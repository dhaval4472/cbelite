# CB Elite — Brokerage Portal

A responsive Django web application for a Winnipeg/Manitoba brokerage. The latest client-document implementation map and unresolved financial/legal decisions are in `CLIENT_DOCUMENTS_IMPLEMENTATION.md`. It replaces the static Google Stitch export with connected workflows for files, agents, reusable contacts and draft billing. The CBE Lite interface uses a calm white/pale-canvas design system with a slim icon sidebar on desktop, labelled mobile drawer, rounded cards, pill controls, Inter + JetBrains Mono typography and Material Symbols icons.

The original export is preserved in `stitch_cb_elite_brokerage_portal/` as a visual reference only.

## Requirements

- Python 3.12
- Node.js + npm (only to build Tailwind CSS)
- SQLite (included with Python)

## Temporarily held back

The file workspace tabs (**Tasks**, **Documents**, **People**, **History**), **Company Settings** and **Task Templates** are built but currently hidden from the sidebar. Their direct URLs redirect to the Overview (agents go to their home). The code, models and data are retained. Each section is controlled independently by a `PORTAL_SHOW_*` flag in `.env`; see `.env.example`.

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

Use **Manage Agents → Add Agent**. Enter a unique **username**, a password, and the existing profile fields. Email is optional.

- The administrator gives the username and password to the agent directly. **No invitation or set-password email is sent** at creation.
- The agent signs in at `/agent-login/` with username/password. Existing email-based agent accounts are migrated to deterministic usernames and can still use their email as an interim sign-in option until a username is confirmed.
- Only an administrator can assign/confirm a username from the Edit Agent page.
- The administrator password fallback on Edit Agent replaces a forgotten password immediately.
- No public registration exists. Admins can still create administrator accounts with a directly set password under **Manage Admins**.

### Account setup: email and Google

After sign-in, agents see a **Finish your account setup** prompt on their home page. They can:

- Add one email address and verify it. Email is optional and is not used for portal sign-in. A saved email cannot be changed by the agent; only an administrator can change it, and the new address must be verified.
- Skip the prompt and return later from **My Profile → Account setup**.
- Optionally connect their own Google account for read-only calendar display and reviewed Contacts import. Google is separate from portal login.

Email verification is required before password-reset links can use the address. Agents with no verified email are directed to their administrator for a password reset. Saving an email happens before verification; this is an implementation choice that can be confirmed with the client.

### Password management

- Agents change their own password at `/my-profile/password/` by confirming the current password.
- **Forgot password?** at `/agent-login/` accepts a username or saved email. The page returns the same message whether or not an account exists, and only sends a link to a verified email.
- Reset links use Django auth tokens, expire, and work once. Reset requests are rate-limited.
- Administrators retain the password-replacement fallback for agents without a verified email.
- The pilot rule remains 4–12 letters, numbers or symbols. It is documented as requiring security review; a stronger policy needs client agreement and a migration decision because existing passwords must not be silently invalidated.

### Agent access, status and home

An agent can sign in only when their status is **Active** and **Account access** is enabled on the Edit Agent page. The same page has a separate **Show My Profile to this agent** checkbox; hiding the profile does not block the home page, assigned files, monthly dues or password changes.

- **Active:** the agent is working and can use an enabled account.
- **On Hold:** login and existing sessions are blocked, while administrators retain all details. Returning the agent to Active resets the accumulated cap to zero, preserves cap/file/billing history and restores access to previous files when account access is enabled.
- **Moved:** permanently closes that account and removes the agent from new assignment pickers. Administrators retain the profile and all historical records. Create a new account if the person returns; do not reopen the Moved account.

Agents land on `/my-home/`, which welcomes them by name and shows client and file follow-ups, Today's Actions, dashboard goals, monthly dues, recent assigned files and quick links. Agents can add contacts to their assigned files, while comments and trust are shown read-only only after finalization. My Profile has Profile and Monthly Dues tabs and omits the Total Dues Paid summary. Administrators can Void duplicate/mistake files (hidden everywhere except the Voided Files archive) or Cancel files (kept in reports and trust management for returning funds). Only administrators can change agent status. Agents can still change their own password with their current password.

Set `TECH_ADMIN_ENABLED=true` in `.env` only if you need the technical `/django-admin/` interface; it is separate from the brokerage dashboard.

## Birthdays, home anniversaries and reminders

