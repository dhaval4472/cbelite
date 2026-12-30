# Client Requirements and Approved Scope

This file records the currently understood client-approved requirements and the items still awaiting confirmation. It is derived from the implemented code and the existing implementation reports (`CLIENT_DOCUMENTS_IMPLEMENTATION.md`, `CLIENT_VIDEO_NOTES_IMPLEMENTATION.md`, `REQUIREMENTS.md`, `HANDOFF.md`) with later Video 1/Video 2 changes reflected. Where the older files say something different, this file and the code win.

Status labels used here:

- **Implemented / tested in code** — present in the codebase with targeted Django tests. It is not a claim that a full-suite or live-production verification was run during this handover.
- **Live-unverified** — depends on credentials, external services, manual browser review or production data checks that were not performed during the handover.
- **Pending confirmation** — a business/legal/accounting rule is deliberately not guessed; confirm with the client/accountant/broker/lawyer before changing behaviour.
- **Deferred / not implemented** — explicitly paused or out of scope.

## Approved platform and interface

- Private Django monolith with SQLite for the pilot, Django Templates, local Tailwind build, HTMX + vanilla JS; no SPA/React/Next.js, Redis/Celery, Docker, SMS, push provider, automatic payment or separate REST frontend.
- Two login roles (`admin`, `agent`) with separate login pages, no public registration, login throttling, CSRF, POST-only logout and server-side object permissions.
- CBE Lite quiet-ledger visual design retained: icon rail on desktop, labelled mobile drawer, soft canvas, rounded white cards, pill controls, Inter + JetBrains Mono, self-hosted Material Symbols.
- **Video 1 client feedback** and **Video 2 buyer workflow** are implemented in the codebase (commit range ending at `4e420f2`). Video 1/2 corrections include connected deal-sheet creation, simplified buyer trust forms with one cheque upload, blank plain-text payer fields, buyer resale/new-home-specific flows, broker review approval, sample cheque vouchers, persistent notifications, sold-file financial locking, and graph date fixes. See `CLIENT_VIDEO_NOTES_IMPLEMENTATION.md`, `docs/BUYER_WORKFLOW.md`, and targeted test modules such as `tests/test_video1_client_feedback.py`, `tests/test_video2_buyer_workflow.py`, and `tests/test_fix_round_2026_12_22*.py`, `test_fix_round_2026_12_23.py`, `test_fix_round_2026_12_24_trust_forms.py`.

## Accounts and access — approved and implemented

- Admins create agents with a unique username, admin-set password and optional email; no invitation/set-password email is sent. Existing email-based agents keep an interim email login and deterministic usernames (`backfill_agent_usernames`).
- Agents can change only their own password (current password required) and add one verified email; only admins change a saved email. Password reset requires a verified email. Tokens/links are not logged or audited.
- **Brokers** (office `designation='broker'`) manage administrator accounts in **Manage Admins**: create/edit/designation/password/disable-enable. Role remains `admin`. Last active administrator cannot be disabled; user cannot disable themselves; last active Broker cannot be disabled/demoted; admin accounts are not hard-deleted.
- Agent status is `Active`, `On Hold` or `Moved`. Active plus enabled login is required. On Hold blocks login/sessions while retaining history; returning to Active resets `cap_accumulated_cents` in legacy mode (cap-spec history preserved). Moved is terminal and removes the agent from new assignment pickers. Deleting an agent with history marks them Moved; only a clean account is deleted.
- Agents may access only assigned files, contacts attached to those files, and read-only billing for those files. **Trust and Internal Comments/commission notes are admin-only and hidden from agents.** MSC renewal fields/reminders are admin-only. Agents can hide/show profile via admin flag (`profile_visible_to_agent`), independent of account access.
- Agent home: personalised greeting, client and file follow-ups, Today's Actions, monthly dues, recent assigned files and performance graph; due/overdue reminders appear as bottom-right toasts/notifications. My Profile uses Profile and Monthly Dues tabs and has no Total Dues Paid summary.
- Password pilot rule: 4–12 letters, numbers or symbols; configurable; **needs security review before public production use**.
- Account/workspace access rules in `company/permissions.py`: region/office scope can narrow but never widen assigned file access. Company Settings UI is currently hidden behind `PORTAL_SHOW_COMPANY_SETTINGS=false`.

## Files, conditions and contacts — approved and implemented

