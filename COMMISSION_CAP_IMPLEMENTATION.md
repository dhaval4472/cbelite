# Commission Cap Specification — Implementation & Operator Guide

Date implemented: 2026-12-19

Reference deployed baseline: `9e0a4a7` (the working tree contains these local
changes uncommitted until separately authorized).

## Activation model

The live cap-spec workflow is opt-in through the existing
`BusinessConfig.cap_trigger_mode` control:

- `condition_or_offer` — **activated** commission cap specification mode. Every
  payout settlement, cap ledger line, invoice/credit, statement, billing
  forecast and agent report uses the canonical `agents.cap_engine` services.
- `unconfirmed` (default) / `billing_push` — legacy compatibility mode. The
  old calculator and legacy CapContribution/FileCapPosting path remain
  untouched for existing data and tests. They never silently drive a new-mode
  settlement, and a new-mode error never falls back to the old formula.

`BusinessConfig.posting_enabled` and all existing review, billing, collection
and Trust prerequisites remain enforced. Draft saves, previews, reports,
reminders and repeated GETs never create a cap ledger charge.

Nullable additive policy fields:

- `cap_collection_policy_enabled` (default `False`): optional suggested
  collection policy. When enabled, open cap invoices/credits are applied to the
  next payout subject to available funds, and the day-30 due-list command can
  flag unpaid items for invoicing. It does not send email or move money.
- `cap_collection_due_days` (default `30`): calendar days from obligation
  creation to the due day.

## Canonical implementation

- **One engine:** `agents/cap_engine.py` (extended existing service; no second
  calculator). It owns date normalization, plan-period validation, target
  sequencing, payout adjustments, GST-per-line calculations, split allocation
  reconciliation, ledger posting, obligations/settlements, standalone
  collapse adjustments and calculation detail snapshots.
  - `get_deal_share()` + `load_cap_deals()` are the single normalized
    per-agent deal loader for billing, payout Push, statements and reports.
    Same-agent dual sides aggregate into one deal/fee; co-agent shares require
    reconciled explicit allocations; opposite-brokerage sides are excluded.
  - `calculate_targets()` orders by qualifying date, original creation time
    then stable key; collapsed deals have zero target and consume zero cap;
    target at/above remaining is `max(remaining, fee)`; only the portion toward
    cap consumes cap; GST is calculated per rounded line and never counts
    toward the cap.
  - `calculate_payout_adjustment()` reconciles target less posted ledger for
    the payout deal plus every OTHER deal with ledger history in the same
    agent-period, including executed removals/collapses and offsetting lines.
    Uncharged future deals are never deducted. GST is summed line-by-line and
    full reversal reverses original remaining GST exactly.
  - `build_payout_settlement_plan()` is re-run inside the locked payout
    transaction; it resolves actual/expected pre-tax commission overrides and
    effective plan periods.
- **Plans and periods:** `CapPlanPeriod` is effective-dated Jan 1–Dec 31 per
  agent, supports Fixed/Split, custom fee/cap/GST and has no team sharing.
  `change_plan()` starts the new plan on the 1st of the following month for
  any request (including day one and December → January), stores `requested_on`
  separately from the explicit `effective_from` so scheduled dates are never
  shifted twice, shortens the prior period to the day before, refuses overlaps
  and identical-term resets, and audits revisions to an unused future period.
  New calendar years carry the latest terms forward with a fresh full cap.
- **Qualifying date:** confirmed condition removal (`condition_removal_date`)
  or a confirmed `CapDealOverride.qualifying_date` wins even if future
  condition deadline fields exist. Deadline-only conditional files and
  unconditional files without a confirmed offer-acceptance date block posting
  with an actionable message. The offer-written `offer_date` is never treated
  as acceptance; use the Trust profile `acceptance_date` or the Billing Cap
  deal details override.
- **Actual/expected commission:** `CapDealOverride` per file+agent stores an
  optional expected override, optional actual pre-tax override (`0` is a known
  zero, blank is unknown) and optional confirmed qualifying date/source.
  Saving through Billing is audited and forecast-only.
- **Append-only ledger:** `CapLedgerEntry` now stores `deal_key`, source date,
  plan snapshot, calculation detail, settlement type, settling payout,
  obligation link, reversal link, idempotency key, reason, actor and timestamp.
  Ordinary saves, deletes, queryset updates/deletes, bulk updates/creates and
  Django admin edits/deletes are blocked; referenced history uses `PROTECT`.
- **Payout Push:** one outer atomic transaction acquires the file write lock,
  locks affected plan periods/obligations deterministically, re-reads all
  authoritative inputs, verifies the preview token, and writes all participants'
  `AgentPayout` rows, signed cap ledger lines, invoices/credits, existing
  obligation applications, durable `CapPayoutReceipt` rows and audit entries
  together. Identical same-date retries return original receipts even when
  forecasts changed; a different date/request token cannot bypass the original
  payout. Failed lines roll back everything.
- **Obligations:** `CapObligation` immediately records any payout invoice or
  credit (and standalone collapse residual) with pre-GST, GST, inclusive total,
  origin date, due date, originating file, period, reference and admin audit.
  `CapObligationSettlement` records partial/full collections or reversals
  without re-assessing cap/GST. Manual settlement and reversal-by-adjustment
  are available on Manage Agent → Edit Agent, require explicit confirmation
  and audit. Open credits/invoices on standalone adjustments are settled by
  the next eligible payout when the optional policy is enabled.
- **Collapse/cancellation:** valid cancellation posts a traceable standalone
  adjustment (idempotent per file/agent/period): the collapsed deal reverses
  to zero, other already-charged deals receive their recalculated differences,
  old entries survive, and a net invoice/credit is created. A never-charged
  earlier deal can still adjust later charged deals. Void remains blocked when
  cap ledger/receipt history exists.
