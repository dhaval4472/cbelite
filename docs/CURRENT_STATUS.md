# Current Status

Handover date: 2026-12-23. Repository HEAD at handover: `4e420f2cade25a6a4679afab14a407ae9e16cde2` (`Apply final Video 1 and Video 2 UI corrections`). `origin/main` matched that commit before this documentation commit.

## Video 9 update

- My CRM charts closed deals by month. Open House goes straight to visitor sign-in and supports date filtering. The thank-you uses the agent's editable profile signature and requires a visitor without a Realtor, an email address and consent.
- Agent Seller and Dual listings require list price and list date. Listing expiry is optional. Eligible drafts without an offer move to Voided Files on the Winnipeg expiry date. A separate in-app alert follows the seven-day reminder. The owner can extend and reopen the same listing. A scheduled job is required for unattended expiry (see [deployment](DEPLOYMENT.md)). Listings with protected financial activity remain available for office review.
- An accepted offer can be saved while conditions are pending. Late removals need an extension covering the removal date.
- A failed or cancelled offer keeps the listing, contacts and earlier trust records. The office handles outstanding refunds before the next offer. Trade ledger sections separate attempts. The official file number stays unchanged.
- Issued, dated trust cheques reserve funds immediately. The bank ledger and disbursements journal use the clearance date. Legacy undated and migrated payments keep their paid-date behaviour. A pending outside brokerage cheque blocks the office transfer. Agents see payment milestones without office trust details.
- Review defaults to a percentage estimate. The office can save outside brokerage contacts while editing Billing. Draft and chat notices are tracked per user, separately from approval.
- New Listing marks an active Seller or Dual draft before an offer. The office bell updates on open pages. Hovering over or focusing a file row acknowledges that specific update for the signed-in person. The Pending total still counts every submission awaiting review.
- Accepted offers link the office to Trust before submission. The agent sees a lawyer receipt notice and an updated payment banner on the open file. The office can see the payer and bank references.
- The trade ledger labels cancelled offers separately. Both trust reports keep the selected dates and search filters in downloads. Confirm the reporting basis with the brokerage accountant before using the draft reports for statutory records.
- Cheque printing remains sample-only. The final Open House artwork and verified postal codes for unmatched addresses are still pending.

## Verified at handover

- Documentation-only task: `AGENTS.md` updated and new `docs/` handover set created; no application code, templates, migrations, settings, database or production data changed.
- `.venv/bin/python manage.py check` ran clean (`System check identified no issues (0 silenced).`).
- Git working tree initially contained only `AGENTS.md` modification (plus these new docs) during handover; no unrelated pending commits. This documentation commit will be pushed to `origin/main` only after review if clean.
- No full test suite was run for this handover (per project rule). Existing tests are intact; historical test counts in older docs are stale snapshots.
- Local environment: `/home/dhaval/cbrealtor`, venv `/home/dhaval/cbrealtor/.venv`; local SQLite DB has small fictional/demo data (last observed: 6 files, 5 agents, 2 admins) and is **not** the production database. Local `.env` and `db.sqlite3` are local artifacts and are not committed.
- Earlier read-only server verification (no writes/deploy) found:
  - live HEAD `4e420f2` (same as repository);
  - `cbelite` service observed active/healthy at that check;
  - representative live records exist:
    - `CBE-000009` (PK 34) — active, Buyer / Resale;
    - `CBE-000011` (PK 36) — active, Buyer / New Home;
    - `CBE-000012` (PK 38) — active, Buyer / Resale;
  - live `BusinessConfig.cap_trigger_mode = 'unconfirmed'` (canonical cap-spec mode not activated).
  - No live records were modified, created or deleted. Recheck service health and data before any future deploy.

## Implemented and covered by targeted automated tests (code status)

These areas exist in the codebase with targeted Django test modules (see `docs/CODE_MAP.md` and `docs/TESTING.md`). "Covered" means tests exist; it is not a fresh full-suite/live-production certification.

