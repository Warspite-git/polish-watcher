"""Links curtos com contagem de cliques (Sink, rodando no Cloudflare).

Cada alerta ganha um link curto próprio em cada grupo, e cada loja um link fixo por grupo
para o botão "Ver a loja". O Sink conta os cliques e o painel dele mostra os números.

Regras:
- o alerta nunca espera nem falha por causa disto: se o Sink não responder, o alerta sai
  com o link original e o encurtador fica desligado até o fim da rodada;
- o código do link (slug) é calculado aqui, com uma chave derivada do SINK_TOKEN: o bot
  sabe o link sem depender da resposta da API, um reenvio reaproveita o mesmo link e
  ninguém consegue adivinhar o link de uma loja (as lojas privadas são segredo);
- o painel do Sink (só o dono acessa) mostra o nome real de todas as lojas, inclusive as
  privadas; nenhum nome de loja nem URL vai para o log (os logs do Actions são públicos);
- só ganha link curto o endereço que fica no domínio da própria loja: o domínio dos links
  nunca serve de fachada para um site de fora (página de loja adulterada, por exemplo).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from .models import RETRACT, SOLD_OUT, STORE_ERROR, STORE_RECOVERED, Alert, clean_text

logger = logging.getLogger("monitor")

TOKEN_ENV = "SINK_TOKEN"
SLUG_LENGTH = 10   # 50 bits: sem risco de dois links caírem no mesmo código
TIMEOUT = 4.0      # segundos por pedido ao Sink
WORKERS = 6        # pedidos em paralelo (lançamento com dezenas de alertas)
BUDGET = 20.0      # segundos no total por rodada: passou disso, o resto vai com o link original

# sem botão de link (resposta "esgotou", apagar alerta) ou só de interesse interno (erros de leitura)
SKIP_KINDS = {SOLD_OUT, RETRACT, STORE_ERROR, STORE_RECOVERED}

# etiqueta do tipo de alerta no Sink, igual às hashtags dos alertas
KIND_TAGS = {
    "new": "novidade", "restock": "restock", "variant_restock": "restock", "replenish": "reposicao",
    "low_stock": "ultimasunidades", "price": "preco", "store_open": "lojaaberta", "store_closed": "lojafechada",
}
STORE_BUTTON_TAG = "ver-loja"

Key = Tuple[str, str]  # (slug, url)


def _is_web(url: str) -> bool:
    return str(url or "").startswith(("https://", "http://"))


def _host(url: str) -> str:
    try:
        host = (urlparse(str(url)).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def same_site(url: str, store_url: str) -> bool:
    """O endereço fica no domínio da loja (ou num subdomínio dele)?"""
    host, store = _host(url), _host(store_url)
    return bool(host and store) and (host == store or host.endswith("." + store))


def _plain(text: str) -> str:
    """Texto para o painel do Sink: sem caracteres de HTML (o nome do produto vem da loja)."""
    return "".join(c for c in clean_text(text) if c not in "<>&\"'`")


def tag(text: str) -> str:
    """Etiqueta do Sink: minúsculas, letras/números separados por hífen, até 32 caracteres."""
    text = unicodedata.normalize("NFKD", str(text).lower())
    text = "".join(c if c.isascii() and c.isalnum() else "-" for c in text if not unicodedata.combining(c))
    return "-".join(p for p in text.split("-") if p)[:32].strip("-")


class Shortener:
    def __init__(self, base_url: str, token: str, timeout: float = TIMEOUT, budget: float = BUDGET):
        self.base = base_url.rstrip("/")
        self._token = token
        self._key = hashlib.sha256(b"polish-watcher/slug\n" + token.encode()).digest()
        self.timeout = timeout
        self.budget = budget
        self._deadline: Optional[float] = None  # começa a contar no primeiro pedido
        self.broken = False   # o Sink falhou nesta rodada: o resto vai com o link original
        self._cache: Dict[Key, str] = {}

    def __repr__(self) -> str:  # nunca mostrar o token
        return f"Shortener({self.base!r})"

    @classmethod
    def from_env(cls, base_url: str) -> Optional["Shortener"]:
        """Encurtador configurado (links_curtos no sites.yaml + segredo SINK_TOKEN) ou None."""
        if not base_url:
            return None
        token = os.environ.get(TOKEN_ENV, "").strip()
        if not token:
            logger.info(f"links curtos: {TOKEN_ENV} não configurado; os alertas vão com o link original")
            return None
        return cls(base_url, token)

    # --- códigos dos links

    def slug(self, *parts: str) -> str:
        digest = hmac.new(self._key, "\n".join(parts).encode(), hashlib.sha256).digest()
        return base64.b32encode(digest).decode().lower()[:SLUG_LENGTH]

    def alert_slug(self, a: Alert, target: str) -> str:
        """Um link por alerta e por grupo (o reenvio de um alerta que falhou usa o mesmo)."""
        url = a.store_url if a.is_store_alert else a.url
        return self.slug("alerta", target, a.kind, url, a.created)

    def store_slug(self, a: Alert, target: str) -> str:
        """Botão "Ver a loja": um link fixo por loja e por grupo."""
        return self.slug("loja", target, a.store_url)

    # --- aplicação

    def apply(self, alerts: List[Alert], target: str) -> None:
        """Preenche link/store_link dos alertas de um grupo. Nunca levanta exceção."""
        try:
            jobs: Dict[Key, dict] = {}
            wanted: List[Tuple[Alert, str, Key]] = []
            off_site = 0

            def want(a: Alert, field_name: str, url: str, slug: str, kind_tag: str):
                if getattr(a, field_name) or not _is_web(url):
                    return
                key = (slug, url)
                jobs.setdefault(key, self._body(a, target, url, slug, kind_tag))
                wanted.append((a, field_name, key))

            for a in alerts:
                if a.kind in SKIP_KINDS:
                    continue
                kind_tag = KIND_TAGS.get(a.kind, tag(a.kind))
                if a.is_store_alert:  # loja aberta/fechada: o botão da loja é o próprio alerta
                    want(a, "store_link", a.store_url, self.alert_slug(a, target), kind_tag)
                else:
                    if same_site(a.url, a.store_url):
                        want(a, "link", a.url, self.alert_slug(a, target), kind_tag)
                    elif _is_web(a.url) and not a.link:
                        off_site += 1
                    want(a, "store_link", a.store_url, self.store_slug(a, target), STORE_BUTTON_TAG)
            if off_site:  # sem URL nem loja no log: só a contagem
                logger.info(f"links curtos: {off_site} produto(s) com endereço fora do domínio da loja "
                            "ficaram com o link original")

            todo = [k for k in jobs if k not in self._cache]
            if todo and not self.broken:
                if self._deadline is None:
                    self._deadline = time.monotonic() + self.budget
                with ThreadPoolExecutor(max_workers=min(WORKERS, len(todo))) as pool:
                    for key, link in zip(todo, pool.map(lambda k: self._create(jobs[k]), todo)):
                        if link:
                            self._cache[key] = link
            for a, field_name, key in wanted:
                if key in self._cache:
                    setattr(a, field_name, self._cache[key])
        except Exception as e:  # nunca derrubar o envio por causa da contagem de cliques
            self.broken = True
            logger.warning(f"links curtos desligados nesta rodada: {type(e).__name__}")

    def test_link(self, url: str) -> Optional[str]:
        """Link de teste (etiqueta "teste"): confere token, domínio e banco antes de ligar o recurso."""
        return self._create({"url": url, "slug": self.slug("teste", url), "tags": ["teste"],
                             "comment": "teste do Polish Watcher (pode apagar)"})

    def _body(self, a: Alert, target: str, url: str, slug: str, kind_tag: str) -> dict:
        store = _plain(a.store) or "loja"
        comment = f"{store} · {kind_tag}" if a.is_store_alert or kind_tag == STORE_BUTTON_TAG \
            else f"{store} · {_plain(a.name)[:150]} · {kind_tag}"
        store_tag = (a.store_tag.split() or [a.store])[0]
        tags = [t for t in (tag(store_tag), kind_tag, tag(target)) if t]
        return {"url": url, "slug": slug, "tags": list(dict.fromkeys(tags)), "comment": comment[:300]}

    def _create(self, body: dict) -> Optional[str]:
        """Cria o link (ou reaproveita o que já existe com o mesmo código). None = falhou."""
        if self.broken:
            return None
        if self._deadline is not None and time.monotonic() > self._deadline:
            self._fail(f"mais de {self.budget:.0f} s para criar os links")
            return None
        try:
            # sem seguir redirecionamentos: a API nunca redireciona, e o token não sai do Sink
            r = requests.post(f"{self.base}/api/link/upsert", json=body, timeout=self.timeout,
                              headers={"Authorization": f"Bearer {self._token}"},
                              allow_redirects=False, stream=True)
        except Exception as e:  # a mensagem pode trazer detalhes do pedido: só o tipo vai para o log
            self._fail(type(e).__name__)
            return None
        status = r.status_code
        try:
            r.close()  # a resposta não é lida: o link é calculado aqui
        except Exception:
            pass
        if not 200 <= status < 300:
            self._fail(f"HTTP {status}")
            return None
        return f"{self.base}/{body['slug']}"

    def _fail(self, why: str):
        if not self.broken:
            self.broken = True
            logger.warning(f"links curtos desligados nesta rodada (Sink: {why}); os alertas vão com o link original")
