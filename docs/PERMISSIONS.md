# Permissions, Privacy and Access Control

Permissions are enforced on the server in views, forms, services and HTMX/POST endpoints; hiding a button or navigation link is not authorization. This file describes the rules at handover commit `4e420f2`.

## 1. Roles and designations

- `accounts.User.role` has two values: `admin` (office) and `agent`.
- Office accounts may have a business **designation** on `User.designation`:
  - `broker` — Head of brokerage. Broker-only capabilities are checked by `company.permissions.is_broker()` (must also be an active authenticated `admin`).
  - `administrator` / blank — ordinary office access.
- Agents do not receive a designation; their profile is `agents.AgentProfile`.
- Login is separated:
  - administrators: `/admin-login/` with email/password;
  - agents: `/agent-login/` with username/password; legacy email login remains an interim fallback for existing agent accounts.
- Authentication backend `accounts.backends.CaseInsensitiveEmailBackend` checks password, user active status and, for agents, `AgentProfile.can_access_account` (status `active` and `user.is_active`). `AgentAccountAccessMiddleware` logs out an existing agent session immediately when access is revoked.

## 2. Account administration and password rules

- **Brokers** manage administrator accounts at `/manage-admins/`:
  - create: first name, last name, unique case-insensitive email, password, designation (role is always `admin`);
  - edit name/email/designation;
  - replace password;
  - disable/enable.
- Safeguards:
  - an administrator cannot disable their own account;
  - the last active administrator cannot be disabled;
  - the last active Broker cannot be disabled or demoted;
  - administrator accounts are never hard-deleted;
  - every change is audited without storing passwords.
- Admins (Broker or Administrator) manage agents at `/agents/`:
  - create agents with unique username, admin-set password, optional email;
  - replace password/username;
  - request an email change (verified at new address before `User.email` changes; cancellable/resendable);
  - edit profile/status/profile visibility/account access;
  - monthly dues and plan changes;
  - delete clean agents or mark agents with history Moved.
- Agent account access:
  - only **Active** + login-enabled agents can sign in or keep a session;
  - **On Hold** blocks login and active sessions, retains admin visibility/history; returning to Active resets `cap_accumulated_cents` in legacy mode and preserves cap-spec plan/ledger history;
  - **Moved** is terminal, disables login, removes agent from new assignment pickers, retains historical records; create a new account if the person returns;
  - `profile_visible_to_agent` controls My Profile independently of login access.
- Password policy: pilot rule 4–12 letters, numbers or symbols (configurable via `AGENT_PASSWORD_MIN_LENGTH`/`MAX`; older `..._DIGITS` names still read). Same rule applies to agent self-change/reset and admin fallback. Passwords are hashed and never stored, revealed, logged or emailed. **Needs security review before public production.**
- Agents change only their own password at `/my-profile/password/` (current password required; session hash updated; other sessions invalidated; audited without value). Forgot-password flow uses one-time Django tokens, rate limiting, generic response, verified email only.
- Agents may add one email during onboarding/profile; verification required before password-reset delivery. Only admins can request email changes; new address must verify before it becomes login email. Raw tokens are only in the emailed link; only SHA-256 hashes are stored.

## 3. Agent object-level access

- `transactions.services.files_for_user(user)` returns files assigned to an agent via:
  - primary `agent`, `buyer_agent`, `seller_agent`; and
  - `FileAgentAssignment` side co-agent rows.
- `file_accessible_by(file, user)` enforces assignment/workspace access. An agent can open only their assigned files; tampering with another file's URL returns 404 (or redirects to login when unauthenticated).
- Agents see:
  - their assigned files and review/draft workflow;
  - contacts attached to their assigned files (read-only snapshots; agents may add contacts or link scoped contacts but cannot edit existing contacts or browse unrelated office contacts);
  - read-only Billing for assigned files (no billing edits, salary/commission controls, payouts, trust data);
  - their own My Profile/account setup, reminders/preferences, monthly dues, own reports and private CRM;
  - own persistent notifications and payment progress wording.
- Agents do **not** see:
  - **Trust** tab/data, trust balances, trust history, trust reports, receipts/attachments (server strips context and redirects/denies routes);
  - **Internal Comments**, legacy comments, commission notes or office-only review conversation content;
  - other agents' files, CRM records, leads, activities or private notes;
  - office admin pages, Manage Admins, Company Settings, Task Templates, admin Overview/Reports, or admin file URLs;
  - other agents' commission/payout/trust records.
- Agent-created file rules:
  - agents create drafts only assigned to themselves; cannot change ownership or official file number;
  - agent may edit/delete own draft only before submission; once submitted it is read-only, and if the office requests corrections the agent may edit and resubmit (becoming read-only again); submitted files cannot be deleted;
  - agents may add conditions only on own draft/corrections-requested files; cannot change void/cancelled/completed;
  - agents may void own unsubmitted draft only; they cannot access office Voided Files archive or other voided files;
  - duplicate-address warning for agents is generic (no unrelated file details) and requires confirmation.

## 4. Office/Admin capabilities

Office accounts (`role='admin'`, active) can:

