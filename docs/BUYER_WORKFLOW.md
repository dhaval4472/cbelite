# Buyer Workflow

This document describes the buyer-facing transaction workflows implemented after the Video 1 and Video 2 corrections. The central workflow selector is `transactions.services.transaction_workflow()`, which uses **both** representation and `deal_type`; do not infer financial behaviour from representation alone.

## Workflow matrix

| Representation | Deal type key | Internal workflow | Trust payout settlement | Buyer-commission collection |
|---|---|---|---|---|
| Buyer | `resale` | `buyer_resale` | Not a commission-settlement file; uses buyer deposit-transfer/refund path | Non-trust receipts into brokerage chequing (`buyer_commission`) |
| Buyer | `new_home` | `buyer_new_home` | Builder commission settlement in trust, then Clear Your Trust Account | Builder-classified Balance entries in trust |
| Buyer | `shay_homes` | `buyer_shay_restricted` | Restricted: no trust payouts or agent payout push | Not supported for agent payout push |
| Seller | `resale`, `new_home`, `shay_homes` | `seller_resale`, `seller_new_home`, `shay_seller` | Resale/new-home commission settlement where applicable | N/A |
| Dual | `resale`, `new_home`, `shay_homes` | `dual_resale`, `dual_new_home`, `shay_dual` | Resale/new-home commission settlement where applicable | N/A |

Deal types are admin/broker-managed `DealType` records with stable keys (`resale`, `new_home`, `shay_homes` seeded by migration `transactions.0037_seed_default_deal_types`); editing the visible label does not change historical workflow behaviour. Legacy/migrated New Home files may still be flagged (`deal_type_review_flagged`) for office confirmation.

## 1. Deal-sheet-first file creation

### Admin/office creation (`/files/add/`, `transactions.views.file_create`)

The admin form is a connected deal sheet. Before a new file is accepted it requires the core usable deal-sheet data:

- address;
- representation and assigned agent(s);
- explicit **Multiple Offers?** answer (`yes`/`no`, not blank);
- explicit **Conditions?** answer (`yes`/`no`) with at least one condition row when Yes and no rows when No.

MLS number, sale price, possession date and offer acceptance date may be blank at creation. A supplied sale price must be positive. Later billing and transfer checks still apply.

The office saves the approved file, assignments, automatic office contacts, conditions, trust profile and any supplied opening deposit. The office enters transaction parties once in Contacts and commission once in Billing after finalization. Removed party and commission inputs in legacy creation requests are ignored. Creating a file initializes empty Billing sides without posting commission, cap charges or payouts.

Existing files with a matching normalized address show a duplicate warning that requires explicit confirmation. Admin sees matching file links; agent gets a generic warning without unrelated file details. Docket/API duplicate lookup is deferred.

### Agent draft creation (`/my-files/add/`, `transactions.views.agent_file_create`)

Agents create an unnumbered **Draft** assigned to themselves and can save incomplete drafts (unlike admin creation, required deal-sheet/draft fields may be filled later before submission). The draft:

- is not in the main admin Files list or overview;
- can be edited and deleted by its creator before submission;
- can link multiple buyers and sellers from the creator's private CRM. The first selection is primary. An unmatched name is saved to the CRM on leaving the search field. The server rejects another agent's contacts.
- can save conditions and add contacts within the assigned-file rules;
- when submitted, becomes **Need Review** (`under_review`), read-only, and cannot be deleted by the agent. The admin **Agent-Created Files** queue receives it. Approval changes only `review_status` and may assign an official file number.

Admin review conversation (`FileReviewComment`) supports append-only messages, correction requests, replies, resolution and resubmission. A combined **Review & Finalize for Billing** action approves and finalizes a submitted Pending file atomically; legacy review/finalize endpoints remain for compatibility.

## 2. Conditions and status gates

