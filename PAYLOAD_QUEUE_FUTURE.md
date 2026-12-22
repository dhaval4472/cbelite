# Payload queue and automatic payment option — future only (P07)

Status: **DEFERRED / documented only**. Payload remains paused. No provider
API calls, credentials, queue worker, automatic sending or sandbox sandbox
integration are implemented or enabled by the Video 2 buyer workflow.

## Intended future scope (requires separate client approval and sandbox phase)

- A dedicated **Payload** tab listing queued files by payout date with
  `Paid` / `Not paid` states. Default is waiting for final send, never automatic.
- Batch sending of explicitly selected items together, plus a separate
  explicit opt-in for automatic sending using configured recipients.
- Save the provider reference/code only after confirmed success. Failures
  remain visible as unpaid. A missing account or error places the item on hold.
- Duplicate requests must be idempotent; a later provider failure must not
  rewrite a confirmed payment. Queuing never means paid.
- Recipients/accounts come from approved configuration, never hardcoded or
  guessed; provider secrets stay in the environment and out of logs/audits.

## Current behaviour (Video 2)

- Payout recording is the existing admin **Record payout** workflow. It records
  an office-confirmed payment; it never transfers money or sends a provider
  request.
- **Broker Review Done** must be set to Yes by the Broker for the exact current
  payout figures before a payout is recorded. A stale approval is rejected.
- The only print output is a clearly marked **sample cheque voucher** preview
  and PDF (plain-paper alignment verification). No cheque is issued.
- The UI shows a disabled "Push to Payload — future / paused" button as a
  placeholder only.
