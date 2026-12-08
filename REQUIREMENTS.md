# CB Elite Brokerage Portal — requirements

## Confirmed scope

### Platform
- Python 3.12, Django 5.2 LTS (pinned to the latest compatible security patch at implementation: 5.2.19), SQLite for the pilot, Django ORM/migrations/forms/auth/sessions, Django Templates, Tailwind CSS with a reproducible local build, HTMX for small interactive improvements, vanilla JS for progressive enhancement.
- Deployable later on Ubuntu ARM / Oracle Cloud with Gunicorn, Nginx, systemd and Let's Encrypt. Not deployed publicly as part of this work.
- No React/Next.js, separate REST frontend, Redis, Celery, Docker, paid services, Vero/QuickBooks integrations, uploads, SMS, push notifications or payments.

### Users and access
- Custom user model with email login, case-insensitive uniqueness, explicit Admin/Agent roles, hashed passwords, session auth, CSRF, POST-only logout, DB-backed login throttling and safe redirects. No public registration.
- Separate `/admin-login/` and `/agent-login/`; each checks the correct role.
- A custom brokerage dashboard is the primary UI. Django admin is optional and disabled unless `TECH_ADMIN_ENABLED=true`.
- Admins manage agents, files, contacts, billing and set/replace agent passwords.
- Agents see only their assigned files, contacts attached to those files and billing for those files. Only administrators change Status and account access. Active plus enabled login permission is required; On Hold blocks login and existing sessions, while Moved permanently closes the account. On Hold → Active resets the accumulated cap without deleting cap/file history. Admins may hide the agent's My Profile page independently of account access. Agents land on a personalised home page with monthly dues and recent assigned files.
- **Pilot password rule:** account passwords are 4–12 letters or numbers, configurable via `AGENT_PASSWORD_MIN_LENGTH` / `AGENT_PASSWORD_MAX_LENGTH` (the older `..._DIGITS` names are still read). The same rule applies when an administrator creates or replaces a password and when an agent changes their own. Passwords are never stored in plaintext, revealed, logged or emailed. **This rule needs a security review before public production use.**
- **Agent password change:** an agent can change their own password at `/my-profile/password/` by confirming the current password, then entering the new one twice. The current browser stays signed in, other sessions are invalidated, the change is audited without the value, and repeated wrong current-password attempts use the same login lockout. An agent never sees or changes another account's password, and administrators can only replace a forgotten password, not recover it.

### Agents
- Fields: MLS ID (replaces Internal ID), First/Last Name, Date of Birth, Gender, Email (username), admin-created password, Cell Phone, Emergency Number (optional), Address, City, Status, GST No., Date Joined CB Elite, MSC Renewal day and month only (no year; real month/day combinations validated).
- Excluded fields: DBA Name, Home Phone, Office Phone, Default Phone, Member ID, Contract Anniversary, Region Anniversary.
- Identifiers and phone numbers are strings. Email, first name and last name are required for account creation; other profile fields are optional rather than silently required.
- Search by name or email (also MLS ID), status filter, pagination.
- **Administrator accounts:** admins can create other administrators from **Manage Admins** (first name, last name, email, password). The same list allows editing the name/email, replacing the password, and disabling/enabling the account. An admin cannot disable their own account and the last active admin cannot be disabled; accounts are never hard-deleted. Administrator names live on the account (agents keep theirs on `AgentProfile`). The sidebar shows the signed-in person's first and last name with **Administrator** or **Agent** underneath.
- **Agent deletion:** an admin can delete an agent from the Edit Agent page. If the agent has no files, dues, billing, cap or contact history, the account and profile are removed. If any of those records exist, the account is marked Moved instead: login is permanently closed (including existing sessions), the agent disappears from file assignment pickers but remains visible to administrators, and all historical files, billing and audit records remain. Every delete/closure is audited. Financial history is never erased to force a deletion. A returning agent receives a new account rather than reopening Moved history.
- **Monthly Dues:** one admin-entered due per agent per month, separate from the Monthly Brokerage Fee, with append-only partial payments and a derived remaining balance. On Add Agent the first due is optional: leaving **Amount due** blank creates no due even though the Due month input is pre-filled with the current month. An amount is still required when adding a due later from the Edit Agent page.

### Commission plans
- One selected plan per agent: Fixed (admin-entered brokerage fee per transaction) or Split (brokerage percentage default 13.5%, annual cap default $10,000, after-cap fee $250 per transaction).
- Cap tracks accumulated brokerage **percentage charges**, not sale value/total agent commission/transaction count.
- Confirmed: $10,000 base × 13.5% = $1,350 charge and $1,350 cap contribution.
- Confirmed: $9,000 prior + $270 (13.5% of $2,000) = $9,270 accumulated; $730 remaining. The incorrect `$1,350 × ...` / “13.5% of the $1,000 cap balance” calculation is not used.
- Effective-dated plan history preserves historical terms. UI shows selected plan, applicable rate/fee, cap, accumulated contributions, remaining cap and after-cap fee.