- Agent **date of birth**, **date joined CB Elite** and **MSC renewal month/day** are stored on `AgentProfile`. Contact birthdays are stored on the shared `Contact` record (and snapshotted on file contacts) and on private `CrmContact` records.
- **Home purchase anniversaries** are derived from a Buyer or Dual file's **Possession Date** and its buyer contacts. They are not a second copy of the date; changing the file updates the anniversary.
- **Today's Actions** on the agent home shows overdue/due-today/upcoming condition-removal deadlines, CRM activities, lead/contact follow-ups, birthdays, home anniversaries and inactivity follow-ups. MSC renewals are administrator-only. Agents can mark an item done, postpone it to a date, or open the related record.
- Home anniversary preferences offer **six-month**, **one-year** and **yearly** options. Six-month/one-year are one-time milestones; yearly is recurring. Work anniversaries are kept separate and are not used as home anniversaries.
- Each agent chooses reminder categories under **My Profile → Reminder preferences** (or the agent-home quick link). Prospect/lead follow-ups and transaction/condition alerts have separate preferences. Portal reminders work with Google disconnected.
- The daily job sends one digest per verified email per day:

```bash
.venv/bin/python manage.py send_daily_reminders
.venv/bin/python manage.py send_daily_reminders --date 2026-12-13 --dry-run
```

Add a cron entry such as `10 7 * * * cd /srv/cbelite && .venv/bin/python manage.py send_daily_reminders`. Set `REMINDER_ADMIN_EMAIL` to receive the brokerage-wide digest. Leave it blank to send only agent digests. Email requires a verified agent email.

Expire old one-time links and record abandoned invitations/email changes:

```bash
.venv/bin/python manage.py expire_account_links
```

Legacy email-only agent accounts can be backfilled safely at any time:

```bash
.venv/bin/python manage.py backfill_agent_usernames --dry-run
.venv/bin/python manage.py backfill_agent_usernames
```

## Private CRM

Every agent has a private CRM at **CRM** in the sidebar:

- **CRM Contacts:** private per-agent contacts with name, email, phone, home address, birthday, notes, last contacted date, next follow-up date, classification (**Customer**, **Prospect**, **Database**), Level A–D for Database contacts, and role tags (Customer, Lawyer, Insurance, Bank/mortgage professional, Other). Agents can create, view, edit, search and filter only their own contacts. These are separate from shared office/file contacts and are never exposed to administrators.
- **Leads:** name, company, email, phone, source, status (**Active**, **Pending**, **Closed**, **Cancelled**), estimated value, optional private CRM contact/file link, next action/date and private notes.
- **Activities:** call, email, meeting, task or note with due and completed dates, linked to a lead, private CRM contact or file.
- **Dashboard:** pipeline counts, overdue/upcoming activities and a lead activity timeline.
- An agent can see and change only leads, contacts and activities assigned to them. Object-level checks run on every page and POST. Other agents and administrators cannot open private CRM contacts.
- The admin **CRM Summary** page shows only aggregate counts by status, agent and date range. It uses lead creation date as the current basis; changing to status-change date needs client confirmation. It never selects contact names, notes, values or activities.
- Audit entries record that a contact/lead/activity changed and status transitions, but never private names, notes, contact details, values or subjects.

This is a focused module built on the existing portal users, contacts and files. The third-party `django-crm` package is deliberately not used because it brings its own users and contact model.

## Google Contacts and Calendar

Each agent connects their own Google account from **Calendar → Google connection**. The integration uses the official Google libraries (`google-api-python-client`, `google-auth`, `google-auth-oauthlib`, `google-auth-httplib2`) and encrypts refresh/access tokens at rest with `cryptography`.

### Google Cloud setup

1. Create a Google Cloud project and enable the **People API** and **Google Calendar API**.
2. Configure an OAuth consent screen. Add the redirect URI `https://YOUR_DOMAIN/integrations/google/callback/` (and the local `http://127.0.0.1:8000/...` URI if developing).
3. Create an OAuth client ID of type **Web application** and put its values in `.env`:

```bash
GOOGLE_OAUTH_CLIENT_ID=...
GOOGLE_OAUTH_CLIENT_SECRET=...
GOOGLE_OAUTH_REDIRECT_URI=https://YOUR_DOMAIN/integrations/google/callback/
GOOGLE_CALENDAR_ID=primary
# Generate once and keep stable:
# .venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
GOOGLE_TOKEN_ENCRYPTION_KEY=...
```

If `GOOGLE_TOKEN_ENCRYPTION_KEY` is omitted in development, a key is derived from `SECRET_KEY`. Set a real key in production so rotating `SECRET_KEY` does not make stored tokens unreadable.

### Calendar — read-only display

