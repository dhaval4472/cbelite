# CB Elite — Brokerage Portal

A responsive Django web application for a Winnipeg/Manitoba brokerage. It replaces the static Google Stitch export with connected workflows for files, agents, reusable contacts and draft billing while preserving the exported design system (navy sidebar, pale canvas, white cards, Inter + JetBrains Mono, Material Symbols, Tailwind spacing/colours).

The original export is preserved in `stitch_cb_elite_brokerage_portal/` as a visual reference only.

## Requirements

- Python 3.12
- Node.js + npm (only to build Tailwind CSS)
- SQLite (included with Python)

## Local setup

```bash
cd /home/dhaval/cbrealtor
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
npm install
npm run build:css
cp .env.example .env          # optional for local use; edit for deployment
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py runserver 127.0.0.1:8000
```

Open <http://127.0.0.1:8000/admin-login/> or <http://127.0.0.1:8000/agent-login/>.

`npm run build:css` writes the gitignored `static/css/app.css`. Run `npm run watch:css` while changing templates/classes.

## Accounts

No accounts are created automatically. For local exploration only, load clearly fictional demo data:

```bash
.venv/bin/python manage.py demo_data --confirm
```

Demo sign-in (all demo accounts): password `1234`.

- Admin: `admin@cbelite.ca` at `/admin-login/`
- Agents: `jordan.lee@cbelite.ca`, `marcus.chen@cbelite.ca`, `priya.sharma@cbelite.ca`, `daniel.okoro@cbelite.ca` at `/agent-login/`

Never run `demo_data` on a public deployment.

### Create a real admin

```bash
.venv/bin/python manage.py shell
```

```python
from accounts.models import User
User.objects.create_superuser(email="you@example.com", password="<strong-password>")
# For a non-technical admin who should only use the brokerage dashboard:
User.objects.create_user(email="admin2@example.com", password="<strong-password>", role="admin")
```

### Create a real agent

Use **Manage Agents → Add Agent** in the dashboard. Enter the agent's email (username), first/last name and a 4–12 digit pilot password. The email becomes available immediately in file assignment dropdowns. An existing agent's password can be replaced from their edit page; current passwords are never displayed.

Set `TECH_ADMIN_ENABLED=true` in `.env` only if you need the technical `/django-admin/` interface; it is separate from the brokerage dashboard.

## Tests and checks

```bash
.venv/bin/python manage.py check
.venv/bin/python manage.py makemigrations --check --dry-run
.venv/bin/python manage.py test -v 2
npm run build:css
.venv/bin/python manage.py collectstatic --noinput
```

Migration files are committed under each app's `migrations/` directory.

## Backups and restore

SQLite data lives on the application server's local disk (not a NAS/network share). Create a consistent backup with the supported online backup API — do not copy the live file:

```bash
.venv/bin/python manage.py backup_db
# or
.venv/bin/python manage.py backup_db --output /secure/path/cbelite-backup.sqlite3 --overwrite
```

Restore into a temporary database for verification:

```bash
cp /secure/path/cbelite-backup.sqlite3 /tmp/restore-test.sqlite3
.venv/bin/python - <<'PY'
import sqlite3
src = sqlite3.connect('/secure/path/cbelite-backup.sqlite3')
dst = sqlite3.connect('/tmp/restore-test.sqlite3')
src.backup(dst)   # consistent copy into the destination
src.close(); dst.close()
PY
DB_PATH=/tmp/restore-test.sqlite3 .venv/bin/python manage.py check
```

To actually restore, stop the application, move the current DB aside, copy the verified backup to the configured `DB_PATH`, then start the application. Verify with `manage.py check` and a login smoke test. SQLite is suitable for this small pilot but serializes writes; keep write transactions short. Portable Django models/migrations preserve a future PostgreSQL path.

## Configuration

Copy `.env.example` to `.env`. Important settings:

- `DEBUG` — must be `false` in production.
- `SECRET_KEY` — long random value.
- `ALLOWED_HOSTS` — comma-separated hostnames.
- `CSRF_TRUSTED_ORIGINS` — comma-separated `https://host` origins when behind a trusted proxy or tunnel such as ngrok.
- `TRUST_X_FORWARDED_PROTO` — set `true` only behind a trusted HTTPS proxy/tunnel so Django recognises forwarded HTTPS requests.
- `DB_PATH` — SQLite path relative to the project root.
- `TECH_ADMIN_ENABLED` — separate Django admin (default false).
- `AGENT_PASSWORD_MIN_LENGTH`, `AGENT_PASSWORD_MAX_LENGTH` — pilot password rule (4–12 letters or numbers; needs security review). The older `..._DIGITS` names still work if the new ones are absent.
- `LOGIN_FAILURE_LIMIT`, `LOGIN_LOCKOUT_MINUTES` — throttling.
- `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_HSTS_SECONDS` — production HTTPS hardening.

## Business decisions still open

Financial finalization is intentionally blocked until all policies are set in `core.models.BusinessConfig` and `posting_enabled` is true. Details are in `REQUIREMENTS.md`. Key items: percentage base, Agent Split meaning, GST in payable, side applicability, cap reset/crossing rules, Dual transaction count and the pilot password security review.

## Deployment notes (later, not performed here)

Example configs are in `deploy/`: `nginx.conf.example`, `gunicorn.service.example`, `cbelite.service.example` (systemd environment file) and `requirements.txt` (adds Gunicorn to the base requirements). They use placeholders such as `YOUR_DOMAIN`, `YOUR_USER` and `/srv/cbelite`. Typical order:

1. Create a dedicated Linux user and directory; place source there and install Python deps into its venv with `.venv/bin/pip install -r deploy/requirements.txt`.
2. Run `npm run build:css` locally or on the server, then `manage.py collectstatic --noinput`.
3. Set production `.env` values, run `migrate`, and create real accounts.
4. Configure Gunicorn + systemd + Nginx, then obtain a certificate with Certbot.
5. Keep SQLite local and schedule `backup_db` to a protected local path.

### Releasing changes

The built Tailwind CSS is committed, so the server no longer needs a manual
`scp`. After the one-time bootstrap below, a release is one command:

```bash
# laptop
git add -A && git commit -m "..." && git push

# server — pull, check, migrate, collectstatic, restart, health-check
sudo /srv/cbelite/deploy/deploy.sh
```

`sudo /srv/cbelite/deploy/deploy.sh --dry-run` previews the incoming commits,
migration plan and collectstatic without changing anything.

One-time bootstrap, because the script does not exist on the server until it is
pulled once:

```bash
sudo -u cbelite git -C /srv/cbelite pull --ff-only
sudo /srv/cbelite/deploy/deploy.sh
```

An older server may still have an untracked `static/css/app.css` from the old
`scp` step. Git replaces ignored files on a fast-forward pull, so that file is
updated automatically.

Install the CSS pre-commit hook once per clone so `static/css/app.css` is rebuilt
and staged before every commit:

```bash
ln -sf ../../deploy/pre-commit .git/hooks/pre-commit
```

If a release is bad, roll back and re-run the script:

```bash
sudo -u cbelite git -C /srv/cbelite reset --hard <previous-sha>
sudo /srv/cbelite/deploy/deploy.sh
```

## Limitations

- Browser-based visual verification (desktop/mobile screenshots) was not available in this environment; responsive behaviour is implemented in templates/CSS but should be reviewed in a real browser before pilot use.
- No document uploads, payments, SMS or external accounting integrations.
- Final/posted financial results are deliberately unavailable until the broker confirms the policies listed above.
