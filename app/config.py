"""Configuration par variables d'environnement (cf. .env.example)."""

from __future__ import annotations

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("*", mode="before")
    @classmethod
    def _empty_means_default(cls, value, info):
        """Une variable présente mais VIDE vaut « non renseignée ».

        Coolify — comme un .env à trous — pose les variables pas encore
        remplies comme chaînes vides. Sans ça, `TELEGRAM_API_ID=` fait planter
        toute l'application au démarrage sur un champ entier.
        """
        if value == "" and info.field_name in cls.model_fields:
            return cls.model_fields[info.field_name].default
        return value

    database_url: str = "sqlite:///./zenews.db"

    # Jeton partagé entre le proxy Next et l'API. S'il est défini, toute requête
    # qui ne le porte pas est refusée : l'API ne fait confiance aux en-têtes
    # d'identité (x-user-*) que s'ils viennent du proxy.
    internal_api_token: str = ""

    # --- Telegram (compte utilisateur via Telethon, pas un bot) ---
    telegram_api_id: int = 0
    telegram_api_hash: str = ""
    # StringSession Telethon : donne un accès COMPLET au compte Telegram.
    # Secret, jamais dans le dépôt ni sur une machine partagée.
    telegram_session: str = ""

    # --- X (messagerie chiffrée XChat, API officielle, cf. scripts/x_login.py) ---
    # Application OAuth 2.0 de console.x.com (client confidentiel : id + secret).
    x_client_id: str = ""
    x_client_secret: str = ""
    # Jeton de rafraîchissement initial. X le fait tourner à chaque usage : le
    # worker le recopie en base (table x_credentials) et n'utilise plus que
    # celui-là, tant que cette variable ne change pas.
    x_refresh_token: str = ""
    # Clé privée XChat exportée (base64) + sa version : déchiffre TOUS les DM
    # du compte. Secret de même niveau que TELEGRAM_SESSION.
    x_chat_private_keys: str = ""
    x_chat_key_version: str = ""
    # Garde-fou de coût : X facture ~0,01 $ par événement lu.
    x_max_events_per_poll: int = 500
    # Premier passage d'un fil X : on ne remonte que N jours (pas tout l'historique).
    x_backfill_days: int = 30

    # --- Codex CLI (résumé + label) ---
    codex_bin: str = "codex"
    codex_model: str = "gpt-5.6-luna"
    # Effort PINNÉ : sinon codex hérite du config.toml ambiant (« high » en dev).
    codex_reasoning: str = "low"
    codex_timeout: int = 300
    # Recherche web native de codex, pour les liens qu'on n'a pas pu lire nous-mêmes.
    codex_web_search: bool = True

    # --- Worker ---
    poll_interval_seconds: int = 600
    enrich_batch_size: int = 20
    enrich_max_attempts: int = 3
    fetch_timeout_seconds: float = 15.0
    # Seuls les liens partagés depuis moins de N jours sont résumés d'office.
    # Les plus anciens restent « en sommeil » (status=dormant), résumables à la
    # demande depuis la recherche. 0 = pas de limite.
    enrich_max_age_days: int = 180


settings = Settings()
