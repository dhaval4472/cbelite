# Financial Rules

This document consolidates the authoritative financial behaviour implemented in service modules at commit `4e420f2`. It does not replace accountant/lawyer confirmation of unresolved rules. Never move authoritative money logic into templates, JavaScript, form `clean()` methods or ad-hoc queryset updates.

## 1. Core money and persistence rules

- **Integer cents** (`*_cents` BigInteger fields) for all stored money. Inputs/percentages use `Decimal`; conversion and formatting live in `core/money.py` (`to_cents`, `from_cents`, `round_money`, `apply_percentage`, `format_cad_cents`).
- Rounding is `ROUND_HALF_UP` to 2 decimals (documented implementation choice; accountant confirmation pending). Never use float arithmetic or Python `round()` for money.
- GST default is 5% (`GST_RATE = Decimal('0.05')` in `billing/services.py`; `BusinessConfig.gst_rate` default `0.0500` for configurable cap-spec calculations). GST is computed on the commission amount (per side in billing; per rounded line in cap-spec mode).
- SQLite runs in `IMMEDIATE` transaction mode with timeout 20. `select_for_update()` is not a row lock on SQLite; services use `transaction.atomic()`, DB constraints, unique idempotency keys and atomic conditional `UPDATE` statements to prevent duplicates/overshoot.
- Draft saves, previews, GETs and repeated reads must never post cap charges, trust debits, payouts, commission collection or obligations.
- **Posted financial rows are immutable**: `TrustDeposit`, `TrustBalancePayment`, `TrustPayout`, `NonTrustReceipt`, `AgentPayout`, cap ledger entries and similar records reject edits/deletes of financial fields. Corrections are new audited reversal/adjustment entries; never overwrite/deleting history.
- `core.models.AuditLog` is used for important changes; never include passwords/tokens/secrets or unnecessary private CRM content.

## 2. Policy gates (`BusinessConfig`)

`core.models.BusinessConfig` is a singleton (pk=1) with explicit policy fields:

- `percentage_base_mode` (`sale_price` default or `manual`)
- `agent_split_meaning` (`deduction` default or `retained`)
- `gst_in_payable` (`included` default or `excluded`)
- `side_applicability` (`both` default; buyer/seller choices)
- `cap_reset_policy` (`calendar_year` default or `joining_anniversary`)
- `cap_crossing_policy` (`prorated` default or `flat_fee`)
- `dual_transaction_count` (`one` default or `two`)
- `posting_enabled`, `gst_rate`, `trust_reviewed_workflow_enabled`, `buyer_trust_deposit_start_date`, `trust_stale_days`, `trust_reconciliation_evidence_required`, `cap_trigger_mode`, `cap_collection_policy_enabled`, `cap_collection_due_days`, `rounding_policy`.

Migration `core.0003_broker_confirmed_defaults_and_finalized_label` seeded broker-confirmed defaults and `posting_enabled=True`. The code still enforces `BusinessConfig.finalisation_available` (`policies_configured and posting_enabled`) in financial posting services (`billing.services.post_cap_contribution`, payout preview/push, cap-spec posting); do not bypass it or add a UI path that circumvents it. At handover, the live server's `cap_trigger_mode` was observed as `unconfirmed`; the live full policy row was not altered.

- `cap_trigger_mode = 'condition_or_offer'` activates the canonical commission-cap specification engine.
- `cap_trigger_mode = 'unconfirmed'` (default) or `'billing_push'` keeps legacy compatibility and never silently drives a new-mode settlement.
- `trust_reviewed_workflow_enabled` defaults `False`; core trust safety controls always run regardless of this flag.

## 3. Billing calculations (`billing/services.py`)

### Side calculation

`calculate_side_values(side, transaction_file)` is the authoritative side calculation (no side effects):

- Mode `$`: commission = rounded entered amount.
- Mode `%`: commission = percentage of the configured base. `percentage_base_mode` must be configured; `sale_price` uses `TransactionFile.sale_price_cents`, `manual` uses `BillingSide.percentage_base_cents`. Missing base/amount yields an explicit incomplete state, never an invented amount.
- `fixed_commission_result()`: GST = `commission × 5%` rounded; total = commission + GST. Commission/total stored in cents on `BillingSide`; draft calculation state is `empty`, `incomplete` or `draft`.

`ensure_billing_sides()` creates buyer/seller rows as needed. `billing_sides_summary()` returns saved sides and represented/outside context.

### Represented sides and totals

