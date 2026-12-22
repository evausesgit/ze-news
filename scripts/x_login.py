"""Connexion à la messagerie X (XChat) → écrit les secrets X dans .env (chmod 600).

    uv run python -m scripts.x_login                 # OAuth puis export de la clé XChat
    uv run python -m scripts.x_login --skip-keys     # OAuth seul (clé déjà exportée)

Prérequis : une application sur https://console.x.com avec OAuth 2.0 activé
(type « Web App, Automated App or Bot » = client confidentiel), l'URL de rappel
https://zenews.ia-do-it.com/x-callback déclarée, et X_CLIENT_ID / X_CLIENT_SECRET dans .env. Des crédits
prépayés sur le compte développeur (lecture d'un DM ≈ 0,01 $).

Étapes :
1. OAuth 2.0 PKCE : ouvrir l'URL affichée, autoriser, puis coller l'adresse de
   la page de rappel (une page d'erreur ou de connexion Ze News : seule
   l'adresse compte).
2. Clé XChat : le PIN de la messagerie chiffrée est demandé UNE fois (saisie
   masquée) pour récupérer la clé privée du compte ; seule la clé exportée
   est gardée, jamais le PIN. Un PIN faux n'est JAMAIS réessayé tout seul :
   X n'accorde que quelques essais avant de verrouiller définitivement.

Rien de secret n'est affiché. X_REFRESH_TOKEN, X_CHAT_PRIVATE_KEYS et
X_CHAT_KEY_VERSION sont écrits dans .env, à recopier dans les variables
Coolify. X_CHAT_PRIVATE_KEYS déchiffre TOUS les DM du compte : même niveau de
secret que TELEGRAM_SESSION.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import secrets
import sys
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from app.config import settings
from app.x_ingest import API, SCOPES, XApi, XApiError, _token_request
from scripts.telegram_login import ENV_PATH, upsert_env

# La page n'a pas besoin d'exister : seule l'adresse finale (avec ?code=…) compte.
# La console X refuse http://127.0.0.1 : on prend le domaine de Ze News.
DEFAULT_REDIRECT = "https://zenews.ia-do-it.com/x-callback"


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:128]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.rstrip(b"=").decode()


def authorize_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    return "https://x.com/i/oauth2/authorize?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })


def code_from_redirect(pasted: str, state: str) -> str:
    query = parse_qs(urlsplit(pasted.strip()).query)
    # Non connectée à Ze News : le site renvoie vers /login?next=/x-callback?code=…
    if "code" not in query and "error" not in query and query.get("next"):
        query = parse_qs(urlsplit(query["next"][0]).query)
    if query.get("error"):
        raise SystemExit(f"Autorisation refusée par X : {query['error'][0]}")
    if query.get("state", [""])[0] != state:
        raise SystemExit("Adresse de rappel invalide (state différent) : recommencer.")
    code = query.get("code", [""])[0]
    if not code:
        raise SystemExit("Pas de « code » dans l'adresse collée.")
    return code


def oauth(http: httpx.Client, redirect_uri: str) -> dict:
    if not settings.x_client_id:
        raise SystemExit("X_CLIENT_ID manquant dans .env (console.x.com → Keys and tokens).")
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    print("1. Ouvre cette adresse, connectée au compte X à lire, et autorise :\n")
    print("   " + authorize_url(settings.x_client_id, redirect_uri, state, challenge) + "\n")
    print("   ⏱  Le code de la page de rappel expire en 30 SECONDES : aie le terminal prêt,")
    print("      et colle l'adresse dès que la page s'affiche.\n")
    code = code_from_redirect(input("2. Colle ici l'adresse de la page de rappel : "), state)
    try:
        token = _token_request(http, {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        })
    except XApiError as e:
        msg = str(e)
        if "authorization code" in msg:
            raise SystemExit("X refuse le code : expiré (30 s) ou déjà utilisé. Relance le "
                             "script et colle l'adresse plus vite.") from None
        if "redirect" in msg.lower():
            raise SystemExit(f"L'URL de rappel ne correspond pas à celle déclarée dans la "
                             f"console X ({redirect_uri}).") from None
        if e.status == 401:
            raise SystemExit("X refuse l'application : vérifie X_CLIENT_ID et "
                             "X_CLIENT_SECRET dans .env.") from None
        raise SystemExit(msg) from None
    if not token.get("refresh_token"):
        raise SystemExit("X n'a pas rendu de refresh_token : le scope offline.access manque.")
    return token


def export_chat_keys(api: XApi, user_id: str) -> tuple[str, str]:
    """PIN → clé privée XChat exportée (base64) et sa version."""
    from chat_xdk import Chat, ImportKeysParams, InvalidPinError

    records = api.public_keys(user_id)
    if not records:
        raise SystemExit(
            "Ce compte n'a pas de clé XChat : active la messagerie chiffrée (choix du PIN) "
            "dans l'application X, puis relance."
        )
    latest = max(records, key=lambda r: int(r.get("public_key_version") or 0))
    version = str(latest.get("public_key_version") or "")
    if not latest.get("juicebox_config"):
        raise SystemExit("X ne fournit pas de juicebox_config pour ce compte : export impossible.")

    chat = Chat(json.dumps(latest["juicebox_config"]))
    pin = bytearray(getpass.getpass("3. PIN de la messagerie chiffrée X (masqué) : ").encode())
    if not pin:
        raise SystemExit("PIN vide.")
    try:
        chat.unlock(pin)
    except InvalidPinError as e:
        left = getattr(e, "guesses_remaining", None)
        hint = f" ({left} essai(s) restant(s))" if left is not None else ""
        raise SystemExit(f"PIN refusé{hint}. Ne relance qu'en étant sûre du PIN.") from None
    finally:
        pin[:] = bytes(len(pin))
    try:
        blob = bytearray(chat.export_keys())
    finally:
        chat.lock()
    try:
        # Vérification : la clé exportée se réimporte et correspond à celle publiée sur X.
        check = Chat()
        check.import_keys(ImportKeysParams(bytes(blob), signing_key_version=version))
        if not check.matches_registered_key(latest.get("public_key") or ""):
            raise SystemExit("La clé exportée ne correspond pas à la clé publiée sur X.")
        return base64.b64encode(bytes(blob)).decode("ascii"), version
    finally:
        blob[:] = bytes(len(blob))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--redirect-uri", default=DEFAULT_REDIRECT,
                   help=f"URL de rappel déclarée dans l'application X (défaut {DEFAULT_REDIRECT})")
    p.add_argument("--skip-keys", action="store_true", help="ne pas réexporter la clé XChat")
    args = p.parse_args()

    with httpx.Client(timeout=30) as http:
        token = oauth(http, args.redirect_uri)
        api = XApi(http, token["access_token"])
        me = api.me()
        values = {"X_REFRESH_TOKEN": token["refresh_token"]}
        if not args.skip_keys:
            keys, version = export_chat_keys(api, str(me["id"]))
            values |= {"X_CHAT_PRIVATE_KEYS": keys, "X_CHAT_KEY_VERSION": version}
    upsert_env(ENV_PATH, values)
    print(f"\nConnecté à X en tant que @{me.get('username')} ({API}).")
    print(f"Écrit dans {ENV_PATH} (chmod 600) : {', '.join(values)}.")
    print("À recopier dans les variables Coolify du worker, puis supprimer de .env si la "
          "machine est partagée.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