- Auth and roles: custom user model, separate admin/agent login, login throttling, CSRF, POST-only logout, password change/reset, verified email onboarding/change, admin accounts (Broker-managed), agent status/access (`Active`/`On Hold`/`Moved`), profile visibility, agent deletion/Moved behavior.
- Files: immutable/auto/manual file numbers, admin and agent draft workflows, review conversation/corrections/approval, conditions/categories/actual removal gate, duplicate-address warning, Void/Cancel/Reactivate/Completed locking, file history, quick status updates, file search/filters, multiple agents and allocations, split waivers, monthly due deductions.
- Contacts: reusable contacts, snapshots, roles, this-file vs address-book edit scope, agent scoped add/link, primary CRM link without leaking private notes.
- Billing: side calculations, GST, totals, Office Breakdown, plan history, draft upsert `AgentCommissionRecord`, monthly dues, split waiver, purchase/payout preview, Sold/Completed locks, price comparison, financial reports.
- Commission cap: legacy cap posting safeguards; opt-in canonical spec engine, plan periods, qualifying dates/overrides, immutable ledger, obligations/settlements, readiness/activation/reconciliation/import commands, safeguards tests. **Live mode remains `unconfirmed`.**
- Trust: admin-only UI/permissions, deposits/balances/adjustments, clearance, receipts/attachments, ledger/trial balance/reports, commission settlement workflow, outside brokerage, seller/builder lawyer excess, status locks, reconciliation/period locks/holidays, expanded workflow services and reversal UI gated by default.
- Buyer workflow / Video 2: deal-sheet creation, separate Contacts and Billing entry, Buyer Resale deposit methods/simplified Trust/acceptance date/listing transfer/direct chequing commission receipts, Buyer New Home builder commission classification/Clear Your Trust Account, Buyer Shay restriction, persistent notifications, sold-file locking, graph date fixes, broker approval and sample cheque vouchers.
- Payouts: `AgentPayout` immutable records/adjustments, Payout Push preview signed token, Broker Review Done fingerprint/staleness, collection prerequisites, correction workflow, sample-only cheque preview/PDF. Brokers can search queued files in Payload, filter by date and payment status, preview sample cheques per agent and confirm manual payouts individually or in a batch. External payments remain deferred.
- Reports: Trust Ledger by Trade, Trial Balance/print, Trust Compliance workspace exports, Agent Volume Report/PDF, agent GST/upcoming commission/period reports.
- CRM: private contacts/statuses/levels/activity/reminders/open house, legacy lead preservation, Google import review batch, aggregate admin summary, privacy/audit rules.
- Reminders/dashboard: Today's Actions, `ReminderAction`/`ReminderDispatch`, daily reminder command, client/file follow-ups, home anniversaries/birthdays, agent dashboard graphs/performance endpoint, monthly dues.
- Google integration: OAuth token encryption, read-only calendar display, explicit `.ics`/optional event actions, reviewed contacts import — **tested with mocks/fakes only**.
- Workspace/company/hidden sections: models/views/permissions retained behind flags; E-Signatures removed; static UI CBE Lite redesign/Video 1/2 corrections.

## Implemented but live/manual verification still needed

Video 5 adds an unread-recipient table in `transactions.0045_file_message_recipients`. Existing conversations stay in place and do not generate retroactive notifications. Release with the usual backup and migration process. Test file messages through `tests.test_video5`. With the default Gmail SMTP host and no credentials, messages and in-app alerts still work and the portal skips email delivery. Live SMTP delivery remains unverified.

These are code-complete (with targeted tests) but not proven in the live environment or without manual review:

1. **Google OAuth, Calendar, Contacts live flow** — no live credentials/consent/API verification during handover; only mocked tests. Existing connections/scopes may need reconnect for optional calendar event writes.
2. **SMTP email delivery** — reminder digests, verification/reset emails; tests use locmem/console; production SMTP credentials and delivery not verified here.
3. **Scheduled jobs** — daily reminders and link expiry require deployment of cron/timer; not verified live.
4. **Browser/device/accessibility UI pass** — automated template/UI tests exist, but a real cross-browser/mobile/screen-reader pass is still recommended.
5. **Broker approval/payout/trust flows on production data** — targeted tests exist; verify real operational procedures and accountant/lawyer approval before using for live money records. System only records money; never moves it.
6. **Physical cheque printing/layout** — only watermarked SAMPLE HTML/PDF previews exist; physical stock alignment/dimensions pending client approval.
7. **Address suggestions** — The portal searches its local Winnipeg index and the signed-in user's permitted saved records. Try `111 Nut` or `89 Young`. Selecting an address fills the available fields. Enter missing details manually. See [address data](#address-data).
8. **Client-document/message delivery** — no external notifications to clients/contacts; receipt copy delivery/offeror/offeree UI removed; confirm no hidden dependency.
9. **Trust expanded reversal UI and period locks/migration** — gated/flagged; legal/accountant review and any live migration/cutover not done.
10. **Cap-spec activation** — live mode `unconfirmed`; readiness report not run/proven against production data in this handover.
11. **Live operational records** — representative records exist and should be inspected manually against client workflow expectations; do not modify/delete them without explicit permission.

