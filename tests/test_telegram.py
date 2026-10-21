from monitor.models import Alert
import json

from monitor.telegram import CAPTION_LIMIT, Telegram, TelegramError, brl, caption, visible_len


def alert(i=1, kind="new", image=True, store="Loja"):
    return Alert(kind=kind, store=store, store_url="https://loja.test", name=f"Esmalte <{i}> & cia",
                 url=f"https://loja.test/produtos/{i}/?a=1&b=2",
                 image=f"https://img.test/{i}.jpg" if image else None, price=65.0, stock=3)


def test_brl():
    assert brl(65) == "R$ 65,00"
    assert brl(1234.5) == "R$ 1.234,50"
    assert brl(None) == "—"


def test_caption_escapes_html():
    text = caption(alert())
    assert "🆕 <b>NOVIDADE</b> · Loja" in text
    assert "<b>Esmalte &lt;1&gt; &amp; cia</b>" in text
    assert "R$ 65,00" in text and "🔥 Só 3 unidades. Corre!" in text
    assert text.endswith("#Loja #novidade")
    # sem botões (fallback), o link vai escapado no texto
    assert 'href="https://loja.test/produtos/1/?a=1&amp;b=2"' in caption(alert(), with_link=True)


def test_price_caption():
    a = alert(kind="price")
    a.old_price = 70
    assert "<s>R$ 70,00</s> → <b>R$ 65,00</b>" in caption(a)


class FakeTelegram(Telegram):
    def __init__(self):
        super().__init__("TOKEN", "123")
        self.calls = []

    def call(self, method, data=None, files=None, retries=3):
        self.calls.append((method, data))
        return {}


def test_few_alerts_go_individually_with_photo():
    tg = FakeTelegram()
    failed = tg.send_alerts([alert(i) for i in range(3)], max_individual=10)
    assert failed == []
    assert [m for m, _ in tg.calls] == ["sendPhoto"] * 3


def test_many_alerts_are_grouped_in_albums(monkeypatch):
    import monitor.telegram as tgmod
    monkeypatch.setattr(tgmod, "download_photo", lambda url: b"\xff\xd8\xffJPEG" if url else None)
    tg = FakeTelegram()
    alerts = [alert(i) for i in range(23)] + [alert(99, image=False)]
    tg.send_alerts(alerts, max_individual=10)
    methods = [m for m, _ in tg.calls if m != "getChat"]
    # 23 com foto → álbuns de 10 + 10 + 3; o sem foto vai no resumo em texto
    assert methods == ["sendMediaGroup", "sendMediaGroup", "sendMediaGroup", "sendMessage"]
    import json
    media = json.loads(tg.calls[0][1]["media"])
    assert len(media) == 10 and visible_len(media[0]["caption"]) <= CAPTION_LIMIT
    assert "(1/3)" in media[0]["caption"]


def test_store_alerts_are_text():
    tg = FakeTelegram()
    a = Alert(kind="store_open", store="Nothing Basic", store_url="https://nb.test", note="reabriu")
    tg.send_alerts([a])
    assert tg.calls[0][0] == "sendMessage"
    assert "🔓" in tg.calls[0][1]["text"]


def test_token_is_redacted():
    tg = Telegram("123:SECRET", "1")
    assert "SECRET" not in tg.redact("erro em https://api.telegram.org/bot123:SECRET/sendPhoto")


def test_follows_supergroup_migration(monkeypatch):
    import monitor.telegram as tgmod

    class R:
        def __init__(self, status, body):
            self.status_code, self._body = status, body

        def json(self):
            return self._body

    sent = []

    def fake_post(url, data=None, files=None, timeout=None):
        sent.append(data["chat_id"])
        if data["chat_id"] == "-555":
            return R(400, {"ok": False, "description": "Bad Request: group chat was upgraded to a supergroup chat",
                           "parameters": {"migrate_to_chat_id": -100555}})
        return R(200, {"ok": True, "result": {}})

    monkeypatch.setattr(tgmod.requests, "post", fake_post)
    monkeypatch.setattr(tgmod, "MIN_INTERVAL", 0)
    tg = Telegram("T", "-555")
    tg.send_text("oi")
    assert sent == ["-555", "-100555"] and tg.chat_id == "-100555"


# ------------------------------------------------------------ bot só no grupo configurado

class GuardTelegram(Telegram):
    def __init__(self, updates, bot_status="administrator"):
        super().__init__("T", "-100111")
        self.updates, self.bot_status, self.left, self.acked = updates, bot_status, [], None

    def call(self, method, data=None, files=None, retries=3):
        if method == "getUpdates":
            if data and "offset" in data:
                self.acked = data["offset"]
                return []
            return self.updates
        if method == "getMe":
            return {"id": 42}
        if method == "getChatMember":
            return {"status": self.bot_status}
        if method == "leaveChat":
            self.left.append(data["chat_id"])
            return True