- **Completion:** in activated mode checks posted payouts and durable receipts
  plus legitimate subsequent posted adjustments, never a changing forecast.
  Zero-charge payouts still persist a receipt.

## UI and reporting

- **Manage Agents → Commission structure:** current plan/period, terms, GST,
  minimum/post-cap explanation, scheduled/prior terms, fresh-cap preview before
  confirmation, plan-change page, cap ledger lines, invoices/credits and
  settlement/reversal forms. Status/On Hold edits do not reset the cap in
  activated mode; plan fields cannot be changed through the ordinary profile
  form (use schedule/preview). Legacy instructions remain in legacy mode.
- **Billing / File Billing:** forecast card shows qualifying date/source,
  expected vs actual pre-tax commission, allocation, plan/period, remaining
  before, normal charge, target, charge GST, toward cap, remaining after,
  posted ledger status, cap deduction pre/GST/incl, dues and forecast net.
  Billing saves are forecasts only and never create legacy or spec charges.
  Admin-only Cap deal details forms are on Billing Edit.
- **Payout Push:** compact per-agent reconciliation with expandable signed
  line detail (originating file, cap date, target, already posted, signed
  pre-GST, GST, total change, reason), gross/GST, cap deduction pre/GST/incl,
  separate dues, invoice/credit, open-balance applications, explicit
  confirmation, submit disabling and durable receipts.
- **Agent reports:** `/my-reports/period/`, `/my-reports/commission/` and
  `/my-reports/gst/` use the same canonical data in activated mode. Year and
  period selectors are preserved, multiple plans within a year are shown, cash
  payout-date/GST reporting is separated from cap-date attribution (December
  deal settled in January appears in the December cap period and January cash
  report), and the competing billing-push provisional cap preview is removed.
  Legacy statements remain reproducible by not changing legacy feeds.
- **Setup:** Prerequisites remain enforced: review/approval, finalized billing,
  commission collection, outside brokerage ordering, cleared trust funds, holds,
  explicit payout date, reference and confirmation. No cap event writes/edits/
  deletes trust transactions.

## Commands

Always run against the intended `DB_PATH` and take a backup before production
activation.

```bash
# Read-only, repeatable cutover reconciliation by agent/year
.venv/bin/python manage.py reconcile_commission_cap --agent <AgentProfile pk> --year 2025
.venv/bin/python manage.py reconcile_commission_cap --year 2025

# Read-only outstanding invoice/credit list; --flag is idempotent day-30 status only
.venv/bin/python manage.py cap_collection_due_list --as-of 2025-01-31
.venv/bin/python manage.py cap_collection_due_list --as-of 2025-01-31 --flag

# Controlled activation / rollback (both require --confirm and audit)
.venv/bin/python manage.py activate_commission_cap_spec --enable --confirm
.venv/bin/python manage.py activate_commission_cap_spec --enable --confirm --collection-policy on --due-days 30 --reason "Broker approved"
.venv/bin/python manage.py activate_commission_cap_spec --disable --confirm --reason "Investigation / legacy compatibility"

# Explicit audited opening/reconciliation plan import, stable source idempotency
.venv/bin/python manage.py import_opening_cap_plan \
  --agent <AgentProfile pk> --effective-from 2025-01-01 --effective-to 2025-12-31 \
  --plan split --split-percentage 10 --annual-cap 10000 --fee-after-cap 250 \
  --gst-rate 0.05 --source-key "opening-2025-agent-<pk>" --reason "Reviewed opening terms" --confirm
```

The reconciliation and due-list commands do not write by default. The opening
import and activation commands refuse to run without `--confirm`; rerunning an
import with the same `--source-key` returns the existing period. Activation
never deletes legacy history.

### Suggested production cutover procedure

1. Take a full `backup_db` backup and preserve `private_media/`.
2. Run `reconcile_commission_cap` by agent/year twice; review legacy
   CapContribution/FileCapPosting/AgentPayout records, missing dates/actuals,
   legacy tax-inclusive flags and unexplained differences.
3. Confirm/schedule effective-dated plan periods (or use the explicit opening
   import with stable source IDs); do not guess historical terms.
4. Verify `posting_enabled`, review functions and trust prerequisites.
5. Enable with `activate_commission_cap_spec --enable --confirm` (optionally
   enable the collection policy separately). Run reconcile again and inspect
   Manage Agents/Billing/Payout previews before first Push.
6. **Rollback:** disable posting for investigation or run
   `activate_commission_cap_spec --disable --confirm` to return to legacy mode.
   Never delete CapLedgerEntry/CapObligation/AgentPayout/Trust history; resolve
   open obligations/corrections before resuming legacy writes.

## Outstanding client/accounting choices (not silently invented)

- Production activation, legacy data mapping and opening effective terms were
  **not** switched or migrated in this work; they require an administrator's
  reviewed confirmation and backup.
- The collection/30-day policy is implemented as an optional safe capability
  (flag/queue + next-payout application) and is not externally emailing or
  moving money. Whether to turn it on and who reviews flagged invoices is a
  brokerage decision.
- Waiver treatment remains an explicit policy gap: active SplitWaiver rows block
  new-mode posting for the affected agent/period instead of inventing a cap
  credit or billing a waived share.
- If a commission basis/qualifying date changes after a payout and no future
  payout exists, the correction is shown as pending in reconciliation/reports;
  an administrator must post an approved standalone correction (or the file's
  cancellation adjustment) with its own reference/audit. No retrospective
  charge is automatically guessed.
- Existing legacy CapContribution/FileCapPosting data may contain
  tax-inclusive display amounts and unresolved historical terms; the read-only
  reconciliation flags these without rewriting them.
