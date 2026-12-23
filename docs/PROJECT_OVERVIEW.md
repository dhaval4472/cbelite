# CB Elite Brokerage Portal — Project Overview

This document is the current high-level map of the application at the start of the OpenAI Codex / ChatGPT Desktop handover (2026-12-23, repository HEAD `4e420f2`). Detailed rules live in the other files under `docs/` and in `AGENTS.md`.

> **Documentation authority:** the new files under `docs/` supersede older statements in `README.md`, `HANDOFF.md`, `REQUIREMENTS.md`, `CLIENT_DOCUMENTS_IMPLEMENTATION.md`, and `CLIENT_VIDEO_NOTES_IMPLEMENTATION.md` where they conflict. Those older documents are retained as historical implementation notes and are not deleted. In particular, earlier notes that said agents can see Trust read-only or that new agent payouts come from trust are superseded: **Trust and Internal Comments/commission notes are admin-only**, and **new agent payouts are recorded from brokerage chequing via Payout Push**, not as trust debits.

## Purpose

CB Elite Brokerage Portal is a private Django web application for a Winnipeg/Manitoba brokerage. It connects:

- transaction files and file review;
- agents, agent profiles, commission plans, monthly dues and reminders;
- shared reusable contacts and per-file contact snapshots;
- private per-agent CRM contacts, leads, activities, reminders and open-house logs;
- buyer/seller/dual billing calculations and commission records;
- commission cap tracking and opt-in commission-cap specification controls;
- admin-only trust ledger, trust workflow, reconciliation and reports;
- broker-approved agent payout recording and persistent payment notifications;
- optional per-agent Google Contacts/Calendar integration; and
- a small hidden workspace/company-settings surface retained behind feature flags.

The client has repeatedly asked for a simple, connected, easy-to-understand portal. The approved visual direction is **CBE Lite quiet-ledger**: a slim white desktop icon rail with hover/focus tooltips, a full labelled mobile drawer, a soft canvas, white rounded cards, pill controls, Inter + JetBrains Mono typography and Material Symbols icons. The Stitch export in `stitch_cb_elite_brokerage_portal/` is historical visual reference only.

## Stack and repository layout

- Python 3.12, Django 5.2 LTS pinned at `5.2.19`, SQLite with `transaction_mode='IMMEDIATE'` and a 20-second timeout.
- Server-rendered Django Templates, HTMX 2.0.4 for small interactive requests, and a vanilla JS enhancement layer at `static/js/app.js`.
- Tailwind CSS 3.4.19, built from `static/src/app.css` into committed `static/css/app.css` (`npm run build:css`).
- ReportLab for server-generated PDFs (volume report, selected trust/cheque previews).
- Google API client libraries for optional Google OAuth; OAuth tokens are encrypted at rest with Fernet.
- Django monolith at the workspace root. Installed apps:
  `core`, `accounts`, `agents`, `company`, `transactions`, `contacts`, `billing`, `crm`, `integrations`.
- Settings: `config/settings.py`. URL roots: `config/urls.py`. Templates: `templates/`. Static assets: `static/`. Private uploads: `private_media/` (outside the web root; no media route).
- Deployment files: `deploy/` (release script, example Gunicorn/systemd/Nginx configs, CSS pre-commit hook, deploy requirements). See `docs/DEPLOYMENT.md`.

## Main user roles and routes

There are two login roles, `admin` (office) and `agent`, with separate login pages:

- `/admin-login/` — administrators, email/password.
- `/agent-login/` — agents, username/password; legacy email fallback remains for existing accounts.
- `/overview/` — administrator dashboard.
- `/my-home/` — agent home; `/my-home/performance/` provides the performance graph data endpoint.
- `/files/` — administrator file list; `/files/<pk>/` file detail.
- `/my-files/` — agent-assigned file list; `/my-files/<pk>/` read-only detail.
- `/agents/`, `/manage-admins/`, `/my-profile/`, `/crm/`, `/integrations/`, `/reports/`, `/my-reports/`.
- `/health/` — unauthenticated JSON health response `{"status": "ok"}`.
- `/django-admin/` — disabled unless `TECH_ADMIN_ENABLED=true`.

Administrator and Broker capabilities are checked server-side through `company/permissions.py` and role checks. Brokers are office accounts with `designation='broker'`; Broker-only actions include administrator management and payout review approval. See `docs/PERMISSIONS.md`.

## What the application contains

### Files and review

- Files carry an immutable unique file number (`CBE-000001` database sequence or admin-entered normalized number; unnumbered agent drafts exist until office assignment).
- Transaction status is separate from review status:
  - status: `pending` (Pending), `active` (Finalized), `sold` (Sold), `cancelled` (Cancelled), `void` (Void);
  - review: `draft`, `under_review` (displayed as **Need Review**), `corrections_requested`, `approved`.
- Admin-created files are approved by default. Agents create drafts assigned to themselves, can edit/delete before submission, submit for review, receive corrections, and are locked afterwards. Approval changes only review status.
- `FileCondition` rows support lawyer/mortgage/inspection/other conditions, multiple rows, deadlines, actual removal dates and custom text. Finalizing a file or marking it Sold requires every active condition to have an actual removal date.
- File detail tabs are Details, Contacts, Billing and Trust (workspace tabs Tasks/Documents/People are held back; History is available; signing is permanently removed).
- Details/inline edit, quick status changes, duplicate-address warnings and append-only office conversation/review comments are implemented.
- **Void** hides duplicate/mistake files from normal views and reports; **Cancelled** keeps the file visible and opens the trust-return path. Brokers/Administrators may reactivate Void/Cancelled files to Pending with audited history.

