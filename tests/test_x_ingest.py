import base64
import datetime as dt

import httpx
import pytest
from sqlalchemy import select

from app import x_ingest
from app.config import settings
from app.models import Feed, FeedMember, Link, Share, XCredential
from app.telegram_ingest import get_or_create_link
from app.x_ingest import (
    XApiError,
    XChatDecryptor,
    access_token,
    collect_feed,
    ingest_x,
    message_urls,
    to_incoming,
)

NOW = dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.UTC)
ME = "100"
YOANN = "200"


def msec(ts: dt.datetime) -> int:
    return int(ts.timestamp() * 1000)


# ------------------------------------------------------------------ OAuth


def _token_server(calls):
    n = {"i": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/2/oauth2/token"
        body = dict(x.split("=") for x in request.content.decode().split("&"))
        calls.append(body)
        n["i"] += 1
        return httpx.Response(200, json={
            "access_token": f"acc{n['i']}", "refresh_token": f"ref{n['i']}", "expires_in": 7200,
        })

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_access_token_seeds_rotates_and_reuses(session, monkeypatch):
    monkeypatch.setattr(settings, "x_client_id", "cid")
    monkeypatch.setattr(settings, "x_client_secret", "sec")
    monkeypatch.setattr(settings, "x_refresh_token", "seed")
    calls = []
    http = _token_server(calls)

    assert access_token(session, http, NOW) == "acc1"
    assert calls[-1]["refresh_token"] == "seed"
    row = session.get(XCredential, 1)
    assert row.refresh_token == "ref1"  # jeton tourné, persisté

    # Encore valide : pas de nouvel appel.
    assert access_token(session, http, NOW + dt.timedelta(minutes=30)) == "acc1"
    assert len(calls) == 1

    # Expiré : on rafraîchit avec le jeton tourné, pas avec celui de l'environnement.
    assert access_token(session, http, NOW + dt.timedelta(hours=3)) == "acc2"
    assert calls[-1]["refresh_token"] == "ref1"

    # Nouvelle connexion (X_REFRESH_TOKEN changé) : on repart de l'environnement.
    monkeypatch.setattr(settings, "x_refresh_token", "seed2")
    access_token(session, http, NOW + dt.timedelta(hours=3))
    assert calls[-1]["refresh_token"] == "seed2"


def test_access_token_refused_says_how_to_fix(session, monkeypatch):
    monkeypatch.setattr(settings, "x_client_id", "cid")
    monkeypatch.setattr(settings, "x_refresh_token", "seed")
    http = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(400, json={"error": "invalid_request"})
    ))
    with pytest.raises(RuntimeError, match="x_login"):
        access_token(session, http, NOW)


# ------------------------------------------------------------------ messages


def _event(eid, text="", *, sender=YOANN, at=NOW, attachments=None, type_="Message"):
    raw = {"id": str(eid), "encoded_event": f"b64-{eid}"}
    event = {
        "type": type_,
        "id": f"msg-{eid}",
        "sender_id": sender,
        "created_at_msec": msec(at),
        "content": {"content_type": "Text", "text": text},
        "attachments": attachments or [],
    }
    return raw, event


def test_message_urls_from_attachments():
    _, ev = _event(1, attachments=[
        {"attachment_type": "Post", "rest_id": "42"},
        {"attachment_type": "Post", "post_url": "https://x.com/a/status/43"},
        {"attachment_type": "UnifiedCard", "url": "https://example.com/card"},
        {"attachment_type": "Url", "url": "https://example.com/page"},
        {"attachment_type": "Media", "media_hash_key": "h"},
    ])
    assert message_urls(ev) == [
        "https://x.com/i/status/42",
        "https://x.com/a/status/43",
        "https://example.com/card",
        "https://example.com/page",
    ]


def test_to_incoming_keeps_only_text_messages():
    raw, ev = _event(5, "regarde https://example.com")
    msg = to_incoming(raw, ev, {YOANN: "Yoann Dupont"}, ME)
    assert (msg.id, msg.sender, msg.date) == (5, "Yoann Dupont", NOW)
    raw, ev = _event(6, "moi aussi", sender=ME)
    assert to_incoming(raw, ev, {}, ME).sender == "moi"
    raw, ev = _event(7, type_="ReadReceipt")
    assert to_incoming(raw, ev, {}, ME) is None
    raw, ev = _event(8)
    ev["content"] = {"content_type": "Reaction", "emoji": "👍"}
    assert to_incoming(raw, ev, {}, ME) is None


