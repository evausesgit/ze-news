# CLAUDE.md

Ze News : liens partagés sur Telegram → résumés par Codex → cartes swipables et
recherche, multi-utilisateur. **`ARCHITECTURE.md` fait foi** (schéma, pipeline,
endpoints) ; le garder synchronisé avec le code. Langue du projet : français.

## Commandes

- Pile locale complète : `bash scripts/dev_up.sh [--demo|--telegram]`,
  arrêt `bash scripts/dev_down.sh` (front :3010, API :8810, Postgres jetable).
- Tests : `uv run --group dev pytest -q` · Lint : `uv run --group dev ruff check`
- Front : `cd web && npx tsc --noEmit && npx next build`
- Migrations : `uv run alembic revision --autogenerate -m "…"` puis `alembic upgrade head`
  (l'API les joue au démarrage du conteneur).

## Règles

- Codex = **CLI `codex exec`** (pas l'API Claude ni OpenAI), même mécanique que
  x-med (`app/codex_cli.py`). `--search` est une option GLOBALE : avant `exec`.
  Effort et modèle toujours passés explicitement.
- Piège PATH : codex est dans `~/.npm-global/bin`, absent du PATH des process
  lancés par un agent → `CODEX_BIN` en chemin absolu.
- Piège cache Turbopack : après un renommage ou une grosse modification,
  `next dev` peut servir un mélange d'anciens et de nouveaux modules — les
  gestionnaires d'événements ne se déclenchent plus alors que le code est bon
  (symptôme observé : le swipe ne répond plus, les boutons si). Remède :
  `rm -rf web/.next` puis relancer. Vérifier cela AVANT de soupçonner le deck.
- Multi-utilisateur : toute requête sur les liens passe par les fils de
  l'utilisateur (`feed_members`). Ne jamais renvoyer un lien hors de ses fils.
- État de lecture = `link_states` (par utilisateur), jamais sur `links`.
- Labels : liste fermée dans `app/labels.py`, dupliquée pour l'affichage dans
  `web/lib/api.ts` (`LABEL_NAMES`) — modifier les deux.
- `TELEGRAM_SESSION` est un secret de niveau compte : jamais dans le dépôt, les
  logs ou un fichier sur la machine partagée. Idem pour `X_CHAT_PRIVATE_KEYS`
  (déchiffre tous les DM X) et les jetons OAuth X (`x_credentials` en base).
- DM X = **API officielle** + `chatxdk` (`app/x_ingest.py`), jamais de scraping
  par cookies. Le PIN XChat n'est jamais stocké ni réessayé automatiquement
  (quelques essais seulement avant verrouillage définitif). Chaque événement lu
  est facturé (~0,01 $) : garder le curseur et `X_MAX_EVENTS_PER_POLL`.
