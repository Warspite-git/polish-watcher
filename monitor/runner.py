"""Orquestra uma rodada: varre as lojas em paralelo, compara, salva o estado e envia os alertas."""
from __future__ import annotations

import logging
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from . import state as st
from .adapters import ADAPTERS, detect_platform
from .config import Settings, StoreConfig
from .diff import baseline, diff_products, recent_posts, select_variant_fetches
from .fetcher import Fetcher, FetchError
from .links import Shortener
from .models import (LOW_STOCK, NEW, PRICE, REPLENISH, RESTOCK, RETRACT, SOLD_OUT, STORE_CLOSED, STORE_ERROR, STORE_OPEN, STORE_RECOVERED,
                     VARIANT_RESTOCK, Alert, clean_text, describe_counts)
from .telegram import Telegram, caption

logger = logging.getLogger("monitor")

OUTBOX_MAX_AGE = timedelta(hours=24)
OUTBOX_MAX_SIZE = 50


def _mask(store: StoreConfig, text: str) -> str:
    """Esconde nome e domínio de loja privada (os logs do Actions são públicos)."""
    text = clean_text(text)
    if store.private:
        host = (store.url.split("://", 1)[-1]).split("/")[0]
        for secret in sorted({store.name, store.key, host}, key=len, reverse=True):
            if secret:
                text = re.sub(re.escape(secret), store.display, text, flags=re.I)
    return text


def _pname(store: StoreConfig, name: str) -> str:
    """Nome de produto para o log: oculto em loja privada."""
    return "um produto" if store.private else f"'{name}'"


