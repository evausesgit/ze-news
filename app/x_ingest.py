"""Ingestion X : lit les DM (messagerie chiffrée XChat) et enregistre les liens.

API officielle uniquement (console.x.com, facturée ~0,01 $ par événement lu) :

- OAuth 2.0 en contexte utilisateur (scopes `dm.read tweet.read users.read
  offline.access`), obtenu une fois avec `python -m scripts.x_login oauth` ;
- les messages arrivent CHIFFRÉS (`encoded_event`) : la bibliothèque officielle
  `chatxdk` les déchiffre avec la clé privée XChat du compte, exportée une fois
  avec le PIN (`python -m scripts.x_login keys`). Le PIN n'est jamais stocké.

Un fil X est un `Feed` dont la référence commence par « x: » :
« x:@username » = la conversation avec cette personne, « x:* » = toute la
messagerie, « x:<id>-<id> » (ou « x:g<id> » pour un groupe) = une conversation
précise, telle qu'elle apparaît dans l'adresse x.com/i/chat/<id>. Le curseur `feeds.last_message_id` est l'id du dernier événement
lu : les ids d'événements X sont des snowflakes, croissants dans le temps, donc
un seul curseur suffit même pour plusieurs conversations.

Les messages décryptés passent ensuite par `record_message`, exactement comme
ceux de Telegram : dédoublonnage, partages, mise en sommeil.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import logging
import re
from collections.abc import Callable, Iterator
from typing import Any, Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Feed, XCredential
from app.telegram_ingest import IncomingMessage, record_message

log = logging.getLogger(__name__)

API = "https://api.x.com"
SCOPES = "tweet.read users.read dm.read offline.access"


class XApiError(RuntimeError):
    def __init__(self, status: int, detail: str):
        self.status = status
        super().__init__(f"API X : HTTP {status} — {detail[:300]}")


# ------------------------------------------------------------------ OAuth


def _seed_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _token_request(http: httpx.Client, data: dict[str, str]) -> dict[str, Any]:
    """POST /2/oauth2/token (client confidentiel : id + secret en Basic)."""
    auth = (settings.x_client_id, settings.x_client_secret) if settings.x_client_secret else None
    if auth is None:
        data = {**data, "client_id": settings.x_client_id}
    r = http.post(f"{API}/2/oauth2/token", data=data, auth=auth)
    if r.status_code != 200:
        # Le corps d'erreur OAuth ne contient pas de jeton : on peut le citer.
        raise XApiError(r.status_code, r.text)
    return r.json()


def access_token(session: Session, http: httpx.Client, now: dt.datetime | None = None) -> str:
    """Un jeton d'accès valide, rafraîchi si besoin.

    Le nouveau jeton de rafraîchissement est COMMITÉ aussitôt : X invalide
    l'ancien, le perdre obligerait à refaire scripts/x_login.
    """
    now = now or dt.datetime.now(dt.UTC)
    seed = settings.x_refresh_token
    row = session.get(XCredential, 1)
    if seed and (row is None or row.seed_hash != _seed_hash(seed)):
        # Première fois, ou nouvelle connexion faite avec scripts/x_login.
        if row is None:
            row = XCredential(id=1)
            session.add(row)
        row.seed_hash = _seed_hash(seed)
        row.refresh_token = seed
        row.access_token = None
        row.expires_at = None
    if row is None:
        raise RuntimeError("X non connecté : X_REFRESH_TOKEN manquant (cf. scripts/x_login).")
    expires_at = row.expires_at
    if expires_at is not None and expires_at.tzinfo is None:  # SQLite rend des dates naïves
        expires_at = expires_at.replace(tzinfo=dt.UTC)
    if row.access_token and expires_at and expires_at > now + dt.timedelta(minutes=2):
        return row.access_token
    try:
        data = _token_request(
            http, {"grant_type": "refresh_token", "refresh_token": row.refresh_token}
        )
    except XApiError as e:
        session.rollback()
        if e.status in (400, 401):
            raise RuntimeError(
                "X : jeton de rafraîchissement refusé — relancer "
                "`python -m scripts.x_login oauth` puis mettre à jour X_REFRESH_TOKEN."
            ) from e
        raise
    row.access_token = data["access_token"]
    row.refresh_token = data.get("refresh_token") or row.refresh_token
    row.expires_at = now + dt.timedelta(seconds=int(data.get("expires_in") or 7200))
    session.commit()
    return row.access_token


# ------------------------------------------------------------------ API REST


def _iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class XApi:
    """Les quelques routes de l'API X dont on a besoin, en httpx."""

    def __init__(self, http: httpx.Client, token: str):
        self.http = http
        self.headers = {"Authorization": f"Bearer {token}"}

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        r = self.http.get(f"{API}{path}", params=params, headers=self.headers)
        if r.status_code != 200:
            raise XApiError(r.status_code, r.text)
        return r.json()

    def me(self) -> dict[str, Any]:
        return self.get("/2/users/me")["data"]

    def user_id(self, username: str) -> str:
        return str(self.get(f"/2/users/by/username/{username.lstrip('@')}")["data"]["id"])

    def public_keys(self, user_id: str) -> list[dict[str, Any]]:
        data = self.get(f"/2/users/{user_id}/public_keys").get("data") or []
        return data if isinstance(data, list) else [data]

    def conversations(
        self, since: dt.datetime, participant_ids: list[str] | None = None
    ) -> Iterator[tuple[dict[str, Any], dict[str, str]]]:
        """Conversations dont le dernier message est postérieur à `since`.

        Donne (conversation, {user_id: nom affiché}) ; les plus récentes d'abord.
        """
        params: dict[str, Any] = {
            "start_time": _iso(since),
            "max_results": 100,
            "expansions": "participant_ids",
            "user.fields": "name,username",
        }
        if participant_ids:
            params["participant_ids"] = ",".join(participant_ids)
            params["type"] = "direct"
        while True:
            page = self.get("/2/chat/conversations", params)
            users = {
                str(u["id"]): u.get("name") or u.get("username") or ""
                for u in (page.get("includes") or {}).get("users") or []
            }
            for conv in page.get("data") or []:
                yield conv, users
            meta = page.get("meta") or {}
            if not (meta.get("has_more") and meta.get("next_token")):
                return
            params["pagination_token"] = meta["next_token"]

    def events(
        self, conversation_id: str, max_results: int, pagination_token: str | None = None
    ) -> dict[str, Any]:
        """Une page d'événements CHIFFRÉS d'une conversation, du plus récent au plus ancien."""
        params: dict[str, Any] = {"max_results": max(1, min(100, max_results))}
        if pagination_token:
            params["pagination_token"] = pagination_token
        return self.get(f"/2/chat/conversations/{conversation_id}/events", params)


