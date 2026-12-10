"""Links curtos (Sink): contam cliques sem nunca atrasar, derrubar ou vazar nada."""
import json
import logging
import re

import pytest
import requests

from monitor import links as lk
from monitor.config import ConfigError, load_settings, parse_short_links
from monitor.links import Shortener
from monitor.models import Alert, Product, ScanResult
from monitor.telegram import buttons, caption, compact_line
from tests.test_private_group import posts, run_round, scan_of, setup  # noqa: F401 (fixture)

BASE = "https://go.polish.test"
TOKEN = "token-secreto-do-sink-123"


class FakeSink:
    """Finge ser o Sink: guarda os pedidos e responde com o status escolhido."""

    def __init__(self, status=200, error=None):
        self.status, self.error, self.calls = status, error, []

    def __call__(self, url, json=None, headers=None, timeout=None, **kwargs):
        self.calls.append({"url": url, "body": json, "headers": headers, "timeout": timeout, **kwargs})
        if self.error:
            raise self.error
        return type("R", (), {"status_code": self.status, "close": lambda self: None})()

    @property
    def bodies(self):
        return [c["body"] for c in self.calls]


@pytest.fixture
def sink(monkeypatch):
    fake = FakeSink()
    monkeypatch.setattr(lk.requests, "post", fake)
    return fake


def alert(i=1, kind="new", store="Loja Boa", **kw):
    data = dict(kind=kind, store=store, store_url="https://loja.test", name=f"Esmalte {i}",
                url=f"https://loja.test/produtos/{i}/", created="2026-12-09T12:00:00+00:00",
                store_key="loja.test", store_tag="LojaBoa", product_id=str(i))
    data.update(kw)
    return Alert(**data)


# ---------------------------------------------------------------- códigos dos links

def test_slug_is_valid_stable_and_depends_on_the_token():
    s = Shortener(BASE, TOKEN)
    a = alert()
    slug = s.alert_slug(a, "principal")
    assert re.fullmatch(r"[a-z0-9]{10}", slug)  # formato aceito pelo Sink
    assert slug == Shortener(BASE, TOKEN).alert_slug(a, "principal")  # reenvio: mesmo link
    others = {s.alert_slug(a, "privado"), s.alert_slug(alert(kind="restock"), "principal"),
              s.alert_slug(alert(created="2026-12-10T12:00:00+00:00"), "principal"),
              s.alert_slug(alert(2), "principal"), Shortener(BASE, "outro-token").alert_slug(a, "principal")}
    assert slug not in others and len(others) == 5
    # sem o token, ninguém calcula o link de uma loja (a lista de lojas privadas é segredo)
    assert s.store_slug(a, "principal") != Shortener(BASE, "outro-token").store_slug(a, "principal")


def test_token_never_in_repr():
    assert TOKEN not in repr(Shortener(BASE, TOKEN))


# ---------------------------------------------------------------- criação dos links

def test_apply_fills_short_links_and_sends_expected_request(sink):
    s = Shortener(BASE, TOKEN)
    a = alert()
    s.apply([a], "principal")
    assert a.link == f"{BASE}/{s.alert_slug(a, 'principal')}"
    assert a.store_link == f"{BASE}/{s.store_slug(a, 'principal')}"
    assert a.url == "https://loja.test/produtos/1/"  # a URL original não muda
    by_url = {c["body"]["url"]: c for c in sink.calls}
    product = by_url["https://loja.test/produtos/1/"]
    assert product["url"] == f"{BASE}/api/link/upsert"
    assert product["headers"] == {"Authorization": f"Bearer {TOKEN}"}
    assert product["timeout"] == lk.TIMEOUT
    assert product["body"]["tags"] == ["lojaboa", "novidade", "principal"]
    assert product["body"]["comment"] == "Loja Boa · Esmalte 1 · novidade"
    assert by_url["https://loja.test"]["body"]["tags"] == ["lojaboa", "ver-loja", "principal"]


def test_buttons_and_text_links_use_the_short_links():
    a = alert(link=f"{BASE}/abc", store_link=f"{BASE}/loja")
    row = buttons(a)["inline_keyboard"][0]
    assert [b["url"] for b in row] == [f"{BASE}/abc", f"{BASE}/loja"]
    assert f'href="{BASE}/abc"' in caption(a, with_link=True)
    assert f'href="{BASE}/abc"' in compact_line(a)
    store = alert(kind="store_open", store_link=f"{BASE}/aberta")
    assert buttons(store)["inline_keyboard"][0][0]["url"] == f"{BASE}/aberta"
    assert f'href="{BASE}/aberta"' in caption(store, with_link=True)
    plain = alert()  # sem link curto: continua com a URL original
    assert [b["url"] for b in buttons(plain)["inline_keyboard"][0]] == ["https://loja.test/produtos/1/", "https://loja.test"]