def added(update_id, chat_id, chat_type="group", status="member"):
    return {"update_id": update_id, "my_chat_member": {
        "chat": {"id": chat_id, "type": chat_type, "title": f"chat {chat_id}"},
        "old_chat_member": {"status": "left"}, "new_chat_member": {"status": status}}}


def test_leaves_foreign_groups_but_not_channels():
    tg = GuardTelegram([added(1, -100111), added(2, -999), added(3, -100222, "channel", "administrator"),
                        added(4, 7, "private")])
    left = tg.leave_foreign_chats()
    # grupos alheios: sai. Canais: só avisa (pode ser o seu canal sendo montado)
    assert tg.left == ["-999"] and len(left) == 1
    assert tg.acked == 5  # atualizações confirmadas


def test_keeps_supergroup_migrated_from_configured_group():
    tg = GuardTelegram([added(1, -100333, "supergroup"),
                        {"update_id": 2, "message": {"chat": {"id": -100333, "type": "supergroup"},
                                                     "migrate_from_chat_id": -100111}}])
    assert tg.leave_foreign_chats() == [] and tg.left == []


def test_does_not_leave_anything_if_bot_not_in_configured_group():
    tg = GuardTelegram([added(1, -999)], bot_status="left")
    assert tg.leave_foreign_chats() == [] and tg.left == []


def test_ignores_chats_already_left():
    tg = GuardTelegram([added(1, -999), added(2, -999, status="kicked")])
    assert tg.leave_foreign_chats() == [] and tg.left == []


# ------------------------------------------------------------ formato novo

from monitor.models import Alert as A
from monitor.telegram import buttons, hashtag, tags


def test_hashtags():
    assert hashtag("By Ana Lima") == "#ByAnaLima"
    assert hashtag("Minha Loja de Esmaltes") == "#MinhaLojaDeEsmaltes"
    assert hashtag("Ésmalte Bónito!") == "#EsmalteBonito"
    assert hashtag("9 Lives") == "#Loja9Lives"
    assert tags(A(kind="restock", store="Luz da Lua", store_url="")) == "#LuzDaLua #restock"
    assert tags(A(kind="store_open", store="X", store_url="", store_tag="MinhaMarca")) == "#MinhaMarca #lojaaberta"


def test_urgency_and_stock_lines():
    one = alert(); one.stock = 1
    assert "🔥 Última unidade. Corre!" in caption(one)
    many = alert(); many.stock = 30
    assert "💰 R$ 65,00 · 📦 30 unidades" in caption(many) and "🔥" not in caption(many)
    unlimited = alert(); unlimited.stock = None
    assert "📦 disponível" in caption(unlimited)
    assert "🔥" not in caption(alert(), urgent_stock=2)  # limite configurável


def test_buttons():
    b = buttons(alert())["inline_keyboard"][0]
    assert [x["text"] for x in b] == ["🛒 Comprar agora", "🏪 Ver a loja"]
    assert b[0]["url"] == "https://loja.test/produtos/1/?a=1&b=2"
    store = A(kind="store_open", store="L", store_url="https://loja.test")
    assert buttons(store)["inline_keyboard"][0] == [{"text": "🏪 Abrir a loja", "url": "https://loja.test"}]
    assert buttons(A(kind="sold_out", store="L", store_url="https://loja.test")) is None
    bad = alert(); bad.url = "javascript:alert(1)"
    assert [x["text"] for x in buttons(bad)["inline_keyboard"][0]] == ["🏪 Ver a loja"]


def test_silent_only_for_less_urgent_alerts():
    tg = FakeTelegram()
    for kind in ("new", "restock", "store_open", "price", "store_closed"):
        a = alert(kind=kind, image=False)
        a.store_url = "https://loja.test"
        tg.send_alert(a)
    silent = [d.get("disable_notification") == "true" for m, d in tg.calls if m.startswith("send")]
    assert silent == [False, False, False, True, True]


def test_sold_out_replies_to_original_message():
    tg = FakeTelegram()
    a = A(kind="sold_out", store="Loja Privada 6", store_url="https://w.test", name="Rose Window",
          reply_to=777, note="Esgotou em menos de 15 minutos", available=False)
    tg.send_alert(a)
    method, data = tg.calls[0]
    assert method == "sendMessage" and data["disable_notification"] == "true"
    assert json.loads(data["reply_parameters"]) == {"message_id": 777, "allow_sending_without_reply": True}
    assert data["text"].startswith("⚡ <b>Esgotou em menos de 15 minutos!</b>")
    assert "#LojaPrivada6 #esgotou" in data["text"] and "reply_markup" not in data