### Agents, auth, reminders and dues

- Custom `accounts.User` supports `admin` and `agent` roles, unique case-insensitive agent usernames and emails, optional verified agent email, login throttling, POST-only logout, password reset for verified emails, and admin-created accounts with no automatic invitation email.
- `AgentProfile` holds status (`Active`, `On Hold`, `Moved`), profile visibility, contact/profile fields, MSC renewal fields (admin-only), commission plan terms, and reminder preferences. Only an Active agent with login access enabled can authenticate or keep a session.
- Monthly dues are stored as one `AgentMonthlyDue` per agent/month plus append-only `AgentMonthlyDuePayment` rows; status and remaining balance are derived in `agents/services.py`.
- Reminders/Today's Actions, `ReminderAction`, `ReminderDispatch`, daily digest command, birthdays, home anniversaries and condition follow-ups are implemented. Portal toasts/notifications work without Google.

### Contacts and private CRM

- `contacts.Contact` is the shared reusable address book; `FileContact` stores per-file roles and snapshots. Agents may add contacts to assigned files and link/search contacts already attached to their assigned files; only admins edit existing contacts.
- `crm` is a private per-agent CRM: contacts with lifecycle/status/levels, recurrence reminders, open-house logs, activities, leads (legacy records preserved), and reviewed Google Contacts import staging. Administrators see only aggregate counts, never private CRM names/notes/values/activities. A linked primary CRM contact on a file exposes only name and Buyer/Seller role to the office.

### Billing, commission and cap

- `billing.BillingSide` stores saved buyer/seller commission inputs and calculated commission, 5% GST and total in cents. Authoritative calculation is in `billing/services.py`; nothing financial is computed in templates/JS.
- Office breakdowns use the represented side(s) and effective-dated `CommissionPlanHistory` terms. Monthly due deductions and split waivers are admin-controlled and audited.
- Legacy cap calculation (`CapContribution`, `FileCapPosting`, `AgentCommissionRecord`) remains for compatibility. The opt-in canonical cap-spec engine in `agents/cap_engine.py` is active only when `BusinessConfig.cap_trigger_mode == 'condition_or_offer'`; the default/live handover value is `unconfirmed`. Activation uses `check_commission_cap_readiness` and `activate_commission_cap_spec`. See `COMMISSION_CAP_IMPLEMENTATION.md` and `docs/FINANCIAL_RULES.md`.

### Trust and payouts

- Trust is **admin-only** in UI, views, context and reports. Agents never receive trust data even for assigned files.
- Trust records (`TrustDeposit`, `TrustBalancePayment`, `TrustPayout`, `NonTrustReceipt`) are in `transactions/models.py`; strict expanded workflow controls are in `transactions/trust_workflow.py`; summaries and legacy ledger calculations are in `transactions/services.py`.
- Current Trust, Trust History, Trust Ledger by Trade and Trust Ledger Trial Balance read the same trust transaction source. Posted financial rows are immutable; corrections use audited reversal/void paths, not edits/deletes.
- Commission settlement supports Seller/Dual resale and new-home workflows, plus buyer-specific paths: Buyer Resale deposits/transfers and direct-to-chequing commission collection; Buyer New Home builder commission classification and **Clear Your Trust Account**. Agent payouts are recorded from brokerage chequing through Payout Push after Broker Review approval and a signed preview confirmation. **Payload and automatic payment remain deferred; the system only records money and never sends it.**
- See `docs/BUYER_WORKFLOW.md` and `docs/FINANCIAL_RULES.md` for detailed paths.

### Reports

- Administrator-only: Trust Ledger by Trade, Trust Ledger Trial Balance (with print view), expanded Trust Compliance/year-end export workspace, Agent Volume Report and PDF.
- Agent-only self-service reports: GST report, upcoming commission/cap report, and period report (`/my-reports/`).
- Report figures are computed in service modules; forecast and posted/actual data are labelled separately.

### Optional integrations and held-back features

- Google OAuth/Calendar/Contacts is per-agent and optional. Calendar is read-only by default; limited explicit user-confirmed event actions use `.ics` or optional `calendar.events`; Contacts import always goes through a review batch. No background sync, no two-way calendar sync, no contact overwrite.
- Workspace tabs (Tasks, Documents, People), Company Settings and Task Templates are built but hidden by `PORTAL_SHOW_*` flags (all default `false`); middleware redirects direct URLs. Models/data remain. `History` remains available on files. The E-Signatures app/demo has been removed.

## Configuration and feature switches

Key switches in `config/settings.py` and `.env.example`:

- `DEBUG`, `SECRET_KEY`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, proxy/HTTPS flags.
- `DB_PATH`, `PRIVATE_MEDIA_ROOT`.
- `TECH_ADMIN_ENABLED` (default false).
- `PORTAL_SHOW_WORKSPACE_TABS`, `PORTAL_SHOW_COMPANY_SETTINGS`, `PORTAL_SHOW_TASK_TEMPLATES` (default false).
- `BusinessConfig.cap_trigger_mode` (default and live handover value: `unconfirmed`).
- `BusinessConfig.trust_reviewed_workflow_enabled` (default false; expanded reversal UI remains gated pending review).
- Email/SMTP and Google OAuth variables; never commit real values or read/print them in logs.

## Known high-level status

Automated tests exist for nearly every feature area, but the full suite was not rerun for this documentation-only handover; historical full-suite counts in older docs are snapshots, not current proof. Live Google/SMTP integration, final business-confirmation decisions, and several trust/cap details remain unverified or pending. See `docs/CURRENT_STATUS.md` and `docs/CLIENT_REQUIREMENTS.md` for the authoritative status list.