- `represented_sides()`: Buyer → `{buyer}`, Seller → `{seller}`, Dual → `{buyer, seller}`.
- **Buyer Resale** does not require opposite Seller side (`buyer_resale_seller_optional`); empty Seller side is treated as optional zero, but an explicitly entered non-zero Seller-side commission is still included where relevant.
- **New Home** workflows (`deal_type == 'new_home'`) treat unrepresented opposite sides as optional; a positive saved opposite-side commission is included as applicable outside-brokerage amount.
- Seller/Dual/Shay retain established both-sides calculation.
- `billing_totals_summary()` sums only calculated sides, flags `incomplete_sides`, and calculates commission/GST/total. Deposit/balance rows apply to Seller/Dual only in this summary; a Buyer file's stored legacy deposit is ignored/hidden in this total.
- `billing_completion_messages()` names missing represented sides and outside-side amounts (`$0` is an explicit "no outside brokerage payable"; missing is not `$0`).

### Office breakdown and commission records

- Office breakdown cards are per represented agent (`office_breakdown_summary`/`office_breakdowns`), covering that agent's represented side(s) (Buyer, Seller, or merged both for Dual same/co-agent allocations).
- Fixed plans charge a fee per file. New split postings use the represented commission before GST and only the percentage charge counts toward the annual cap. For example, $100 at 13.5% uses $13.50 of a $10,000 cap and leaves $9,986.50 if the opening usage was zero. The GST on the office split is separate. Older inclusive postings retain their saved basis. In cap-spec mode the breakdown is a read-only forecast from `agents/cap_engine.py` (actual charge settles on Payout Push or collapse).
- Legacy Billing records the opening cap balance in `FileCapPosting.cap_before_cents` when it posts the charge. Billing and payout calculations use that opening position so reaching the cap does not trigger the after-cap fee on the same file. For older rows without a snapshot the portal subtracts this and subsequent file postings from the effective balance, floored at zero. This cannot reconstruct prior resets or unrelated manual adjustments. Review older files with those changes before relying on historical projections. Existing posted payouts and cap entries are unchanged.
- Legacy cap preview:
  - accumulated cap tracks brokerage percentage charges, not sale value, total commission or transaction count;
  - below/at cap: percentage charge applies; crossing file is prorated to remaining cap plus the after-cap fee; after cap: flat after-cap fee per file;
  - fixed plans do not post a percentage cap charge; the `FileCapPosting` row is created with zero as appropriate;
  - split waiver (admin-only, reason required, audited) zeroes that represented side charge in preview and pauses automatic cap posting pending GST/cap confirmation; it does not change GST or other files/plans.
- `refresh_file_commission()` upserts one `AgentCommissionRecord` per file+agent (replaces, never appends), storing plan/calculation snapshots. Re-saving Billing does not double count. `reconcile_agent_commissions()` backfills complete Finalized files on agent page load.
- Monthly due deduction (`billing.FileMonthlyDueDeduction`) is one per file+agent, amount + comment, cannot exceed final pay before deductions, and is included in `AgentCommissionRecord.deduction_cents`; admin-only CRUD audited.
- `AgentCommissionRecord` is the admin/agent-report source for saved commission; agents never see office split/payout controls for other agents.

### Sold / Completed lock

`financial_action_state()` is the single source for UI and server checks:

- `billing_terms_open` only when status is Finalized (`active`) and not completed/locked;
- Sold files keep collection actions open until collection is complete; Billing term edits/waiver removals are refused on Sold files;
- Void/Cancelled/Completed files lock financial changes (Cancelled keeps only allowed trust return; Completed requires reopen with reason first);
- `billing_is_draft_state()` only labels Billing as draft before any real commission receipt/payout is recorded.

## 4. Commission cap: legacy vs canonical specification

### Legacy mode (default/unconfirmed/billing_push)

- `AgentProfile` stores `plan` (fixed/split), split percentage, annual cap, after-cap fee, accumulated cap/period start. `CommissionPlanHistory` is effective-dated and preserves historical terms (`agents/services.py`).
- On file finalization or Billing save, `apply_file_cap_charge()` computes each represented agent's contribution and calls `post_cap_contribution()`:
  - unique idempotency key `file-cap-<file_pk>-<agent_pk>`;
  - atomic conditional `UPDATE` ensures accumulated cap cannot overshoot;
  - creates `CapContribution` and `FileCapPosting`;
  - `TransactionFile.cap_posting_done` is true only when every represented agent has posted.
- Legacy history (`CapContribution`, `FileCapPosting`, `AgentCommissionRecord`, `CommissionPlanHistory`) is never rewritten by cap-spec activation.