- Legacy date fields (`condition_removal_date`, `mortgage_condition_date`, `inspection_condition_date`, `lawyer_condition_date`, `other_condition_date`, `other_condition_text`) are preserved; new `FileCondition` rows support multiple conditions including multiple same-type rows and custom Other label.
- `FileCondition.actual_removal_date` is a separate field from the deadline. A scheduled deadline alone never counts as removal.
- Finalizing to **Finalized** (`active`) or marking **Sold**, and creating a file directly as Finalized/Sold, are rejected while any condition row lacks an actual removal date (`transactions.services.unresolved_file_conditions`, `file_finalization_blockers`, `change_file_status`, and form validation). An admin must record the actual removal date first.
- The single actual offer acceptance date is stored on `TrustFileProfile.acceptance_date`; saving through the file form or `/files/<pk>/acceptance-date/` updates it once and is shared by Details/Trust/deadline logic. The offer-written `offer_date` is not treated as acceptance for cap-spec qualifying dates.
- Clicking Sold is manual; there is no automatic background status transition. A Sold file locks billing terms as history but keeps collection actions open until buyer commission collection is complete (`billing.services.financial_action_state`).

## 3. Billing for buyer files

- Buyer side is a represented side. Buyer-only Resale does not require a Seller-side entry; an empty Seller side is treated as zero and hidden in the simplified buyer billing UI. Buyer New Home likewise does not require the opposite side, and includes an opposite-brokerage amount only when a positive saved draft commission genuinely exists for it (outside-brokerage share).
- GST is 5% (`GST_RATE`), calculated server-side in `billing.services.calculate_side_values`; totals are integer cents. Percentage mode uses `BusinessConfig.percentage_base_mode` (broker-confirmed default Sale Price) and requires sale price.
- Buyer Resale expected buyer-side commission collection is the represented buyer side total including GST (not the optional opposite side).
- On the Billing tab, an administrator can double-click the entered commission row or use its pencil to edit just that side. Both entry paths use the Billing form and server calculations. Blank commissions start in percentage mode. Saved dollar values retain their mode.

In the simplified buyer UI:
  - Billing terms can be edited only while the file is Finalized (`active`) and not completed/locked; Sold keeps collection open but refuses billing-term changes/waiver removals.
  - Buyer Resale shows **Record buyer commission** on Billing and opens the Trust commission receipt flow in the Trust tab (`?tab=trust&commission=1`).
  - Buyer New Home shows **Clear your trust account** on Billing once eligible cleared builder commission exists.

## 4. Buyer Resale — deposits, transfers and direct commission collection

Buyer Resale uses a simplified Trust interface without seller-side Outside Brokerage/Pay Agent panels. Trust remains admin-only.

### Deposits

- Buyer Resale trust deposits accept only **Cheque**, **Bank Draft** or **E-transfer**; server rejects legacy wire/money-order methods for new buyer deposits.
- Forms show blank plain-text payer and received-from inputs (no contact dropdown suggestions), one cheque/proof upload field (PDF/JPG/PNG up to 10 MB) and specific field errors for amount, payer, date, upload size/type and late deposit.
- A deposit requires a date received; `date_deposited` is the date it counts towards Current Trust (per existing trust ledger rule). Late deposits require an explanatory note.
- Buyer trust deposits can be subject to the `BusinessConfig.buyer_trust_deposit_start_date` activation gate when set; leave blank only if buyer trust deposits are not activated.
- The private original is available beside the receipt. HTML and PDF receipts omit the recording administrator. Internal attribution remains available for audit. With JavaScript enabled, a validation error keeps the selected cheque in the open form.
- Entering **Date deposited** confirms receipt for new opening deposits, additional deposits and balance receipts. The portal uses that date for `date_cleared` unless a separate clearance date is supplied. Corrections retain any existing clearance date. Undated or planned receipts stay pending. Existing posted records are unchanged. Outgoing cheque confirmation remains separate.
- Admins and brokers can edit the full deposit, including dates and proof. A posted correction preserves the original receipt and offsets it before recording the replacement. Clearing the deposit date returns the replacement to pending. Attaching a missing copy alone leaves the ledger unchanged.

### Deposit transfer to listing brokerage or seller lawyer