- Immutable unique file number; admin may enter a custom number on creation (normalized, validated) or blank auto-allocates `CBE-000001`. Agent drafts remain unnumbered until the office assigns a number during review. Number cannot be changed after assignment.
- Conditional Buyer/Seller/Dual fields; changing representation must not erase saved dates/financial data.
- Admin file list search/status/deal-type/date-range filters; agent list scoped to assigned files. Duplicate normalized property address warning requires explicit confirmation for both admin and agent; docket/API duplicate checking deferred.
- **Void/Cancelled/reactivation:** office-only Void/Cancel with required reason/audit. Void blocked by trust/commission/cap history; hidden from normal views/reports/agents; admin Voided Files archive. Cancelled remains in Files/trust reports, read-only for agents, uses Return Trust to return funds. Brokers/Administrators can reactivate Void/Cancelled to Pending, preserving the same record/history. Agents can void only their own unsubmitted drafts and see their own Voided Files view.
- Agent-created drafts workflow: create/edit/delete draft, submit → Need Review, corrections requested → editable/resubmit, admin approval changes review status only. `AgentFileAction` immutable snapshots survive draft deletion. Append-only review conversation (`FileReviewComment`) supports messages/corrections/replies/resolution. Combined **Review & Finalize for Billing** action exists for submitted files in Pending status and leaves legacy endpoints for compatibility.
- **CRM deletion (Dec 28 clarification)** — Delete Contact replaces the CRM Void action. The owning agent must confirm permanent loss of their private data. Block deletion until every linked file is fully closed, including links through the shared file contact. Keep the file contact snapshots and office records. Existing archived CRM history and the separate Void File workflow remain unchanged.
- **Closing (Dec 28 clarification)** — Close Today requires bank clearance on all outstanding posted Trust entries in addition to the existing completion checks. Void entries and both sides of a reversal are excluded.
- **Chequing receipts (Dec 28 clarification)** — Click the receipt in Buyer commission receivable to edit the amount, received date/time and applicable cheque/deposit dates, or confirm deletion. Additional entries use Record buyer commission. Only the office can change these receipts, before payout and closing. Corrections retain the original for audit and update active collection totals without posting anything to trust.
- **Video 5** — Agent chat is shared between the office and assigned agents on both office-created and agent-created files. New office messages and correction requests notify active assigned agents. Agent replies notify active administrators and brokers in the bell. The preview shows the property, sender, time and message. Opening the chat clears unread alerts for that person only. Only the existing review actions can resolve an issue. Payout holds retain their separate Check Docket alert.
- Office email alerts go individually to verified assigned agents after the message is saved. The email links to the conversation through sign-in and omits the message text and property address. Replies notify the office in the portal only.
- Authors can delete their own Agent chat messages and internal notes. The portal removes the message from the conversation, unread notifications and printouts while preserving the office audit history. Open correction requests must be addressed first. An email already sent cannot be recalled.
- Agents can delete individual private CRM notes, including the original contact note, on their own active contacts. The Activity tab groups completed interactions, scheduled follow-ups, feedback and reminders with edit, complete, reopen and postpone actions.
- Contacts are optional on agent drafts. Search the agent's private CRM by name, email or phone. **Add** selects an exact match or saves a new name immediately, even when similar names appear. Leaving the field with an unmatched name also adds it automatically. Saving the draft attaches the selected buyers and sellers. Removing a selection or cancelling the draft keeps the CRM record. File snapshots stay separate.
- **Internal notes** are office-only. Record missing documents and completion as separate dated notes on the file. General, Needs attention and Urgent priorities and the printable history are preserved. Internal notes never create shared chat alerts or emails.
- Conditions: category date fields plus multiple `FileCondition` rows (lawyer, mortgage, inspection, other with required custom label), deadline, actual removal date, notes, audit. Actual removal is required before Finalized/Sold.
- Contacts: reusable address book with roles on `FileContact`, snapshots; manual roles plus auto office roles (not offered in manual picker). Agents add contacts to assigned files and can link only contacts already attached to assigned files or create shared contacts; agents cannot edit existing contacts. Edit scope defaults to this-file-only; explicit choice updates address-book copy. File dates/CRM private notes are not copied to shared office contacts; a linked primary CRM contact exposes only name/role.

## Billing and commission — approved and implemented