### Canonical cap specification (opt-in `condition_or_offer`)

- Canonical implementation: `agents/cap_engine.py`, wired into Billing, Payout Push, statements/reports and readiness tools. Do not create a second parallel engine.
- Effective-dated `CapPlanPeriod` (Jan 1–Dec 31), fixed/split terms, GST rate, custom fees/caps. `change_plan()` starts a scheduled plan change on the first of the following month; overlaps/identical-term resets refused; new calendar year carries latest terms forward with fresh cap.
- Qualifying date: confirmed condition removal or confirmed `CapDealOverride.qualifying_date` (explicit override/acceptance) wins; deadline-only conditional files and unconditional files without confirmed offer-acceptance date block posting. `offer_date` (offer written) is never treated as acceptance by itself.
- Deal loader (`get_deal_share`, `load_cap_deals`) normalizes per-agent shares; same-agent dual sides aggregate into one fee/deal; co-agent shares require reconciled explicit allocations; opposite-brokerage sides excluded.
- `calculate_targets()` orders by qualifying date, creation time and stable key; collapsed deals have zero target/zero cap consumption; target at/above remaining is `max(remaining, fee)`; only portion toward cap consumes cap; GST computed per rounded line and never counts toward cap.
- `CapDealOverride` stores optional expected/actual pre-tax commission overrides (`0` is a known zero; blank unknown) and qualifying date/source, audited from Billing.
- `calculate_payout_adjustment()` reconciles target less posted ledger for payout deal and other deals with history in same agent-period; future uncharged deals are never deducted; line-level GST and full reversal handled.
- **Append-only ledger**: `CapLedgerEntry` is protected from ordinary saves/deletes/queryset updates/admin edits; stores deal key, source date, plan snapshot, calculation detail, settlement type, payout/obligation/reversal links, idempotency key, reason, actor/time.
- **Payout Push settlement** writes all participants' `AgentPayout` rows, signed cap ledger lines, invoices/credits, existing obligation applications and durable `CapPayoutReceipt` rows in one outer atomic transaction, re-validating inputs/preview/broker approval. Identical retries return existing receipts; conflicting retry requires audited correction.
- `CapObligation` records invoices/credits with pre-GST, GST, inclusive total, due date; `CapObligationSettlement` records partial/full settlement/reversal without re-assessing cap/GST. Optional collection policy (`cap_collection_policy_enabled`, default false) and due-list command are suggested/flagging only; no email/money movement.
- Readiness: `agents/readiness.py` / `manage.py check_commission_cap_readiness` is SELECT-only and reports activation blockers (mode, posting/policies, migrations, plan coverage/overlaps, missing qualifying dates, legacy mapping, collection differences). `activate_commission_cap_spec --confirm/--enable` refuses while blockers remain; `--disable` returns to unconfirmed without deleting history.
- Historical migration/opening mapping: `import_opening_cap_balance`, `reconcile_legacy_cap_records`, `LegacyCapReconciliation`; paired legacy CapContribution+FileCapPosting recognized once; non-financial dispositions possible; dry-run default; never modifies legacy rows.
- See `COMMISSION_CAP_IMPLEMENTATION.md` for detailed operator examples. Client/accountant confirmation of trigger/date/plan/rounding/collection rules remains pending (see `docs/CLIENT_REQUIREMENTS.md`).

## 5. Trust ledger rules

Trust models in `transactions/models.py`; strict services in `transactions/trust_workflow.py`; summaries/legacy calculations in `transactions/services.py`.

### Incoming entries and ledger

- `TrustDeposit` (deposits/adjustments) and `TrustBalancePayment` (balance entries/builder commission) count/are posted only when they have a date (`date_deposited`) and a non-zero amount. Entries without dates remain visible but "not counted yet".
- Negative amounts are allowed for administrator-entered adjustments; require a reason in notes and post as a debit (DR). Positive entries post as credit (CR).
- A **new** posted debit/negative adjustment/payout may not take Current Trust below zero (`validate_trust_credit_fields`, `validate_trust_payout_fields`, ledger timeline checks). A negative historical balance already in data is preserved, shown/flagged for review and never auto-corrected.
- Validation checks no future dates, date order (`date_received`, `date_deposited`, `date_cleared`, cheque date), locked accounting period (`TrustPeriodLock`), file profile status (`open`/`on_hold`/`closed`), cancelled/void/completed status, required reason/payer/reference/scan rules, late-deposit explanation, approved payment method and 10 MB PDF/JPG/PNG scan limits.
- Buyer Resale new deposits accept only Cheque/Bank Draft/E-transfer and may be gated by `BusinessConfig.buyer_trust_deposit_start_date`; wire/money order are rejected for new buyer deposits.
- `TrustDeposit.is_opening`/`sync_opening_trust_deposit` keeps the original file-creation trust amount as a dedicated opening deposit without rewriting posted history. Original single-record fields remain preserved.
- `trust_transactions()` is the single source for Current Trust, Trust History, Trust Ledger by Trade and Trial Balance. `trust_current_balance_cents()` computes dated credits minus dated debits as of date. Reports exclude Void and include Cancelled.