def test_rejected_button_falls_back_to_link_in_text():
    class Picky(FakeTelegram):
        def call(self, method, data=None, files=None, retries=3):
            if data and "reply_markup" in data:
                raise TelegramError("sendPhoto: Bad Request: BUTTON_URL_INVALID")
            return super().call(method, data, files, retries)
    tg = Picky()
    tg.send_alert(alert())
    method, data = tg.calls[-1]
    assert "reply_markup" not in data and 'href="https://loja.test/produtos/1/' in data["caption"]


def test_message_ids_are_recorded(monkeypatch):
    import monitor.telegram as tgmod
    monkeypatch.setattr(tgmod, "download_photo", lambda url: b"\xff\xd8\xffJPEG")
    class Ids(FakeTelegram):
        n = 100
        def call(self, method, data=None, files=None, retries=3):
            super().call(method, data, files, retries)
            if method == "sendMediaGroup":
                return [{"message_id": i} for i in range(1, len(json.loads(data["media"])) + 1)]
            Ids.n += 1
            return {"message_id": Ids.n}
    tg = Ids()
    single = alert()
    tg.send_alert(single)
    assert single.message_id == 101
    group = [alert(i) for i in range(3)]
    tg.send_album(group, "h")
    assert [a.message_id for a in group] == [1, 2, 3]


def test_replenish_caption():
    a = alert(kind="replenish")
    a.old_stock, a.stock = 3, 30
    text = caption(a)
    assert text.startswith("📦 <b>REPOSIÇÃO</b> · Loja")
    assert "💰 R$ 65,00 · 📦 3 → 30 unidades (+27)" in text
    assert text.endswith("#Loja #reposicao")
    assert [b["text"] for b in buttons(a)["inline_keyboard"][0]] == ["🛒 Comprar", "🏪 Ver a loja"]


def test_zero_price_is_possible_freebie():
    a = alert(); a.price = 0.0; a.stock = 50
    text = caption(a)
    assert "🎁 R$ 0,00 (possível brinde) · 📦 50 unidades" in text and "grátis" not in text
    assert text.endswith("#Loja #novidade #brinde")
    from monitor.telegram import compact_line
    assert "🎁 possível brinde" in compact_line(a)


def test_store_with_several_hashtags():
    a = A(kind="new", store="Nothing Basic & Phoenix", store_url="https://nb.test", name="X", url="https://nb.test/p",
          price=50.0, stock=10, store_tag="NothingBasic Phoenix")
    text = caption(a)
    assert "🆕 <b>NOVIDADE</b> · Nothing Basic &amp; Phoenix" in text
    assert text.endswith("#NothingBasic #Phoenix #novidade")
    opened = A(kind="store_open", store="Nothing Basic & Phoenix", store_url="https://nb.test", store_tag="NothingBasic Phoenix")
    assert caption(opened).endswith("#NothingBasic #Phoenix #lojaaberta")


def test_hide_stock_counts():
    from monitor.telegram import compact_line
    a = alert(); a.stock = 30
    assert "📦 disponível" in caption(a, show_stock=False) and "30" not in caption(a, show_stock=False)
    low = alert(); low.stock = 3
    text = caption(low, show_stock=False)
    assert "🔥 Últimas unidades. Corre!" in text and "3 unidades" not in text
    rep = alert(kind="replenish"); rep.old_stock, rep.stock = 3, 30
    text = caption(rep, show_stock=False)
    assert "📦 Chegaram mais unidades" in text and "30" not in text
    assert "un." not in compact_line(a, show_stock=False)
    assert "🔥 últimas unidades" in compact_line(low, show_stock=False)
    tg = FakeTelegram(); tg.show_stock = False
    tg.send_alert(low)
    assert "3 unidades" not in tg.calls[0][1]["caption"]


def test_retract_deletes_old_message_without_posting():
    tg = FakeTelegram()
    r = A(kind="retract", store="L", store_url="https://l.test", name="X", url="https://l.test/x", reply_to=321)
    assert tg.send_alerts([r]) == []
    assert [(m, d.get("message_id")) for m, d in tg.calls] == [("deleteMessage", 321)]


def test_download_photo_falls_back_to_webp_and_converts(monkeypatch):
    import io
    import monitor.telegram as tgmod
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 50, 120)).save(buf, "WEBP")
    webp = buf.getvalue()
    asked = []

    def fake_download(url, limit=0):
        asked.append(url)
        return webp if url.endswith(".webp") else None   # o .jpg dá 403
    monkeypatch.setattr(tgmod, "_download", fake_download)
    out = tgmod.download_photo("https://cdn.test/stores/1/products/img-abc-640-0.jpg")
    assert asked == ["https://cdn.test/stores/1/products/img-abc-640-0.jpg",
                     "https://cdn.test/stores/1/products/img-abc-640-0.webp"]
    assert out[:3] == b"\xff\xd8\xff"  # virou JPEG