class StoreLog(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        return f"[{self.extra['store'].display}] {_mask(self.extra['store'], str(msg))}", kwargs


@dataclass
class Outcome:
    store: StoreConfig
    alerts: List[Alert] = field(default_factory=list)
    status: str = "?"
    products: int = 0
    available: int = 0
    requests: int = 0
    seconds: float = 0.0
    note: str = ""
    error: Optional[str] = None


def process_store(store: StoreConfig, settings: Settings, now: datetime, state_dir: Path, save: bool) -> Outcome:
    log = StoreLog(logger, {"store": store})
    out = Outcome(store)
    t0 = time.monotonic()
    if store.private and not st.has_key():
        out.status, out.error = "erro", "STATE_KEY não configurada: loja privada ignorada"
        log.error(out.error)
        return out
    state = st.load(store.key, state_dir, private=store.private)
    fetcher = Fetcher(delay=store.delay, allowed_host=store.key)
    now_iso = now.isoformat(timespec="seconds")

    def finish() -> Outcome:
        out.requests = fetcher.requests
        out.seconds = time.monotonic() - t0
        if save:
            st.save(store.key, state, state_dir, private=store.private)
        return out

    try:
        platform = store.platform
        if platform == "auto":
            platform = state.get("platform") or detect_platform(fetcher, store.url)
        adapter = ADAPTERS[platform](store, fetcher, log)
        log.info(f"lendo catálogo ({platform})…")
        scan = adapter.scan()
    except Exception as e:  # uma loja com problema não pode derrubar as outras
        state["errors"] = int(state.get("errors") or 0) + 1
        out.status, out.error = "erro", _mask(store, str(e))
        log.error(f"falhou ({state['errors']}ª vez seguida): {e}")
        if state["errors"] == settings.error_alert_after:
            out.alerts.append(Alert(kind=STORE_ERROR, store=store.name, store_url=store.url, store_key=store.key, store_tag=store.hashtag,
                                    private=store.private,
                                    note=f"{state['errors']} tentativas seguidas falharam. Último erro: {str(e)[:300]}"))
        if store.platform == "auto" and state["errors"] >= 3:
            state["platform"] = None  # tenta detectar a plataforma de novo
        return finish()

    state["platform"] = platform
    if int(state.get("errors") or 0) >= settings.error_alert_after:
        out.alerts.append(Alert(kind=STORE_RECOVERED, store=store.name, store_url=store.url, store_key=store.key,
                                store_tag=store.hashtag, private=store.private))
    state["errors"] = 0
    prev_status = state.get("status")
    state["status"] = out.status = scan.status

    if scan.status == "password":
        out.note = "fechada com senha"
        log.info("loja fechada com senha (/password)")
        if prev_status == "open" and store.alerts.store_status:
            out.alerts.append(Alert(kind=STORE_CLOSED, store=store.name, store_url=store.url, store_key=store.key, store_tag=store.hashtag,
                                    private=store.private,
                                    note="A loja foi fechada com senha. Pode ser lançamento chegando! 👀"))
        return finish()

    out.products = len(scan.products)
    out.available = sum(1 for p in scan.products.values() if p.available)
    log.info(f"{out.products} produtos lidos ({out.available} disponíveis)"
             + ("" if scan.complete else " — varredura INCOMPLETA"))

    if prev_status == "password" and store.alerts.store_status:
        out.alerts.append(Alert(kind=STORE_OPEN, store=store.name, store_url=store.url, store_key=store.key, store_tag=store.hashtag,
                                private=store.private,
                                note="A loja reabriu."))  # sem contar produtos: quantidades não são divulgadas

    if not state.get("baseline"):
        if not scan.complete:
            out.note = "linha de base adiada (varredura incompleta)"
            log.warning(out.note)
            return finish()
        state["products"] = baseline(scan, now)
        state["baseline"] = now_iso
        out.note = "linha de base registrada (sem alertas)"
        log.info(f"primeira execução: {out.note}")
        return finish()

    fetched = set()
    if not adapter.variants_in_listing:
        ids = select_variant_fetches(state["products"], scan, settings.max_product_pages, now, store.wants)
        for pid in ids:
            p = scan.products[pid]
            try:
                variants = adapter.fetch_variants(pid, p.url)
            except Exception as e:
                log.warning(f"não consegui ler variantes de {_pname(store, p.name)}: {e}")
                continue
            if variants:
                p.variants = variants
                fetched.add(pid)
        if ids:
            log.info(f"{len(fetched)}/{len(ids)} páginas de produto abertas para conferir variantes")

    alerts, products = diff_products(store, state["products"], scan, now, fetched)
    state["products"] = products
    alerts = _confirm_retractions(alerts, fetcher, log, store)
    for a in alerts:
        if a.kind == RETRACT:  # os alertas vão ser apagados agora: não tenta de novo nas próximas rodadas
            products.get(a.product_id, {}).pop("posts", None)
    _fill_missing_photos(alerts, store, fetcher, log)
    out.alerts.extend(alerts)
    out.note = describe_counts(a.kind for a in alerts) or "sem novidades"
    log.info(out.note)
    return finish()


LOGO_KINDS = {NEW, RESTOCK, VARIANT_RESTOCK, REPLENISH, LOW_STOCK, PRICE}
OG_IMAGE_RE = re.compile(r'<meta property="og:image(?::secure_url)?" content="([^"]+)"')
LD_LOGO_RE = re.compile(r'"logo"\s*:\s*"([^"]+)"')


def _fill_missing_photos(alerts: List[Alert], store: StoreConfig, fetcher: Fetcher, log):
    """Logo da loja (sites.yaml `logo`, ou o do próprio site): foto de quem não tem foto e
    reserva de quem tem, caso a foto do produto falhe no envio."""
    product_alerts = [a for a in alerts if a.kind in LOGO_KINDS]
    if not product_alerts:
        return
    logo = store.logo or _find_logo(store, fetcher)
    if not logo:
        if any(not a.image for a in product_alerts):
            log.info("alerta(s) sem foto e sem logo da loja: usam a foto do grupo")
        return
    for a in product_alerts:
        if a.image:
            a.fallback_image = logo
        else:
            a.image = logo


def _confirm_retractions(alerts: List[Alert], fetcher: Fetcher, log, store: Optional[StoreConfig] = None) -> List[Alert]:
    """Só apaga o alerta se a página do produto der 404/410 (retirado de verdade).

    Página ainda no ar = a loja só escondeu o produto (ex.: esgotado): o alerta fica.
    """
    confirmed, removed, gone = [], set(), {}
    for a in alerts:
        if a.kind != RETRACT:
            continue
        if a.url not in gone:  # vários anúncios do mesmo produto: abre a página uma vez só
            gone[a.url] = _page_gone(fetcher, a.url)
            if gone[a.url]:
                who = _pname(store, a.name) if store else f"'{a.name}'"
                log.info(f"{who} foi retirado do site (404): o(s) alerta(s) será(ão) apagado(s) do grupo")
        if gone[a.url]:
            confirmed.append(a)
            removed.add(a.product_id)
    kept = [a for a in alerts if a.kind != RETRACT and not (a.kind == SOLD_OUT and a.product_id in removed)]
    return kept + confirmed


def _page_gone(fetcher: Fetcher, url: str) -> bool:
    try:
        fetcher.get(url)
    except FetchError as e:
        return bool(re.search(r"HTTP (404|410)", str(e)))
    return False


def _find_logo(store: StoreConfig, fetcher: Fetcher) -> Optional[str]:
    try:
        page = fetcher.get(store.url + "/").text
    except FetchError:
        return None
    for url in OG_IMAGE_RE.findall(page)[::-1] + LD_LOGO_RE.findall(page):
        url = "https:" + url if url.startswith("//") else url
        if url.startswith("https://") and "no-photo" not in url and "placeholder" not in url:
            return url
    return None


def run(settings: Settings, only: Optional[str] = None, dry_run: bool = False,
        state_dir: Path = st.STATE_DIR, now: Optional[datetime] = None) -> int:
    now = now or datetime.now(timezone.utc)
    stores = [s for s in settings.stores if s.enabled]
    if only:
        q = only.lower()
        stores = [s for s in stores if q in s.key or q in s.name.lower()]
        if not stores:
            logger.error(f"Nenhuma loja corresponde a '{only}'")
            return 2
    save = not dry_run

    with ThreadPoolExecutor(max_workers=max(1, min(8, len(stores)))) as pool:
        outcomes = list(pool.map(lambda s: process_store(s, settings, now, state_dir, save), stores))

    alerts = [a for o in outcomes for a in o.alerts]
    for a in alerts:
        a.created = now.isoformat(timespec="seconds")
    _print_summary(outcomes, len(alerts))

    if dry_run:
        _print_alerts(alerts, settings)
    else:
        _deliver(alerts, settings, state_dir, now)

    _github_output(outcomes, alerts)
    return 1 if outcomes and all(o.error for o in outcomes) else 0


# Grupos do Telegram: o principal (público) e, opcionalmente, um privado que recebe tudo.
CHAT_ENV = {"principal": "TELEGRAM_CHAT_ID", "privado": "TELEGRAM_CHAT_ID_PRIVADO"}


# problemas de leitura de uma loja não são assunto do grupo público
PRIVATE_ONLY_KINDS = {STORE_ERROR, STORE_RECOVERED}


def _targets(a: Alert, chats: dict) -> List[str]:
    """Loja privada ou problema de leitura → só o grupo privado; o resto → principal e privado."""
    if a.private or a.kind in PRIVATE_ONLY_KINDS:
        return ["privado"] if "privado" in chats else []
    return [k for k in ("principal", "privado") if k in chats]


def _for_target(a: Alert, target: str) -> Optional[Alert]:
    """"Esgotou"/apagar alerta respondem à mensagem daquele grupo; sem ela, não há o que fazer."""
    if a.kind in (SOLD_OUT, RETRACT):
        mid = a.reply_targets.get(target) or (a.reply_to if target == "principal" else None)
        if not mid:
            return None
        a.reply_to = mid
    return a


def _deliver(alerts: List[Alert], settings: Settings, state_dir: Path, now: datetime):
    chats = {k: os.environ[v] for k, v in CHAT_ENV.items() if os.environ.get(v)}
    token = os.environ.get("TELEGRAM_TOKEN")
    # sem o grupo principal configurado, os alertas vão para a fila e saem quando ele existir
    routing = chats if "principal" in chats else {**chats, "principal": ""}
    fresh = [replace(a, target=t) for a in alerts for t in _targets(a, routing)]
    dropped = sum(1 for a in alerts if not _targets(a, routing))
    if dropped:
        logger.info(f"{dropped} alerta(s) sem grupo configurado (descartados)")
    pending = [a for a in st.load_outbox(state_dir) if _recent(a, now)]
    for a in pending:
        a.target = a.target or "principal"  # alertas antigos da fila eram do grupo principal
    pending = [a for a in pending if a.target in routing]
    if pending:
        logger.info(f"reenviando {len(pending)} alerta(s) que falharam na rodada anterior")
    queue = pending + fresh
    if not token or "principal" not in chats:
        if queue:
            logger.warning(f"TELEGRAM_TOKEN/TELEGRAM_CHAT_ID não configurados: {len(queue)} alerta(s) guardado(s) para depois")
        st.save_outbox(queue[-OUTBOX_MAX_SIZE:], state_dir)
        return
    show = {"principal": settings.show_stock, "privado": settings.show_stock_private}
    bots = {k: Telegram(token, cid, urgent_stock=settings.urgent_stock, show_stock=show[k])
            for k, cid in chats.items()}
    if settings.guard:  # o bot só funciona nos grupos configurados: sai de qualquer outro
        try:
            for chat in bots["principal"].leave_foreign_chats(allowed=list(chats.values())):
                logger.warning(f"o bot foi adicionado a outro chat e saiu: {clean_text(chat)}")
        except Exception as e:
            logger.warning(f"verificação de chats do Telegram falhou: {bots['principal'].redact(str(e))}")
    failed: List[Alert] = []
    sent: List[Alert] = []
    links = Shortener.from_env(settings.short_links)
    for key, tg in bots.items():
        items = [x for x in (_for_target(a, key) for a in queue if a.target == key) if x is not None]
        if not items:
            continue
        if links:  # links curtos para contar cliques; se o Sink falhar, vai o link original
            links.apply(items, key)
        try:
            failed_here = tg.send_alerts(items, settings.max_individual_alerts)
        except Exception as e:  # nunca perder os alertas por um erro inesperado
            logger.error(f"Telegram ({key}): {tg.redact(str(e))}")
            failed_here = items
        failed += failed_here
        sent += [a for a in items if a not in failed_here]
        logger.info(f"grupo {key}: {len(items) - len(failed_here)} alerta(s) enviado(s)"
                    + (f", {len(failed_here)} para tentar de novo" if failed_here else ""))
    st.save_outbox(failed[-OUTBOX_MAX_SIZE:], state_dir)
    _remember_messages(sent, settings, state_dir, now)


ANNOUNCE_KINDS = {NEW, RESTOCK, VARIANT_RESTOCK, REPLENISH, LOW_STOCK}


def _remember_messages(sent: List[Alert], settings: Settings, state_dir: Path, now: datetime):
    """Guarda qual mensagem anunciou cada produto em cada grupo: todos os anúncios recentes
    em "posts" (para apagar se ele for retirado do site, mesmo que tenha entrado esgotado) e
    o último anúncio de produto disponível em "alert" (para responder "esgotou")."""
    private_keys = {s.key for s in settings.stores if s.private}
    now_iso = now.isoformat(timespec="seconds")
    by_store: dict = {}
    for a in sent:
        if a.kind in ANNOUNCE_KINDS and a.message_id and a.store_key and a.product_id:
            by_store.setdefault(a.store_key, []).append(a)
    # resumo em texto com vários produtos: não é apagado por causa de um só
    shared = Counter((a.target, a.message_id) for a in sent if a.message_id)
    for key, items in by_store.items():
        private = key in private_keys
        if private and not st.has_key():
            continue
        state = st.load(key, state_dir, private=private)
        for a in items:
            rec = (state.get("products") or {}).get(a.product_id)
            if rec is None:
                continue
            if shared[(a.target, a.message_id)] == 1:
                rec["posts"] = posts = recent_posts(rec, now)
                post = next((x for x in posts if x.get("at") == now_iso), None)
                if post is None:
                    post = {"at": now_iso, "msgs": {}}
                    posts.append(post)
                post["msgs"][a.target or "principal"] = a.message_id
            if not (a.available and rec.get("available")):
                continue
            current = rec.get("alert") or {}
            if a.kind == LOW_STOCK and current and current.get("at") != now_iso:
                continue  # "esgotou" responde ao anúncio original (novidade/restock), não ao "últimas unidades"
            if current.get("at") != now_iso:
                current = {"at": now_iso, "msgs": {}}
            current.setdefault("msgs", {})[a.target or "principal"] = a.message_id
            current.pop("msg", None)
            rec["alert"] = current
        st.save(key, state, state_dir, private=private)


def _recent(a: Alert, now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(a.created) <= OUTBOX_MAX_AGE
    except (TypeError, ValueError):
        return False


def _print_summary(outcomes: List[Outcome], n_alerts: int):
    logger.info("=" * 78)
    logger.info(f"{'Loja':<22}{'Status':<9}{'Produtos':>9}{'Disp.':>7}{'Req.':>6}{'Tempo':>7}  Resultado")
    for o in outcomes:
        result = o.error[:60] if o.error else o.note
        logger.info(f"{o.store.display[:21]:<22}{o.status:<9}{o.products:>9}{o.available:>7}{o.requests:>6}"
                    f"{o.seconds:>6.0f}s  {result}")
    logger.info(f"Total de alertas nesta rodada: {n_alerts}")
    logger.info("=" * 78)

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        rows = ["| Loja | Status | Produtos | Disponíveis | Requisições | Tempo | Resultado |",
                "|---|---|---:|---:|---:|---:|---|"]
        for o in outcomes:
            result = f"❌ {o.error[:120]}" if o.error else o.note
            rows.append(f"| {o.store.display} | {o.status} | {o.products} | {o.available} | {o.requests} "
                        f"| {o.seconds:.0f}s | {result} |")
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(f"### Polish Watcher — {n_alerts} alerta(s)\n\n" + "\n".join(rows) + "\n")


def _print_alerts(alerts: List[Alert], settings: Settings):
    if not alerts:
        logger.info("[dry-run] nenhum alerta")
        return
    logger.info(f"[dry-run] {len(alerts)} alerta(s) que seriam enviados:")
    for a in alerts:
        print("-" * 60)
        if a.private and os.environ.get("GITHUB_ACTIONS"):
            print("(alerta de loja privada: oculto no log público)")
            continue
        print(caption(a, settings.urgent_stock, show_stock=settings.show_stock))
        if a.image:
            print(f"(foto: {a.image})")
    print("-" * 60)


def _github_output(outcomes: List[Outcome], alerts: List[Alert]):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    # a mensagem do commit é pública: não conta alertas de lojas privadas
    summary = describe_counts(a.kind for a in alerts if not a.private) or "sem alertas"
    errors = sum(1 for o in outcomes if o.error and not o.store.private)
    if errors:
        summary += f", {errors} loja(s) com erro"
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"summary={summary}\n")