# ------------------------------------------------------------------ déchiffrement


class Decryptor(Protocol):
    def __call__(self, page: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """(événement REST brut, événement déchiffré) pour chaque événement lisible."""
        ...


def _as_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    try:
        return dict(obj)
    except (TypeError, ValueError):
        return {}


class XChatDecryptor:
    """Déchiffre les pages d'événements avec la clé privée XChat du compte.

    Une instance par passage du worker : le SDK y garde en cache les clés de
    conversation et les clés publiques des correspondants.
    """

    def __init__(
        self,
        private_keys_b64: str,
        key_version: str,
        user_id: str,
        fetch_public_keys: Callable[[str], list[dict[str, Any]]],
    ):
        from chat_xdk import Chat, ImportKeysParams, SetIdentityParams

        self.chat = Chat()
        blob = bytearray(base64.b64decode(private_keys_b64))
        try:
            self.chat.import_keys(ImportKeysParams(bytes(blob), signing_key_version=key_version))
        finally:
            blob[:] = bytes(len(blob))  # ne pas laisser traîner la clé en mémoire
        self.chat.set_identity(SetIdentityParams(user_id, key_version))
        self.chat.set_cache_keys(True)

        def resolve(user_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
            records = {}
            for uid in user_ids:
                try:
                    records[uid] = fetch_public_keys(uid)
                except Exception:  # un correspondant illisible n'arrête pas les autres
                    log.warning("X : clés publiques de %s introuvables", uid, exc_info=True)
            return records

        self.chat.set_resolve_public_keys(resolve)

    def __call__(self, page: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        from chat_xdk import DecryptEventsParams

        data = [e for e in page.get("data") or [] if e.get("encoded_event")]
        # Les changements de clé arrivent à part, dans meta : ils portent les
        # clés de conversation sous lesquelles les messages sont chiffrés.
        key_events = list((page.get("meta") or {}).get("conversation_key_events") or [])
        by_b64 = {e["encoded_event"]: e for e in data}
        result = self.chat.decrypt_events(
            DecryptEventsParams(key_events + [e["encoded_event"] for e in data])
        )
        if result.get("errors"):
            log.warning("X : %d événement(s) indéchiffrable(s)", len(result["errors"]))
        out = []
        for item in result.get("events") or []:
            raw = by_b64.get(item.get("original_b64") or "")
            if raw is not None:
                out.append((raw, _as_dict(item.get("event"))))
        return out


# ------------------------------------------------------------------ messages


def _norm(value: Any) -> str:
    return str(value or "").replace("_", "").lower()


def message_urls(event: dict[str, Any]) -> list[str]:
    """URLs portées hors du texte : post partagé, carte de lien, entités."""
    content = event.get("content") or {}
    urls: list[str] = []
    for att in [*(event.get("attachments") or []), *(content.get("attachments") or [])]:
        att = _as_dict(att)
        kind = _norm(att.get("attachment_type"))
        if kind == "post":
            if att.get("post_url"):
                urls.append(att["post_url"])
            elif att.get("rest_id"):
                urls.append(f"https://x.com/i/status/{att['rest_id']}")
        elif kind in ("url", "unifiedcard") and att.get("url"):
            urls.append(att["url"])
    for ent in content.get("entities") or []:
        ent = _as_dict(ent)
        for key in ("expanded_url", "url"):
            if isinstance(ent.get(key), str) and ent[key].startswith("http"):
                urls.append(ent[key])
                break
    return urls


def to_incoming(
    raw: dict[str, Any], event: dict[str, Any], names: dict[str, str], me_id: str
) -> IncomingMessage | None:
    """Un message texte déchiffré → IncomingMessage ; None pour le reste
    (réactions, accusés de lecture, changements de clé, modifications…)."""
    if _norm(event.get("type")) != "message":
        return None
    content = event.get("content") or {}
    if _norm(content.get("content_type") or "text") != "text":
        return None
    try:
        event_id = int(raw.get("id") or event.get("id") or 0)
    except (TypeError, ValueError):
        return None
    if not event_id:
        return None
    msec = event.get("created_at_msec")
    date = (
        dt.datetime.fromtimestamp(int(msec) / 1000, tz=dt.UTC)
        if msec
        else dt.datetime.now(dt.UTC)
    )
    sender_id = str(event.get("sender_id") or "")
    return IncomingMessage(
        id=event_id,
        date=date,
        sender="moi" if sender_id == me_id else names.get(sender_id, ""),
        text=content.get("text") or "",
        entity_urls=message_urls(event),
    )


_CHAT_URL = re.compile(r"^(?:https?://)?(?:www\.)?(?:x|twitter)\.com/i/chat/", re.IGNORECASE)
_DIRECT_ID = re.compile(r"^(\d+)[-:](\d+)$")
_GROUP_ID = re.compile(r"^g\d+$")


def parse_ref(raw: str) -> tuple[str, str]:
    """Référence d'un fil X → (genre, valeur).

    « * » → ("all", "") ; « @pseudo » → ("user", "pseudo") ;
    « 111-222 », « 111:222 » ou l'adresse x.com/i/chat/111-222 → ("conversation",
    "111-222") ; « g123 » → ("conversation", "g123").
    """
    ref = raw.removeprefix("x:").strip()
    ref = _CHAT_URL.sub("", ref).split("?")[0].strip("/")
    if ref in ("*", ""):
        return "all", ""
    if m := _DIRECT_ID.match(ref):
        return "conversation", f"{m.group(1)}-{m.group(2)}"
    if _GROUP_ID.match(ref):
        return "conversation", ref
    return "user", ref.lstrip("@")


def _same_conversation(a: str, b: str) -> bool:
    """« 111-222 », « 111:222 » et « 222-111 » désignent la même conversation 1:1."""
    da, db = _DIRECT_ID.match(a), _DIRECT_ID.match(b)
    if da and db:
        return set(da.groups()) == set(db.groups())
    return a == b


def collect_feed(
    feed: Feed,
    api: XApi,
    decrypt: Decryptor,
    me_id: str,
    now: dt.datetime,
    budget: int,
) -> tuple[list[IncomingMessage], int, int]:
    """Les messages X nouveaux d'un fil, du plus ancien au plus récent.

    Retourne aussi le nombre d'événements lus (facturés) et le plus grand id
    d'événement vu (nouveau curseur, même si aucun message n'a de lien). On
    s'arrête, par conversation, au curseur du fil ; au premier passage, à
    `x_backfill_days`.
    """
    kind, ref = parse_ref(feed.telegram_chat)
    cursor = feed.last_message_id or 0
    backfill = now - dt.timedelta(days=settings.x_backfill_days)
    if cursor == 0:
        since = backfill
    else:
        # Marge d'une heure : une conversation active juste avant le dernier passage.
        since = max(backfill, (feed.last_polled_at or backfill) - dt.timedelta(hours=1))
        if since.tzinfo is None:
            since = since.replace(tzinfo=dt.UTC)
    participants = None
    if kind == "user":
        participants = [api.user_id(ref)]
    elif kind == "conversation" and (m := _DIRECT_ID.match(ref)):
        if me_id not in m.groups():
            raise XApiError(403, f"la conversation {ref} n'appartient pas au compte connecté")
        # Filtre sur l'autre participant : la liste ne renvoie alors que cette conversation.
        participants = [uid for uid in m.groups() if uid != me_id] or [me_id]

    messages: dict[int, IncomingMessage] = {}
    read = 0
    newest = cursor
    for conv, names in api.conversations(since, participants):
        # La liste sert de filtre « activité depuis le dernier passage » : sans
        # elle, chaque cycle paierait au moins un événement déjà lu.
        if kind == "conversation" and not _same_conversation(str(conv["id"]), ref):
            continue
        token = None
        while read < budget:
            page = api.events(str(conv["id"]), max_results=budget - read, pagination_token=token)
            data = page.get("data") or []
            read += len(data)
            done = not data
            for raw, event in decrypt(page):
                msg = to_incoming(raw, event, names, me_id)
                if msg is None:
                    continue
                if msg.id <= cursor or msg.date < backfill:
                    done = True
                    continue
                messages[msg.id] = msg
            for raw in data:  # même les événements illisibles disent où l'on en est
                try:
                    event_id = int(raw.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                newest = max(newest, event_id)
                if event_id <= cursor:
                    done = True
            token = (page.get("meta") or {}).get("next_token")
            if done or not token:
                break
        if read >= budget:
            log.warning(
                "fil %s : plafond de %d événements X atteint, des messages plus anciens "
                "sont ignorés (X_MAX_EVENTS_PER_POLL)", feed.name, budget,
            )
            break
    return [messages[k] for k in sorted(messages)], read, newest


def ingest_x(
    session: Session,
    *,
    http: httpx.Client | None = None,
    api: XApi | None = None,
    decrypt: Decryptor | None = None,
    now: dt.datetime | None = None,
) -> int:
    """Lit tous les fils X. Retourne le nombre de partages créés."""
    feeds = [f for f in session.scalars(select(Feed).order_by(Feed.id)) if f.source == "x"]
    if not feeds:
        return 0
    now = now or dt.datetime.now(dt.UTC)
    own_http = http is None and api is None
    if own_http:
        http = httpx.Client(timeout=30)
    try:
        if api is None:
            if not (settings.x_client_id and settings.x_chat_private_keys
                    and settings.x_chat_key_version):
                raise RuntimeError(
                    "X non configuré : X_CLIENT_ID, X_REFRESH_TOKEN, X_CHAT_PRIVATE_KEYS et "
                    "X_CHAT_KEY_VERSION sont requis (cf. scripts/x_login.py)."
                )
            api = XApi(http, access_token(session, http, now))
        me_id = str(api.me()["id"])
        if decrypt is None:
            decrypt = XChatDecryptor(
                settings.x_chat_private_keys, settings.x_chat_key_version, me_id, api.public_keys
            )
        total = 0
        budget = settings.x_max_events_per_poll
        for feed in feeds:
            try:
                messages, read, newest = collect_feed(feed, api, decrypt, me_id, now, budget)
            except XApiError as e:
                # Un fil mal référencé ne doit pas bloquer les autres ; 402/429 = crédits
                # épuisés ou quota : inutile d'insister ce cycle-ci.
                log.error("fil %s : %s", feed.name, e)
                session.rollback()
                if e.status in (402, 429):
                    break
                continue
            budget -= read
            count = sum(record_message(session, feed, m) for m in messages)
            feed.last_message_id = max(feed.last_message_id or 0, newest)
            feed.last_polled_at = now
            session.commit()
            log.info("fil %s : %d nouveau(x) partage(s), %d événement(s) X lu(s)",
                     feed.name, count, read)
            total += count
            if budget <= 0:
                break
        return total
    finally:
        if own_http:
            http.close()