### Outgoing trust payments

`TrustPayout.payment_type` values include:
- `outside_brokerage`, `seller_lawyer`, `brokerage_account` (commission settlement);
- `listing_brokerage`, `deposit_refund`, `trust_return` (buyer/cancelled return paths);
- `nsf_reversal`, `correction_reversal` (credit reversals represented as payouts);
- `other` legacy/generic (new validation rejects unrestricted `other`; `agent_payout` is rejected for new entries).

Rules:
- Actual amount, paid-to, date paid are admin-entered; payout always posts a debit and is never derived from expected/saved commission or agent payout fields.
- Payout must be within current/cleared/remaining limits; new debit cannot take balance negative; payee/recipient authorization may be required (e.g. listing brokerage/seller lawyer/builder lawyer from file contacts).
- A clearance date may be added after the initial entry. Close Today requires all outstanding posted trust entries to have a clearance date. Voids and reversal pairs are excluded. Receipt-copy dates and scans remain optional. Posted dates cannot be overwritten. Posted entries/rows cannot be edited/deleted/cascade-deleted.
- `OutsideBrokeragePayment` metadata/cheque record never posts a direct debit; actual payment must be recorded as a typed `TrustPayout` through the workflow.
- Cancelled files allow only `trust_return`; Buyer Resale allows only deposit refund/listing transfer/seller lawyer/trust return paths; void/completed/cancelled restrictions enforced server-side.
- Strict expanded `trust_workflow` also enforces cleared-funds availability (`date_cleared`) before payouts/transfers, refund source allocation (`TrustRefundAllocation`), deadline/period lock, NSF/shortfall hold, reconciliation and evidence, year-end exports. The expanded reversal UI is gated by `trust_reviewed_workflow_enabled` (default false), but core safety controls always apply.

### Commission settlement workflow (Seller/Dual resale + new-home settlement)

Implemented in `transactions/services.py`, `transactions/operations.py`, `transactions/trust_workflow.py`:

- **Expected Total Commission** = sum of saved Billing sides including GST where both sides apply (buyer-specific variants in `docs/BUYER_WORKFLOW.md`).
- Before payout start, compare Current Trust (or builder-classified received for Buyer New Home) exactly with expected:
  - shortfall: show amount needed, lock payout;
  - excess: show excess, lock ordinary payout, optionally offer admin-confirmed seller/builder lawyer payment (prompt, not legal rule); only actual recorded payment posts debit;
  - exact match: display "Matched — Ready for payout review." and require explicit **Begin Payout**;
  - incomplete/missing Billing locks and names missing sides.
- `CommissionPayoutState` stores snapshot expected total, outside-brokerage required and trust at start. After start, later trust reductions are not re-compared to original expected. Outside brokerage is paid first (partial allowed within balance/remaining), then remainder transferred to brokerage account (`brokerage_account`). Changes to Billing/posted trust after start flag payout stale; recalculation allowed only when Current Trust equals current expected less payments since start and no payment exceeds limits.
- **Outside brokerage amount** comes from non-represented Billing side including GST; explicit `$0` means "No payment required"; missing means "Not entered".
- **Buyer Resale** does not use this settlement; its deposit transfers/refunds and direct chequing commission collection are separate (`docs/BUYER_WORKFLOW.md`).
- **Buyer New Home** only builder-classified Balance entries count as commission; Clear Your Trust Account transfers eligible cleared builder commission to chequing (`brokerage_account`) after prerequisites; regular deposits protected.
- **Agent Payout** is not a trust payout: historical direct-trust `agent_payout` rows remain readable; new direct-trust agent payouts are rejected. New agent payouts are recorded from brokerage chequing via Payout Push.

## 6. Agent payouts, Broker approval and preview confirmation

