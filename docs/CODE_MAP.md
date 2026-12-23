# Code Map

This map helps OpenAI Codex/ChatGPT Desktop navigate the repository without scanning every file. Paths are relative to `/home/dhaval/cbrealtor` unless absolute.

## Root

- `manage.py` — Django entry point.
- `config/` — project package:
  - `settings.py` — env loading, apps, middleware, SQLite `IMMEDIATE`, auth backend, static/private media, email/Google/auth/feature flags, production hardening.
  - `urls.py` — root URL conf, role logins, health, includes.
  - `wsgi.py`, `asgi.py` — server entry points.
- `requirements.txt` — Python dependencies (Django 5.2.19, dotenv, reportlab, Google libs, cryptography).
- `package.json`, `package-lock.json`, `tailwind.config.js` — Tailwind 3.4.19 build; `npm run build:css` writes `static/css/app.css`; `npm run watch:css` watches.
- `static/src/app.css` — Tailwind/design source; `static/css/app.css` committed build; `static/js/app.js` progressive enhancement only (no money calculations); `static/fonts/material-symbols-outlined.woff2`; `static/img/favicon.svg`.
- `templates/` — all Django templates grouped by app (`base.html`, `auth_base.html`, components, transactions, accounts, billing, reports, crm, contacts, agents, company, integrations, task_templates, emails).
- `deploy/` — `deploy.sh`, `requirements.txt`, `pre-commit`, example `gunicorn.service.example`, `cbelite.service.example`, `nginx.conf.example`.
- `tests/` — 60 targeted Django test modules + `tests/helpers.py`; see `docs/TESTING.md`.
- `docs/` — current handover docs (this set).
- Historical/root docs retained: `README.md`, `HANDOFF.md`, `REQUIREMENTS.md`, `CLIENT_DOCUMENTS_IMPLEMENTATION.md`, `CLIENT_VIDEO_NOTES_IMPLEMENTATION.md`, `COMMISSION_CAP_IMPLEMENTATION.md`, `PAYLOAD_QUEUE_FUTURE.md`; `AGENTS.md` is the concise permanent rulebook.
- Local-only ignored artifacts may exist: `.env`, `db.sqlite3`, `.venv/`, `node_modules/`, `staticfiles/`, `private_media/`, backups; never commit or expose them.

## `core` app

- `core/models.py`:
  - `AuditLog` — actor/action/object/summary/timestamp audit trail.
  - `FileNumberSequence` — database sequence backing `CBE-000001` allocation.
  - `BusinessConfig` — singleton policy/feature flags (`percentage_base_mode`, `agent_split_meaning`, `gst_in_payable`, `side_applicability`, `cap_reset_policy`, `cap_crossing_policy`, `dual_transaction_count`, `posting_enabled`, `gst_rate`, `trust_reviewed_workflow_enabled`, `buyer_trust_deposit_start_date`, `trust_stale_days`, `trust_reconciliation_evidence_required`, `cap_trigger_mode`, cap collection policy/due days, rounding policy).
- `core/money.py` — integer-cent and Decimal helpers (`to_cents`, `from_cents`, `round_money`, `apply_percentage`, `format_cad_cents`); `ROUND_HALF_UP`.
- `core/views.py` — role-aware home, `health`, file/address suggestions, admin `OverviewView`, `ReportsHomeView`, trust ledger/trial balance/print/compliance report views, trust holiday/period/reconciliation/migration actions, `VolumeReportView`/PDF, report exports/helpers.
- `core/agent_report_views.py` — agent-only GST, upcoming commission/cap and period report views; guard own-agent access.
- `core/urls_overview.py`, `core/urls_reports.py`, `core/urls_agent_reports.py` — URL maps (`/overview/`, `/reports/...`, `/my-reports/...`).
- `core/middleware.py` — `HideUnfinishedSectionsMiddleware` for held-back flags (`PORTAL_SHOW_COMPANY_SETTINGS`, `PORTAL_SHOW_TASK_TEMPLATES`, `PORTAL_SHOW_WORKSPACE_TABS`) and permanent signing removal.
- `core/context_processors.py` — shared template context (sidebar/notifications/etc.).
- `core/storage.py` — private document storage root for `PRIVATE_MEDIA_ROOT`.
- `core/mixins.py` — role/login mixins.
- `core/templatetags/portal_tags.py` — presentation filters/tags (including `cad_amount`/money formatting; no authoritative calculations).
- `core/management/commands/`:
  - `backup_db.py` — SQLite online backup.
  - `demo_data.py --confirm` — fictional demo data only (never production).