- manage files, contacts, billing, trust and payouts according to role/action checks;
- add/edit/delete/void/cancel/reactivate files (with safeguards and audit);
- approve/review agent-created files;
- approve/finalize files for billing; quick status changes (Finalized/Pending/Sold) with blockers;
- post trust deposits/balances/payouts, mark clearance, perform allowed reversal/correction workflows and period operations;
- manage agents, admin accounts (Broker only for admin accounts), monthly dues, commission plan changes;
- view all reports, including trust and volume reports;
- view CRM **aggregate summary only** (no private CRM contact details/notes/values/activities).

Additional **Broker-only** restrictions (`company/permissions.py::is_broker`):

- Manage Administrators page (`/manage-admins/`) create/edit/password/disable/enable.
- **Broker Review Done** payout approval (`transactions.views.file_payout_review`, `transactions.deal_sheet.set_payout_broker_approval`). An ordinary admin or agent cannot set/clear it; a stale approval fingerprint blocks payout.
- Last active Broker cannot be disabled or demoted.

Other office actions available to active Brokers/Administrators:

- Deal Types settings (`/settings/deal-types/`, `can_manage_deal_types`).
- Void/Cancelled file reactivation (`can_reactivate_file`; completed files require reopening completion first).
- File status quick changes (`is_office_user` + `file_status_change_blocker`: approved file, not void/cancelled/completed, conditions actually removed for Finalized/Sold).

## 5. Void, Cancelled and Completed safeguards

- **Void**: admin-only from approved Pending/Finalized/Sold files with required reason/who/when/audit. Blocked if posted trust activity or saved commission/posted cap history exists (`void_file_blocker`). Voided files are excluded from normal lists/search/overview/reminders/duplicate-address matching/trust & volume reports/totals and agent access, except:
  - office Voided Files archive (`/files/?show_voided=1`);
  - agent's own unsubmitted voided drafts in `/my-files/voided/`.
  - For an automatic listing expiry, the assigned agent who created the draft or an authorized office user can reopen it with a future expiry date. This exception requires the current system expiry event. It never applies to a manual void. Expiry leaves CRM stages unchanged.
- **Cancelled**: admin-only from approved Pending/Finalized/Sold with required reason/audit. File remains in Files list and trust reports; agent read-only; normal payout closed; trust return via `trust_return`; excluded from Active/Pending/Sold counts and volume/commission totals.
- **Reactivate**: active Broker/Administrator can change Void/Cancelled to Pending (POST `/files/<pk>/reactivate/`), preserving same pk, file number, assignments, contacts, billing, trust and financial history; audit event records prior status/reason; idempotent on repeat; agents cannot.
- **Completed / 100%**: admin-only `complete_file` after blocker checklist; locks ordinary edits, billing changes, conditions, void/cancel; reopening requires an audited reason (`reopen_file_completion`). Agents are read-only.

## 6. Workspace, company and document permissions

- `company/permissions.py` is the server-side workspace permission layer:
  - `has_permission` returns true for admins; agents need an explicit permission on `MemberProfile.brokerage_role`, denied by default;
  - `workspace_files_for` / `can_access_workspace` start from the existing file assignment or `workspace_users` access and apply `MemberProfile.access_level` scoping (`company`, `region`, `office`, `contributor`);
  - region/office scopes can narrow assigned files but **never widen** them;
  - financial/billing/trust views retain their existing role checks (workspace scope does not grant them).
- Private documents under `PRIVATE_MEDIA_ROOT` are served only through permission-checked Django views (`core/storage.py`, workspace/trust download views). Never expose `private_media/` via Nginx, static URLs or media routes.
- Held-back sections (middleware `HideUnfinishedSectionsMiddleware`):
  - `PORTAL_SHOW_COMPANY_SETTINGS=false` hides/blocks `/company/*`;
  - `PORTAL_SHOW_TASK_TEMPLATES=false` hides/blocks `/task-templates/*`;
  - `PORTAL_SHOW_WORKSPACE_TABS=false` hides Tasks/Documents/People tabs; file History remains available; `signing` is permanently blocked.
  - Flag changes must not bypass server permission checks on the underlying views/actions.

## 7. Private CRM and audit privacy

- `crm` records are private per agent: every contact/lead/activity/recurrence/open-house/import query is filtered by `request.user.agent_profile`; cross-agent access returns 404/403. Admin CRM pages may not select private contact names/notes/values/activities; only aggregate counts (`crm_admin_summary`) and linked primary file contact name/role are exposed.
- CRM import batches (`CrmImportBatch`/`CrmImportRow`) are per-agent; merge blanks only; never overwrite manual values or change login email; no background sync.
- `core.models.AuditLog.record()` captures important profile, file, financial, permission and auth changes. It must never include passwords, raw tokens, email link secrets, OAuth tokens, private CRM content or triggering note bodies. Review summaries before logging.

## 8. Secret handling and files

- Never commit `.env`, `db.sqlite3`, backups, keys, tokens, OAuth credentials, SMTP credentials, SSH keys or `SECRET_KEY`; never log or render secrets.
- `.env.example` contains placeholders only.
- Demo data is fictional and manual-only (`manage.py demo_data --confirm`); never run on production or create test records in live data.
- `.gitignore` excludes virtualenv, local DB/backups, node_modules and private artifacts; verify before committing.