- `AgentPayout` (models.py) records immutable office-confirmed payout/adjustment from brokerage operating account (not trust/bank transfer), with gross/GST/total, office split, deductions, net, payout date, method, reference, notes, idempotency key, creator.
- Prerequisites (`payout_collection_prerequisites`) depend on workflow:
  - Buyer Resale: buyer-side commission collected into chequing via eligible `buyer_commission` receipts;
  - Buyer New Home / seller/dual resale/new home / Shay seller/dual: trust settlement started, outside share paid in full, required brokerage commission transferred to chequing;
  - Buyer-only Shay restricted: blocked.
- `payout_push_preview()` builds authoritative preview + signed token bound to admin, file, canonical snapshot digest, jti, issue/expiry (default `PAYOUT_PREVIEW_TTL_SECONDS=900`) and trigger mode. Missing/expired/wrong-admin/file/stale token is rejected in view and inside posting transaction; stale preview shows changed categories and re-requires explicit confirmation. Identical retry same date/method/reference returns existing receipt; different date/method/reference rejected as conflict requiring audited correction.
- **Broker Review Done** (`PayoutBrokerApproval`) is required and tied to a fingerprint of exact payout rows. Only active Broker can set/clear (`set_payout_broker_approval`). Changing Billing/commission/deduction/allocation changes fingerprint and makes approval stale; payout blocked until Broker re-approves. Ordinary admins and agents cannot set it.
- `push_file_payout()` runs in atomic transaction, re-validates collection/reconciliation/config/preview/approval, creates `AgentPayout` row(s), ledger/obligation/receipt records in cap-spec mode, audit entries, and persistent `AgentPayoutNotification`. It records money only; never sends bank transfer/cheque.
- Corrections use `correct_agent_payout()` creating signed adjustment rows; original immutable payout is not edited/deleted. Payout date cannot be future; date is locked on details form after payout.
- **Trust cheque samples** are available to scoped brokers on Trust payment forms when Cheque is selected. Enter the payee, amount, cheque date and reference. The preview checks eligibility as of the payment date or today if blank. Print the watermarked PDF on plain paper only. It creates no debit, payment, clearance or bank instruction. Record the actual payment separately after issuance. Live printing requires the approved stock layout.
- **Sample cheque voucher** (`transactions/cheque_voucher.py`, `/files/<pk>/cheque-preview/`) renders HTML/PDF preview from posted payouts or forecast preview; always watermarked SAMPLE; never creates payment/trust/payout records or issues a cheque. Physical stock/alignment pending client confirmation.
- **Payload** and automatic payment are explicitly deferred (`PAYLOAD_QUEUE_FUTURE.md`); UI placeholder only. Never implement provider calls without explicit approval/new scope.

## 7. Reports and provisional figures

- Trust reports compute from the same `trust_transactions` rows; date-filtered Ledger by Trade includes opening balance rows for dormant files so closing total reconciles to Trial Balance as of same date. Trial Balance excludes future transactions, shows pending no-date records separately, excludes Void/includes Cancelled, flags negative balances.
- Agent Volume Report (`transactions/services.py: agent_volume_report`, PDF via `transactions/volume_pdf.py`) uses active seller listings at period end, Pending Date inside period, Sold + Close Date inside period; Sale Price for volume; agent's saved `AgentCommissionRecord.commission_cents` before split/deductions; missing values `—` and excluded from totals; Void excluded; sold without Close Date reported notice.
- Agent GST/upcoming/period reports (`billing/reporting.py`) separate posted/actual, closed/Sold provisional and forecast rows; cap-spec mode uses spec ledger/statement data; legacy vs spec cap shown separately. "Paid/closed" GST basis, cap trigger, volume/unit sharing and provisional definitions need client/accountant confirmation.
- CRM admin summary is aggregate-only and uses lead creation date currently (confirmation pending if status-change date desired).

## 8. Unresolved accounting/legal decisions

Do not guess these; see `docs/CLIENT_REQUIREMENTS.md` for the full list:

- Cap-spec activation/trigger/rounding/collection/historical migration and legacy conflicts.
- Split waiver GST/cap treatment.
- Buyer deposit forwarding deadline/recipient/refund/excess rules and business holiday source approval.
- Trust expanded workflow legal review, reversal UI activation, reconciliation evidence/cutover, interest/NSF treatment.
- Co-agent allocation final posting rule and GST allocation rounding, volume/unit sharing.
- Agent GST "paid/closed" definition; dashboard income/commission earned definition.
- Completion checklist/office collection proof and physical cheque layout.
- Office dues handwritten setup/negative amount meaning.
- Payload/automatic payment — deferred.