### Files
- Immutable, unique file number separate from MLS No. On Add File an admin may type their own number (letters, numbers, hyphens, dots, underscores or slashes, max 20, normalised to uppercase); leaving it blank allocates the next database sequence number `CBE-000001`. Auto-allocation skips any number already used. The number cannot be changed after creation.
- Admin create/edit; fields: Assigned Agent (searchable dropdown, “Full Name — Email”, search by name/email), Status (Active/Pending/Sold/Void), Type (Residential/Condo/Commercial), MLS No., Address, City, Postal Code, Representation (Buyer/Seller/Dual).
- Conditional fields: Buyer → Offer/condition-removal/possession dates. Seller or Dual → List Date, Offer/condition-removal/possession dates, Date Cheque Received, Cheque Amount, Date Cheque Deposited. Server-side validation plus browser enhancement. Changing representation never erases saved data.
- Excluded: Office, second property type, Country, Province.
- Admin file list: search by file number/address, status filter, pagination, empty/no-results states, preserved parameters. Agent list is scoped before filtering, search and pagination. The admin list also has a **Filters** panel with an inclusive date range on **Offer date**, **Condition removal** or **Possession date** (either bound may be blank). The selected date is shown as an extra column, invalid dates and `From > To` show a readable notice without applying the range, and the agent `My Files` view ignores date parameters.
- Open file: address as heading, file number secondary, status badge, back link, exactly three tabs (Details / Contacts / Billing). Details maps Listing Agent → assigned agent, Listing Type → representation (provisional label), Contract Status → file status, Property Type → existing Type field. Expected Agent Payout is a money amount editable only in the inline Edit Details form and displayed as CAD on the Details tab. Comments, Sale Price and Payout Date are admin-editable on both the Add/Edit File form and the Details tab, sharing the same stored fields. The **Trust deposit** (formerly "Trust balance") and its received/deposited dates live in the admin-only Trust deposit record on the Details tab. The record's **Balance** is not entered by hand: it displays the billing draft's Net Balance (Total including GST − Trust deposit), or "Not calculated yet" before billing exists; the stored `balance_cents` field is kept but no longer displayed or overwritten. Sale Price, Trust deposit and Expected Agent Payout are stored as integer cents; Payout Date is a date; comments are escaped.

### Contacts
- Reusable address book with roles stored on the file-contact relation. Roles: Seller, Buyer, Dual, Lawyer — Buyer Side, Lawyer — Seller Side, Lawyer — Dual, Opposite Brokerage.
- Fields: First/Last Name, Company, Address, City, Country, Province, Postal Code, Phone, Mobile, Email. Company-only contacts are valid.
- Excluded: Pay To, Address 2, Track, Best Contacts, Note, Side, EIN.
- Admin can add multiple contacts, create new ones or select existing ones, search by name/company/email, and edit with an explicit scope: this file only (default) versus reusable address-book contact. Other files' snapshots are never silently changed. Agents see only contacts on their files.

### Billing
- Sections: Buyer Side, Seller Side, Office Breakdown.
- Buyer/Seller: Agent Brokerage selected from contacts attached to the file, commission mode `%` or `$`, entered value, server-calculated commission, GST 5%, total including GST. For `$`: GST = amount × 5%, total = amount + GST.
- Percentage base is an explicit config setting, unset initially. If unset or missing an amount, the UI shows an incomplete state instead of inventing a total.
- Office Breakdown is one combined section (not per-side): Total Commission (inc GST), Office Split (inc GST) and Final Pay. It uses only the represented side(s) of the file, merging both for Dual, and applies the assigned agent's effective plan. Split plans charge the plan percentage of the represented total including GST; Fixed plans charge the fixed fee once per file. The percentage charge stops at the annual cap, a crossing file is prorated to the cap plus the after-cap fee, and later files use that fee. Cap figures are illustrative only. Saving a billing draft stores per-file draft figures; the admin agent page totals them across all files. Drafts/previews only; no finalization while policies are unset, no cap posting on draft save, no payment execution. A manual Payout Date is not a payment.
- **Monthly due deduction:** an admin-only Edit control in each Office Breakdown withholds a free dollar amount (with a required comment) from that agent's final pay. One deduction per file and agent, so editing replaces it. The amount cannot exceed the pre-deduction final pay, billing figures must be complete, and it is allowed after finalization. Setting/editing/removing is audited and snapshotted on the agent's commission record (`deduction_cents`, `deduction_comment`); the comment is shown to the agent on the Billing tab, and the agent page reports final pay before deductions, total deductions and net final pay. Agents never see the Edit/Remove controls, and the POST view re-checks the admin role.

