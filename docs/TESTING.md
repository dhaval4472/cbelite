# Testing Guide

## Current verification state for this handover

This handover is documentation-only. The following checks were run while preparing it:

- `.venv/bin/python manage.py check` → `System check identified no issues (0 silenced).`
- Repository git status/diff reviewed; only `AGENTS.md` and `docs/*` changed.
- No full test suite was run (per project rules, avoid the full suite unless requested or needed for a release decision). No tests were added or changed.

Historical counts in `README.md`, `HANDOFF.md`, `CLIENT_VIDEO_NOTES_IMPLEMENTATION.md`, and similar files (for example "560 tests passed" or "660 tests passed") are snapshots from earlier commits and **must not be presented as current proof**. The repo has 60 test modules under `tests/test_*.py`; targeted suites exist for each area listed below.

## Commands

```bash
# Targeted tests (preferred during development)
.venv/bin/python manage.py test tests.test_module

# Multiple targeted modules
.venv/bin/python manage.py test tests.test_video2_buyer_workflow tests.test_client_financial_workflow

# Lightweight checks
.venv/bin/python manage.py check
.venv/bin/python manage.py makemigrations --check --dry-run
node --check static/js/app.js
git diff --check

# CSS/static checks when templates/CSS changed
npm run build:css
.venv/bin/python manage.py collectstatic --noinput

# Full suite only when requested or for a release decision
.venv/bin/python manage.py test -v 1
```

Tests run with Django's isolated test SQLite database; `config/settings.py` forces `locmem` email backend when `test` is in `sys.argv`. Test helpers live in `tests/helpers.py` (`create_admin`, `create_agent`, `create_file`, `make_policies`, `file_form_payload`, `ensure_broker_payout_approval`, `push_file_payout_with_preview`, etc.).

Test warnings to expect:

- Some backup tests override `DATABASES`, producing `UserWarning: Overriding setting DATABASES...`; documented historically as harmless in the test environment.
- Tests must not touch local `db.sqlite3` data or production; never create test records against live data.

## Targeted test map

| Area | Primary test modules |
|---|---|
| Auth, roles, accounts, passwords | `test_auth.py`, `test_phase1_auth.py`, `test_admin_accounts.py`, `test_agent_access.py`, `test_agent_delete.py`, `test_password_change.py`, `test_permissions.py`, `test_agent_file_creation.py`, `test_phase9_deal_review.py` |
| Agent home, reminders, dues, dashboard | `test_agent_access.py`, `test_dashboard_corrections.py`, `test_phase2_reminders.py`, `test_phase10_actions_dashboard.py`, `test_monthly_dues.py`, `test_monthly_due_deduction.py`, `test_latest_requirements.py` |
| Files, conditions, dates, review, void/cancel | `test_files.py`, `test_file_date_filters.py`, `test_client_files_workflow.py`, `test_void_cancel.py`, `test_agent_file_creation.py`, `test_batch2_requirements.py`, `test_batch3_requirements.py`, `test_fix_round_2026_12_22.py`, `test_kit_layout_corrections.py` |
| Contacts and private CRM | `test_contacts.py`, `test_phase3_crm.py`, `test_client_crm_pipeline.py`, `test_client_crm_void_and_linked_files.py`, `test_phase11_crm_calendar.py`, `test_crm_followup_and_filters.py`, `test_crm_ui_optimization.py`, `test_crm_activity_history_lock.py` |
| Billing and commission | `test_billing.py`, `test_client_financial_workflow.py`, `test_fix_round_2026_12_22_financial.py`, `test_fix_round_2026_12_23.py`, `test_phase11_reports_cap.py` |
| Commission cap specification/safeguards | `test_commission_cap_spec.py`, `test_commission_cap_safeguards.py`, `test_phase11_reports_cap.py` |
| Trust, payouts, buyer workflow, broker approval | `test_trust_tab.py`, `test_commission_payout.py`, `test_trust_account_report.py`, `test_trust_trial_balance.py`, `test_phase11_trust.py`, `test_trust_module_acceptance.py`, `test_trust_six_fixes.py`, `test_trust_clearance_collection_fixes.py`, `test_trust_final_corrections.py`, `test_trust_final_integrity.py`, `test_trust_final_edge_cases.py`, `test_trust_spec_final_alignment.py`, `test_fix_round_2026_12_22_financial.py`, `test_fix_round_2026_12_24_trust_forms.py`, `test_video2_buyer_workflow.py` |
| Reports/volume | `test_volume_report.py`, `test_report_layout.py`, `test_phase11_reports_cap.py`, `test_client_financial_workflow.py` |
| Google integration (mocked) | `test_phase4_google.py`, `test_phase11_crm_calendar.py` |
| Workspace/company/hidden flags/UI | `test_workspace.py`, `test_hidden_sections.py`, `test_redesign_ui.py`, `test_kit_layout_corrections.py`, `test_batch2_requirements.py`, `test_batch3_requirements.py`, `test_video1_client_feedback.py`, `test_latest_requirements.py` |
| Backup/restore | `test_backup.py` |