- Buyer/Seller sides, commission `%` or `$` (percentage first for empty entries), direct single-side editing from Billing, server-calculated 5% GST and total. Dollar entries normalized to cents. Percentage base configured in `BusinessConfig` (broker-confirmed default Sale Price; migration `core.0003` seeded policies and `posting_enabled=True`).
- One combined Office Breakdown per represented agent: plan Fixed or Split; the percentage split and annual cap contribution use commission before GST. GST on the split is kept separate. Existing historical postings, after-cap fees and prorating at the cap retain their treatment; monthly due deduction admin-only with comment/audit; split waiver admin-only with reason/audit (pauses automatic cap posting pending confirmation).
- AgentCommissionRecord upserted per file/agent on finalization/billing save; re-save does not double count. Draft preview/save does not post a cap charge. Agent payout projection and reports are service-owned.
- Commission cap specification implemented end to end in opt-in mode (`BusinessConfig.cap_trigger_mode == 'condition_or_offer'`): effective-dated plan periods, Jan–Dec cap, pre-GST cap calculation, capping deal `max(remaining, fee)`, GST per line, positions/ledger/obligations/credits/invoices, readiness/activation/reconciliation/import commands. **Live mode is not activated by migration and is currently `unconfirmed` on the live server as observed during handover.**
- Legacy cap/posting stays compatible when unconfirmed/billing_push; no silent fallback between modes.
- Buyer Resale commission is collected directly into brokerage chequing through `NonTrustReceipt(source='buyer_commission')`, never trust. Buyer New Home builder commission is received in trust as Builder-classified `TrustBalancePayment` and cleared to chequing; regular deposits are not builder commission.

## Trust and payouts — approved and implemented (with pending legal/accounting rules)

- Admin-only Trust tab and reports. Current Trust is recorded dated credits minus debits, not a bank balance. Entries count only with date and non-zero amount; negative adjustments need a reason and display as debit. New posted debit cannot take balance below zero; existing negative balances preserved/flagged.
- Cheque dates stored separately on deposits, balances, outside-brokerage records, payouts and monthly dues payments. Deposit/balance methods per workflow; buyer resale allows Cheque, Bank Draft, E-transfer; 10 MB PDF/JPG/PNG trust uploads.
- Trust Ledger by Trade supports From/To range with opening/closing balances; reconciles with Trial Balance as of date including dormant opening balances. Both exclude Void and include Cancelled. Reports read the same `trust_transactions` source.
- Commission payout workflow:
  - Seller/Dual resale and new-home builder settlement; Buyer Resale has its separate listing-brokerage deposit-transfer path and buyer-commission chequing path.
  - Expected total compares to Current Trust exactly before start: shortfall locks; excess locks ordinary payout and may offer admin-confirmed seller/builder lawyer payment; match requires explicit **Begin Payout**.
  - `CommissionPayoutState` snapshot; outside brokerage paid first, then brokerage account transfer; partial payments within balance/limits; changes after start flag review; recalculation rules enforced.
  - Borrower/New Home "Clear Your Trust Account" (Billing tab) records actual trust-to-chequing transfer of eligible cleared builder commission; destination is fixed `Coldwell Banker Elite Realty`; regular deposits protected.
  - Trust payouts are never agent payouts; direct-trust `agent_payout` is rejected for new entries. Historical rows remain readable.
- Agent payouts:
  - Recorded from brokerage chequing through Payout Push; immutable `AgentPayout` (+ signed correction adjustments), idempotent key, no future date.
  - Requires collection/transfer prerequisites, current signed payout preview token (15-minute default), and **Broker Review Done** tied to a fingerprint of current payout figures; ordinary admins cannot set Broker approval.
  - Sample cheque voucher HTML/PDF is watermarked SAMPLE and records no payment. **Physical cheque stock/layout approval is pending.**
- Strict expanded trust workflow services (`transactions/trust_workflow.py`) implement cleared-funds gates, deadlines, holidays, period locks, reconciliation records, reversals/NSF, year-end exports, migration review, etc. The expanded reversal UI is gated by `BusinessConfig.trust_reviewed_workflow_enabled` default `false` pending accountant/lawyer review. Core safety controls remain enforced.
- **Payload** is a broker-only manual queue. Use Push to Payload on eligible, reviewed files. Search by file number, address or agent and filter by queue date and Paid or Not paid. Send to Payload reviews one or more selected files. Completed records confirmed manual payments for all agents on each file. Cheque previews are agent-specific samples. External payments remain deferred.

## Reports, CRM, reminders and Google — approved and implemented