def test_jpeg_and_png_pass_through():
    from monitor.telegram import _as_jpeg
    assert _as_jpeg(b"\xff\xd8\xff\xe0data") == b"\xff\xd8\xff\xe0data"


# ------------------------------------------------------------ fotos garantidas

class Recorder(FakeTelegram):
    def __init__(self, fail_urls=(), group=b""):
        super().__init__()
        self.fail_urls, self.group = set(fail_urls), group

    def call(self, method, data=None, files=None, retries=3):
        self.calls.append((method, data, files))
        if method == "sendPhoto" and not files and data.get("photo") in self.fail_urls:
            raise TelegramError("sendPhoto: Bad Request: failed to get HTTP URL content")
        if method == "getChat":
            return {"photo": {"big_file_id": "F"}} if self.group else {}
        return {"message_id": 1, "photo": [{}]} if method == "sendPhoto" else {}

    def group_photo(self):
        return self.group or None


def test_single_post_falls_back_to_store_logo(monkeypatch):
    import monitor.telegram as tgmod
    monkeypatch.setattr(tgmod, "download_photo", lambda url: None)  # foto quebrada no site
    tg = Recorder(fail_urls={"https://img.test/1.jpg"})
    a = alert(1); a.fallback_image = "https://img.test/logo.png"
    tg.send_alert(a)
    photos = [d["photo"] for m, d, f in tg.calls if m == "sendPhoto" and not f]
    assert photos == ["https://img.test/1.jpg", "https://img.test/logo.png"]


def test_single_post_falls_back_to_group_photo(monkeypatch):
    import monitor.telegram as tgmod
    monkeypatch.setattr(tgmod, "download_photo", lambda url: None)
    tg = Recorder(fail_urls={"https://img.test/1.jpg"}, group=b"\xff\xd8\xffGROUP")
    tg.send_alert(alert(1))  # sem logo da loja (caso VMystic)
    method, data, files = tg.calls[-1]
    assert method == "sendPhoto" and files["photo"][1] == b"\xff\xd8\xffGROUP"


def test_launch_album_survives_webp_and_broken_photos(monkeypatch):
    """Lançamento grande: fotos .webp e uma foto quebrada não derrubam o álbum."""
    import monitor.telegram as tgmod
    def fake(url):
        if url and "broken" in url:
            return None
        return b"\xff\xd8\xffJPEG" if url else None
    monkeypatch.setattr(tgmod, "download_photo", fake)
    tg = Recorder(group=b"\xff\xd8\xffGROUP")
    alerts = [alert(i) for i in range(12)]
    alerts[3].image = "https://img.test/broken.jpg"  # sem logo: usa a foto do grupo
    alerts[5].image = "https://img.test/broken.jpg"; alerts[5].fallback_image = "https://img.test/logo.png"
    assert tg.send_alerts(alerts, max_individual=10) == []
    albums = [(json.loads(d["media"]), f) for m, d, f in tg.calls if m == "sendMediaGroup"]
    assert [len(media) for media, _ in albums] == [10, 2]
    media, files = albums[0]
    assert media[0]["media"] == "attach://p0" and len(files) == 10  # fotos enviadas como arquivo
    assert files["p3"][1] == b"\xff\xd8\xffGROUP" and files["p5"][1] == b"\xff\xd8\xffJPEG"
    assert not [m for m, d, f in tg.calls if m == "sendMessage"]  # nada virou texto


def test_guard_keeps_configured_group_that_became_supergroup(monkeypatch):
    import monitor.telegram as tgmod
    monkeypatch.setattr(tgmod, "_migration_target", lambda token, cid: "-1004457" if cid == "-5597" else None)
    tg = GuardTelegram([added(1, -1004457, "supergroup", "administrator"), added(2, -999)])
    tg.leave_foreign_chats(allowed=["-5597"])  # o privado estava configurado com o ID antigo
    assert tg.left == ["-999"]  # não sai do grupo privado convertido; sai do grupo estranho


def test_photo_conversion_only_parses_webp():
    import io
    from PIL import Image
    from monitor.telegram import _as_jpeg
    def encoded(fmt):
        out = io.BytesIO()
        Image.new("RGB", (4, 4), "red").save(out, fmt)
        return out.getvalue()
    assert _as_jpeg(encoded("WEBP"))[:3] == b"\xff\xd8\xff"  # webp vira JPEG
    tiff = encoded("TIFF")
    assert _as_jpeg(tiff) == tiff                             # outros formatos nem são abertos
