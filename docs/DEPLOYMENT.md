# Deployment and Operations

No deployment was performed during the documentation handover. This file documents the existing local and server deployment workflow and the known safe operating rules.

## Environments and paths

- Local project directory: `/home/dhaval/cbrealtor`
- Local virtualenv: `/home/dhaval/cbrealtor/.venv`
- Repository branch: `main`; remote `origin` points to the existing GitHub repository.
- Production Ubuntu server (Oracle Cloud): `ubuntu@168.138.77.25`
- No SSH alias is configured in this environment (`~/.ssh/config` is absent). SSH uses an explicit identity/key stored **outside the repository**; never copy key contents, paths or tokens into the repo, docs, logs or chat.
- Server app directory: `/srv/cbelite`
- Server application user: `cbelite`
- systemd service: `cbelite`
- Gunicorn binding in the example: `127.0.0.1:8000`
- Nginx + Certbot reverse proxy; health host in deployment script: `168.138.77.25.sslip.io`
- Health endpoint: `/health/` (unauthenticated JSON `{"status": "ok"}`).
- SQLite DB lives on the app server's local disk (not network storage); private uploads live under `PRIVATE_MEDIA_ROOT` (default `private_media/`).

## Local setup and checks

```bash
cd /home/dhaval/cbrealtor
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
npm install
npm run build:css
cp .env.example .env   # optional locally; edit for deployment; never commit .env
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py check
.venv/bin/python manage.py runserver 127.0.0.1:8000
```

Key local commands:

- Tailwind build: `npm run build:css` (writes committed `static/css/app.css`); optional watch: `npm run watch:css`.
- Django check: `.venv/bin/python manage.py check`.
- Migration check: `.venv/bin/python manage.py makemigrations --check --dry-run`.
- Targeted tests: `.venv/bin/python manage.py test tests.test_module` (see `docs/TESTING.md`).
- Collectstatic: `.venv/bin/python manage.py collectstatic --noinput`.
- Backup: `.venv/bin/python manage.py backup_db` (uses SQLite online backup API; do not copy live SQLite file directly).
- Daily reminders: `.venv/bin/python manage.py send_daily_reminders`.
- Account link expiry: `.venv/bin/python manage.py expire_account_links`.
- Legacy username backfill: `.venv/bin/python manage.py backfill_agent_usernames --dry-run` then without `--dry-run`.

Fictional demo data is manual only and never runs at startup:
`.venv/bin/python manage.py demo_data --confirm`. **Never run demo_data on production/public deployment.**

## Configuration

Copy `.env.example` to `.env`; production uses environment variables or a root-owned `0600` systemd environment file as in `deploy/cbelite.service.example`. `.env` is ignored by git and must never be committed or printed.

Important variable groups (see `.env.example` for all names):

