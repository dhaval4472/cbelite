# CB Elite — Brokerage Portal

A responsive Django web application for a Winnipeg/Manitoba brokerage. It replaces the static Google Stitch export with connected workflows for files, agents, reusable contacts and draft billing while preserving the exported design system (navy sidebar, pale canvas, white cards, Inter + JetBrains Mono, Material Symbols, Tailwind spacing/colours).

The original export is preserved in `stitch_cb_elite_brokerage_portal/` as a visual reference only.

## Requirements

- Python 3.12
- Node.js + npm (only to build Tailwind CSS)
- SQLite (included with Python)

## Temporarily held back

The file workspace tabs (**Tasks**, **Documents**, **People**, **Signing**, **History**), **Company Settings**, **Task Templates** and the **E-Signatures** demo are built but currently hidden from the sidebar. Their direct URLs redirect to the Overview (agents go to their home). The code, models and data are retained. Each section is controlled independently by a `PORTAL_SHOW_*` flag in `.env`; see `.env.example`.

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

### Agent access, status and home

An agent can sign in only when their status is **Active** and **Account access** is enabled on the Edit Agent page. The same page has a separate **Show My Profile to this agent** checkbox; hiding the profile does not block the home page, assigned files, monthly dues or password changes.

- **Active:** the agent is working and can use an enabled account.
- **On Hold:** login and existing sessions are blocked, while administrators retain all details. Returning the agent to Active resets the accumulated cap to zero, preserves cap/file/billing history and restores access to previous files when account access is enabled.
- **Moved:** permanently closes that account and removes the agent from new assignment pickers. Administrators retain the profile and all historical records. Create a new account if the person returns; do not reopen the Moved account.

Agents land on `/my-home/`, which welcomes them by name and shows outstanding/paid monthly dues, recent assigned files and quick links. Only administrators can change agent status. Agents can still change their own password with their current password.

Set `TECH_ADMIN_ENABLED=true` in `.env` only if you need the technical `/django-admin/` interface; it is separate from the brokerage dashboard.

## E-Signatures — Demo / Test Mode

When enabled, the admin sidebar includes **E-Signatures** for a DocuSign-style workflow demonstration using test PDFs and fictional data. It is not presented as legally compliant, equivalent to DocuSign, or suitable for real transactions.

### Create and demonstrate

1. Install the updated Python and Node dependencies and migrate:
   ```bash
   .venv/bin/pip install -r requirements.txt
   npm install
   npm run build:css
   .venv/bin/python manage.py migrate --noinput
   .venv/bin/python manage.py collectstatic --noinput
   ```
2. Sign in as an administrator and open **E-Signatures → New signing request**.
3. Upload a test PDF (1–100 pages, maximum 15 MB), enter a title, optionally link a transaction file, and add signers. Roles are free text; use separate rows for multiple roles belonging to one person/email.
4. On **Prepare document**, select a signer and a field type, then click the PDF. Place Signature, Initials, Full name, Date signed, Text, or Checkbox fields on any page. Drag fields to move them, drag the lower-right handle to resize, and use **×** (or the Delete key) to remove them. The layout autosaves; **Save layout** is also available.
5. Choose **Save & start demo signing**. This locks the layout but sends no email.
6. On request details, open each role's signing page. Draw with a mouse/touchscreen, choose **Review & apply**, complete the highlighted fields, tick the explicitly placeholder test consent, and finish. A signer can decline instead.
7. Status moves through Draft, Sent, Partially Signed, and Completed (or Declined). Once every signer role finishes, request details provides the generated completed PDF and separate completion certificate. The original upload is preserved byte-for-byte.

### Demo storage and access

- Original PDFs, completed PDFs and completion certificates are stored under `PRIVATE_MEDIA_ROOT` (default `private_media/`), outside static files. Do not configure Nginx to serve this directory.
- Every admin preview/download is role-checked. Signer PDF previews use the same random per-role token as the signing page; tokens use `secrets.token_urlsafe(48)`.
- Signing URLs contain bearer tokens, not login sessions. Each role receives a different token, even when names/emails repeat. Django redacts `/sign/` paths from its request logs; the supplied Nginx/Gunicorn examples disable raw signer access logs. Never add tokens or drawn-image data to application/audit log messages.
- A successful finish records the exact placeholder notice version and acceptance timestamp. If available, it also records the validated client IP and browser user agent. `TRUST_X_FORWARDED_FOR` must remain false unless the trusted proxy overwrites/sanitises forwarded IP headers.
- PDF.js is pinned through `pdfjs-dist`; the runtime worker/module files are committed in `static/vendor/` and collected normally.
- Completed PDFs are server-generated overlays merged onto a copy of the original. Privately stored certificates include document/certificate page counts, actual signature/initial counts, per-signer drawing previews and timestamps, consent version, configured-time-zone display, and only metadata/events actually recorded. The certificate references were used for structure only; their branding and legal disclosure wording were not copied.