def test_store_button_link_is_one_per_store_and_group(sink):
    s = Shortener(BASE, TOKEN)
    pub = [alert(1), alert(2)]
    s.apply(pub, "principal")
    assert pub[0].store_link == pub[1].store_link and pub[0].link != pub[1].link
    assert len(sink.calls) == 3  # dois produtos + uma loja
    priv = [alert(1)]
    s.apply(priv, "privado")
    assert priv[0].store_link != pub[0].store_link and priv[0].link != pub[0].link


def test_store_alerts_reuse_the_fixed_store_link(sink):
    """Loja aberta/fechada leva à página principal: usa o mesmo link fixo do botão "Ver a loja",
    em todas as rodadas, sem criar um link novo a cada aviso."""
    product = alert()
    Shortener(BASE, TOKEN).apply([product], "principal")
    opened = alert(kind="store_open", url="", name="", created="2026-12-10T10:00:00+00:00")
    closed = alert(kind="store_closed", url="", name="", created="2026-12-11T10:00:00+00:00")
    Shortener(BASE, TOKEN).apply([opened], "principal")  # outra rodada
    Shortener(BASE, TOKEN).apply([closed], "principal")
    assert opened.store_link == closed.store_link == product.store_link
    assert not opened.link and not closed.link
    store_bodies = [b for b in sink.bodies if b["slug"] == product.store_link.rsplit("/", 1)[-1]]
    assert len(store_bodies) == 3 and all(b == store_bodies[0] for b in store_bodies)  # o mesmo link, sem mudar
    assert store_bodies[0]["tags"] == ["lojaboa", "ver-loja", "principal"]
    assert store_bodies[0]["comment"] == "Loja Boa · ver-loja"
    privado = alert(kind="store_open", url="", name="")
    Shortener(BASE, TOKEN).apply([privado], "privado")
    assert privado.store_link != opened.store_link  # cada grupo com o seu


def test_alert_that_already_has_links_is_not_recreated(sink):
    """Alerta que volta da fila de reenvio já traz os links curtos."""
    a = alert()
    Shortener(BASE, TOKEN).apply([a], "principal")
    again = Alert.from_dict(a.to_dict())
    assert again.link == a.link and again.store_link == a.store_link
    sink.calls.clear()
    Shortener(BASE, TOKEN).apply([again], "principal")
    assert sink.calls == []


def test_skips_alerts_without_buttons_and_bad_urls(sink):
    s = Shortener(BASE, TOKEN)
    skipped = [alert(kind=k) for k in ("sold_out", "retract", "store_error", "store_recovered")]
    bad = alert(url="javascript:alert(1)", store_url="ftp://loja.test")
    s.apply(skipped + [bad], "principal")
    assert sink.calls == [] and not any(a.link or a.store_link for a in skipped + [bad])


# ---------------------------------------------------------------- falhas

def test_sink_down_falls_back_to_original_links_and_stops_trying(monkeypatch, caplog):
    fake = FakeSink(error=requests.ConnectionError(f"falhou {BASE} {TOKEN}"))
    monkeypatch.setattr(lk.requests, "post", fake)
    s = Shortener(BASE, TOKEN)
    items = [alert(i) for i in range(20)]
    with caplog.at_level(logging.WARNING):
        s.apply(items, "principal")
        s.apply([alert(99)], "privado")
    assert not any(a.link or a.store_link for a in items)
    assert len(fake.calls) <= lk.WORKERS  # desiste na primeira falha (pedidos já em voo podem terminar)
    assert [b["url"] for b in buttons(items[0])["inline_keyboard"][0]] == ["https://loja.test/produtos/0/", "https://loja.test"]
    assert caplog.text.count("links curtos desligados") == 1 and "ConnectionError" in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("status", [401, 423, 500])
def test_http_error_falls_back_without_leaking(monkeypatch, caplog, status):
    monkeypatch.setattr(lk.requests, "post", FakeSink(status=status))
    a = alert(private=True, store="Loja Secreta", store_key="secreta.test", url="https://secreta.test/p/1/")
    with caplog.at_level(logging.WARNING):
        Shortener(BASE, TOKEN).apply([a], "privado")
    assert not a.link and f"HTTP {status}" in caplog.text
    for secret in (TOKEN, "secreta", "Secreta"):
        assert secret not in caplog.text


