"""Boucle du worker : ingestion Telegram et X, puis enrichissement Codex, en continu.

    python -m app.worker          # boucle infinie (service `worker` du compose)
    python -m app.worker --once   # un seul cycle (debug, cron)

Les étapes sont indépendantes : si Telegram ou X est en panne, on continue de
lire l'autre et d'enrichir les liens déjà en attente.
"""

from __future__ import annotations

import argparse
import logging
import time

from app.config import settings
from app.db import SessionLocal
from app.enrich import archive_old_pending, enrich_pending
from app.telegram_ingest import ingest_all
from app.x_ingest import ingest_x

log = logging.getLogger("zenews.worker")


def run_cycle() -> None:
    with SessionLocal() as session:
        try:
            n = ingest_all(session)
            log.info("ingestion : %d nouveau(x) partage(s)", n)
        except Exception:
            session.rollback()
            log.exception("ingestion Telegram en échec")
    with SessionLocal() as session:
        try:
            n = ingest_x(session)
            if n:
                log.info("ingestion X : %d nouveau(x) partage(s)", n)
        except Exception:
            session.rollback()
            log.exception("ingestion X en échec")
    with SessionLocal() as session:
        try:
            dormis = archive_old_pending(session)
            if dormis:
                log.info("%d lien(s) ancien(s) mis en sommeil", dormis)
            ok, ko = enrich_pending(session)
            log.info("enrichissement : %d réussi(s), %d échec(s)", ok, ko)
        except Exception:
            session.rollback()
            log.exception("enrichissement en échec")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    while True:
        started = time.monotonic()
        run_cycle()
        if args.once:
            return
        elapsed = time.monotonic() - started
        time.sleep(max(30, settings.poll_interval_seconds - elapsed))


if __name__ == "__main__":
    main()