def test_post_by_id_merges_with_known_tweet(session):
    known = get_or_create_link(session, "https://twitter.com/yoann/status/42")
    assert get_or_create_link(session, "https://x.com/i/status/42").id == known.id


# ------------------------------------------------------------------ ingestion


class FakeApi:
    """Une messagerie X en mémoire : conversations → événements (récents d'abord)."""

    def __init__(self, convs, users=None):
        self.convs = convs  # {conv_id: [(raw, event), …]} du plus récent au plus ancien
        self.users = users or {YOANN: "Yoann Dupont"}
        self.reads = 0
        self.since = []

    def me(self):
        return {"id": ME}

    def user_id(self, username):
        if username.lstrip("@") != "yoann":
            raise XApiError(404, "inconnu")
        return YOANN

    def conversations(self, since, participant_ids=None):
        self.since.append(since)
        for cid in self.convs:
            yield {"id": cid}, self.users

    def events(self, cid, max_results, pagination_token=None):
        start = int(pagination_token or 0)
        page = self.convs[cid][start:start + min(max_results, 2)]  # pages de 2
        self.reads += len(page)
        nxt = start + len(page)
        meta = {"next_token": str(nxt)} if nxt < len(self.convs[cid]) else {}
        return {"data": [raw for raw, _ in page], "meta": meta, "_events": page}


def fake_decrypt(page):
    return page["_events"]


@pytest.fixture
def x_feed(session, feeds):
    feed = Feed(name="Yoann (X)", telegram_chat="x:@yoann", last_message_id=0)
    session.add(feed)
    session.flush()
    session.add(FeedMember(feed_id=feed.id, user_id=feeds["eva"].id, role="owner"))
    session.commit()
    return feed


def test_ingest_x_records_links_and_moves_cursor(session, x_feed):
    api = FakeApi({"100-200": [
        _event(13, "rien"),
        _event(12, "", attachments=[{"attachment_type": "Post", "rest_id": "777"}]),
        _event(11, "https://example.com/a?utm_source=x", sender=ME),
    ]})
    assert ingest_x(session, api=api, decrypt=fake_decrypt, now=NOW) == 2
    assert x_feed.last_message_id == 13
    shares = session.scalars(select(Share).order_by(Share.telegram_message_id)).all()
    assert [(s.telegram_message_id, s.sender_name) for s in shares] == [(11, "moi"), (12, "YD")]
    assert {link.canonical_url for link in session.scalars(select(Link))} == {
        "https://example.com/a", "https://x.com/i/status/777",
    }

    # Passage suivant : rien de nouveau → on s'arrête dès le curseur.
    api.convs["100-200"].insert(0, _event(14, "https://example.com/b"))
    api.reads = 0
    assert ingest_x(session, api=api, decrypt=fake_decrypt, now=NOW) == 1
    assert api.reads == 2  # une seule page : 14 puis 13 (≤ curseur)
    assert x_feed.last_message_id == 14


def test_cursor_moves_even_without_links(session, x_feed):
    api = FakeApi({"c": [_event(21, "salut"), _event(20, "ça va ?")]})
    ingest_x(session, api=api, decrypt=fake_decrypt, now=NOW)
    assert x_feed.last_message_id == 21  # sinon on repaierait ces événements à chaque passage


def test_first_pass_is_limited_to_backfill(session, x_feed, monkeypatch):
    monkeypatch.setattr(settings, "x_backfill_days", 30)
    old = NOW - dt.timedelta(days=40)
    api = FakeApi({"c": [
        _event(31, "https://example.com/new"),
        _event(30, "https://example.com/old", at=old),
        _event(29, "https://example.com/older", at=old),
    ]})
    assert ingest_x(session, api=api, decrypt=fake_decrypt, now=NOW) == 1
    assert api.reads == 2  # la page qui atteint la limite est la dernière
    assert api.since[0] == NOW - dt.timedelta(days=30)