## Regression guidance by change type

Run at least the relevant targeted modules before handing back a change:

- **Auth/roles/permissions:** `test_auth`, `test_phase1_auth`, `test_admin_accounts`, `test_agent_access`, `test_permissions`; add `test_permissions`/`test_trust_tab`/`test_video2_buyer_workflow` when trust/agent access changes.
- **Files/conditions/status:** `test_files`, `test_client_files_workflow`, `test_void_cancel`, `test_batch2_requirements`, `test_fix_round_2026_12_22`; add `test_agent_file_creation`, `test_phase9_deal_review` for review workflow.
- **Billing/commission/cap:** `test_billing`, `test_fix_round_2026_12_22_financial`, `test_fix_round_2026_12_23`; add `test_commission_cap_spec` + `test_commission_cap_safeguards` for cap engine or settlement changes.
- **Trust/trust reports:** `test_trust_tab`, `test_trust_account_report`, `test_trust_trial_balance`, `test_commission_payout`, `test_trust_spec_final_alignment`; add the specific trust fix/edge/integrity/acceptance module for the area touched (clearance, collection, final corrections, edge cases, final integrity, six fixes).
- **Buyer workflow:** `test_video2_buyer_workflow`, `test_fix_round_2026_12_22`, `test_fix_round_2026_12_22_financial`, `test_fix_round_2026_12_23`, `test_fix_round_2026_12_24_trust_forms`, `test_trust_six_fixes`.
- **CRM/Google:** `test_phase3_crm`, `test_client_crm_pipeline`, `test_client_crm_void_and_linked_files`, `test_phase11_crm_calendar`; add `test_phase4_google` for OAuth/import/calendar.
- **Reminders/dashboard/dues:** `test_phase2_reminders`, `test_phase10_actions_dashboard`, `test_dashboard_corrections`, `test_monthly_dues`, `test_monthly_due_deduction`, `test_latest_requirements`.
- **UI/layout:** `test_redesign_ui`, `test_kit_layout_corrections`, `test_batch2_requirements`, `test_batch3_requirements`, `test_video1_client_feedback`, `test_latest_requirements`, `test_hidden_sections`.
- **Reports/exports:** `test_volume_report`, `test_report_layout`, `test_trust_account_report`, `test_trust_trial_balance`, `test_client_financial_workflow`, `test_phase11_reports_cap`.
- **Deployment/backup:** `test_backup`.

## What tests cover vs. what requires manual/live verification

Automated tests cover:

- Django view/URL/form/service behaviour in isolated SQLite test DBs;
- role/object-level permissions, CSRF/POST-only flows, security redirects, agent isolation, admin privacy;
- financial calculations, idempotency, overshoot guards, posted-history immutability, trust ledger/report reconciliation, buyer workflow and broker approval/preview tokens;
- template rendering, HTML structure, JS hook markers and hidden-section redirects;
- mocked Google OAuth/Calendar/Contacts flows and console/locmem email.

Automated tests do **not** prove:

- Live Google OAuth consent/API/Calendar/Contacts behavior (no credentials used; tests use fakes/mocks).
- Live SMTP delivery of verification, password-reset or daily reminder emails.
- Real browser/device visual layout/accessibility/responsive behavior (manual browser pass recommended).
- Actual bank transfers, cheque issuance, QuickBooks/bank sync or payment provider calls (none implemented; system records money only).
- Production data integrity or production migration/cutover. No live customer data was modified in testing; production backup/verification must be planned before deploy.
- Business/legal/accounting decisions listed in `docs/CLIENT_REQUIREMENTS.md` and `docs/CURRENT_STATUS.md`.

When changing templates/CSS, rebuild CSS (`npm run build:css`) and verify `static/css/app.css` is staged; when changing JS, run `node --check static/js/app.js`. Do not invent new test data in production or run `demo_data` on the deployed instance.

## Testing rules for OpenAI Codex

- Prefer targeted tests and lightweight checks; do not run the full suite by default.
- Review `git status`/`git diff`; do not overwrite unrelated work.
- Never bypass or weaken tests to hide real permission/financial failures.
- Never assert or document unverified features as production-verified.
- Keep test additions scoped and use `tests/helpers.py` conventions where practical.
