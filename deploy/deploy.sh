#!/usr/bin/env bash
#
# One-command release for the CB Elite Brokerage Portal.
#
#   sudo /srv/cbelite/deploy/deploy.sh
#   sudo /srv/cbelite/deploy/deploy.sh --dry-run
#
# Pulls main, runs Django checks, applies migrations, republishes static files,
# restarts gunicorn and waits for the health endpoint. Safe to run repeatedly.
#
# Override any of these with environment variables before the command:
#   APP_DIR APP_USER SERVICE BRANCH HEALTH_HOST HEALTH_URL
#
set -Eeuo pipefail

APP_DIR="${APP_DIR:-/srv/cbelite}"
APP_USER="${APP_USER:-cbelite}"
SERVICE="${SERVICE:-cbelite}"
BRANCH="${BRANCH:-main}"
HEALTH_HOST="${HEALTH_HOST:-168.138.77.25.sslip.io}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/health/}"
PYTHON="${PYTHON:-$APP_DIR/.venv/bin/python}"

DRY_RUN=0

usage() {
  cat <<EOF
Usage: sudo $APP_DIR/deploy/deploy.sh [--dry-run]

  --dry-run   Fetch and show what would change (migrate --plan, collectstatic
              --dry-run) without pulling, restarting or writing files.
  -h, --help  Show this help.
EOF
}

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "Run this script with sudo: sudo $APP_DIR/deploy/deploy.sh" >&2
  exit 1
fi

as_app() {
  sudo -u "$APP_USER" "$@"
}

cd "$APP_DIR"

# Never overwrite edits made directly on the server. Ignored files such as
# db.sqlite3, .env and staticfiles/ do not appear here.
if [[ -n "$(as_app git status --porcelain)" ]]; then
  echo "Refusing to deploy: $APP_DIR has uncommitted changes." >&2
  as_app git status --short >&2
  echo "" >&2
  echo "Commit, stash or discard them on the server, then run this again." >&2
  exit 1
fi

before="$(as_app git rev-parse --short HEAD)"
echo "On $BRANCH at $before"
as_app git fetch --prune origin

incoming="$(as_app git log --oneline "HEAD..origin/$BRANCH")"
if [[ -z "$incoming" ]]; then
  echo "Already up to date."
else
  echo ""
  echo "Incoming commits:"
  echo "$incoming" | sed 's/^/  /'
fi
echo ""

incoming_migrations="$(as_app git diff --name-only "HEAD..origin/$BRANCH" -- '*migrations/*.py' \
  | grep -v '__init__.py' || true)"
if [[ -n "$incoming_migrations" ]]; then
  echo "Incoming migrations (applied after the pull):"
  echo "$incoming_migrations" | sed 's/^/  /'
  echo ""
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  as_app "$PYTHON" manage.py check
  echo ""
  if [[ -n "$incoming_migrations" ]]; then
    echo "Migration plan for the code currently on the server (the incoming"
    echo "migrations above are not in this plan yet):"
  else
    echo "Migration plan:"
  fi
  as_app "$PYTHON" manage.py migrate --plan
  echo ""
  as_app "$PYTHON" manage.py collectstatic --noinput --dry-run | tail -3
  echo ""
  echo "Dry run complete. Nothing was changed."
  exit 0
fi

as_app git pull --ff-only origin "$BRANCH"

# Run Django as the app user so ownership under /srv/cbelite stays correct.
as_app "$PYTHON" manage.py check
as_app "$PYTHON" manage.py migrate --noinput
as_app "$PYTHON" manage.py collectstatic --noinput | tail -3

systemctl restart "$SERVICE"

health=""
for _ in $(seq 1 15); do
  health="$(curl -s -o /dev/null -w '%{http_code}' \
    -H "Host: $HEALTH_HOST" \
    -H 'X-Forwarded-Proto: https' \
    "$HEALTH_URL" || true)"
  [[ "$health" == "200" ]] && break
  sleep 1
done

after="$(as_app git rev-parse --short HEAD)"

if [[ "$health" != "200" ]]; then
  echo "" >&2
  echo "Health check failed (HTTP $health) after restarting $SERVICE." >&2
  echo "Recent service logs:" >&2
  journalctl -u "$SERVICE" -n 30 --no-pager >&2 || true
  echo "" >&2
  echo "The code is at $after but the service is not healthy." >&2
  exit 1
fi

echo ""
echo "Deployed $before -> $after. $SERVICE is healthy (HTTP $health)."
as_app git log -1 --pretty='  %h %s (%an, %ar)'
