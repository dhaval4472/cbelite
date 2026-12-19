# CB Elite Brokerage Portal — final handoff

Date: 2026-12-17

## Status

The Django brokerage portal is implemented and locally verified. The Stitch export in
`stitch_cb_elite_brokerage_portal/` remains the visual reference only. This workspace is a
Django monolith at the repository root with the apps `core`, `accounts`, `agents`,
`transactions`, `contacts`, `billing`, `crm` and `integrations`.

## Client documents implementation (2026-12-17)

- Read all three client documents and recorded the requirement-by-requirement findings matrix, decisions, migration/rollback notes and test/limitations report in `CLIENT_DOCUMENTS_IMPLEMENTATION.md`.
- Contact-first CRM: lifecycle statuses Database/Lead/Customer/Closed/Cancelled with Prospect→Lead migration preserving `legacy_classification`; legacy Active/Pending leads flagged and preserved; A–D levels independent of status; house/marriage anniversaries, source and safe same-agent referrals; accessible contact list/status change/notes reveal; simple completed-activity form; legacy task/lead/file activity selectors/due dates preserved.
- Recurring Lead reminders with Completed/Pass/Opt out, idempotent occurrence history, month-end date handling and home reminder box with distinct Database/Lead labels + colours; birthdays/house/marriage anniversaries included; optional `.ics` or explicitly consented Google event actions.
- Open House Log with private agent ownership, existing contact linking or new contact duplicate review; file-contact add can select agent CRM contacts and adds newly entered people to CRM without copying private notes to shared office contacts; e-signature external integration remains deferred.
- File date categories added (mortgage, inspection, lawyer, other condition) with original single condition-removal date preserved separately; explicit file date calendar confirmation/dedupe/change-safety.
- Agent-only GST report (provisional closed vs forecast separated) and upcoming commission/cap year report showing all dates and both cap trigger previews; `billing_pushed_on` stored.
- Reviewable cap-spec engine additively implemented with tests for all client examples; existing billing calculator/posting untouched pending accounting/client confirmation of conflicts.
- Draft expanded trust workflow additively implemented and tested (cleared-funds gate, deadlines, receipts, reversals/NSF, period locks, QuickBooks reconciliation record, fiscal-year reports, migrated mode fields, non-trust receipts). Existing Trust tab preserved; new reversal UI gated off by default pending reviewer approval; no live trust migration/cutover performed.
- Google OAuth adds least-privilege optional `calendar.events` scope; existing read-only connections must reconnect; live credentials/SMTP still unconfigured and tests are simulated/mocked.

## CBE Lite visual redesign (2026-12-16)

- Reworked the shared app shell into a calm, premium CBE Lite interface inspired by the client's Wealthsimple reference: slim white desktop icon rail (`76px`) with accessible hover/focus tooltips, active-page highlight, mobile labelled drawer, and a bottom-left profile trigger opening an account menu with existing profile/account links and POST sign-out.
- Updated the design tokens in `tailwind.config.js` and `static/src/app.css`: cool mist canvas, deeper ink, refined cobalt accent, softer borders/shadows, larger card/table/button radii, pill buttons, roomier card padding, and improved focus styles.
- Added a real sidebar notification drawer. Agent notifications reuse the existing Today's Actions/follow-up engine for due/overdue items; admin notifications show the actual agent-created review queue count. Supports close button, Escape, outside click, focus return/trap, and truthful empty states. No fake notifications or new read/unread model were invented.
- Dashboard headers now show configured-timezone greetings (`Good morning/afternoon/evening, First Name`) with graceful name fallbacks. Admin overview and agent home were reorganized into cleaner hierarchy with real existing cards, primary create actions, and preserved search/recent/follow-up/dues/dashboard content.
- Auth pages use the updated clean shell/header. All existing routes, permissions, feature flags, forms, and financial/business logic remain unchanged. No Rooms, Inbox/messages, My Documents/signing, investment, or holdings widgets were added because those features do not exist in this product.
- Added `tests/test_redesign_ui.py`; full regression batches passed after the redesign.

## Void and Cancelled files (2026-12-15)

- Added admin-only **Void File** and **Cancel File** buttons on approved Pending/Finalized/Sold files. Both open a confirmation dialog with a required reason; the reason, actor and timestamp are stored on the file and audited. General Edit File hides those two statuses and cannot edit a terminal file.
- **Void** hides the file from the main/agent/agent-created lists, overview, live suggestions, reminders/follow-ups, duplicate-address matching, volume reports and both trust reports, and blocks assigned agent access. Only the admin-only **Voided Files** archive (`/files/?show_voided=1`) shows voided files and their reasons. Void is blocked when posted trust activity or saved commission/posted cap history exists.
- **Cancel** adds the `cancelled` transaction status. Cancelled files remain in the main Files list (with a Cancelled badge) and both trust reports, are read-only for assigned agents, retain a read-only Billing tab, and keep trust management available. Normal commission payout steps are closed; admins can use **Return Trust** (`trust_return` payout type) with Date Paid and Cheque Date to return the remaining trust. Cancelled files are excluded from volume/commission totals, reminders and active/pending/sold counts.
- Migration `transactions.0022` adds `status_reason`, `status_changed_at`, `status_changed_by`, the `cancelled` status and the `trust_return` payout type. New tests are in `tests/test_void_cancel.py`.

## Latest client change list (2026-12-15)

- Removed MSC renewal from the agent profile, agent month panel, agent reminder preferences and agent actions; admin retains the fields and receives MSC reminders in the admin digest.
- My Profile now has **Profile** and **Monthly Dues** tabs. Total Dues Paid / Total paid summary cards were removed from the agent view; payment history stays visible under the Monthly Dues tab. Agent home shows separate **Client follow-ups** and **File follow-ups** cards, and flash messages plus due follow-ups appear as dismissible bottom-right pop-ups.
- Agent-created submissions display **Need Review** while keeping the draft → submit → review → approved workflow. Agents have no Internal Comments field; comments and trust are hidden from agents until the file is finalized, then shown read-only with server-side mutation checks unchanged.
- Agents can add contacts to assigned files and search/match only contacts already attached to their assigned files. They can attach a matching contact directly or create a new shared contact from the form; editing existing contacts stays admin-only.
- File creation (admin and agent) checks normalized portal property addresses and shows a duplicate warning requiring explicit confirmation. Admin sees matching file links; agents get a generic warning without unrelated file details. Docket integration is deferred.
- Trust Ledger by Trade accepts From/To dates and shows opening/closing balances. Cheque date is stored and displayed on trust deposits, balance payments, outside-brokerage records, trust/commission payouts and monthly dues payments. Commission payout shows a Paid To brokerage breakdown for both sides, Date Paid and Cheque Date columns, and an admin-only **Agent Payout** action (`agent_payout`) available after payout start and outside-brokerage payment.
- Migration files: `agents.0013` (due payment cheque date) and `transactions.0021` (cheque dates, Need Review choice, agent payout type).
- Still pending: client's handwritten office-dues example and negative-amount meaning (item 15); docket integration (item 13). Existing dual-agent and seller-only billing were verified by the existing regression suite.

## Auth, reminders, private CRM and Google integration (2026-12-14 review update)

### Accounts, usernames and email

