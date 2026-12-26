# Current Status

Handover date: 2026-12-23. Repository HEAD at handover: `4e420f2cade25a6a4679afab14a407ae9e16cde2` (`Apply final Video 1 and Video 2 UI corrections`). `origin/main` matched that commit before this documentation commit.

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

These are code-complete (with targeted tests) but not proven in the live environment or without manual review:

1. **Google OAuth, Calendar, Contacts live flow** — no live credentials/consent/API verification during handover; only mocked tests. Existing connections/scopes may need reconnect for optional calendar event writes.
2. **SMTP email delivery** — reminder digests, verification/reset emails; tests use locmem/console; production SMTP credentials and delivery not verified here.
3. **Scheduled jobs** — daily reminders and link expiry require deployment of cron/timer; not verified live.
4. **Browser/device/accessibility UI pass** — automated template/UI tests exist, but a real cross-browser/mobile/screen-reader pass is still recommended.
5. **Broker approval/payout/trust flows on production data** — targeted tests exist; verify real operational procedures and accountant/lawyer approval before using for live money records. System only records money; never moves it.
6. **Physical cheque printing/layout** — only watermarked SAMPLE HTML/PDF previews exist; physical stock alignment/dimensions pending client approval.
7. **Address suggestions** — Signed-in users search bundled Manitoba and Winnipeg civic addresses and their permitted portal records first. Try `111 Nut` or `89 Young`. Selecting a result fills available fields. If a search finds nothing or a selected address lacks a postal code, **Check Google Maps** opens a search in another tab. Enter missing details manually. See [address data](#address-data).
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
- No payment/bank/QuickBooks/e-signature/Docket integrations. The optional address demo is independent of Google Contacts/Calendar.
- Older docs (`README.md`, `HANDOFF.md`, `REQUIREMENTS.md`, `CLIENT_DOCUMENTS_IMPLEMENTATION.md`, `CLIENT_VIDEO_NOTES_IMPLEMENTATION.md`) contain stale statements (e.g., trust read-only access for agents, agent payouts from trust, "void/cancel irreversible", old test counts) that are superseded by newer client changes and code. Do not use them alone to infer current behaviour; use `docs/` + code.
- Local and production databases differ (construction/demo data vs representative live records). Never reset/flush or copy production data over local or vice versa without explicit approval.

## Address data

Adapted from Statistics Canada, National Address Register, December 2026. This does not constitute an endorsement by Statistics Canada of this product.

Contains information licensed under the [Open Government Licence – Winnipeg](https://data.winnipeg.ca/stories/s/Open-Data-Licence/rwzh-4ijx/).

The bundled file `core/data/manitoba.tsv.gz` contains public addresses only. Winnipeg's civic list fills gaps in the national register, including Youngstown Road. The city data has no postal codes. Where a code is missing, Django can reuse a single matching code from the current user's visible results for the same unit, house, street and city. Otherwise enter the code manually. The lookup runs locally and cannot verify delivery or guarantee coverage of new construction.

Leave `GOOGLE_MAPS_DEMO_KEY` blank for normal use. The [Google Maps search link](https://developers.google.com/maps/documentation/urls/get-started) needs no key and sends the search text to Google only when clicked. It cannot return data to the form.

**Optional testing only.** A local Chrome check using the real Places API confirmed that the agent's Add File form filled the missing postal code for 89 Youngstown Road after one selection. The check also confirmed that a complete local match required no Google request. Coverage of other addresses depends on the available data.

Review the [demo terms](https://cloud.google.com/terms/maps-platform/demo-project-terms) and [Places policies](https://developers.google.com/maps/documentation/places/web-service/policies), including public terms of use and privacy notices, before enabling. Use only an unbilled [Maps Demo Key](https://developers.google.com/maps/demo-key) in the test environment and restart the app. Never use a billing-enabled key or enable the demo in production.

With a demo key, suggestions show the normal address. Selecting an eligible local address with a missing postal code sends it to Google Places. For one result, the portal checks its details against the selected street, house, unit, city and province before filling the missing postal code. Changes to the address or postal code cancel the pending update. When there is no local match, an eligible search can send the typed text to Google automatically, and the user chooses a suggestion before the portal requests details. The portal does not cache Google responses. For uncertain matches, a missing code or an exhausted demo quota, use the link or type the details manually.

**Usage limits.** Each portal database shares one counter across users and workers. `PlacesUsage` stores Pacific dates, Autocomplete and Place Details attempt counts, and any pause deadline. A typical lookup uses two calls. Failed calls count, while local searches and manual Maps links do not. A new search needs room for its details call. The portal allows up to 90 combined calls per Pacific day against the demo allowance of 100. It also caps each method at 9,000 attempts per Pacific calendar month. The daily cap takes effect first in demo mode. Counters roll over automatically at [midnight Pacific](https://developers.google.com/maps/billing-and-pricing/manage-costs) and on the [first of the month](https://developers.google.com/maps/billing-and-pricing/pay-as-you-go). A Google 429 pauses requests until the indicated retry time in seconds or the next daily reset.

The counters start with this release and exclude calls made outside this database. They cannot guarantee zero charges across a shared billing account. The demo key is for testing only. [Production Places usage](https://developers.google.com/maps/documentation/places/web-service/usage-and-billing) requires a separately approved billing setup.

To refresh, extract `Addresses/Address_46.csv` from the [National Address Register](https://www150.statcan.gc.ca/n1/pub/46-26-0002/462600022022001-eng.htm) and export the [City of Winnipeg Addresses dataset](https://data.winnipeg.ca/City-Planning/Addresses/cam2-ii3u) as CSV. Run `.venv/bin/python -m core.data.build_manitoba /path/to/Address_46.csv /path/to/winnipeg.csv`. Update the reference date here and in `core/addresses.py`, check the [Statistics Canada open licence](https://www.statcan.gc.ca/en/terms-conditions/open-licence) and city licence, run `.venv/bin/python manage.py test tests.test_addresses` and include the rebuilt file with the release.

## Handover readiness summary

The repository is ready for OpenAI Codex/ChatGPT Desktop to continue development from `/home/dhaval/cbrealtor` using `AGENTS.md` and `docs/`. Before any release or financial/live operation, complete the manual/live verification and business confirmations above, take a DB backup, and follow `docs/DEPLOYMENT.md`.