- The agent sees their own authorized Google Calendar on **Calendar**.
- Events are fetched when the page is opened and rendered directly. The portal does **not** store Google event data, create/update Google events, run a scheduled calendar sync, or offer a conflict queue. Google manages the calendar and its events.
- Connecting is optional and happens separately from portal username/password login.
- A Google failure shows a reconnect/error message; it does not break portal reminders, files or CRM.
- The OAuth request uses `calendar.readonly`; the portal never makes a private calendar public.

This release intentionally does not implement two-way calendar sync, automatic event creation/updates, push webhooks or conflict review. Those need a separate client decision.

### Google Contacts — reviewed import

- Click **Import Google Contacts** from the Google connection or CRM Contacts page.
- The portal stages fetched contacts in a review batch and identifies possible duplicates by email, then name.
- For each row the agent chooses **Import as new**, **Keep existing and fill blank fields**, or **Skip**. Manual values and notes are never overwritten. Imported contacts go into that agent's private CRM, not the shared office address book.
- Google resource IDs and last-import timestamps are recorded on the private CRM contact. The portal never changes a login email from a Google import.
- No automatic background contact sync runs.
- The import batch has a `source` field ready for CSV, Excel or Google Sheets. Those parsers are not implemented until the client confirms that scope.

## Agent-created files

Agents can create their own transaction files from **My Files → New File**. A new file is saved as a **Draft** assigned to the signed-in agent, with an automatically allocated `CBE-` number. The agent can edit the draft, then **Submit for Review** or delete it while it is still a draft.

- Submitted files become **Under Review**, are read-only for the agent, and appear in the admin **Agent-Created Files** section. They cannot be deleted by the agent after submission.
- The office can add append-only review comments or return a file with **Corrections requested**. A corrections-requested file becomes editable for the agent, who can resubmit it; comments, earlier actions and submission history are retained. The agent sees a corrections banner and badge.
- Agents may optionally link one of their private CRM contacts as the **primary CRM contact** with a Buyer or Seller role. Existing multiple file contacts remain supported separately; private CRM notes are never shown on the file or to admins.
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

Each existing agent account (never a duplicate account) has a `MemberProfile` with a default **Contributor** access level. The access-scope controls are not shown on the Add/Edit Agent page at this stage; existing role, region and office data is retained for the workspace permission checks. Company access never widens an agent beyond their assigned files.

When the workspace tabs are enabled, transactions gain **Tasks**, **Documents**, **People** and **History** tabs beside Details, Trust and Contacts:

- **Task templates** (`/task-templates/`, administrator) define ordered tasks, required/review flags, due offsets, roles and document types, and can be limited to regions or offices. Applying a template copies its values into the file; later template edits never change existing tasks.
- Tasks track required/review state, assignment, due date, a linked document and progress. A review-required task goes to **In review** instead of being treated as approved.
- Documents are stored in private storage and served only through permission-checked views.
- People lists the existing assigned agents plus recorded contacts and external participants (external people get no portal access).
- History is an append-only activity log for the workspace.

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
- `PRIVATE_MEDIA_ROOT` — private workspace-document storage; never serve it directly.
- `DB_PATH` — SQLite path relative to the project root.
- `TECH_ADMIN_ENABLED` — separate Django admin (default false).
- `PORTAL_SHOW_WORKSPACE_TABS`, `PORTAL_SHOW_COMPANY_SETTINGS`, `PORTAL_SHOW_TASK_TEMPLATES` — held-back sections; all default to false, which hides the sidebar links and redirects direct URLs until set true.
- `AGENT_PASSWORD_MIN_LENGTH`, `AGENT_PASSWORD_MAX_LENGTH` — pilot password rule (4–12 letters, numbers or symbols; needs security review). The older `..._DIGITS` names still work if the new ones are absent.
- `LOGIN_FAILURE_LIMIT`, `LOGIN_LOCKOUT_MINUTES` — throttling.
- `EMAIL_BACKEND`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `DEFAULT_FROM_EMAIL`, `PORTAL_BASE_URL` — email verification, password-reset and reminder delivery. Local defaults use the console backend; production should use Google Workspace SMTP or a relay.
- `AGENT_INVITE_TIMEOUT_HOURS`, `AGENT_EMAIL_CHANGE_TIMEOUT_HOURS`, `EMAIL_VERIFICATION_TIMEOUT_HOURS`, `PASSWORD_RESET_TIMEOUT`, `PASSWORD_RESET_REQUEST_LIMIT`, `PASSWORD_RESET_REQUEST_WINDOW_MINUTES` — one-time link lifetimes and reset-request throttling.
- `REMINDER_FROM_EMAIL`, `REMINDER_ADMIN_EMAIL` — daily digest sender and optional brokerage-wide recipient.
- `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, `GOOGLE_OAUTH_REDIRECT_URI`, `GOOGLE_CALENDAR_ID`, `GOOGLE_TOKEN_ENCRYPTION_KEY` — per-agent Google connection for read-only calendar display and reviewed CRM contact import.
- `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_HSTS_SECONDS` — production HTTPS hardening.

## Business decisions still open

Financial finalization is intentionally blocked until all policies are set in `core.models.BusinessConfig` and `posting_enabled` is true. Details are in `REQUIREMENTS.md`. Key items: percentage base, Agent Split meaning, GST in payable, side applicability, cap reset/crossing rules, Dual transaction count and the pilot password security review.

## Commission cap specification mode

The commission cap specification (Fixed/Split, calendar-year cap, capping/crossing minimum, per-line GST, chronological payout reconciliation, invoices/credits, statements and opt-in collection policy) is implemented end to end behind `BusinessConfig.cap_trigger_mode == 'condition_or_offer'`. The default `unconfirmed` and `billing_push` values keep legacy compatibility and never drive a new-mode settlement. See `COMMISSION_CAP_IMPLEMENTATION.md` for the read-only reconciliation, activation/rollback, opening-plan import and day-30 due-list commands. Production activation is deliberately not performed by migrations.

## Deployment notes (later, not performed here)

> **Before upgrading an existing deployment:** back up the SQLite database and `private_media/`. `accounts.0004` adds optional usernames/verified-email fields and deterministically backfills existing agent usernames from agent emails (email login remains interim). `integrations.0003` removes the discontinued two-way calendar link/conflict tables. Run `manage.py migrate --noinput`, then review the generated usernames with agents. No financial, file, contact, trust or billing tables are dropped.

Example configs are in `deploy/`: `nginx.conf.example`, `gunicorn.service.example`, `cbelite.service.example` (systemd environment file) and `requirements.txt` (adds Gunicorn to the base requirements). They use placeholders such as `YOUR_DOMAIN`, `YOUR_USER` and `/srv/cbelite`. Typical order:

1. Create a dedicated Linux user and directory; place source there and install Python deps into its venv with `.venv/bin/pip install -r deploy/requirements.txt`.
2. Run `npm run build:css` locally or on the server, then `manage.py collectstatic --noinput`.
3. Set production `.env` values, run `migrate`, and create real accounts.
4. Configure Gunicorn + systemd + Nginx, then obtain a certificate with Certbot.
5. Keep SQLite local and schedule `backup_db` to a protected local path.

### Initial Broker designation and Batch 2 deployment order

Batch 2 introduces the Broker designation (Broker-only administrator management),
dynamic Deal Types under **Settings → Deal Types**, Void/Cancelled reactivation
with **File History**, and filename-hover actions for agents. Existing
Administrators remain ordinary office users until explicitly promoted.

Deploy in this order so the brokerage cannot lose access to administrator management:

1. Back up the SQLite database and `private_media/` (`manage.py backup_db`).
2. Pull the release and run `sudo /srv/cbelite/deploy/deploy.sh` so the new
   migrations (`transactions.0036`, `transactions.0037`, `accounts.0006`) are
   applied and static files are republished. No production user permissions are
   changed automatically by the migrations.
3. Explicitly assign the initial Broker to an **existing active Administrator**:

   ```bash
   cd /srv/cbelite
   sudo -u cbelite .venv/bin/python manage.py assign_initial_broker --email <existing-admin-email>
   ```

   The command validates the account, never creates a user, never changes a
   password and never grants Django superuser. It records an audit event and is
   idempotent; it refuses if another active Broker already exists. Then sign in
   as that Broker and verify **Manage Administrators** and **Settings**.
4. Brokers can promote or demote other office accounts through Manage
   Administrators. The last active Broker cannot be disabled or demoted.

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
- No payments, SMS or accounting-system integrations. Google Contacts/Calendar is the only external data integration.
- Google OAuth requires a Google Cloud project, consent screen and registered redirect URI. Google may require verification if users are outside the brokerage's Workspace domain.
- Calendar display is read-only. Two-way sync, automatic event creation, push webhooks, conflict review and local Google event storage are intentionally out of scope for this release.
- Google Contacts import already uses a review batch ready for CSV/Excel/Google Sheets sources, but those spreadsheet parsers are not implemented until the client confirms scope.
- Migration of existing agents to usernames uses deterministic derived usernames; administrators should communicate confirmed usernames to agents. Existing email login remains an interim option.
- Final/posted financial results are deliberately unavailable until the broker confirms the policies listed above.
