# Handover Guide — OpenAI Codex / ChatGPT Desktop

**Start here.** This handover is documentation-only: no application functionality, UI, calculation, database, permissions or production data was changed.

## Handover facts

- Handover date: 2026-12-23.
- Baseline application commit at handover: `4e420f2cade25a6a4679afab14a407ae9e16cde2` (`Apply final Video 1 and Video 2 UI corrections`), branch `main`, matching `origin/main` before the documentation commit.
- Documentation commit: the commit that adds this `docs/` set and updates `AGENTS.md`; report the commit hash/push result in the handover response. Do not claim a push if it was not performed.
- Local project directory: `/home/dhaval/cbrealtor`
- Local virtualenv: `/home/dhaval/cbrealtor/.venv`
- Remote: existing GitHub repository on branch `main`; push only when requested; never force push.
- Production server: `ubuntu@168.138.77.25` (no SSH alias configured in `~/.ssh/config`; use the operator's explicit key outside the repo). App dir `/srv/cbelite`, app user `cbelite`, service `cbelite`, health `/health/`.
- Deployment command: `sudo /srv/cbelite/deploy/deploy.sh` (supports `--dry-run`). **No deployment was performed for this handover.**
- Working tree expectation after documentation commit: clean (no untracked/modified files except intentionally ignored local artifacts such as `.env`, `db.sqlite3`, `.venv`, `staticfiles`, `private_media`). Confirm with `git status --short`; never commit ignored local artifacts.
- No secrets were added to docs/repo: no passwords, API keys, tokens, `SECRET_KEY`, DB/env values, SSH/GitHub keys or cookies.

## Documentation created/updated in this handover

New `docs/` set:

- `docs/PROJECT_OVERVIEW.md` — purpose, stack, apps, routes, major features, feature switches.
- `docs/CLIENT_REQUIREMENTS.md` — approved scope, later removals/simplifications, status labels, pending client/accountant/lawyer confirmation and deferred items.
- `docs/BUYER_WORKFLOW.md` — buyer deal-sheet creation, Buyer Resale, Buyer New Home, Buyer Shay restriction, trust/commission/payout paths, broker approval and completion gates.
- `docs/FINANCIAL_RULES.md` — money rules, BusinessConfig gates, billing formulas, legacy vs canonical cap-spec, trust ledger/payout rules, Payout Push/Broker Review/preview, reports, unresolved accounting/legal rules.
- `docs/PERMISSIONS.md` — roles/Broker designation, login/account access, password/email security, object-level file permissions, admin/agent visibility, Void/Cancel/Reactivate/Completion, workspace scopes, privacy/audit rules.
- `docs/DEPLOYMENT.md` — local/server paths, environment config, release script behavior, backups/restore, schedule/commands, rollback caveats, hardening and live caveats.
- `docs/TESTING.md` — current handover checks, targeted test commands/map, regression guidance, what tests cover/do not cover.
- `docs/CURRENT_STATUS.md` — verified handover facts, implemented/tested areas, live/manual unverified areas, pending confirmations, limitations.
- `docs/CODE_MAP.md` — repository layout, app/model/service/view/template/command map.
- `docs/HANDOVER.md` — this guide.

Updated:

- `AGENTS.md` — concise permanent project rules, current app list, handover doc map, trust admin-only rule, buyer/payout changes, Void/Cancel/Reactivate correction, Broker-only admin management, commands including targeted tests, git/deploy/testing workflow, financial/data protection, client restrictions and UI rules.

Preserved untouched:

- `README.md`, `HANDOFF.md`, `REQUIREMENTS.md`, `CLIENT_DOCUMENTS_IMPLEMENTATION.md`, `CLIENT_VIDEO_NOTES_IMPLEMENTATION.md`, `COMMISSION_CAP_IMPLEMENTATION.md`, `PAYLOAD_QUEUE_FUTURE.md`.
- These older docs contain useful history but some statements are stale/superseded. Trust `docs/` and the code where they conflict (examples: agents do **not** see Trust read-only; new agent payouts come from brokerage chequing via Payout Push, not direct trust; Void/Cancelled files can be reactivated by Brokers/Administrators; earlier test counts are snapshots).

## Read order for Codex

1. `AGENTS.md` — permanent rules and safety constraints.
2. `docs/HANDOVER.md` (this file), `docs/PROJECT_OVERVIEW.md`, `docs/CURRENT_STATUS.md`.
3. Relevant feature docs: `docs/CLIENT_REQUIREMENTS.md`, `docs/FINANCIAL_RULES.md`, `docs/BUYER_WORKFLOW.md`, `docs/PERMISSIONS.md`, `docs/TESTING.md`, `docs/DEPLOYMENT.md`, `docs/CODE_MAP.md`.
4. For detailed historical/operator context: `COMMISSION_CAP_IMPLEMENTATION.md`, `CLIENT_VIDEO_NOTES_IMPLEMENTATION.md`, `CLIENT_DOCUMENTS_IMPLEMENTATION.md`, `PAYLOAD_QUEUE_FUTURE.md`, and older root docs with caution.

## Quick local start

```bash
cd /home/dhaval/cbrealtor
# .venv already exists at .venv with dependencies installed
.venv/bin/python manage.py check
.venv/bin/python manage.py runserver 127.0.0.1:8000
# UI: http://127.0.0.1:8000/admin-login/ or /agent-login/
```

Fresh setup if needed:

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
npm install
npm run build:css
cp .env.example .env
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py runserver 127.0.0.1:8000
```

Do not run `demo_data --confirm` against a public deployment. Local `db.sqlite3` is local/demo data (6 files, 5 agents, 2 admins at last observation) and does **not** contain production representative records `CBE-000009`, `CBE-000011`, `CBE-000012`. Never point development commands at production or modify/delete live records.

## What works — implemented and targeted-tested

- Django monolith with apps `core`, `accounts`, `agents`, `company`, `transactions`, `contacts`, `billing`, `crm`, `integrations`.
- Role-separated login/admin/agent accounts, broker-managed admin accounts, agent account status/access controls, password/email verification flows, profile visibility.
- Files with immutable numbers, agent draft/review/corrections/approval conversation, deal-sheet creation/prefill, conditions/actual removal gate, duplicate-address warning, Void/Cancel/Reactivate, Completed lock/reopen, multi-agent assignments/allocations/waivers.
- Shared contacts/snapshots and private per-agent CRM (contacts/leads/activities/recurrence/open house/reviewed Google import/aggregate admin summary).
- Billing calculations, GST, Office Breakdown, plan history, commission records, monthly dues/deductions, reports.
- Opt-in canonical commission-cap specification engine and activation/readiness/reconciliation commands; live server remains `cap_trigger_mode='unconfirmed'`.
- Admin-only trust ledger/reports and strict trust workflow services; commission settlement for Seller/Dual resale and new-home; Buyer Resale deposit transfer and direct chequing collection; Buyer New Home builder commission and Clear Your Trust Account.
- Payout Push from brokerage chequing with signed preview confirmation, Broker Review Done fingerprint/staleness, immutable payouts/corrections, persistent notifications, SAMPLE-only cheque vouchers. Payload/automatic payment deferred.
- Reminders/dashboard/dues and optional mocked Google integration.
- Hidden workspace/company/task-template sections behind flags; E-Signatures removed; CBE Lite + Video 1/2 UI changes.
- Backups via SQLite online API.

## Live/manual verification still needed

- Google OAuth/Calendar/Contacts live flow (tests use mocks; no credentials verified).
- SMTP email delivery for verification/reset/reminders (tests use locmem/console; production SMTP not verified here).
- Scheduled cron/timer jobs for reminders/link expiry.
- Real browser/mobile/accessibility pass.
- Broker approval/trust/payout operational procedures on production data; accountant/lawyer approval for financial/trust rules.
- Physical cheque stock/layout (only SAMPLE vouchers; pending client approval).
- Address suggestions use [bundled Manitoba addresses](CURRENT_STATUS.md#address-data) and permitted portal records. Check new builds manually.
- Cap-spec readiness/activation against production data (currently `unconfirmed`).
- Live representative record review (read-only) and server health recheck before any deploy.

## Unresolved handover issues / confirmations

1. **Cap specification activation and business rules** — live mode `unconfirmed`; confirm cap trigger/date precedence, plan change boundaries/backdating, rounding/fees, collection/invoice rules and legacy mapping. See `COMMISSION_CAP_IMPLEMENTATION.md` and `docs/CLIENT_REQUIREMENTS.md`.
2. **Trust legal/accounting rules** — deposit deadlines/exceptions, permitted payout/refund authority, excess/NSF/shortfall/interest/disputed funds, business holiday source, reconciliation evidence/cutover, expanded reversal UI approval (flag default off).
3. **Buyer workflow rules** — exact deposit forwarding deadline/recipient rules, buyer trust activation date (`buyer_trust_deposit_start_date`), completion prerequisites/office collection proof, Buyer Shay restriction expectations.
4. **Financial reporting definitions** — agent GST "paid/closed" basis/date, dashboard "commission earned"/income goal definition, co-agent allocation final rule/GST rounding/volume-unit sharing, split waiver GST/cap treatment.
5. **Other pending confirmations** — office dues handwritten setup/negative amount meaning, CRM legacy Active/Pending mapping and admin summary date basis, shared-contact default, workspace access rules/held-back features, pilot password security review, Docket integration and API duplicate checks, physical cheque layout.
6. **Deferred** — Payload queue/automatic payment/sending; bank/cheque issuance, QuickBooks live sync, e-signatures, SMS, push provider, automatic/two-way Google sync, spreadsheet parsers.
7. **Operational** — no SSH alias configured; no deploy performed; documentation commit hash/push result recorded in final response; full test suite not rerun for this docs handover; older root docs are not fully rewritten (retained historical docs with known superseded statements).

## Rules to carry forward

- Read and follow `AGENTS.md`. Keep the portal simple; smallest scoped fix; no unsolicited features/redesigns.
- Never delete production/testing data, reset/flush DB, or overwrite unrelated uncommitted work. Preserve representative records and append-only audit/history.
- Never bypass financial readiness/posting gates (`BusinessConfig.finalisation_available` / posting guards), Broker Review approval, trust clearance/shortfall/hold rules, payout locks or cap safeguards; never invent missing financial data.
- Never expose secrets (passwords, tokens, encrypted/decrypted Google credentials, `SECRET_KEY`, SMTP/SSH/GitHub keys, raw auth links) in code, templates, logs, audits or docs.
- Authoritative money calculations only in service modules; integer cents/Decimal/`ROUND_HALF_UP`; no authoritative JS/template arithmetic.
- Use targeted Django tests and lightweight checks, not the full suite by default. Review `git status`/`git diff`; commit only scoped changes; never force push.
- Push only when requested; never deploy unless requested; deploy through `/srv/cbelite/deploy/deploy.sh` after DB backup and only on the server, never from local code changes directly.
- Do not reintroduce removed UI fields/workflows listed in `docs/CLIENT_REQUIREMENTS.md`.