- `accounts.User` now has a unique case-insensitive `username` for agents and optional
  `email`/`email_verified_at`. Admins keep email login and have no username. Existing agent
  usernames are backfilled deterministically from the email local part with collision suffixes
  (`accounts.0004`, `accounts/username_utils.py`); legacy email login remains as an interim
  fallback. Existing agent emails are treated as administrator-verified; new agent emails require
  verification. `manage.py backfill_agent_usernames` is available as an idempotent safety check.
- Admins create agents with username, password and optional email. No automatic invitation or
  set-password email is sent. The old `AgentInvite` model/link remains only as a legacy path for
  previously issued links; creation/resend UI was removed. Admin can assign/confirm usernames and
  replace passwords as a fallback.
- Agent home shows a skippable **Finish your account setup** prompt; **My Profile → Account setup**
  remains available later. An agent can add one email, resend verification, and cannot change a
  saved email. Only admins can request a change, which requires verification at the new address.
  Verification is required before password-reset links are sent. Saving an email before
  verification is an explicit implementation choice pending client confirmation.
- Forgot Password accepts username or email, gives a generic response, rate-limits requests, sends
  only to verified email, uses expiring single-use Django tokens, and directs users without a
  verified email to an administrator. Audit entries contain no tokens/passwords.

### Reminders, Today's Actions and dashboard

- `ReminderAction` stores done/postpone state per dated occurrence; `ReminderDispatch` prevents
  duplicate daily emails. Today's Actions covers condition-removal deadlines, CRM activities,
  lead/contact follow-ups, birthdays, home anniversaries (yearly plus optional six-month and
  one-year milestones), inactivity reminders and MSC renewals. Agents can complete/postpone items
  and open the related record. Preferences separate transaction/condition alerts, lead/prospect
  follow-ups, inactivity, birthdays and anniversaries.
- Agent dashboard adds active/pending deals, homes sold, total volume by property, yearly income
  goal/progress/remaining gap and charts. Closed sales use approved Sold files with Close Date in
  the year (matching the Volume Report). Income progress uses recorded agent commission on those
  closed files and is explicitly provisional; final income definition needs client confirmation.
  Drafts and Under Review files are not counted as closed sales.
- Existing monthly dues, This month panel, recent files and daily email command remain.

### Private CRM and reviewed Google Contacts import

- `CrmContact` is a private per-agent contact database separate from shared office/file contacts:
  name, email, phone, home address, birthday, notes, last contacted, next follow-up,
  classification (Customer/Prospect/Database), Database Level A–D and role tags. Agents have
  create/list/search/filter/detail/edit and linked activity/lead/deal history; other agents and
  admins cannot open private contacts.
- `CrmImportBatch`/`CrmImportRow` stage Google Contacts for review. Duplicates are detected by
  email then name; agents choose import-new, merge-blank or skip. Manual values/notes are never
  overwritten and imports never create shared office contacts or change login email. No background
  contact sync runs. Import source is extensible for CSV/Excel/Google Sheets but those parsers are
  not implemented until scope is confirmed.
- Leads and activities now link to private `CrmContact`; legacy shared contact fields remain for
  existing data. Admin CRM Summary remains aggregate-only and explicitly uses lead creation date
  as its current basis (needs confirmation if status-change date is preferred).

### Google Calendar display only

- Two-way calendar sync, local event mapping/conflict queue, automatic event creation/editing,
  scheduled calendar sync and Workspace directory sync were removed from runtime and their
  `CalendarEventLink`/`CalendarConflict` models were dropped by migration `integrations.0003`.
- Per-agent OAuth still encrypts tokens with Fernet. Scopes are read-only (`calendar.readonly`,
  `contacts.readonly`, plus OpenID email). The Calendar page fetches and renders the agent's own
  authorized calendar when opened; nothing is stored locally and no event edits are pushed.
  Errors show a reconnect message and never expose tokens.
- Google connection remains optional and separate from portal login. Disconnect clears tokens.
- Google Cloud setup, scopes and environment variables are documented in `README.md`.

### Deal review corrections and primary CRM contact

- `FileReviewComment` stores append-only office comments/correction requests. Admins can request
  corrections (required comment) on an Under Review file; it becomes **Corrections Requested**,
  the agent sees a banner/badge and may edit and resubmit (becoming Under Review again) but cannot
  delete. Comments and submission/resubmission actions remain in history; approval keeps the
  transaction status unchanged.
- `TransactionFile` has one optional `primary_crm_contact` and Buyer/Seller role. Agents select
  only their own private CRM contacts; private notes are never shown to admins. Existing multiple
  `FileContact` records remain supported separately.

The portal is deployed at `/srv/cbelite` on the Oracle VM (systemd `cbelite`, Gunicorn,
Nginx + Certbot on `168.138.77.25.sslip.io`). Releases run through `deploy/deploy.sh`.

## What works

- **Auth and roles:** custom user model with unique case-insensitive agent usernames, optional
  verified email, email login for administrators and an interim email fallback for legacy agents;
  separate `/admin-login/` and `/agent-login/`, role checks, login throttling, CSRF, POST-only
  logout, safe redirects and no public registration. Technical Django admin is disabled unless
  `TECH_ADMIN_ENABLED=true`.
- **Admins:** manage agents, files, file-scoped contacts and billing drafts. Agent accounts
  and password replacements are admin-only; passwords are hashed and never displayed.
- **Agents:** land on a personalised `/my-home/` with monthly dues and recent assigned files; they see only their assigned files, attached contacts and billing. Only admins control status, profile visibility and account access. Agents cannot change their own status but can change their password with the current password.
- **Agent profiles:** requested fields, effective-dated commission plans, search/filter/
  pagination, plan history and preserved historical financial values. The pilot 4–12 digit
  password rule is configurable and documented as needing security review.
- **Files:** immutable `CBE-000001` sequence, search/filter/pagination, conditional Buyer vs
  Seller/Dual fields, no data erasure when representation changes, Details/Contacts/Billing
  tabs and object-level permissions including HTMX partials.
- **Contacts:** reusable address book, per-file roles and snapshots, company-only contacts,
  explicit edit scope (this file only by default vs address book), and agent isolation.
- **Billing:** buyer/seller draft calculation, 5% GST, CAD-cent formatting, policy-aware
  incomplete states, server-calculated HTMX live preview, single-page Office Breakdown draft
  preview, cap preview and posting guardrails.
- **Financial safety:** integer-cent storage, `Decimal` math in service modules,
  `ROUND_HALF_UP`, idempotent posting, overshoot-safe conditional updates, immediate SQLite
  transactions, audit logging and no plaintext secrets.
- **Operations:** migration files, demo data command, SQLite online-backup command, env
  configuration, deployment examples and documentation.

## Final verification actually run

| Command | Result |
| --- | --- |
| `.venv/bin/python manage.py test -v 1` | `Ran 560 tests in 879.060s` — `OK`; `Found 560 test(s)`; system check clean. Three `UserWarning: Overriding setting DATABASES...` messages come from backup tests and are harmless. |
| `.venv/bin/python manage.py check` | `System check identified no issues (0 silenced).` |
| `.venv/bin/python manage.py makemigrations --check --dry-run` | `No changes detected`. |
| `.venv/bin/python manage.py migrate --noinput` | Applied `company.0001`, `company.0002`, `transactions.0009`–`transactions.0015` to the local database. |
| `npm run build:css` | Tailwind rebuild succeeded in 2141 ms. Only the outdated `caniuse-lite` Browserslist warning appeared. |
| `.venv/bin/python manage.py collectstatic --noinput` | `1 static file copied, 135 unmodified.` |
| Backup/restore tests | Covered in the 69-test suite; all passed. |

