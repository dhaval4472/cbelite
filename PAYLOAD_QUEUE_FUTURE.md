# Payload queue and external payment integration

## Manual queue

Brokers can select **Push to Payload** in Billing after Broker Review Done and payout checks pass. The queue shows one entry per file with each agent’s approved net amount. Queueing records no payment.

**Completed** opens the existing signed payout preview. The broker confirms the actual payment details for the listed agents. The resulting AgentPayout records determine completion. A change to the figures requires a fresh review and queue update. No money is sent from the portal.

## External payments

External integration is **DEFERRED**. Automated sending through Payload remains paused.

## Intended future scope (requires separate client approval and sandbox phase)

- Batch sending of explicitly selected items together, plus a separate
  explicit opt-in for automatic sending using configured recipients.
- Save the provider reference/code only after confirmed success. Failures
  remain visible as unpaid. A missing account or error places the item on hold.
- Duplicate requests must be idempotent; a later provider failure must not
  rewrite a confirmed payment. Queuing never means paid.
- Recipients/accounts come from approved configuration, never hardcoded or
  guessed; provider secrets stay in the environment and out of logs/audits.