## Partially implemented / explicitly pending confirmation

- Cap-spec activation/business rules (trigger precedence/dates, plan change boundaries, rounding/fees, collection policy, historical mapping/dispositions) — see `COMMISSION_CAP_IMPLEMENTATION.md` and `docs/CLIENT_REQUIREMENTS.md`.
- Trust legal/accounting rules (deadlines, payouts/refunds, NSF/shortfall, interest, holidays source, reconciliation/cutover, expanded workflow approval).
- Buyer deposit forwarding deadline/recipient rules, trust activation date, completion checklist proof, split waiver GST/cap, co-agent allocations/GST rounding/volume sharing, GST/paid/closed definition, dashboard income definition, shared-contact default, workspace access rules, legacy CRM mapping/admin summary date basis.
- Office dues handwritten setup and negative-amount meaning.
- Docket integration and API duplicate-address checks — deferred.
- Workspace tabs/Company Settings/Task Templates — built but hidden by flags; access-scope confirmation pending.
- External Payload integration and automatic payment sending remain deferred.

## Known project-level limitations / cautions

- SQLite is suitable for the small pilot but serializes writes; keep transactions short and use `backup_db` (never raw file copy). No PostgreSQL migration done.
- Pilot password rule 4–12 letters/numbers/symbols needs security review before public use.
- No payment/bank/QuickBooks/e-signature/Docket integrations. Google Contacts and Calendar remain independent of the local address lookup.
- Older docs (`README.md`, `HANDOFF.md`, `REQUIREMENTS.md`, `CLIENT_DOCUMENTS_IMPLEMENTATION.md`, `CLIENT_VIDEO_NOTES_IMPLEMENTATION.md`) contain stale statements (e.g., trust read-only access for agents, agent payouts from trust, "void/cancel irreversible", old test counts) that are superseded by newer client changes and code. Do not use them alone to infer current behaviour; use `docs/` + code.
- Local and production databases differ (construction/demo data vs representative live records). Never reset/flush or copy production data over local or vice versa without explicit approval.

## Address data

Adapted from Statistics Canada, National Address Register, December 2026. This does not constitute an endorsement by Statistics Canada of this product.