- Only eligible Buyer Resale files have the listing-transfer path (`listing_brokerage_transfer_applies`).
- Before transferring a buyer deposit, the admin must record the offer **acceptance date** (future dates rejected). The file stores a calculated next-business-day listing transfer deadline using `deposit_deadline()` and the confirmed `BusinessHoliday` calendar, with corrected-date support and audit.
- The recipient must be an authorized listing brokerage or seller's lawyer from the file's contacts; if missing, the UI asks for the appropriate contact. The server validates the payee against current file contact snapshots and rejects outdated recipient details.
- The transfer amount cannot exceed cleared/remaining transferable buyer deposit; an over-amount or repeated submission must not create a second debit. `trust_workflow.validate_trust_payout_fields` and `buyer_deposit_transfer_figures` enforce the limits.
- Only `listing_brokerage` and `seller_lawyer` (plus `deposit_refund`/`trust_return` when justified) are allowed payout purposes on Buyer Resale; general other-brokerage/brokerage-account transfer purposes are refused.
- `Return Trust` (`trust_return`) is the Cancelled-file path for returning remaining trust; normal refund eligibility and source allocation rules apply. Buyer Resale uses `deposit_refund` for authorized deposit refunds.
- Exact legal deadline/refund rules remain subject to client/accountant/lawyer confirmation (see `docs/CLIENT_REQUIREMENTS.md`).

### Buyer commission collected directly into chequing

Buyer-side commission for Buyer Resale is **never** posted as a trust credit/debit. It is recorded as a `NonTrustReceipt`:

- Admin records partial or full receipts with source **`buyer_commission`** (separately from `other`, which is visible history only and never satisfies commission collection).
- `transactions.services.buyer_commission_collection_summary()` is authoritative:
  - expected = represented buyer-side total including GST;
  - eligible received = active posted `buyer_commission` receipts;
  - outstanding = expected − eligible received;
  - collection date = date cumulative eligible receipts first reach expected;
  - status examples: `Commission not entered yet.`, `Commission collection outstanding`, `Commission collection incomplete`, `Commission collected into chequing`.
- Recording these receipts never changes Current Trust or trust reports.
- The agent file view shows payment progress wording based on these receipts (`Commission not yet received by the brokerage`, partial, `Brokerage has received your commission`, then `Payout recorded` after an `AgentPayout` exists) without exposing trust history.

## 5. Buyer New Home — builder commission settlement and Clear Your Trust Account

- Buyer New Home uses the `buyer_new_home` workflow. Billing buyer side is represented; opposite side is optional unless a positive outside amount exists.
- Regular trust deposits (e.g. buyer deposits) are **not** builder commission income. Only active posted positive `TrustBalancePayment` rows explicitly classified `source_type='builder'` count as builder commission received.
- `transactions.services.buyer_new_home_commission_figures()` calculates:
  - builder commission received (net of excess returned);
  - builder cleared vs pending clearance (`date_cleared`);
  - transferred to chequing (posted `brokerage_account` trust payouts);
  - eligible commission remaining and eligible cleared remaining, limited by expected commission less required outside-brokerage share;
  - outstanding/excess commission vs expected.
- Billing and Trust label the route **Builder Commission Settlement** (not resale listing transfer).
- The admin Billing tab exposes **Clear your trust account** when the file is active, Current Trust is positive, and cleared eligible builder commission is available after prerequisites:
  - Billing complete;
  - no trust hold/shortfall or stale payout state;
  - builder commission received matches expected or no excess; if excess, resolve the authorized excess return in Trust first;
  - outside-brokerage share paid first if required;
  - no pending uncleared builder funds.
- `POST /files/<pk>/billing/clear-trust/` records a posted `TrustPayout(payment_type='brokerage_account')` to the brokerage destination `Coldwell Banker Elite Realty` for an actual admin-entered amount up to eligible cleared funds, with date paid, method, reference, optional scan/notes. It starts `CommissionPayoutState` if not already started. It records the transfer only; no bank instruction is sent.
- As with Seller/Dual settlement, outside-brokerage payment (if applicable) must be recorded first; partial transfers are permitted within limits. Regular deposits remain protected.
- After the required trust-to-chequing transfer is complete, the agent payout proceeds through **Payout Push** with Broker Review approval and signed preview confirmation. Buyer New Home is one of the workflows supporting Payout Push after trust clearance.