### Before any production or real-world use

Obtain legal/compliance review and a full approved Electronic Record and Signature Disclosure (including paper copies, withdrawal, retention and support wording); add authenticated signer identity verification, token hashing/expiry/revocation, secure email delivery, rate limiting, malware scanning, encryption and monitored private object storage, immutable/tamper-evident audit protection, reliable timestamping, backup/restore of uploaded documents, and operational security review. Complete privacy/retention review for IP addresses, user agents and signature images, and keep upstream access/error logs token-safe. Add concurrency controls and broader PDF compatibility testing (rotation, forms, unusual encodings). Move drawn-image data out of field text rows, add lifecycle/deletion policies, and assess accessibility with assistive technology. The demo has no digital certificate, trusted timestamp, witnessing, identity assertion, non-repudiation guarantee, or DocuSign integration.

## Agent-created files

Agents can create their own transaction files from **My Files → New File**. A new file is saved as a **Draft** assigned to the signed-in agent, with an automatically allocated `CBE-` number. The agent can edit the draft, then **Submit for Review** or delete it while it is still a draft.

- Submitted files become **Under Review**, are read-only for the agent, and appear in the admin **Agent-Created Files** section. They cannot be deleted by the agent after submission.
- An administrator reviews and **Approves** a submitted file. Approval changes only the review status; the transaction status (Pending, Finalized, Sold or Void) is left untouched, and the agent assignment is retained.
- Only approved files appear in the main admin **Files** list and overview. Admin-created files are approved by default and continue to work as before.
- Draft creation, edits, submission, deletion, blocked deletion and admin approval are recorded in **Agent File Actions**. The action record keeps the file number and agent name after a draft is deleted.

## Reports

Administrator-only under **Reports** in the sidebar. Agents are redirected home.

- **Trust Ledger by Trade** and **Trust Ledger Trial Balance** read the trust deposit record on each file. The trial balance also has a print/save-as-PDF view.
- **Agent Volume Report** (`/reports/volume/`) follows the client's sample: choose an agent and a period to see **Active Listings**, **Pending Sides** and **Closed Sides** with volume and commission totals, or download the same content as a server-generated PDF.

The volume report is built from the file status, the optional **Pending Date** and **Close Date** on the file's Details tab, the sale price and each agent's saved commission share (before office split and monthly-due deductions). Active Listings is a snapshot of seller-side listings still open at the period end; Pending uses a Pending Date inside the period; Closed uses a Sold file with a Close Date inside the period. Void files are excluded. A missing value shows as `—` and is left out of the totals, and sold files without a Close Date are reported rather than silently dropped. The Side and Units columns of the sample are intentionally omitted.

## Trust records

Every file has a **Trust** tab beside Details and Contacts. It is a record-keeping feature for the brokerage's trust activity, not a bank connection and not a guarantee of Manitoba trust-account compliance. The commission payout workflow applies only to Seller and Dual files; Buyer files keep their stored trust record and show that the workflow does not apply.