def test_budget_caps_events_read(session, x_feed, monkeypatch):
    monkeypatch.setattr(settings, "x_max_events_per_poll", 3)
    api = FakeApi({
        "c1": [_event(i, f"https://example.com/{i}") for i in range(50, 40, -1)],
        "c2": [_event(60, "https://example.com/60")],
    })
    ingest_x(session, api=api, decrypt=fake_decrypt, now=NOW)
    assert api.reads == 3


def test_all_conversations_feed_and_unknown_user(session, feeds):
    tout = Feed(name="X", telegram_chat="x:*", last_message_id=0)
    inconnu = Feed(name="Inconnu", telegram_chat="x:@personne", last_message_id=0)
    session.add_all([tout, inconnu])
    session.commit()
    api = FakeApi({"c1": [_event(1, "https://a.example")], "c2": [_event(2, "https://b.example")]})
    # Le fil mal référencé est ignoré, l'autre est lu.
    assert ingest_x(session, api=api, decrypt=fake_decrypt, now=NOW) == 2
    assert inconnu.last_polled_at is None


def test_parse_ref():
    from app.x_ingest import parse_ref

    assert parse_ref("x:*") == ("all", "")
    assert parse_ref("x:@yoann") == ("user", "yoann")
    assert parse_ref("x:100-200") == ("conversation", "100-200")
    assert parse_ref("x:100:200") == ("conversation", "100-200")
    assert parse_ref("x:https://x.com/i/chat/100-200?s=1") == ("conversation", "100-200")
    assert parse_ref("x:g123") == ("conversation", "g123")


def test_conversation_id_feed_reads_only_that_conversation(session, feeds):
    feed = Feed(name="Conv", telegram_chat="x:https://x.com/i/chat/200-100", last_message_id=0)
    session.add(feed)
    session.commit()
    seen = []

    class Api(FakeApi):
        def conversations(self, since, participant_ids=None):
            seen.append(participant_ids)
            return super().conversations(since, participant_ids)

    api = Api({
        "100-200": [_event(2, "https://a.example")],
        "100-300": [_event(3, "https://b.example")],
    })
    assert ingest_x(session, api=api, decrypt=fake_decrypt, now=NOW) == 1
    assert seen == [[YOANN]]  # filtré sur l'autre participant, pas sur moi
    assert api.reads == 1  # 100-300 n'est pas lue (ni facturée)
    assert {link.canonical_url for link in session.scalars(select(Link))} == {"https://a.example"}


def test_conversation_of_another_account_is_refused(session, feeds):
    feed = Feed(name="Pas à moi", telegram_chat="x:300-400", last_message_id=0)
    session.add(feed)
    session.commit()
    api = FakeApi({"300-400": [_event(1, "https://a.example")]})
    assert ingest_x(session, api=api, decrypt=fake_decrypt, now=NOW) == 0
    assert api.reads == 0 and feed.last_polled_at is None


def test_no_x_feed_does_nothing(session, feeds):
    assert ingest_x(session, api=None, now=NOW) == 0  # pas d'appel réseau, pas d'erreur


def test_collect_feed_since_uses_last_poll(session, x_feed):
    x_feed.last_message_id = 5
    x_feed.last_polled_at = NOW - dt.timedelta(minutes=10)
    api = FakeApi({"c": []})
    collect_feed(x_feed, api, fake_decrypt, ME, NOW, 100)
    assert api.since == [NOW - dt.timedelta(minutes=70)]


# ------------------------------------------------------------------ vrai déchiffrement
# Événements construits comme le serveur X les relaie, d'après les tests du SDK
# (github.com/xdevplatform/chat-xdk, examples/python/tests, licence MIT).

chat_xdk = pytest.importorskip("chat_xdk")


def _string_field(field_id: int, value: str) -> bytes:
    data = value.encode("utf-8")
    return b"\x0b" + field_id.to_bytes(2, "big") + len(data).to_bytes(4, "big") + data


def _delivered(event_b64: str, sequence_id: str) -> str:
    return base64.b64encode(_string_field(1, sequence_id) + base64.b64decode(event_b64)).decode()