## 6. Buyer-only Shay Homes restriction

`buyer_shay_restricted` is explicitly restricted in the financial services:

- trust payouts are refused;
- agent payout push prerequisite returns a blocker that Buyer-only Shay Homes files are restricted and do not support agent payout pushes;
- trust profile may flag builder-held initial deposit for Shay seller/dual flows, but buyer-only Shay handling is not an equivalent settlement workflow.

Confirm client expectations before extending this workflow.

## 7. Payout Push, Broker Review and completion gates

All agent payouts (buyer and non-buyer workflows that support Payout Push) are recorded from **brokerage chequing**, never as trust debits:

1. Billing, collection/transfer prerequisites and cap reconciliation must be satisfied (`transactions.operations.payout_collection_prerequisites`).
   - Buyer Resale requires commission collected into chequing via eligible `buyer_commission` receipts.
   - Buyer New Home requires trust settlement started, outside share paid if required, and required brokerage commission transferred to chequing.
2. **Broker Review Done** must be set by an active Broker using the exact current payout figures. `PayoutBrokerApproval` stores a fingerprint; any figure change makes it stale and blocks payout until re-approved.
3. The payout preview must be confirmed with a current signed `preview_token` bound to admin, file, snapshot and expiry (default 15 minutes). Stale/invalid/wrong-admin tokens are rejected inside the posting transaction; identical retries return the existing receipt, conflicting date/method/reference requires an audited correction.
4. Payout records are immutable `AgentPayout` rows; corrections are separate signed adjustment rows, never edits/deletes. Persistent `AgentPayoutNotification` records notify the agent in the portal without updating scripts or sending external messages.
5. **Sample cheque voucher** selection/HTML/PDF is available for posted payouts; output is watermarked `SAMPLE — NOT A NEGOTIABLE CHEQUE` and records no payment. Physical stock/layout remains unconfirmed.
6. The file completion checklist (`file_completion_blockers`) requires approval/review, Finalized/Sold status, complete Billing, zero trust balance, no trust hold/NSF shortfall, outside share paid, posted payouts / cap receipts as appropriate, office collection proof (eligible buyer commission receipt or posted trust transfer/return), and no unresolved correction requests. Completion is locked until reopened with an audited reason. Current prerequisites are an implementation assumption pending client confirmation.

## 8. Notifications and agent-visible status

- Buyer/WIN file views hide trust tabs, trust balances, receiver/outgoing details and Internal Comments/commission notes from agents. The server strips office-only context and rejects agent POSTs.
- Agents see their own commission collection/payout progress and expected payment status on their assigned file and notifications; they never see office trust history or private notes.
- Persistent notifications for commission received/payout recorded appear in the portal notification drawer/Toasts. Email/SMTP delivery is not verified live.

## 9. Verification and unresolved items

- Targeted automated tests exist for the buyer workflow in `tests/test_video2_buyer_workflow.py`, `tests/test_fix_round_2026_12_22.py`, `tests/test_fix_round_2026_12_22_financial.py`, `tests/test_fix_round_2026_12_23.py`, `tests/test_fix_round_2026_12_24_trust_forms.py`, `tests/test_trust_six_fixes.py`, and related trust suites. They run against isolated test databases; the full suite was not rerun for this documentation handover.
- Before production reliance, manually review with the client/accountant/lawyer: buyer deposit forwarding deadline/recipient rules, trust activation date, legal refund/excess treatment, completion proof checklist, physical cheque layout, and live SMTP/browser behavior.
- Representative live records observed read-only during handover: `CBE-000009` (PK 34, active buyer/resale), `CBE-000011` (PK 36, active buyer/new_home), `CBE-000012` (PK 38, active buyer/resale). Do not modify or delete them.
