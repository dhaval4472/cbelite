# Engineering rules — CB Elite Brokerage Portal

## Stack and layout
- Python 3.12, Django 5.2 LTS (pinned `5.2.19`), SQLite, Django Templates, Tailwind CSS 3.4 (local build), HTMX + a small vanilla JS enhancement layer.
- Django monolith at the workspace root. Apps: `core`, `accounts`, `agents`, `transactions`, `contacts`, `billing`, `esignatures`.
- Business calculations live only in service modules (`core/money.py`, `agents/services.py`, `billing/services.py`). Never calculate authoritative money in templates or JavaScript.
- The Stitch export in `stitch_cb_elite_brokerage_portal/` is the visual reference. Keep its navy sidebar, pale canvas, white cards, Inter + JetBrains Mono typography, Material Symbols icons, spacing and responsive behaviour. Its fabricated compliance copy is intentionally not used.

## Permissions
- Two explicit roles: `admin` and `agent`. Separate login pages (`/admin-login/`, `/agent-login/`) with login throttling, CSRF and POST-only logout.
- No public registration. Admins create agent accounts and set/replace passwords.
- Admins manage other administrator accounts from **Manage Admins**: create (first name, last name, email, password), edit name/email, replace the password, and disable/enable. Role is always `admin`. An administrator cannot disable their own account, and the last active administrator cannot be disabled. Administrator accounts are never hard-deleted; disabling blocks the login immediately and keeps the audit history.
- Admins control each agent's profile visibility, working status and login permission. Only an **Active** agent with login permission enabled can authenticate or keep a session. **On Hold** blocks access while retaining admin visibility and previous files; returning On Hold → Active resets only `cap_accumulated_cents` to zero, never cap contribution history. **Moved** permanently closes that login and excludes the agent from new assignments while retaining all historical records for admins; create a new account if the person returns. Deleting an agent with history marks them Moved rather than erasing records; only a clean account may be hard-deleted.
- Agents may access only their assigned files, contacts attached to those files, and billing for those files. Their home page shows a personalised welcome, monthly dues and recent assigned files. Admins may hide **My Profile** without disabling account access. Agents cannot change their own status; they may change only their own password (current password required; 4–12 letters or numbers).
- **Agent-created files:** an agent may create a draft assigned to themselves, edit it while it is a draft, submit it for review, and delete it before submission. Ownership and draft status are enforced on the server for view, edit, submit and delete. Once submitted, the file is read-only and cannot be deleted by the agent. An administrator approves it from **Agent-Created Files**; approval changes only the separate `review_status` and never the transaction status. Only approved files appear in the main Files list and overview. `AgentFileAction` records creation, edits, submission, deletion, blocked deletion and admin approval; its file number and agent name are snapshots so deletion does not erase the history.
- Enforce role and object-level permissions in every view and mutation, including HTMX partial requests. Hiding a button is not authorization. Workspace permissions are checked on the server through `company/permissions.py`: region/office scope may narrow but never widen the existing admin/agent file rules, and financial, billing and trust pages keep their existing role checks.
- Never store, reveal, log, email or audit plaintext passwords. Existing passwords are not recoverable.