def _delivered_action(action, sender_id, conversation_id, sequence_id) -> str:
    signed = action["message_event_signature"]
    signature = (
        _string_field(1, signed["signature"])
        + _string_field(2, signed["public_key_version"])
        + _string_field(3, signed["signature_version"])
        + b"\x00"
    )
    event = (
        _string_field(1, sequence_id)
        + _string_field(2, action["message_id"])
        + _string_field(3, sender_id)
        + _string_field(4, conversation_id)
        + b"\x0c\x00\x07"
        + base64.b64decode(action["encoded_message_event_detail"])
        + b"\x0c\x00\x09"
        + signature
        + b"\x00"
    )
    return base64.b64encode(event).decode()


class Party:
    def __init__(self, user_id):
        from chat_xdk import Chat, ImportKeysParams, SetIdentityParams

        self.user_id = user_id
        gen = Chat()
        reg = gen.generate_keypairs().public_key
        self.private_keys_b64 = base64.b64encode(bytes(gen.export_keys())).decode()
        self.chat = Chat()
        self.chat.import_keys(
            ImportKeysParams(base64.b64decode(self.private_keys_b64), signing_key_version="1")
        )
        self.chat.set_identity(SetIdentityParams(user_id, "1"))
        self.chat.set_cache_keys(True)
        self.identity = {"user_id": user_id, "identity_public_key": reg.public_key,
                         "public_key_version": "1"}
        self.record = {
            "public_key_version": "1",
            "public_key": reg.public_key,
            "signing_public_key": reg.signing_public_key,
            "identity_public_key_signature": reg.identity_public_key_signature,
            "juicebox_config": None,
        }


def test_real_binding_decrypts_a_page():
    from chat_xdk import ConversationKeyChangeParams, EncryptMessageParams

    yoann, eva = Party(YOANN), Party(ME)
    conv = "g900"
    prepared = yoann.chat.prepare_conversation_key_change(
        ConversationKeyChangeParams([yoann.identity, eva.identity], conversation_id=conv)
    )
    key_change = _delivered_action(prepared["action_signatures"][0], YOANN, conv, "2100000000000000000")
    payload = yoann.chat.encrypt_message(EncryptMessageParams(
        conv, "lis ça https://example.com/article",
        conversation_key=prepared["conversation_key"],
        conversation_key_version=prepared["conversation_key_version"],
    ))
    message = _delivered(payload.event_b64, "2100000000000000001")

    asked = []

    def fetch(uid):
        asked.append(uid)
        return [{YOANN: yoann.record, ME: eva.record}[uid]]

    decrypt = XChatDecryptor(eva.private_keys_b64, "1", ME, fetch)
    raw = {"id": "2100000000000000001", "encoded_event": message}
    page = {"data": [raw], "meta": {"conversation_key_events": [key_change]}}
    out = decrypt(page)
    assert asked == [YOANN]
    assert len(out) == 1 and out[0][0] is raw
    msg = to_incoming(out[0][0], out[0][1], {YOANN: "Yoann"}, ME)
    assert msg.id == 2100000000000000001
    assert msg.text == "lis ça https://example.com/article"
    assert msg.sender == "Yoann"


def test_exported_identity_matches_published_key():
    # scripts/x_login vérifie la clé exportée contre la clé publiée sur X (format SPKI).
    from chat_xdk import Chat, ImportKeysParams

    p = Party("1")
    check = Chat()
    check.import_keys(ImportKeysParams(base64.b64decode(p.private_keys_b64), signing_key_version="1"))
    assert check.matches_registered_key(p.record["public_key"])
    assert not check.matches_registered_key(Party("2").record["public_key"])


def test_scopes_are_read_only():
    assert x_ingest.SCOPES.split() == ["tweet.read", "users.read", "dm.read", "offline.access"]


def test_login_reads_code_even_through_login_redirect():
    from urllib.parse import quote

    from scripts.x_login import code_from_redirect

    direct = "https://zenews.ia-do-it.com/x-callback?state=st&code=abc"
    assert code_from_redirect(direct, "st") == "abc"
    via_login = "https://zenews.ia-do-it.com/login?next=" + quote("/x-callback?state=st&code=abc")
    assert code_from_redirect(via_login, "st") == "abc"
    with pytest.raises(SystemExit):
        code_from_redirect("https://zenews.ia-do-it.com/x-callback?state=autre&code=abc", "st")