- `core/migrations/` — schema/config/audit history.

## `accounts` app

- `accounts/models.py` — custom `User` (role, designation, username, email/verification, names, permissions), `LoginAttempt`, legacy `AgentInvite`, `EmailChangeRequest`, `PasswordResetRequest`.
- `accounts/backends.py` — `CaseInsensitiveEmailBackend` (admin email login, agent username/email legacy fallback; checks active/access).
- `accounts/middleware.py` — `AgentAccountAccessMiddleware` immediate session revocation.
- `accounts/passwords.py` — pilot 4–12 letters/numbers/symbols validation and shared help.
- `accounts/username_utils.py` — deterministic username derivation/normalization/validation.
- `accounts/tokens.py` — one-time token generation/hash/expiry helpers (never log raw tokens).
- `accounts/emails.py` — verification/reset/email-change email composition/sending.
- `accounts/throttling.py` — failed-login throttling.
- `accounts/services.py` — account/email invite/verification services; audit without secrets.
- `accounts/forms.py`, `accounts/views.py` — login pages, admin manage accounts, agent invite/email verify/account setup, profile, password change/reset, notifications, home/performance views, admin views.
- URLs in `accounts/urls_admin_login.py`, `urls_agent_login.py`, `urls_admins.py`, `urls_profile.py`; root includes tokens at `/agent-invite/...`, `/agent-email-change/...`, `/agent-email-verify/...`, `/my-home/...`, `/my-profile/...`, `/manage-admins/...`.
- `accounts/management/commands/` — `assign_initial_broker`, `backfill_agent_usernames`, `expire_account_links`.

## `agents` app

- `agents/models.py` — `AgentProfile` (status/profile visibility/contact/MSC/plan/cap/preferences), `ReminderDispatch`, `ReminderAction`, `AgentMonthlyDue`, `AgentMonthlyDuePayment`, `CommissionPlanHistory`, `AgentCommissionRecord`, legacy `CapContribution`/`FileCapPosting`, canonical cap models `CapPlanPeriod`, `CapDealOverride`, `CapObligation`, `CapObligationSettlement`, `CapPayoutReceipt`, `LegacyCapReconciliation`, `CapLedgerEntry` (append-only manager/queryset guard).
- `agents/services.py` — plan snapshots/history, cap period snapshots, calendar-year legacy cap calculation, commission record sync/earnings, monthly due ledger/payment/deletion/amount correction, plan display.
- `agents/cap_engine.py` — canonical cap specification engine: plan periods/change, deal loader/shares/allocations, target calculation, payout adjustments, ledger posting, obligations/settlements/reconciliation/import, readiness helpers.
- `agents/reconciliation.py` — canonical read-only commission reconciliation (billing vs collection vs effective payment basis).
- `agents/readiness.py` — read-only cap-spec readiness report.
- `agents/reminders.py` — condition deadlines, CRM activities/follow-ups, birthdays, home anniversaries, MSC admin digest, `send_daily_reminders` logic.
- `agents/dashboard.py` — agent home/performance dashboard data (sales graph, goals, finalized estimates, cap projection).
- `agents/forms.py`, `agents/views.py`, `agents/urls.py` — agent list/add/edit/plan change/cap obligation settle/reverse/delete/password/username/email/access; `/agents/` routes.
- `agents/management/commands/` — `send_daily_reminders`, `activate_commission_cap_spec`, `cap_collection_due_list`, `check_commission_cap_readiness`, `commission_plan_terms_report`, `import_opening_cap_balance`, `import_opening_cap_plan`, `reconcile_commission_cap`.

## `company` app

- `company/models.py` — `Region`, `Office`, `Permission`, `Role`, `MemberProfile`.
- `company/permissions.py` — `is_office_user`, `is_broker`, `can_manage_administrators`, `can_manage_deal_types`, `can_reactivate_file`, `has_permission`, `workspace_files_for`, `can_access_workspace`; narrowing-only scope rule.
- `company/views.py`, `settings_views.py`, `forms.py` — company settings (regions/offices/roles) and deal types management; hidden by default flags for `/company/`; deal types at `/settings/deal-types/`.
- `company/urls.py`, `company/urls_settings.py`.

## `transactions` app (largest domain)