def test_unexpected_error_never_reaches_the_sender(monkeypatch):
    s = Shortener(BASE, TOKEN)
    monkeypatch.setattr(s, "_body", lambda *a: 1 / 0)
    a = alert()
    s.apply([a], "principal")  # não levanta
    assert not a.link and s.broken


# ---------------------------------------------------------------- lojas privadas

def test_private_store_uses_real_name_in_sink_but_never_in_logs(sink, caplog):
    """O painel do Sink é só do dono: lá a loja privada aparece com o nome real (decisão do dono).
    Os logs continuam sem nome nem URL."""
    s = Shortener(BASE, TOKEN)
    a = alert(private=True, store="Loja Secreta", store_key="secreta.test", store_tag="LojaSecreta",
              name="Esmalte Secreto", url="https://secreta.test/p/1/", store_url="https://secreta.test")
    with caplog.at_level(logging.DEBUG):
        s.apply([a], "privado")
    assert a.link and a.store_link
    assert {b["comment"] for b in sink.bodies} == {"Loja Secreta · Esmalte Secreto · novidade", "Loja Secreta · ver-loja"}
    assert all(b["tags"][0] == "lojasecreta" and "privado" in b["tags"] for b in sink.bodies)
    assert "ecret" not in caplog.text


# ---------------------------------------------------------------- configuração

def test_from_env_needs_address_and_token(monkeypatch, caplog):
    monkeypatch.delenv(lk.TOKEN_ENV, raising=False)
    assert Shortener.from_env("") is None
    with caplog.at_level(logging.INFO):
        assert Shortener.from_env(BASE) is None
    assert "SINK_TOKEN não configurado" in caplog.text
    monkeypatch.setenv(lk.TOKEN_ENV, TOKEN)
    assert Shortener.from_env(BASE + "/").base == BASE


def test_links_curtos_config(tmp_path):
    cfg = tmp_path / "sites.yaml"
    cfg.write_text("telegram:\n  links_curtos: https://go.polish.test/\nlojas:\n  - url: https://a.test\n")
    assert load_settings(str(cfg), private_yaml="").short_links == BASE
    cfg.write_text("lojas:\n  - url: https://a.test\n")
    assert load_settings(str(cfg), private_yaml="").short_links == ""
    assert parse_short_links("") == "" and parse_short_links(None) == ""
    for bad in ("http://go.polish.test", "https://go.polish.test/caminho", "go.polish.test",
                "https://user@go.polish.test", "https://go.polish.test?x=1"):
        with pytest.raises(ConfigError):
            parse_short_links(bad)


def scan_on(host, *items):
    """Como scan_of, mas com os produtos no domínio da própria loja."""
    return ScanResult(status="open", products={
        pid: Product(id=pid, name=name, url=f"https://{host}/produtos/{pid}/", available=avail, stock=stock,
                     price=60.0, image=f"https://img.test/{pid}.jpg") for pid, name, avail, stock in items})


# ---------------------------------------------------------------- reforços da auditoria

def test_off_site_product_url_keeps_original_link(sink, caplog):
    """Página de loja adulterada apontando para outro site: o domínio dos links não vira fachada."""
    s = Shortener(BASE, TOKEN)
    evil = alert(url="https://golpe.test/loja.test/produtos/1/")
    sub = alert(2, url="https://shop.loja.test/produtos/2/")  # subdomínio da loja: ok
    www = alert(3, url="https://www.loja.test/produtos/3/")
    with caplog.at_level(logging.INFO):
        s.apply([evil, sub, www], "principal")
    assert not evil.link and evil.store_link  # o botão da loja continua contando
    assert sub.link and www.link
    assert "1 produto(s) com endereço fora do domínio" in caplog.text and "golpe" not in caplog.text
    assert lk.same_site("https://loja.test.golpe.test/x", "https://loja.test") is False
    assert lk.same_site("https://xloja.test/x", "https://loja.test") is False


def test_time_budget_falls_back_to_original_links(sink, caplog):
    s = Shortener(BASE, TOKEN, budget=-1)  # prazo já estourado
    a = alert()
    with caplog.at_level(logging.WARNING):
        s.apply([a], "principal")
    assert sink.calls == [] and not a.link and "links curtos desligados" in caplog.text