- **Summary:** *Current Trust* is the balance recorded in this system (dated entries, credits minus debits), not a verified bank balance. The card breaks it down into the amount **deposited when the file was created** and the **trust received since**, and repeats the merged total on its own line. A **+** button on the card opens a menu to add a **Deposit** or a **Balance**; the chosen form opens in a focused dialog and closing it leaves you at the same place on the page. *Expected Total* is the commission including GST from both saved Billing sides, clearly marked as expected, not received.
- **Adding an entry:** amount, date received, deposit/transaction date, reference and a reason / description. There is no Deposited checkbox: **a date and a non-zero amount are what count the entry**, so an entry without a date stays visible but out of Current Trust. The amount may be **negative to record an adjustment**, which then needs a reason so the history explains it. A negative entry shows as a debit (DR); a positive one as a credit (CR). A **new posted debit may not take Current Trust below zero**; an already-negative balance is preserved, shown and flagged for review and is never corrected automatically.
- **Commission comparison:** compares Current Trust with the Expected Total exactly. A **shortfall** shows the amount still needed and locks payout; an **excess** shows the excess and locks the ordinary payout; an exact **match** shows *Matched — Ready for payout review.* and needs the explicit **Begin Payout** action. Incomplete or missing Billing is shown clearly and locks the payout. Additional money is never added automatically; an excess may offer an administrator-confirmed payment to the seller's lawyer, which is a prompt, not a legal determination.
- **Commission payout:** **Begin Payout** stores a `CommissionPayoutState` snapshot (expected total, outside-brokerage required and trust at start). Pay the outside brokerage first, then transfer the remainder to the brokerage account; partial payments are allowed within the recorded balance and remaining limits. After starting, Current Trust is not compared with the original expected total again. A later Billing or posted-trust change flags the payout for review; recalculation only succeeds when Current Trust equals the current expected total less the payments recorded since the start, and no payment exceeds its limit.
- **Outside Brokerage:** the amount payable comes from the non-represented Billing side including GST. An explicit `$0` means *No payment required*; a missing amount means *Not entered*. The cheque-details record never posts a trust debit on its own.
- **Pay Agent:** expected and saved commission pay are shown for review only. Agent pay leaves from the brokerage account, not directly from trust by this system. Nothing is sent and no agent is marked paid automatically.
- **Trust History:** every entry for the file, oldest first, with type (Deposit / Balance / Adjustment / Outside brokerage / Seller lawyer / Brokerage transfer / Payout), received and deposited/paid dates, description, signed amount, whether it is counted, and the running balance. Entries without a date are listed as *Not counted yet* and can still be edited or removed; counted entries are posted history and are locked.

Posted (deposited or paid) history is locked rather than edited or deleted: a correction workflow is still to be defined with the broker and accountant. The original single-record trust values are preserved and displayed for review, and the Balance amount derived from billing is not turned into a confirmed deposit. The Trust Ledger by Trade and Trial Balance reports read the same transaction rows.

## Company structure, access and workspace

When enabled, administrators manage the company structure under **Company Settings** (`/company/`):

- **Regions** and **Offices** can be added, edited, enabled and disabled. Offices may belong to a region and carry contact details. Disabling preserves history; nothing referenced is deleted.
- **Roles & Permissions** are separate from the existing admin/agent login role. Permissions are grouped and denied by default.
- **E-Signature Profiles** are assigned independently of the brokerage role (E-Sign Admin, E-Sign Sender, E-Sign Viewer, Manage Company Members by default).

Each existing agent account (never a duplicate account) can be given a brokerage role, an access level (**Company**, **Region**, **Office** or **Contributor**), applicable regions/offices and an e-signature profile from the Add/Edit Agent page. New members start as **Contributor** with no role or profile. Region and office scope narrows access; **Company** access never widens an agent beyond their assigned files, and only explicitly assigned files are reachable. Agents cannot change their own role, scope or profile.

When the workspace tabs are enabled, transactions gain **Tasks**, **Documents**, **People**, **Signing** and **History** tabs beside Details, Trust and Contacts:

- **Task templates** (`/task-templates/`, administrator) define ordered tasks, required/review flags, due offsets, roles and document types, and can be limited to regions or offices. Applying a template copies its values into the file; later template edits never change existing tasks.
- Tasks track required/review state, assignment, due date, a linked document and progress. A review-required task goes to **In review** instead of being treated as approved.
- Documents are stored in private storage and served only through permission-checked views.
- People lists the existing assigned agents plus recorded contacts and external participants (external people get no portal access).
- History is an append-only activity log for the workspace.
- Signing requests already linked to the file are listed in **Signing**, with the existing Test Mode notice.

Permission checks run on the server (`company/permissions.py`). The existing admin/agent rules for financial, billing and trust pages are unchanged.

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
- `TRUST_X_FORWARDED_FOR` — set `true` only when that proxy overwrites/sanitises `X-Forwarded-For`; otherwise the demo records `REMOTE_ADDR` and ignores a spoofable forwarded IP.
- `PRIVATE_MEDIA_ROOT` — private original, completed and certificate PDF storage; never serve it directly.
- `DB_PATH` — SQLite path relative to the project root.
- `TECH_ADMIN_ENABLED` — separate Django admin (default false).
- `PORTAL_SHOW_WORKSPACE_TABS`, `PORTAL_SHOW_COMPANY_SETTINGS`, `PORTAL_SHOW_TASK_TEMPLATES`, `PORTAL_SHOW_ESIGNATURES` — held-back sections; all default to false, which hides the sidebar links and redirects direct URLs until set true.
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