### Reports
- **Reports** at `/reports/` is the administrator-only landing page with two cards: **Trust Ledger by Trade** (the detailed ledger) and **Trust Ledger Trial Balance** (the dated summary). Both are in the admin sidebar under **Reports**; agents are redirected home.
- **Trust Ledger by Trade** at `/reports/trust-account/`. Trust activity is grouped by transaction file: trade number (the file number), property address, and the file's current trust balance, followed by a table of Date, Particulars, DR, CR and Trust Balance.
- A credit comes only from the file's existing trust deposit record: a **Trust cheque amount** greater than zero plus a **Trust date cheque deposited**. The credit date is the deposited date, never the received date, with the particulars “Trust cheque deposited”. A missing date or amount produces no credit and no empty group.
- A file with a trust amount but no deposit date is listed in an **awaiting deposit date** notice with its amount and a link to the file's trust record. Its amount stays out of the credits and totals, so an omission is visible instead of silent.
- The running balance is calculated in transaction-date order and kept separate per file. Amounts use integer cents and are displayed as `$10,000.00`. DR is a placeholder column until debit rules are supplied; no withdrawals, transfers or automatic clearing are implemented.
- The report reads the trust fields directly, so it cannot duplicate a credit on repeated saves. Editing the amount or deposit date updates the same entry, and clearing either removes it. Existing eligible files appear without a backfill or migration.
- Search by file number or property address with a clear no-results state; the summary totals reflect the current search. Responsive table on desktop and stacked transaction cards on mobile.
- **Trust Ledger Trial Balance** at `/reports/trial-balance/`: one row per file with Trade / File No., Property Address, Trust Balance, CR/DR type and **View Ledger** (the detailed report filtered to that file), plus a net total. The **As of date** defaults to the last day of the previous month, accepts any date, and has previous/next-month navigation. Only trust transactions dated on or before the selected date are counted, so a later deposit never affects an earlier report.
- The balance is the per-file opening balance (only when one is verified) plus credits minus debits as of the date. Today the only transaction is the eligible trust cheque deposit, so no opening balances, debits, withdrawals or automatic clearing are invented. Positive is **CR**, negative is **DR** and highlighted for review, and zero balances are hidden unless **Show zero balances** is ticked. A negatives-only filter is available.
- Search by file number or address. When a search or the negatives filter is active the page shows the **filtered total** and the **all-files total** side by side. A file with a trust amount but no deposit date is reported as pending and excluded from the balances.
- Every trial balance page carries **Draft — incomplete trust activity** and states that the total is not a bank balance or bank reconciliation. **Print / PDF** opens a standalone print view with the title, as-of date, rows, totals, draft notice and generation timestamp. Both views call the same `transactions.services.trust_ledger_trial_balance` calculation. Viewing, searching or printing writes nothing.

### Financial accuracy and history
- `Decimal` everywhere for authoritative math; integer cents storage; `ROUND_HALF_UP` to 2 decimals (implementation choice pending accountant confirmation). No float SUMs and no JS financial authority.
- Draft view/save never touches cap progress. Posting is idempotent, cannot duplicate charges, uses reversals/adjustments for corrections and cannot overshoot a cap. Writes use `IMMEDIATE` transactions plus DB constraints/conditional updates because SQLite doesn't provide row locks via `select_for_update()`.
- Draft and ledger history retain plan and calculation inputs. Payout, GST, commission and deposit records remain separate.

### Security, UX and operations
- CSRF, POST-only mutations, allowlisted form fields, role/object permissions, escaped templates, env-based secrets, DEBUG off in production, allowed hosts/HTTPS settings, login throttling, audit history without secrets.
- Secrets, virtualenvs, DB/backups and personal data are gitignored. SQLite lives on local disk (not NAS); `backup_db` uses SQLite's supported backup API. Restore steps documented in README.
- Fictional demo data only via explicit `demo_data --confirm`; never automatic at startup.

## Unresolved business decisions — deliberately not guessed

These are configured in `core.models.BusinessConfig` and block final posting until explicitly set:

1. **Percentage commission base** — Sale Price or manually entered base. Unset initially.
2. **“Agent Split” meaning** — retained agent earnings or brokerage deduction.
3. **GST treatment of final agent payable** — included in or excluded from Total Payable.
4. **Side applicability** — Buyer only, Seller only or both (including Dual).
5. **Annual cap reset** — calendar year or joining anniversary.
6. **Date determining cap period** for a transaction.
7. **Cap-crossing transaction treatment** — prorated contribution or flat $250 fee.
8. **Whether the $250 after-cap fee applies to the same crossing transaction.**
9. **Dual files** — one transaction or two sides for fee purposes.
10. **Shared-contact edit historical scope** — implemented with an explicit choice; broker must confirm the default (currently this-file-only).
11. **Pilot password rule (4–12 digits)** — requires security review before public production use.

For the Office Breakdown preview only, the broker has confirmed items 2, 7 and 8 as: the split is a brokerage deduction from the represented side(s) including GST; a crossing file is prorated to the cap plus $250 on that same file; and after the cap each file is charged $250. These rules are not posted to the cap ledger, and the config flags still gate final posting.

## Verification status
System checks, migrations, tests, static build/collection, backup/restore and HTTP smoke checks were run locally. See README and the final handoff report for commands and results. Browser-based visual verification was not available in this environment.