Contains information licensed under the [Open Government Licence – Winnipeg](https://data.winnipeg.ca/stories/s/Open-Data-Licence/rwzh-4ijx/).

Contains information licensed under the [Open Government Licence – Canada](https://open.canada.ca/en/open-government-licence-canada/).

The portal uses a local snapshot of public addresses in `core/data/manitoba.tsv.gz`. Public suggestions are limited to Winnipeg. The rest of the Manitoba register remains available in the bundle. Existing permission checks still apply to saved file, contact and private CRM addresses. Address searches require no provider account, network request outside the portal, API key or billing. The former Maps route and link have been removed. Historical request counts are preserved.

The December 27, 2026 build covers all 245,876 City rows at the civic address or unit level. Building identifiers are separate from suite numbers. After merging spelling variants such as `Boul` and `Blvd`, the index contains 386,336 distinct Winnipeg addresses and units. Of those, 371,228 have a postal code (96.09%). The other 12,384 civic addresses and 2,724 units may require manual entry. These counts describe the snapshot, not every deliverable address in Winnipeg.

The national register takes priority. The builder fills gaps from City Public Works records only when the number, suffix, street, type, direction and unit match and the codes agree. It never applies a building's code to a suite or copies a neighbour's code. A permitted saved address can still supply an unambiguous missing code for the same address and unit. Search accepts both `1-188 Centennial St` and `188 Centennial St Unit 1`, as well as spaced civic suffixes such as `3311 A Roblin Blvd`.

The optional private file `core/data/winnipeg_verified.csv` fills remaining blanks for exact Winnipeg addresses and units. Use the missing-address export columns `Address,City,Province,Postal Code` with the address as displayed. Include only individually verified matches approved for internal use. Conflicting codes are skipped. This file stays outside Git and survives register rebuilds. Keep a protected copy with the installation, restore it on a new host with read access for the application user, and restart the service after changes. A fresh clone without the file uses the public snapshot. Never include client details.

The December 27 local supplement includes 123 matches. Sources include individual street address checks, [active federal corporation records](https://open.canada.ca/data/en/dataset/0032ce54-c5dd-4b66-99a0-320a7b5e99f2), the [2025](https://open.canada.ca/data/en/dataset/4b60228a-2b78-45d3-8e05-f7150b8fe8d8) and [2024](https://open.canada.ca/data/en/dataset/80c00cdb-1358-415c-bb8b-0de7f12675b8) charity registers, the [school directory](https://www.winnipegsd.ca/harrow/administration), public organization addresses, national mailing names and City address points. The combined index has 371,351 codes. Of the remaining 14,985 addresses, 6,585 have a possible code and 8,400 require manual entry before any office confirmations.

**Possible postal code** appears only for an unresolved selection. The postal field stays blank until the user chooses **Use this code**. A possible code needs checking, even if a previous file used it. Only an explicit office confirmation promotes it to shared autofill. Estimates are separate from postal searches, register codes and office confirmations. The original estimates use consistent codes at a civic number or matching lower and higher numbers with the same parity on the same street. An estimate never supplies evidence for another estimate.

The latest review added 1,044 optional codes. Of those, 618 use City block or address point evidence on the same street and parity, 407 use published records at the same development and 19 use public facility listings. A code published for one unit may differ from another unit's code. Always check it before use. The 14 additional automatic matches come from independently corroborated exact public addresses.

After rebuilding the register, recheck the public review files and run `python -m core.data.build_possible_codes review-exclusions.csv review-additions.csv`. The exclusions file has an `Address` column. The additions file uses `Address` and `Possible postal code` for individual public entries, including the exact unit. Store both files with the data sources. The builder skips excluded addresses, disagreements and addresses already coded in the register. Never include private file or contact data.

For a blank, the lookup checks office confirmations, then the user's permitted, non-void files and permitted contacts, including abbreviated street types and alternate unit formats. A full pasted Winnipeg address can supply its own postal code for that selection. Conflicting saved codes leave the public suggestion blank. Saving a file or contact does not publish its details to other users.

Select a suggestion by tapping it or using the arrow keys and Enter. On forms with separate city and postal fields, leaving a complete Winnipeg address with Tab can fill those fields on an exact match. The menu stays closed for an unknown address, and manual entry remains available. The external postal lookup link has been removed.

After selecting an exact public Winnipeg suggestion and checking a missing code, an administrator or broker can enter or correct it and choose **Confirm postal code for future searches**. Only the address and code are shared in suggestions. The database stores the staff member and time and records an audit event. This never edits existing files or contacts. Updated register and private supplement codes take precedence.

To refresh, extract `Addresses/Address_46.csv` from the [National Address Register](https://www150.statcan.gc.ca/n1/pub/46-26-0002/462600022022001-eng.htm). Download complete CSV exports of the City's [Addresses](https://data.winnipeg.ca/d/cam2-ii3u), [Spring Cleanup Status](https://data.winnipeg.ca/d/gfsw-xge2) and [Snow Clearing Status](https://data.winnipeg.ca/d/g3p4-h83y) datasets. Use the address and postal columns only. Run the following from the repository root.

```bash
.venv/bin/python -m core.data.build_manitoba Address_46.csv civic.csv spring.csv snow.csv
.venv/bin/python manage.py test tests.test_addresses
```

Check the [Statistics Canada open licence](https://www.statcan.gc.ca/en/terms-conditions/open-licence) and city licence, update coverage here and the reference date in `static/licences.html`, and include the compressed file with the release. The profile menu links to **Licences** so suggestions contain only addresses. The portal does not fetch data on startup.

## Handover readiness summary

The repository is ready for OpenAI Codex/ChatGPT Desktop to continue development from `/home/dhaval/cbrealtor` using `AGENTS.md` and `docs/`. Before any release or financial/live operation, complete the manual/live verification and business confirmations above, take a DB backup, and follow `docs/DEPLOYMENT.md`.