- Runtime: `DEBUG` (must be `false` in production), `SECRET_KEY`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`.
- Proxy/HTTPS: `TRUST_X_FORWARDED_PROTO=true` only behind trusted HTTPS proxy; `TRUST_X_FORWARDED_FOR=true` only if proxy overwrites/sanitises X-Forwarded-For. Production hardening: `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_HSTS_SECONDS`.
- Storage: `DB_PATH`, `PRIVATE_MEDIA_ROOT`.
- Feature switches: `TECH_ADMIN_ENABLED=false` by default; `PORTAL_SHOW_WORKSPACE_TABS`, `PORTAL_SHOW_COMPANY_SETTINGS`, `PORTAL_SHOW_TASK_TEMPLATES` all default false (hide links and block direct URLs).
- Auth: `AGENT_PASSWORD_MIN_LENGTH`, `AGENT_PASSWORD_MAX_LENGTH` (pilot 4–12), `LOGIN_FAILURE_LIMIT`, `LOGIN_LOCKOUT_MINUTES`.
- Email/links: `EMAIL_BACKEND`, SMTP host/port/user/password/TLS/SSL/from, `PORTAL_BASE_URL`, link lifetimes, reset limits, `REMINDER_FROM_EMAIL`, `REMINDER_ADMIN_EMAIL`.
- Google: `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_OAUTH_REDIRECT_URI`, `GOOGLE_CALENDAR_ID`, `GOOGLE_TOKEN_ENCRYPTION_KEY` (Fernet key; generate with cryptography; set stable key in production so rotating SECRET_KEY does not break stored tokens).

Use placeholders only in docs; never commit real values. Existing `.env` and `db.sqlite3` in the working directory are local artifacts and must not be staged.

## Deployment workflow

The server release script is `/srv/cbelite/deploy/deploy.sh` (repo source: `deploy/deploy.sh`).

### Required release command

1. Commit and push changes to `main` (only when requested and after reviewing diff/status).
2. Take a fresh DB backup on the server before deployed migrations (`sudo -u cbelite /srv/cbelite/.venv/bin/python /srv/cbelite/manage.py backup_db` or backup to a protected path); back up `private_media/` separately if it changed/was requested.
3. Connect to the server using the configured explicit identity/key outside the repo (no SSH alias):

   ```bash
   ssh -i <path-to-key-outside-repo> ubuntu@168.138.77.25
   sudo /srv/cbelite/deploy/deploy.sh
   ```

   Preview without writing:

   ```bash
   sudo /srv/cbelite/deploy/deploy.sh --dry-run
   ```

What `deploy/deploy.sh` does:

- requires root (`sudo`), changes to `/srv/cbelite`;
- refuses to run if the server checkout has uncommitted changes (`git status --porcelain`; ignored DB/.env/staticfiles do not appear);
- fetches `origin`, shows incoming commits/migrations (dry-run shows check/plan/collectstatic dry-run only);
- `git pull --ff-only origin main` (never force; if diverged, stop and resolve safely);
- runs `manage.py check`, `manage.py migrate --noinput`, `manage.py collectstatic --noinput` as the app user;
- restarts `cbelite` via systemd;
- polls `http://127.0.0.1:8000/health/` up to 15 seconds with Host `168.138.77.25.sslip.io` and `X-Forwarded-Proto: https`, expecting HTTP 200;
- on failure prints recent `journalctl -u cbelite -n 30` and exits non-zero;
- on success prints old → new commit and service health.

Override env vars if needed: `APP_DIR`, `APP_USER`, `SERVICE`, `BRANCH`, `HEALTH_HOST`, `HEALTH_URL`, `PYTHON`.

One-time bootstrap if the script is not yet present on the server (historical note; current server already has it at the handover commit):

```bash
sudo -u cbelite git -C /srv/cbelite pull --ff-only
sudo /srv/cbelite/deploy/deploy.sh
```

### Initial Broker designation

Existing admins remain ordinary office users until explicitly promoted. After deploying the release that introduced the Broker designation, an existing active Administrator may be promoted once (idempotent, audits, never changes password or grants Django superuser, refuses if another active Broker already exists):

```bash
cd /srv/cbelite
sudo -u cbelite .venv/bin/python manage.py assign_initial_broker --email <existing-admin-email>
```

Then sign in as that Broker and verify **Manage Admins** and **Settings**. Never run this command with a guessed/invented email; use a real existing active admin.

### Rollback

`deploy/deploy.sh` always fetches and fast-forwards `main`, so it is not itself a rollback tool when `origin/main` still points at the bad commit. If a release is bad:

1. Stop and take a fresh backup before changing anything.
2. Prefer a reviewed revert commit on `main` and deploy that through the normal release script when code rollback is possible with the current schema.
3. For an urgent server-only rollback to a known-good commit, use the app-server git checkout/restart procedure agreed with the operator (run as the app user, restart systemd `cbelite`, verify health), and avoid rewriting or deleting posted financial history.
4. Restore the database from the pre-deploy backup only when migrations/data genuinely require it, with brokerage approval and after taking a safety backup of the current state.