## Financial rules
- Store money as integer cents (`*_cents`). Convert with `core.money` helpers. Use `Decimal` for input, percentages and display; rounding is `ROUND_HALF_UP` to 2 decimals (documented implementation choice pending accountant confirmation).
- Cap contributions track accumulated brokerage percentage charges, not sale value, total commission or transaction count.
- Unresolved policies are explicit fields on `core.models.BusinessConfig`. Final posting is blocked until all are configured **and** `posting_enabled=True`. Drafts/previews must never look finalized or paid.
- Posting is idempotent (unique `idempotency_key`) and overshoot-safe (atomic conditional `UPDATE` on cents). SQLite does not provide row locks via `select_for_update()`; rely on `IMMEDIATE` transactions plus constraints/conditional updates.
- Trust records: a trust entry counts towards the balance only when it has a **date and a non-zero amount**; an entry without a date stays visible but is not counted. A deposit or balance entry may hold a negative amount to record an administrator-entered adjustment, which needs a reason and shows as a debit. A **confirmed payout** is recorded on the file as a `TrustPayout` with the actual amount paid, a paid date and a free-text payee; it always posts a debit. Its amount is never derived from the expected or saved commission figures, and the expected payout / payout date fields do not record a payment. Current Trust, the Trust tab history and both trust reports come from the same `trust_transactions` source. Posted trust history — including posted payouts — is never edited or deleted in place; corrections require an auditable workflow (not yet defined). A **new** posted debit must never take a file's trust balance below zero; a balance that is already negative in existing data is preserved, shown and flagged for review and is never corrected automatically. Outside-brokerage records never post a trust debit automatically. The original single-record fields are preserved, not overwritten.
- Commission payout workflow (Seller and Dual files only): Expected Total Commission is the sum of **both saved Billing sides incl. GST**. Current Trust is compared with it exactly. A shortfall locks the payout and shows the amount still needed; an excess locks the ordinary payout and may offer an administrator-confirmed seller's-lawyer payment (a prompt, not a legal rule); an exact match shows “Matched — Ready for payout review.” and needs an explicit **Begin Payout** action. `CommissionPayoutState` stores the expected total, outside-brokerage amount and trust at start; after starting, do not re-compare the reduced trust with the original expected. Pay the outside brokerage first, then transfer the remainder to the brokerage account; partial payments are allowed within the balance and remaining limits. Billing or posted trust changes after the start flag the payout for review; recalculation is allowed only when Current Trust equals the current expected total less the payments recorded since the start and no payment exceeds its limit. Only admins record trust entries or payouts; the system records money, it never sends it. The outside-brokerage amount comes from the non-represented Billing side incl. GST; an explicit `$0` means “No payment required” and a missing amount means “Not entered”.
- Keep property cheque/deposit records, commission earnings, GST and payout amounts conceptually separate. A Payout Date does not record payment.

## Data and history
- File numbers may be entered by an admin when a file is created, or allocated from the database-generated sequence (`CBE-000001`), never `max()+1`. They are unique, normalised to uppercase and immutable after creation; the sequence skips any number an admin already used.
- Changing representation must not erase previously saved dates or financial data.
- Contacts are reusable; roles live on the file-contact relation. File-contact rows carry snapshots. Editing a shared contact defaults to this-file-only and requires an explicit choice to update the address-book copy.
- Commission plans are effective-dated (`CommissionPlanHistory`). Never rewrite historical plan terms.
- Audit important profile, file, contact and financial changes with `AuditLog.record()`; never include secrets.

## Commands
```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
npm install && npm run build:css
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py check
.venv/bin/python manage.py test
.venv/bin/python manage.py collectstatic --noinput
.venv/bin/python manage.py runserver 127.0.0.1:8000
```
Fictional demo data (never at startup): `.venv/bin/python manage.py demo_data --confirm`
Backups: `.venv/bin/python manage.py backup_db` (uses SQLite's online backup API).

## Style and safety
- Preserve form values and show field-level errors plus a readable error summary on validation failure.
- Use success messages and `redirect` after successful POSTs to avoid duplicate submissions.
- Keep templates escaped; do not use `|safe` on user input. Structured JSON passed to JavaScript belongs in Django's `json_script` output.
- E-Signatures is explicitly demo/test-only. Keep its Demo / Test Mode notices, admin-only management, per-role random signing tokens, and private authorised document/certificate downloads. Never expose `private_media/` through Nginx or static/media URLs. Never log signing tokens or signature contents; keep `/sign/` access logs redacted/disabled. Certificate consent, timestamps, IP/device and event details must come only from recorded events. It does not claim identity verification, digital certification, witnessing, legal compliance or DocuSign equivalence.
- Keep changes small, scoped and consistent with the surrounding code. Do not overwrite unrelated user files.