### HTTP smoke checks

A local `runserver 127.0.0.1:8123 --noreload` was started and exercised with CSRF-aware
`curl` requests, then stopped.

- Admin login posted successfully and redirected to `/overview/`.
- All returned `200`: `/overview/`, `/files/`, `/files/add/`, `/files/1/` and its three tabs,
  `/files/1/edit/`, `/files/1/contacts/add/`, `/files/1/contacts/picker/`,
  `/files/1/billing/edit/`, `/agents/`, `/agents/add/`, `/health/` and `/static/css/app.css`.
- Admin logout posted successfully and redirected to `/admin-login/`.
- Agent login now redirects to `/my-home/`; the current focused suite verifies that flow.
- Agent pages returned `200`: `/my-home/`, `/my-files/`, `/my-profile/`, `/my-files/1/` and its three tabs.
- An unassigned file (`/my-files/5/`) correctly returned `404`.
- Agent status is now admin-only. On Hold blocks login/session until reactivation, which resets the accumulated cap without erasing history. Moved permanently closes the account and cannot be changed back to Active.
- Expected Agent Payout renders in inline Edit Details (`?tab=details&edit=1`). A rolled-back
  POST saved `1575000` cents and the Details tab rendered `$15,750.00 CAD`; the real file value
  was left unchanged.
- A temporary ngrok tunnel to port 8000 was verified with `DEBUG=False`, the ngrok host in
  `ALLOWED_HOSTS`/`CSRF_TRUSTED_ORIGINS`, secure cookies and `--insecure` static serving. Health,
  login, overview, file pages and CSS returned the expected statuses through the public URL.
- After the interaction/design pass, CSRF-aware Django test-client checks returned `200` for the
  billing edit page, the file Billing tab, the admin Edit Agent page and the billing preview POST.
  Rebuilt CSS/JS hashes in `staticfiles/` match their source files.

## Fixes and adjustments made during verification

- The add-agent **Brokerage Split Percentage** field now renders `13.5 %` by default while remaining admin-editable; editing an existing agent still uses that agent's saved value (shown without trailing zeros, with a `%` suffix), and a Split plan still requires a value. Stored precision is unchanged.
- **List Price** is now stored as integer cents and rendered directly after Sale Price on the Add/Edit File form and the Details tab. It is informational only: billing percentages still use Sale Price. Omitting it on edit preserves the saved value; submitting it empty clears it.
- Admin file pages now expose the existing **Edit Contact** action on contact cards in both the Details and Contacts tabs. Agent read-only pages still hide it; the admin-only edit view and this-file/address-book scope rules are unchanged.
- Billing now shows explicit Brokerage/Agent rows on both sides: the represented side uses the fixed label `CB Elite` plus the assigned agent, while the opposite side uses the selected Opposite Brokerage company and its contact person's name. A combined draft totals block shows Total Commission (before GST), Total including GST, Minus Deposit (Trust Deposit) and Net Balance (total including GST − deposit, allowed to be negative). Only calculated sides are summed; incomplete sides are flagged. All values remain draft previews with no posting side effects.
- The per-side **Office Split** cards were replaced by one **Office Breakdown** section per represented agent. It uses only that agent's represented side(s) from the file (Buyer, Seller, or both merged for Dual/same) and shows Total Commission (inc GST), Office Split (inc GST) and Final Pay in one place. Combined totals still show both sides, including the opposite brokerage. The split follows each agent's plan: 13.5%-style percentage of the represented total including GST for Split plans, or the fixed fee once per file for Fixed plans. The percentage charge is compared with that agent's annual cap: below/at cap it is charged in full, a crossing file is prorated to the cap plus the $250 after-cap fee, and after the cap each file is charged $250. Draft previews do not post a contribution; a complete represented side posts its own charge and `FileCapPosting` row when finalization or a billing save triggers it.
- Saving a billing draft now upserts one `AgentCommissionRecord` per file (replacing, not appending, so re-saves cannot double count) with the plan terms used. The admin Edit Agent page sums these across all files and shows draft agent commission earned, office split earned from that agent, and final pay; agent profiles never show these figures.
- The billing **Entered commission value** field is now a plain text input (`inputmode="decimal"`) instead of a 0.001-step number input, so mouse-wheel scrolling can no longer nudge a dollar entry (for example 5000 becoming 4999.999). Dollar-mode entries are normalized to cents on save and in the live preview, displayed as currency, while percentage entries keep three decimals. Migration `billing/0003_normalize_dollar_entered_values` rounded existing dollar entries to cents.
- **Monthly Dues** is a separate monthly obligation from the Monthly Brokerage Fee (`monthly_fee_cents` is unchanged). `AgentMonthlyDue` stores one admin-entered due per agent per month (unique `agent`+`period`, always the 1st) and `AgentMonthlyDuePayment` stores append-only full or partial payments with their received dates. Status (Unpaid / Part paid / Paid) and the remaining balance are derived in `agents.services.monthly_due_ledger`, never stored or calculated in templates. Payments are capped at the remaining balance; a wrong payment is deleted (audited) rather than edited, and a due amount can be corrected only while no payment exists (audited as "Monthly due amount updated").
- The `/agents/` list is the fast monthly collection sheet. A shared month picker at the top of the results (defaults to the current month) controls every row and stays in the URL/HTMX refresh; it also shows how many filtered agents are charged and the month's outstanding total. An agent with no due for that month sees only a dollar amount input and **Set due**; once a due exists the row shows its status and remaining balance plus a received-date field and **Mark received**, which records the full remaining balance for that date (partial payments remain on the agent page). A fully paid row shows the amount, received date and no action; still-unpaid older months appear separately as **Earlier outstanding** so they are not silently collected by the current month's button. Search, status and page survive every save. The agent create/edit page keeps the full ledger, partial-payment form, payment deletion and the **Edit amount** control. Agents see their own ledger and payments read-only on **Home** and, when enabled, **My Profile**. Every add, payment, deletion and amount correction writes an `AuditLog` entry. `/agents/` rows and mobile cards are fully clickable via `data-row-href`; clicks on links, buttons, inputs and inline due forms do not navigate.
- **Agent access and home:** `AgentProfile.profile_visible_to_agent` is independent of `User.is_active`. `CaseInsensitiveEmailBackend` requires Active status plus login permission, and `AgentAccountAccessMiddleware` revokes an existing session immediately after a status/access block. Admin Edit Agent controls Active/On Hold/Moved, profile visibility and account enable/disable. On Hold → Active resets `cap_accumulated_cents` and the current period start while retaining cap contributions and previous files. Moved is terminal, disables login, remains visible to admins and is excluded from new assignment pickers. Deleting an agent with history now marks it Moved instead of hiding it. The new `/my-home/` shows the agent's name, monthly due totals/history and recent files; profile hiding removes both navigation and direct profile access without blocking files or password changes. Migration `agents.0009` adds the visibility flag and closes existing Moved logins. `tests/test_agent_access.py` covers these transitions and history preservation.