Never force push. Never reset/flush production data casually. Code rollback must not bypass financial readiness/audit safeguards.

## Backups and restore

```bash
.venv/bin/python manage.py backup_db
# optional:
.venv/bin/python manage.py backup_db --output /secure/path/cbelite-backup.sqlite3 --overwrite
```

`backup_db` uses SQLite's supported online backup API and is safe against the running app. Keep backups on protected storage outside the repo/public web root. Verify a restore into a temporary database (`DB_PATH=/tmp/restore-test.sqlite3 manage.py check`) before relying on it. Actual restore: stop app, move current DB aside, copy verified backup to configured `DB_PATH`, correct ownership/permissions, start service, verify `manage.py check` and login/health. Back up `private_media/` separately; the DB backup does not contain uploaded files.

## Scheduled jobs and operations

- On the first release with automatic listing expiry, after migrations and a successful health check, install the schedule with `sudo install -o root -g root -m 0644 /srv/cbelite/deploy/cbelite-expire-listings /etc/cron.d/cbelite-expire-listings`. Verify `systemctl is-active cron`. It runs at midnight and every 15 minutes for catch-up. Django uses the Winnipeg date. The command `manage.py expire_listings` changes eligible drafts and records an audit event once per expiry. Remove this schedule if rolling back to a version without that command.
- Daily reminders: schedule `.venv/bin/python manage.py send_daily_reminders` (example cron `10 7 * * * cd /srv/cbelite && .venv/bin/python manage.py send_daily_reminders`). Requires configured SMTP and verified agent emails; `ReminderDispatch` prevents duplicate sends per address/date. Portal reminders work without Google/SMTP.
- Link expiry: schedule `.venv/bin/python manage.py expire_account_links`.
- Commission cap readiness/activation/due-list commands are documented in `COMMISSION_CAP_IMPLEMENTATION.md`. Live cap mode is not activated by migrations; current live value was observed as `unconfirmed`.
- Trust audit commands: `audit_trust_history`, `audit_trust_integrity`; holiday seeding: `seed_business_holidays` (unconfirmed 2028 candidates require administrator review).
- Backups should be scheduled regularly via cron/timer with protected local storage; test restore occasionally.

## Static assets, CSS and JS

- `static/css/app.css` is committed and built from `static/src/app.css` using `npm run build:css`. `deploy/pre-commit` rebuilds and stages it before commits; install once per clone with `ln -sf ../../deploy/pre-commit .git/hooks/pre-commit` (or use `git commit --no-verify` if Node is unavailable).
- Server release runs `collectstatic`; Nginx serves `staticfiles/` and application static only. Private media is never served by Nginx or a media URL; permission-checked views deliver it.
- JS enhancement layer `static/js/app.js` has no financial authority; validate syntax with `node --check static/js/app.js` when changed.

## Production hardening and known operational caveats

- Ensure `DEBUG=false`, strong `SECRET_KEY`, correct `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, HTTPS/proxy flags and secure cookie/HSTS settings behind TLS; never expose `private_media/`.
- SMTP/Google OAuth credentials were not configured/verified live during handover. Test real email reset/reminder delivery and Google consent separately before claiming they work.
- E-Signature tables/records were removed by earlier migrations; backup before deploying migrations. Existing older docs may mention historical migrations/sign URLs that are no longer relevant; current repo is at `4e420f2` with all committed migrations through `transactions.0040_commission_received_notifications`.
- Protect representative live records (observed read-only): `CBE-000009` (PK 34), `CBE-000011` (PK 36), `CBE-000012` (PK 38). Never delete/reset production DB or test on live records. Local `db.sqlite3` is separate demo/local data and lacks those records; do not confuse it with production.
- Web server access logs historically included bearer-token URLs; signing was removed, but avoid logging raw tokens/links and ensure proxy logs do not capture secrets.
- Do not deploy unless explicitly requested. No deploy was performed during this handover.