- Admin reports: Trust Ledger by Trade, Trial Balance + print, expanded Trust Compliance workspace (journals/outstanding/late/stale/year-end/migration/reconciliation), Agent Volume Report + PDF; agent self-report GST/upcoming commission/period.
- Private CRM: per-agent contacts (lifecycle status Database/Lead/Customer/Closed/Cancelled, A–D levels independent, role tags, anniversaries, notes), leads (legacy preserved/flagged), activities, recurring Lead reminders with append-only occurrence actions, open-house logs, reviewed Google Contacts import (`CrmImportBatch`/`CrmImportRow`, import/merge-blank/skip, fill blanks only, no background sync), quick completed activity, Create File shortcut from eligible CRM contact with authorized prefill. Admin CRM summary aggregate-only using lead creation date.
- Reminders: agent DOB/date joined/MSC admin-only; contact birthdays; home purchase anniversaries derived from Buyer/Dual possession date + buyer contacts; separate client/file follow-up cards; six-month/one-year/yearly home options; inactivity preference; `ReminderAction`/`ReminderDispatch`; daily command.
- Google: per-agent OAuth, encrypted tokens at rest; Calendar read-only by default; limited explicit confirmed `.ics`/optional Google event actions; Contacts import review batch; no two-way sync, background sync or contact overwrite.
- Hidden sections: workspace tabs (Tasks/Documents/People), Company Settings, Task Templates controlled by `PORTAL_SHOW_*` flags default false. E-Signatures demo/signing/certificates removed permanently.

## Later approved removals / simplifications

Do not reintroduce these into the ordinary UI:

- Add File commission-party entry, Deal Sheet Parties section, duplicate buyer/seller/lawyer entry blocks.
- Receipt-copy delivery / offeror/offeree copy fields and UI.
- Ordinary Reverse/NSF forms and related copy (audited correction/reversal endpoints and historical fields remain for compatibility and are gated where applicable).
- Ordinary Migrated/Historical checkbox.
- E-Signatures app, signer links, certificates and signing tab.
- Buyer Resale seller-side panels and generic trust panels that do not apply; buyer trust payer/contact dropdown suggestions and extra supporting-proof upload fields. (Stored historical fields remain readable.)

## Pending confirmation / unresolved business rules

These are explicitly not guessed; confirm before changing calculations or production workflows:

1. **Commission cap activation and date basis** — live `cap_trigger_mode=unconfirmed`; confirm condition-removal/offer-accepted vs billing-push precedence, plan-change boundaries/backdating, multiple changes, rounding/minimums, collection/invoice rules, and legacy-vs-spec migration mapping.
2. **Agent GST / period report "paid/closed" definition** — current closed rows use Sold/Close Date provisionally; forecast uses possession date; posted payout rows use actual payout date provisionally. Confirm inclusion rule and controlling date.
3. **Co-agent allocation final rule** — percentage vs fixed controlling rule, GST allocation rounding, partial allocations, volume/unit sharing (current equal/provisional rules need confirmation).
4. **Split waiver treatment** — current code sets office split to zero, leaves GST unchanged and pauses automatic cap posting; confirm GST remittance and cap contribution.
5. **Completion prerequisites / office collection proof** — current explicit blocker list is an implementation assumption; confirm with client/accountant.
6. **Trust legal/accounting rules** — deposit deadline exceptions, permitted payout purposes/conditions, refund authority/payee especially after firm sale, insufficient commission/other-brokerage agreement, NSF/shortfall handling, interest, disputed funds, cutover/historical migration approval, expanded reversal UI approval. Manitoba holiday source/dates and observed-date maintenance need confirmation.
7. **Buyer Resale deposit forwarding deadline** — acceptance date drives a next-business-day listing-transfer deadline calculation and holiday calendar, but the exact legal rule/recipient circumstances should be confirmed and reviewed.
8. **Physical cheque voucher layout** — sample-only until stock dimensions/alignment are approved.
9. **Office dues handwritten setup / negative amount meaning** — pending client example and whether negative is payment/credit/adjustment.
10. **Docket integration and duplicate-address API check** — deferred until API exists.
11. **CRM legacy Active/Pending mapping and admin summary date basis** — legacy lead rows flagged; aggregate summary uses lead creation date pending confirmation if status-change date preferred.
12. **Agent income goal / dashboard "commission earned" definition** — uses recorded agent commission on approved Sold files by Close Date; explicitly provisional pending client confirmation.
13. **Shared-contact edit default and workspace automatic access** — current this-file-only default and narrowing-only scope rules need broker confirmation; workspace tabs/flags remain off.
14. **Email/Google live readiness** — SMTP/OAuth credentials and real consent/email delivery were not live-verified during handover.
15. **External Payload integration and automatic payment** — explicitly deferred.

## Explicitly deferred / out of scope

- External Payload integration, batch and automatic payment sending.
- Bank transfers, actual cheque printing/issuance, QuickBooks live sync/bank feeds, e-signatures, Docket API, SMS, push notifications.
- CSV/Excel/Google Sheets import parsers beyond the existing review-batch source field.
- Automatic/two-way Google Calendar sync, background contact sync, invites/notifications to contacts.
- Company-wide access widening beyond assigned files; no new modules/unsolicited features.