- **Agent-created files and review workflow:** agents can create a `Draft` from **My Files → New File**, always assigned to themselves. They can edit it while it is a draft, submit it for review, or delete it before submission. Submission sets the separate `review_status` to **Under Review**, makes the file read-only and blocks agent deletion on the server. Admin **Agent-Created Files** lists drafts, submissions and approved history, and an admin approval sets `review_status='approved'`, `reviewed_by` and `reviewed_at` without changing the transaction status. Approved agent-created files appear in the main Files list and overview; admin-created files default to approved. `AgentFileAction` records created/edited/deleted/submitted/delete-blocked/approved with file-number and agent-name snapshots, so the history survives draft deletion. Migration `transactions/0018_transactionfile_created_by_and_more`. Thirteen tests in `tests/test_agent_file_creation.py` cover the workflow, ownership, forged assignment and URL tampering, approval, status preservation, deletion history and audit records.
- The file form no longer shows the visible “Seller / Dual details” heading. Seller and Dual now share one conditional section with the same seven fields, order, layout and validation: List Date, Offer Date, Condition Removal Date, Possession Date, Date Cheque Received, Cheque Amount and Date Cheque Deposited. Cheque Received and Cheque Amount sit together, switching Seller↔Dual preserves all values, Buyer still shows only the three transaction dates, and Dual now offers “Same agent for both sides” or separate buyer-side and seller-side CB Elite agents.
- The Add/Edit File form now places agent assignment inside the **Representation** card, directly below the representation choices: one **Assigned Agent** picker for Buyer, Seller and Dual-same, and Buyer-side/Seller-side pickers for Dual-different. The separate Dual agent setup card and the top-of-form Assigned Agent field were removed so there is one place to choose one or two agents.
- **Dual files with different agents** are fully supported. `TransactionFile` keeps `agent` as the primary/listing convenience plus `buyer_agent` and `seller_agent`; model save and form validation normalise Buyer/Seller/Dual-same/Dual-different. Both agents see the whole file read-only in `/my-files/`, each with their own Office Breakdown and cap status (the viewer's own breakdown is tagged "Your breakdown"), while admins see every breakdown. Billing sides, commission records, cap postings, earnings and auto contacts are per agent. `AgentCommissionRecord` is unique per `(transaction, agent)`, `FileCapPosting` makes cap posting idempotent per agent, and the file-level `cap_posting_done` flag is derived only when every represented agent has posted. Reassigning a side whose cap already posted is blocked; money corrections remain allowed. New assignments offer active agents only, while an already-saved moved/on-hold agent stays selectable so unrelated edits do not silently reassign it.
- **Sale Price** is now available on the Add/Edit File form, stored in the same `sale_price_cents` field as the Details tab. Entering, editing, omitting and clearing it are handled without erasing existing values unintentionally.
- The Add/Edit File form now has a **File details** card covering every editable value shown on the file Details tab: MLS No., Listing Agent, Listing Type, Property Type, Comments, Sale Price, Contract Status, Trust Balance and Payout Date. The inline **Edit Details** form still works against the same stored fields. Expected Agent Payout is now a money amount editable only in that inline form, stored in `expected_agent_payout_cents`, and displayed as CAD on the Details tab; omitted fields are preserved on edit.
- Admin login now redirects directly to `/overview/` instead of through `/`.
- Role-mismatched class-based views redirect to `/`; function-based admin-only views redirect
  to `/admin-login/`, with tests aligned to that intentional distinction.
- Agent read-only file pages no longer advertise an admin-only Add Contact action in the
  empty state.
- Contact edit mode now renders editable contact fields and non-field validation errors.
- Invalid contact edits with no name/company are rejected with a clear field-level error.
- Billing amounts use the `cad_amount` template filter so CAD display is comma-grouped and
  consistent instead of locale-dependent NBSP separators.
- Pagination preserves active search/filter query parameters.
- The file detail Billing tab now passes the `office_breakdown` context required by its template,
  so the single-page Office Breakdown renders instead of being omitted.
- File details updates are POST-only, and the Details tab form errors are handled safely.
- The billing editor now has an HTMX live preview: changing a commission input posts the current
  form values to a new admin-only `/files/<pk>/billing/preview/` endpoint, and the server returns
  recalculated combined totals and Office Breakdown without saving. Invalid entries are reported
  in the preview, the preview is POST-only and CSRF-protected, and no audit, commission-record,
  cap or billing-row writes occur. The native Save Billing Draft button still uses the normal
  save/redirect flow.
- Billing now uses sentence-case section labels, Buyer/Seller side badges, shared calculation
  markup for edit and read-only views, a navy final-pay settlement row, a collapsible
  “How this is calculated” explainer and a visible updating indicator. The base font import now
  matches the design token (`JetBrains Mono`), and the mobile navigation toggle exposes correct
  `aria-controls`/`aria-expanded` state.
- Admin Edit Agent now shows a collapsible per-file draft earnings table with file links,
  represented sides and the same commission/split/final-pay figures as the aggregate totals.
  Agent self-service profile pages still never show these figures.
- The user-facing label **Trust balance** is now **Trust deposit** everywhere (file form hint,
  Details tab card, record heading, totals row and validation messages). The stored field and
  its cents value are unchanged, so no data is migrated.
- The Details tab **Balance** is no longer hand-entered. It shows the billing draft's
  **Net Balance** (Total including GST − Trust deposit) and explains when it is calculated from
  calculated sides only, or "Not calculated yet" before a billing draft exists. The Balance
  received/deposited dates stay editable in the Trust deposit record, and the old stored
  `balance_cents` value is no longer displayed or overwritten.
- **Monthly due deduction on commission** (`billing.FileMonthlyDueDeduction`): admins get an
  **Edit** control in each Office Breakdown on the Billing tab. They enter a free dollar amount
  plus a required comment; the amount is withheld from that agent's final pay and the comment is
  shown to the agent (and admins) on the same breakdown. One deduction per file and agent, so
  editing replaces the amount instead of stacking. The amount cannot exceed the pre-deduction
  final pay, billing figures must be complete, and deductions remain allowed after finalization.
  Setting, editing and removing are audited and recalculated through
  `refresh_file_commission`, which snapshots `deduction_cents`/`deduction_comment` on
  `AgentCommissionRecord`. The agent page shows final pay before deductions, total monthly due
  deductions and net final pay, with a per-file Deduction column. Agents never see the Edit,
  Remove or Save controls; the view re-checks the admin role on POST.
- **Agent self-service password change** at `/my-profile/password/`, linked from a Password card on My Profile. The agent confirms the current password, then enters the new one twice. On success the current browser stays signed in (`update_session_auth_hash`), other sessions are invalidated, the change is audited as "Agent password changed" without the value, and the success message uses a redirect (no duplicate submit). A wrong current password, mismatch, same-as-current value or weak value re-renders the page with field errors and the shared error summary; only wrong current-password attempts count towards the existing login lockout, so a typo in the new password never locks the account. Admins are redirected away, and an agent can only ever change their own password.
- The pilot password rule is now **4–12 letters, numbers or symbols** (no spaces), enforced by one shared helper (`accounts/passwords.py`) for the agent's own change, password reset/setup, admin agent creation and admin password replacement. Existing passwords remain valid. Help text and error messages use the same wording everywhere. Settings are `AGENT_PASSWORD_MIN_LENGTH` / `AGENT_PASSWORD_MAX_LENGTH`; the older `AGENT_PASSWORD_MIN_DIGITS` / `AGENT_PASSWORD_MAX_DIGITS` env names are still read so an existing deployment `.env` keeps working. No migration is needed. The rule still needs the documented security review.
- `AGENTS.md` now records admin-only status/access controls and agent password self-service; the login page, agent form and requirements text say "letters, numbers or symbols".
- **Optional first monthly due on Add Agent:** leaving **Amount due** blank now creates no due, even though the Due month input is pre-filled with the current month. Previously the pre-filled month made the form look non-empty, so the amount was effectively required. Entering an amount still creates the due, and a missing month is still rejected. The Edit Agent “Add a monthly due” form keeps its required amount. No migration.
- **Admin-entered file numbers:** Add File now has an optional **File Number** field. Blank auto-allocates the next `CBE-000001` sequence value; an entered value is stripped, uppercased and validated for letters, numbers, `- . _ /` (max 20), then checked for a case-insensitive duplicate. The number remains immutable after creation (the field is removed from Edit File and the model field stays `editable=False`). Auto-allocation now loops until it finds an unused number, so an admin-entered `CBE-000010` cannot cause a future unique-constraint failure. A concurrent duplicate is turned into a field error rather than a 500. No migration.
- **Delete Agent:** a POST-only admin action in a Danger Zone card on Edit Agent. If the agent has no files, monthly dues, commission records, cap contributions/postings, billing representations/deductions or auto file contacts, the user and profile are deleted (plan history cascades; it is not counted because every agent has an initial row). If any history exists, the login is disabled, the agent is hidden from `/agents/` and the file assignment pickers (already-saved files keep them), and all records stay. `user.is_active=False` also ends existing sessions on their next request via Django's `ModelBackend.get_user`. Both outcomes are audited (`Agent deleted` / `Agent deactivated`), `ProtectedError` falls back to deactivation, and the confirmation explains the difference. No migration.
- **Administrator accounts and sidebar names:** `accounts.User` now stores `first_name` and `last_name` (migration `accounts.0002`, with a data backfill from `AgentProfile`; agent names still resolve from the profile so edits can never go stale). Admins create, edit, password-reset and disable other admins from **Manage Admins** at `/manage-admins/`; the role is always `admin`, agents cannot reach the screens, an admin cannot disable themselves, and the target count/update runs inside an IMMEDIATE transaction so the last active admin cannot be disabled. Every create/update/password/disable/enable is audited. The sidebar now shows the signed-in person's name with **Administrator** or **Agent** underneath instead of the email, and an admin with no name yet shows "Administrator" rather than their address. 22 new tests in `tests/test_admin_accounts.py`.
- **File date filter:** the admin `/files/` list has a **Filters** dropdown with an inclusive `From`/`To` range on **Offer date**, **Condition removal** or **Possession date**, combinable with the text search and status filter. Unknown field names fall back to offer date, blank bounds are open-ended, NULL dates are excluded, and invalid dates or `From > To` show a notice without applying the range. The chosen date is added as a column/row in the results, the filter is summarised as a removable chip, and pagination keeps all parameters. The agent `My Files` view ignores date parameters. `portal_tags.field_value` renders the selected date. No migration; 16 tests in `tests/test_file_date_filters.py`.
- **Clickable file rows:** on both the admin `/files/` list and the agent `/my-files/` list, every row (desktop table) and every file card (mobile) opens that file when clicked, using the existing `data-row-href` enhancement. The **Action** column and its **Open File** button were removed; the whole row is the only affordance. Rows and cards have a pointer cursor plus a hover/focus highlight, are keyboard focusable (`tabindex="0"`, `role="link"`, `aria-label`) and open on Enter or Space. Clicks on links, buttons, form controls and `[data-no-row-link]` elements keep their own behaviour, and admin rows target `/files/<pk>/` while agent rows target `/my-files/<pk>/`. Tests assert that both the desktop row and the mobile card of each file point at its own correct URL, that no Action column remains, and that agent lists only expose assigned files; suite now 363 tests.
- **Trust Account Report:** a **Reports** item in the admin sidebar opens `/reports/trust-account/` (agents are redirected home). Trust activity is grouped per file with the trade number, address and current trust balance, then a Date / Particulars / DR / CR / Trust Balance table. Credits are derived from the existing file trust record only: `trust_balance_cents > 0` plus `date_cheque_deposited`, dated by the deposit (not received) date with the particulars “Trust cheque deposited”. Nothing is copied, so repeated saves cannot duplicate a credit, edits to the amount or date update the same row, and clearing either removes it. Running balances are per file and in date order; DR is a placeholder until debit rules arrive. Files with a trust amount but no deposit date are listed in a pending notice with a link to add the date, and their amounts stay out of the totals. Search by file number or address updates the summary totals, HTMX swaps only the results, and mobile uses stacked cards. `transactions.services.trust_account_report` holds the calculation and `portal_tags.money` formats `$10,000.00`. No migration; 27 tests in `tests/test_trust_account_report.py`. The page is now titled **Trust Ledger by Trade**.
- **Reports home and Trust Ledger Trial Balance:** `/reports/` lists **Trust Ledger by Trade** and **Trust Ledger Trial Balance** as cards. The trial balance at `/reports/trial-balance/` shows one row per file (trade number, address, balance, CR/DR, **View Ledger**) with a net total as of a selected date. The date defaults to the previous month-end, accepts any date, and has previous/next-month navigation; a transaction dated after the date is excluded, and an invalid date falls back to the default with a message. Positive is CR, negative is DR and highlighted, zero balances are hidden until **Show zero balances**, and **Only negatives needing review** filters them. A search or the negatives filter shows the filtered total beside the all-files total. Files with an amount but no deposit date are reported as pending and stay out of the balances. The page carries a **Draft — incomplete trust activity** notice and states it is not a bank balance or reconciliation. **Print / PDF** at `/reports/trial-balance/print/` uses the same `transactions.services.trust_ledger_trial_balance` calculation and includes the title, as-of date, rows, totals, draft notice and generated timestamp. Opening, searching or printing writes nothing. No migration; 30 tests in `tests/test_trust_trial_balance.py`.

- **Agent Volume Report:** `/reports/volume/` (admin-only, third card on `/reports/`) shows one agent's **Active Listings**, **Pending Sides** and **Closed Sides** for a period, matching the client's sample without its Side/Units columns. `transactions.services.agent_volume_report` holds the logic: Active is a snapshot of seller-side listings open at the period end; Pending needs a Pending Date inside the period and not closed by the end; Closed needs a Sold file with a Close Date in the period; Void files are skipped. Volume is `sale_price_cents`; Commission is the agent's own `AgentCommissionRecord.commission_cents` before office split and deductions, so dual files report each agent separately. Missing values render as `—` and are excluded from totals, and sold files without a Close Date are counted in a notice. Optional **Pending Date** and **Close Date** fields were added to the file Details tab (`transactions.0009`); a Close Date before a Pending Date is rejected and the invalid details form is re-rendered with field errors instead of redirecting. **Download PDF** at `/reports/volume/pdf/` uses reportlab (`transactions/volume_pdf.py`, Letter landscape, repeating headers, totals, page numbers). 16 tests in `tests/test_volume_report.py`.

- **Trust tab:** Details / **Trust** / Contacts / Billing. The old single Trust Deposit Record moved off Details into the Trust tab, which now has the recorded Current Trust and the billing Expected Total incl. GST (marked not a bank balance and not money received), multiple **Deposit** cheques, multiple **Balance Received** payments, an **Outside Brokerage** record, a review-only **Pay Agent** box, and a **Trust History** table with running balance. `TrustDeposit`, `TrustBalancePayment` and `OutsideBrokeragePayment` live in `transactions/models.py` (migration `0010`); `0011` imports the original trust record into a deposit only when a positive amount and deposit date actually support it. A row is a trust credit only when marked deposited with an amount and date. `transactions.services.trust_transactions` is now the single source for the tab, Trust Ledger by Trade and Trial Balance, so the reports cannot disagree; its legacy fallback keeps files with only the original fields working. Posted entries are locked (no in-place edit/delete) because a correction workflow is not defined yet. Outside brokerage never posts a trust debit, and a blank amount stays distinct from an explicit `$0`.

- **Opening trust deposit and the "+" control:** the trust cheque amount and the received/deposited dates entered when a file was created are the opening trust credit. They are now kept as one dedicated deposit row flagged `is_opening` (migration `0014` adds the flag, `0015` marks the imported rows and creates the row where a file has none), so the tab can show the deposited value from file creation separately from trust received later. Creating or editing a file calls `transactions.services.sync_opening_trust_deposit`, which keeps that row in step with the file record and never rewrites a row that is already posted history. The **Current Trust** card now breaks the figure into *Deposited when the file was created* (with its received and deposited dates) and *Trust received since*, repeats the merged total on its own line, and carries a **+** button that opens the deposit entry form where both the date received and the date deposited are saved. The add control is admin-only; agents see their trust tab read-only as before.

- **Confirmed payouts post a trust debit:** the **Pay Agent** box is no longer review-only. A new `TrustPayout` model (migration `0016`) records a confirmed payment out of trust: the actual amount paid (entered by the administrator, never derived from the expected or saved commission figures), a free-text **Paid to**, the **Date paid**, a reference and an optional reason. **Record Payout** in the Pay Agent section opens the form inline, and saved payouts are listed there with Edit/Remove while unposted. A payout counts once it has a paid date and a non-zero amount, and it always posts a **debit**: `transactions.services.trust_transactions` emits a `Payout to …` DR row, so Current Trust, the Trust History, the Trust Ledger by Trade and the Trial Balance all agree. A zero or negative payout amount is rejected (record a negative amount as an adjustment instead). Posted payouts are locked as history, and a **new** posted payout may not take Current Trust below zero; an already-negative balance from existing data stays flagged and is never corrected automatically. The file's existing `payout_date` still does not record a payment, and nothing is sent and no agent is marked paid automatically. 8 new tests in `tests/test_trust_tab.py` (`TrustPayoutTests`). The typed commission payout workflow below extends this.

- **Trust entries managed from Current Trust:** the **+** button beside Current Trust opens a **Deposit / Balance** menu and the chosen form opens under the summary cards. The separate Deposit and Balance Received sections are removed; every deposit and balance record now lives in **Trust History**, with the type (Deposit / Balance / Adjustment / Payout), received and deposited or paid dates, description, signed amount, counted status and running balance. Entries without a date stay visible as *Not counted yet* and can still be edited or removed; counted entries are posted history and stay locked.

- **Deposited checkbox removed; dated signed entries:** the checkbox is gone from the forms and the interface. An entry counts when it has a **deposit date and a non-zero amount** (`TrustDeposit.is_posted` / `TrustBalancePayment.is_posted`); a blank or zero amount is rejected. The amount may be **negative to record an adjustment**, which requires a reason in the notes and is shown in the history and the ledger wording. `transactions.services.trust_transactions` now emits a debit row for a negative entry, so the Trust Ledger by Trade shows DR for adjustments and the Trial Balance sums credit − debit as before. The `deposited` column is kept in the database for the record but is no longer read when the balance is worked out, so no migration was needed. **Client-confirmed on 2026-12-09:** a **new** posted debit may not take Current Trust below zero; a balance that is already negative in existing data is preserved, flagged *DR — needs review* and never corrected automatically. 39 tests in `tests/test_trust_tab.py` plus updated file and report tests.

- **Commission payout workflow for Seller and Dual files (2026-12-09):** the Trust tab now compares Current Trust with the **Expected Total Commission including GST from both saved Billing sides** and gates the payout on an exact match. A shortfall shows the amount still needed and locks payout; an excess shows the excess and locks the ordinary payout while offering an administrator-confirmed seller's-lawyer payment (a prompt, not a universal legal rule); a match shows *Matched — Ready for payout review.* and requires an explicit **Begin Payout**. Incomplete or missing Billing is named and locks payout. Money is never added automatically. After starting, `CommissionPayoutState` stores the expected total, outside-brokerage required amount and trust at start, so a later outside-brokerage payment is not re-compared with the original expected total. The outside brokerage is paid first, then the remainder is transferred to the brokerage account; partial payments are allowed within the recorded balance and remaining limits. A later Billing or posted-trust change flags the payout for review, and recalculation only succeeds when Current Trust equals the current expected total less the payments recorded since the start, and no payment exceeds its limit. `TrustPayout` gained typed `payment_type` / `side` values (`outside_brokerage`, `seller_lawyer`, `brokerage_account`, plus the legacy `other`), and `TrustDeposit`, `TrustBalancePayment`, `TrustPayout` gained `created_by`; `CommissionPayoutState` records `started_by` and `recalculated_by`. Migration `transactions/0017_commission_payout_workflow`. All typed payments appear as DR rows in `trust_transactions`, so the Trust tab, Trust Ledger by Trade and Trial Balance agree. 21 tests in `tests/test_commission_payout.py` cover match, excess, shortfall, pending deposits, repeated saves, negative-balance guards, missing Billing, `$0` versus missing outside amounts, stale/recalculate, Dual/Buyer files, admin/agent permissions, audit attribution and ledger consistency. The 51 trust-tab tests cover the no-overdraw rule, rejecting a negative opening cheque or original trust amount, and the dialog-based entry forms.

- **Interaction and responsive pass (2026-12-10):** small edits that used to reload into an inline box at the top of the page now open in a focused native `<dialog>` and restore the previous scroll position when closed: file Details edit, trust Deposit/Balance add or edit, original trust record, other payment, outside brokerage record and the monthly due deduction. Destructive actions use one in-app confirmation dialog instead of `window.confirm`, with the action label carried into the confirm button. The file-detail tab bar is sticky under the header with an edge fade and auto-centres the active tab; long trust, payout, workspace, agent-home and profile tables switch to compact cards below `md`. File numbers can be copied with one click and show a success toast. The shared dialog, confirm, toast and unsaved-change behavior lives in `static/js/app.js`; the surface styling is in `static/src/app.css`. No financial calculation was moved into JavaScript.

- **E-Signatures removed; agent Access & permissions hidden (2026-12-12):** the `esignatures` app, admin and signing URLs, templates, PDF.js assets, private certificate storage and tests were removed. The file Signing tab/workspace section and public `/sign/` links are gone. `EsignProfile`, `MemberProfile.esign_profile`, the E-Signature Profiles settings page and all `signing.*` permission rows were removed through `company.0003`; old `esignatures_*` tables are dropped by `core.0004` after backup. The private storage helper moved to `core.storage` so workspace document uploads and downloads keep working under `PRIVATE_MEDIA_ROOT`; only `private_media/esignatures/` was deleted. `pypdf`, `Pillow` and `pdfjs-dist` were removed; `reportlab` remains for the Agent Volume Report PDF. The **Access & permissions** card was removed from Add/Edit Agent, while new agents still receive a default Contributor `MemberProfile` and existing access data remains stored. Back up the server database and `private_media/` before deploying: `company.0003` and `core.0004` drop e-signature tables and records permanently; delete `private_media/esignatures/` separately on the server. Targeted tests passed; the full suite has not been rerun at the client's request.

- **Office-side agent contact tags (2026-12-12):** the automatically added assigned-agent contact now stores and displays **Office Buyer Side** (`office_buyer`), **Office Seller Side** (`office_seller`) or **Dual** (`dual`). Existing auto-managed links were migrated; manually added Buyer/Seller contacts and their numbering are unchanged, and the manual Add Contact picker hides the office-only roles. Contact card badges use the same buyer/seller colours.

- **Held-back sections (2026-12-11):** the file workspace tabs (Tasks, Documents, People, History), Company Settings and Task Templates are hidden from the sidebar and blocked at direct URLs while their `PORTAL_SHOW_*` flags are false. `core.middleware.HideUnfinishedSectionsMiddleware` redirects admins to `/overview/`, agents to `/my-home/` and anonymous users to `/admin-login/`; file-detail hidden tab URLs fall back to `?tab=details`. The flags default off in `config/settings.py` and `.env.example`, so any section can be restored independently. Workspace models, views, permissions and data are retained. Tests in `tests/test_hidden_sections.py` cover the sidebar, redirects and flag restoration.
- **Company structure, permissions and transaction workspace:** a new `company` app holds `Region`, `Office`, `Permission`, `Role` and one-to-one `MemberProfile` (brokerage role, access level, regions, offices). **Company Settings** in the admin sidebar manages regions/offices (enable/disable, never delete) and roles with grouped permission checkboxes. New agents receive a Contributor `MemberProfile` automatically; the Access & permissions controls are no longer shown on the Add/Edit Agent page. `company/permissions.py` checks permissions server-side and applies region/office/contributor scope only as a narrowing of the existing file assignment rules, so Company access cannot show an agent another agent's file. `TransactionFile` keeps an optional stored `office` for existing data and workspace scoping, but the Add/Edit File forms no longer show the Office selector; `workspace_users` remains explicit (migration `0012`). The file workspace adds Tasks, Documents, People and History tabs: `TaskTemplate`/`TaskTemplateItem` (admin pages at `/task-templates/`), `WorkspaceTask` (review-aware completion and progress), `WorkspaceDocument` (private storage, authorised download), `WorkspaceParticipant` and append-only `WorkspaceEvent` (migration `0013`). Applying a template copies values so later template edits never change applied tasks. Existing trust/billing/admin/agent checks are untouched. 14 tests in `tests/test_workspace.py`.

Earlier fixes also preserved `fee_after_cap_cents` on agent edits, made agent Status required,
added the visible after-cap fee input, hardened `post_cap_contribution()` with an `F()`
comparison and savepoint, and removed deprecated `USE_L10N`.


## Commission payout workflow verification

### Migration and commands

```bash
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py check
.venv/bin/python manage.py makemigrations --check --dry-run
.venv/bin/python manage.py test tests.test_commission_payout tests.test_trust_tab
```

The only schema change is `transactions/0017_commission_payout_workflow`, which adds `created_by` to `TrustDeposit`, `TrustBalancePayment` and `TrustPayout`, adds `TrustPayout.payment_type` / `side`, and creates `CommissionPayoutState`. Existing rows keep working; `payment_type` defaults to `other` and existing payouts retain their old behaviour in the Trust Ledger and reports.

The full suite after this workflow and the later UI and held-back-section passes: `Ran 498 tests in 666.293s` — `OK`; system check clean; `makemigrations --check --dry-run` reported no changes. The focused `tests.test_commission_payout` + `tests.test_trust_tab` suite runs 72 tests.

### How to exercise each scenario locally

Use a Seller or Dual file that has been finalized so Billing is available, then use the Trust tab.

1. **Match:** save both Billing sides so the totals incl. GST add up to the trust held. Record dated trust entries until Current Trust equals the Expected Total. The comparison reads *Matched — Ready for payout review.* and **Begin Payout** appears. Record the outside-brokerage payment first, then the remaining transfer to the brokerage account; both appear as DR rows.
2. **Shortfall:** record less trust than the expected total. The exact shortfall is shown and payout is locked. Add trust or correct Billing; the comparison recalculates from the saved figures.
3. **Excess:** record more trust than the expected total. The excess is shown and payout is locked. If a seller's-lawyer payment is appropriate, confirm the recipient, amount, date, reference and instructions and record it; only then is a DR posted. The suggestion is not a legal determination.
4. **Pending deposits:** save an entry without a date. It stays in Trust History as *Not counted yet* and does not change Current Trust until a date is entered. Saving the same entry repeatedly updates it rather than duplicating it.
5. **Negative guard:** try a new posted negative adjustment or payout larger than Current Trust. It is refused and the balance is unchanged. Existing historical negative balances remain visible and flagged for review.
6. **Missing Billing:** clear a side. The payout is locked and the missing side is named. A missing outside amount shows *Not entered*; an explicit `$0` shows the green *No payment required* and means no outside payment is required.
7. **Changes after start:** edit Billing or a posted trust entry after **Begin Payout**. The payout is flagged for review and further payments are blocked. **Recalculate Payout** only succeeds when Current Trust equals the current expected total less the payments recorded since the payout started.
8. **Permissions:** an agent can read the Trust tab for an assigned file but sees no Begin Payout, payment or recalculate controls; direct POSTs redirect to `/admin-login/`.

The automated tests in `tests/test_commission_payout.py` cover the same scenarios plus Dual files (no outside brokerage), Buyer files (workflow not applicable), repeated saves, audit attribution and the Trust Ledger report.

### Data preservation

No posted trust entry or payout is edited or deleted in place. The workflow only adds new typed payout rows and the `CommissionPayoutState` snapshot. Existing negative balances, legacy imported deposits and the original single-record trust fields are preserved exactly as before. `OutsideBrokeragePayment` remains a metadata/cheque record and never posts a debit on its own.

### Assumptions and incomplete parts

- The expected total is the sum of **both** Billing sides incl. GST because the trust holds the full commission and the outside brokerage is paid from it. The non-represented side is the outside-brokerage amount.
- The exact-match gate is a workflow rule, not a claim of legal or accounting correctness.
- A seller's-lawyer payment is offered only while Current Trust is more than the expected total and before the payout starts; it is a suggested resolution, not a universal rule.
- Recalculation compares Current Trust with the current expected total less the payments recorded since the start. Payments made before the start (such as a seller's-lawyer excess payment) are already reflected in the trust at start and are not deducted twice. It refuses rather than writing off an unexplained difference.
- A correction/reversal workflow for posted trust history, and the final treatment of partial outside-brokerage payments, still need broker and accountant confirmation.
- The system records payments only. It never sends money, issues a cheque or marks an agent paid.

### Needs broker/accountant review

1. Confirm that Expected Total Commission incl. GST should always be the sum of both Billing sides and that the outside brokerage is always the opposite side.
2. Confirm that an exact match is the required condition for starting payout, and whether any tolerance is ever acceptable.
3. Confirm the permitted use and wording of the seller's-lawyer excess payment; legal review is required before presenting it as a rule.
4. Confirm the correction/reversal process for posted trust entries and payouts.
5. Confirm how partial outside-brokerage payments and rounding differences should be handled.
6. Confirm who may transfer trust to the brokerage account and what reference/instructions must be recorded.

## UI and responsive verification (2026-12-10)

- Full suite after the pass: `Ran 498 tests in 666.293s` — `OK`; system check clean.
- An automated Chrome pass visited the admin overview, files, every file tab, add/edit forms, agents, admins, reports, company settings, task templates, and the agent home/files/profile/password pages at 390×844 and 1440×1000. No page produced document-level horizontal overflow and no JavaScript page errors were reported.
- Native dialogs now cover the file-details edit, trust Deposit/Balance add or edit, original trust record, other payment, outside brokerage record, and monthly due deduction. Chrome checks covered auto-open, focus into the first field, Escape/backdrop close, validation-error re-open, URL cleanup, scroll lock while open and restoration of the previous page position on close.
- Destructive actions use the in-app confirmation dialog; cancel and accept paths were exercised, including a confirm accept that removed a test-unposted trust entry.
- Long tables on small screens now use stacked cards for trust history, payouts, workspace documents/people/history, agent-home dues, profile dues and the related report views. The file-detail tab bar is sticky, auto-centres the active tab and fades its scroll edges.

## Start locally

```bash
cd /home/dhaval/cbrealtor
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
npm install
npm run build:css
cp .env.example .env          # optional locally; edit for deployment
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py runserver 127.0.0.1:8000
```

`static/css/app.css` is gitignored; regenerate it with `npm run build:css` (or
`npm run watch:css` during template work).

## Accounts

No accounts are created automatically. The local database currently contains fictional demo
data loaded with `demo_data --confirm`. Demo password for all demo accounts: `1234`.

- Admin: `admin@cbelite.ca` at `/admin-login/`
- Agents: `jordan.lee@cbelite.ca`, `marcus.chen@cbelite.ca`, `priya.sharma@cbelite.ca`,
  `daniel.okoro@cbelite.ca` at `/agent-login/`

Create a real admin:

```bash
.venv/bin/python manage.py shell
```

```python
from accounts.models import User
User.objects.create_superuser(email="you@example.com", password="<strong-password>")
# Dashboard-only admin:
User.objects.create_user(email="admin2@example.com", password="<strong-password>", role="admin")
```

Create real agents through **Manage Agents → Add Agent**. Never run `demo_data` on a public
deployment.

## Releasing changes

The built `static/css/app.css` is committed (it is no longer gitignored), so the server
never needs a manual `scp`. `deploy/deploy.sh` pulls `main`, runs `manage.py check`,
`migrate --noinput` and `collectstatic --noinput`, restarts `cbelite`, and polls `/health/`
for up to 15 seconds. It refuses to run if the server checkout has uncommitted changes, and
on failure it prints the recent `journalctl` lines and exits non-zero. `--dry-run` shows the
incoming commits, migration plan and collectstatic result without changing anything.

```bash
# laptop
git push

# server
sudo /srv/cbelite/deploy/deploy.sh
```

Bootstrap once, because the script itself arrives with a pull:

```bash
sudo -u cbelite git -C /srv/cbelite pull --ff-only
sudo /srv/cbelite/deploy/deploy.sh
```

The `deploy/pre-commit` hook rebuilds and stages the CSS before each commit. Install it
once per clone with `ln -sf ../../deploy/pre-commit .git/hooks/pre-commit`; use
`git commit --no-verify` on a machine without Node.

## Commission cap specification

Opt-in live mode is activated only with `BusinessConfig.cap_trigger_mode == 'condition_or_offer'` using the controlled `activate_commission_cap_spec --confirm` command. The canonical engine lives in `agents/cap_engine.py` and is wired into Billing forecasts, Payout Push settlement, cap ledger, invoices/credits, statements and agent reports; legacy `CapContribution`/`FileCapPosting` history is preserved and never rewritten. Run `reconcile_commission_cap` twice before activation and see `COMMISSION_CAP_IMPLEMENTATION.md` for cutover, rollback, collection policy and unresolved client/accounting choices.

## Deliberate blockers and unresolved business decisions

Final posting is intentionally blocked until all policies are configured in
`core.models.BusinessConfig` **and** `posting_enabled=True`. Drafts and previews never look
finalized or paid.

Open decisions are listed in `REQUIREMENTS.md`: percentage base, Agent Split meaning, GST in
payable, side applicability, cap reset date/period rule, cap-crossing treatment, whether the
$250 fee applies to a crossing transaction, Dual one-vs-two transaction count, shared-contact
historical scope and the pilot password security review.

Confirmed examples implemented and tested: `$10,000 × 13.5% = $1,350`, and
`$9,000 + $270 = $9,270` with `$730` remaining.

## Limitations / not performed

- The portal should receive normal cross-browser and assistive-technology review before pilot use.
- The portal runs on the Oracle VM at `/srv/cbelite` (systemd `cbelite`, Gunicorn on
  `127.0.0.1:8000`, Nginx + Certbot). `deploy/` contains the release script
  (`deploy.sh`) and the CSS pre-commit hook in addition to the example configs.
- The 4–12 digit pilot password rule is weak by modern standards and needs a security review
  before public production use.
- Workspace document uploads remain intentionally limited to the transaction workspace. No payments,
  SMS, push notifications, Vero/QuickBooks integrations, Redis/Celery, Docker,
  React/Next.js or separate REST frontend were added.
- SQLite is suitable for this small pilot but serializes writes; keep write transactions short
  and use `backup_db`, not raw file copies, for backups.

## Key files

- `AGENTS.md` — engineering, permission and financial rules.
- `REQUIREMENTS.md` — confirmed scope and unresolved decisions.
- `README.md` — setup, accounts, tests, backups and deployment notes.
- `HANDOFF.md` — this report.
- `.env.example`, `.gitignore`, `deploy/` — configuration and deployment examples.
- `core/money.py`, `agents/services.py`, `billing/services.py` — authoritative calculations.
- `tests/` — 498 tests passed at the last full-suite run. Since then the agent file creation/review workflow added 13 tests and the E-Signatures removal deleted its own tests; the targeted suites all pass, but the full suite has not been rerun (pending the client's instruction).