- `transactions/models.py`:
  - `DealType`, `TransactionFile` (status/review status/file number/representation/deal type/agents/dates/conditions fields/office/workspace users/CRM primary link/details/commission/trust legacy fields/completion fields), `AgentFileAction`, `FileReviewComment`, `FileCondition`, `FileAgentAssignment`, `FileAgentAllocation`, `SplitWaiver`, `CommissionCalculationSnapshot`, `PayoutBrokerApproval`.
  - Trust/financial: `TrustDeposit`, `TrustBalancePayment`, `TrustPayout`, `TrustRefundAllocation`, `NonTrustReceipt`, `CommissionPayoutState`, `OutsideBrokeragePayment`, `OutsideBrokerageAgreement`, `TrustFileProfile`, `TrustReceiptCounter`, `TrustMigrationReview`, `BusinessHoliday`, `BusinessHolidayCalendarReview`, `TrustPeriodLock`, `QuickBooksReconciliation(+History)`.
  - Payouts/notifications: `AgentPayout`, `AgentPayoutNotification`.
  - Workspace: `WorkspaceTask`, `WorkspaceDocument`, `WorkspaceParticipant`, `WorkspaceEvent`.
  - `PostedFinancialRecordMixin`/pre-delete receivers enforce posted immutability.
- `transactions/services.py` — core file/number/duplicate-address/assignment/access helpers, trust transaction/ledger/current balance/history, legacy vs commission payout summary/state, buyer commission collection summary, buyer new home commission figures, workflow selector, outside brokerage summary, agent payout progress, report/ledger/trial balance/volume report, trust opening deposit sync, calendar date events, workspace helpers.
- `transactions/operations.py` — assignments sync, allocations/waivers, office breakdown helpers, payout collection prerequisites, cap-spec settlement rows, signed payout preview tokens/digests, `payout_push_preview`, `push_file_payout`, `correct_agent_payout`, `approve_and_finalize_file`, `file_completion_blockers`, `complete_file`, `reopen_file_completion`, `void_agent_draft_file`.
- `transactions/trust_workflow.py` — strict reviewable trust services: validation for credits/payouts, deadlines/holidays, period locks, reconciliation records, ledger fingerprint, cleared funds/shortfall, refund source planning/allocation, postings, clearance, reversals/NSF/void, trust holds/close, non-trust receipts, journals/reports/year-end/migration review/outside brokerage agreement, `reviewed_workflow_enabled()`.
- `transactions/deal_sheet.py` — creation party persistence, initial commission draft carry, acceptance-date/deadline update, payout approval payload/fingerprint/state/set approval.
- `transactions/deal_types.py` — deal type choices/labels/seed helpers.
- `transactions/history.py` — file history event aggregation/presentation helpers.
- `transactions/cheque_voucher.py` — SAMPLE cheque voucher data/rendering helpers (no payment effect).
- `transactions/volume_pdf.py` — ReportLab volume report PDF.
- `transactions/trust_exports.py` — trust report export helpers.
- `transactions/forms.py` — file/draft/filter/condition/trust deposit/balance/payout/receipt/status/review/payout-push/cheque forms; field validation/upload size/type.
- `transactions/views.py` — admin/agent file lists/detail/create/edit/review/conditions/status/void/cancel/reactivate/assign number/finalize/complete/trust actions/payout push/cheque preview/workspace actions; large central view module.
- `transactions/urls.py`, `urls_agent.py`, `urls_templates.py` — `/files/...`, `/my-files/...`, `/task-templates/...`.
- `transactions/templates` under `templates/transactions/` — file forms/list/detail, trust tab partials, payout push, cheque preview, history, financial summary, review comments, agent void/list, internal comments print.
- `transactions/management/commands/` — `audit_trust_history`, `audit_trust_integrity`, `seed_business_holidays`.

## `contacts` app

- `contacts/models.py` — `Contact` reusable address book; `FileContact` per-file role/snapshots.
- `contacts/services.py` — contact sync/snapshot/duplicate/lookup helpers, auto agent contacts, scoped contact access.
- `contacts/forms.py`, `contacts/views.py`, `contacts/urls.py` — add contact to file, picker, edit with this-file/address-book scope (`/files/<pk>/contacts/...`).
- Templates: `templates/contacts/...`, `templates/components/contact_card.html`.

## `billing` app