def test_request_never_follows_redirects(monkeypatch, caplog):
    fake = FakeSink(status=302)  # ex.: domínio apontando para outro lugar
    monkeypatch.setattr(lk.requests, "post", fake)
    a = alert()
    with caplog.at_level(logging.WARNING):
        Shortener(BASE, TOKEN).apply([a], "principal")
    assert fake.calls and all(c["allow_redirects"] is False for c in fake.calls)
    assert not a.link and "HTTP 302" in caplog.text


def test_comment_sent_to_sink_has_no_html(sink):
    a = alert(name='<img src=x onerror="alert(1)"> Esmalte', store="Loja <b>Boa</b>")
    Shortener(BASE, TOKEN).apply([a], "principal")
    for body in sink.bodies:
        assert not set(body["comment"]) & set("<>&\"'`")
        assert all(re.fullmatch(r"[a-z0-9-]{1,32}", t) for t in body["tags"])


# ---------------------------------------------------------------- rodada completa

def _buttons(sent, chat):
    return [[b["url"] for b in json.loads(d["reply_markup"])["inline_keyboard"][0]]
            for c, m, d in sent if c == chat and "reply_markup" in d]


def test_full_round_sends_short_links_per_group(setup, monkeypatch, sink):
    settings, state_dir, sent = setup
    settings.short_links = BASE
    monkeypatch.setenv(lk.TOKEN_ENV, TOKEN)
    run_round(settings, state_dir, scan_on("publica.test", ("1", "Esmalte A", False, 0)),
              scan_on("www.secreta.test", ("9", "Esmalte Secreto", False, 0)))
    run_round(settings, state_dir, scan_on("publica.test", ("1", "Esmalte A", True, 30)),
              scan_on("www.secreta.test", ("9", "Esmalte Secreto", True, 12)))
    (pub,) = _buttons(sent, "-100PUBLICO")
    priv = _buttons(sent, "-555PRIVADO")
    assert len(priv) == 2
    assert all(u.startswith(BASE + "/") for row in [pub, *priv] for u in row)
    assert not set(pub) & {u for row in priv for u in row}  # cada grupo com os seus links
    # loja privada: links só com a etiqueta do grupo privado
    assert not any("secreta" in b["url"] for b in sink.bodies if "principal" in b["tags"])
    assert any("secreta" in b["url"] and "privado" in b["tags"] for b in sink.bodies)


def test_full_round_without_sink_keeps_original_links(setup, monkeypatch):
    settings, state_dir, sent = setup
    settings.short_links = BASE
    monkeypatch.setenv(lk.TOKEN_ENV, TOKEN)
    monkeypatch.setattr(lk.requests, "post", FakeSink(error=requests.Timeout()))
    run_round(settings, state_dir, scan_of(("1", "Esmalte A", False, 0)), scan_of(("9", "S", False, 0)))
    run_round(settings, state_dir, scan_of(("1", "Esmalte A", True, 30)), scan_of(("9", "S", False, 0)))
    (pub,) = _buttons(sent, "-100PUBLICO")
    assert pub == ["https://x.test/1", "https://publica.test"]
    assert len(posts(sent, "-100PUBLICO")) == 1  # o alerta saiu normalmente


def test_feature_off_makes_no_requests(setup, monkeypatch, sink):
    settings, state_dir, sent = setup
    monkeypatch.setenv(lk.TOKEN_ENV, TOKEN)  # token sem links_curtos: continua desligado
    run_round(settings, state_dir, scan_of(("1", "A", False, 0)), scan_of(("9", "S", False, 0)))
    run_round(settings, state_dir, scan_of(("1", "A", True, 30)), scan_of(("9", "S", False, 0)))
    assert sink.calls == [] and _buttons(sent, "-100PUBLICO") == [["https://x.test/1", "https://publica.test"]]


# ---------------------------------------------------------------- comando de teste

def test_test_links_command(monkeypatch, sink, capsys, tmp_path):
    from monitor.__main__ import main
    monkeypatch.chdir(tmp_path)  # longe do .env de verdade (o comando carrega o .env da pasta)
    (tmp_path / "sites.yaml").write_text("lojas:\n  - url: https://a.test\n")
    monkeypatch.setenv("SITES_PRIVADOS", "")
    monkeypatch.setenv(lk.TOKEN_ENV, TOKEN)
    assert main(["test-links", "--sink", BASE]) == 0
    (body,) = sink.bodies
    assert body["tags"] == ["teste"] and body["url"].startswith("https://")
    assert f"{BASE}/{body['slug']}" in capsys.readouterr().out