- `billing/models.py` — `BillingSide`, `FileMonthlyDueDeduction`.
- `billing/services.py` — authoritative side calculation, represented sides, billing summaries/totals, draft-state helper, office breakdown, monthly due deduction, clear trust account state, refresh commission record, cap preview/posting legacy, spec office breakdown summary.
- `billing/reporting.py` — agent GST/upcoming/period forecast reports and spec/legacy report builders.
- `billing/forms.py`, `billing/views.py`, `billing/urls.py` — `/files/<pk>/billing/edit/`, preview HTMX POST, clear trust, waivers, monthly due deduction, cap deal save; all admin-only and `billing_accessible` guard.
- Templates: `templates/billing/edit.html`, `templates/billing/partials/live_preview.html`, shared `templates/components/billing_calculation.html`, `billing_side_outputs.html`, `billing_summary.html`, `commission_reconciliation.html`.

## `crm` app

- `crm/models.py` — `CrmContact` (private per-agent fields, lifecycle/pipeline/levels/anniversaries/referrals), `CrmImportBatch`/`CrmImportRow`, legacy `Lead`, `CrmActivity`, `ContactRecurrenceRule`, `ContactRecurrenceAction`, `OpenHouseLog`.
- `crm/services.py` — private queries/follow-ups/recurrence/duplicate detection, lifecycle/level counts, admin aggregate summary (no private content).
- `crm/forms.py`, `crm/views.py`, `crm/urls.py` — private CRM home/contacts/leads/activities/open houses/recurrence/calendar/import review/admin summary; every query filtered by owning agent.
- Templates: `templates/crm/...`.

## `integrations` app

- `integrations/models.py` — `CalendarConnection` (encrypted tokens), `CalendarAction` (explicit/idempotent event action history).
- `integrations/crypto.py` — Fernet token encryption helpers.
- `integrations/google_api.py` — thin wrappers around Google OAuth/People/Calendar APIs; scopes read-only plus optional `calendar.events`; network access isolated for mocking.
- `integrations/calendar_actions.py` — explicit confirmation/`.ics`/optional Google event insert/dedupe; no two-way sync.
- `integrations/services.py` — connection/token refresh/import staging services.
- `integrations/views.py`, `integrations/urls.py` — `/integrations/google/...`, `/integrations/calendar/`.
- Templates: `templates/integrations/...`.

## Shared templates/UI conventions

- `templates/base.html` — CBE Lite shell: sidebar/rail, mobile drawer, account popup, notification panel/Toasts, global dialogs.
- `templates/components/` — reusable form field/error summary/search/pagination/status/review badge/empty state/billing components.
- `templates/transactions/file_detail.html` with partials is the main file workspace UI; trust UI is admin-only and uses several partials.
- `static/src/app.css` holds design tokens/component classes; rebuild committed CSS after template/CSS changes. `static/js/app.js` handles dialogs, row navigation, search/filter helpers, notifications, sidebar, scroll restoration, copy/toast interactions — never calculate money.

## Service ownership quick reference

| Domain | Authoritative module(s) |
|---|---|
| Money conversion/formatting | `core/money.py` |
| Billing side/office breakdown/reports | `billing/services.py`, `billing/reporting.py` |
| Agent plan/cap legacy, dues, dashboard/reminders | `agents/services.py`, `agents/dashboard.py`, `agents/reminders.py` |
| Commission cap specification | `agents/cap_engine.py`, `agents/reconciliation.py`, `agents/readiness.py` |
| File workflow/access/trust ledger summary/commission summary | `transactions/services.py` |
| Payout Push, allocations, waivers, completion | `transactions/operations.py` |
| Trust validation/clearance/reversal/reconciliation | `transactions/trust_workflow.py` |
| Deal-sheet setup/broker approval fingerprint | `transactions/deal_sheet.py` |
| Permissions/workspace scopes | `company/permissions.py`, role checks in views/services |
| Private CRM scoping/aggregates | `crm/services.py`, `crm/views.py` |
| Account verification/token/password helpers | `accounts/services.py`, `tokens.py`, `passwords.py` |

## Migrations and commands

- Migrations are committed under each app's `migrations/` (latest `transactions.0040_commission_received_notifications` at handover; see `git log`/folders for full list). Never edit applied production history; create new migrations.
- Management commands are listed per app above; always run read-only/dry-run variants first where available (`--dry-run`, `--plan`) and never run demo/import/activation commands on production without explicit approval.
