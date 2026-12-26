# CB Elite · Video 4 review

[Watch the original recording](/home/dhaval/Documents/CB-Elite-References/Video-4.mp4) · 37m 03.5s · Gujarati and English

This is a review of the client's walkthrough. Timestamps are elapsed minutes and seconds. The checkboxes are a walkthrough for client testing. The implementation notes below explain how to check the local changes. Notes marked **Example**, **Question**, **Preference**, **Later** or **Keep** distinguish commentary from agreed changes. The client's later clarifications within the recording take precedence.

## Review priorities

- **34:45–35:55** Verify that GST does not inflate the agent cap.
- **24:10–28:51** Save an incomplete agent draft first. Check dates and conditions before office submission.
- **13:18–20:42** Link repeat transactions to one contact and distinguish the current relationship from annual file counts.
- **00:00–06:21** Organize visitor sign-in around scheduled open houses and explicit interest in further information.

## 1. My CRM → Open House Log

- **00:00–00:37 · Example.** The client compares a paper sign-in sheet with Back At You. Use a simple digital registration landing page. The external listing feed, marketing tools and full platform are outside the request.
- **00:37–01:11 · Example.** The reference lets the host customise questions and shows a short name, phone, email and thank-you flow. A custom form builder is not confirmed.
- [ ] **01:11–01:21** Include the question about already working with a Realtor. The client also mentions consent. The follow-up permission question is separate, below.
- **01:21–01:39 · Question.** He receives the visitor's details by email in the reference app and corrects himself about the recipient. It goes to the hosting agent. Confirm whether CB Elite should also email the agent. No visitor email campaign is requested.
- **01:39–01:52 · Earlier suggestion.** He considers a free-text property preference question. At 04:00 he narrows the initial form to four questions, so keep this out of the first screen pending confirmation.
- **01:52–02:19 · Later.** Use the property location now. Creating a listing from a seller lead and its address is a future idea.
- [ ] **02:20–02:51** Keep the current CRM entry point. Let the agent find today's open house, browse the log by address or create a sign-in form.
- [ ] **02:51–03:19** Open a small setup window for the agent. Ask for property address and event date with a date picker.
- [ ] **03:19–03:30** Use From and To times. Noon to 2 pm and 2 to 4 pm are examples.
- [ ] **03:30–03:44** Allow advance setup. Save the event in the log and reopen it on the day.
- [ ] **03:44–03:55** Open a visitor-facing sign-in sheet with the event address and date already displayed.
- [ ] **03:55–04:22** Ask for name, phone, email and whether the visitor is working with a Realtor. Use three text inputs and a Yes/No choice.
- [ ] **04:22–04:42** Show the next question only when applicable. A popup or a short step-by-step flow is suggested.
- [ ] **04:42–04:52** If already represented, log the visit and stop. Use the event date and time automatically.
- [ ] **04:52–05:15** If unrepresented, ask whether they want more information about available listings in the area. Offer Yes and No.
- [ ] **05:15–05:35 and 07:40–08:05** Only the unrepresented visitor who opts in becomes a private CRM **Contact** automatically. Set Source to **Open House**. Leave the A–D label blank for the agent. The client corrects “Customer” to “Contact”.
- [ ] **05:35–05:54** Let visitors stop if unwilling to share more. A completed No leaves a visitor log only. Do not infer permission from incomplete answers.
- [ ] **05:54–06:21** Open an event to see **Potential Leads** and **Other Visitors**. Show names, email, phone, answers and arrival time in visit order. Potential Leads here is a visitor grouping, not an instruction to set CRM status to Lead.

## 2. CRM overview and contact details

- [ ] **06:23–06:35** Remove Cancelled from the prominent overview cards. Preserve existing records.
- [ ] **06:35–06:49** Remove the redundant Contact card beside All Contacts. Keep All Contacts, Lead and Customer prominent.
- **06:49–07:21 · Preference.** He initially includes Closed, then discusses **Closed This Year** in the annual overview or reports. See the later repeat-business discussion before changing the lifecycle.
- [ ] **07:21–07:32** Keep the A–D groupings and remove the folder symbol. Replacement graphics are deferred.
- **07:32–07:40 · Example.** He prepares sample contacts to demonstrate the following screens.
- [ ] **08:05–08:25** Give unlabelled contacts a visible reminder, such as a colour or small label. The agent decides A–D.
- [ ] **08:26–08:54** Check why a saved next follow-up is hard to find. Show the contact's name and follow-up in reminders. The example is January 29, 2027. The overview covers only the next seven days, so verify the date range before treating this as a lost reminder. He wonders whether Google needs connecting. No automatic Google sync requested.
- [ ] **08:54–09:10** Make the last contact and activity history easy to inspect and update, alongside Last Contacted.
- **09:10–09:50 · Preference.** He suggests three contact tabs for contact information, reminders, and Log Activity with Activity History. He also accepts one page with history near the top or side. Easy access is the firm goal.
- **09:50–09:59 · Question.** Investigate what “Historical linked leads” means. He does not understand the legacy panel.
- **09:59–10:36 · Keep.** He suggests hiding empty Linked Files or placing it at the bottom, then explicitly accepts leaving it as it is.

- [ ] **10:38–10:55** Use the existing Log Activity button to open a popup with the current form. Remove the duplicate full form from the contact page.
- [ ] **10:55–11:15** Save into Activity History on the same contact. Move history up into the space freed by the form to avoid scrolling.
- [ ] **11:16–11:40** Make the home anniversary date input smaller and add a Yes/No question asking whether the home was purchased through this agent. He questions whether to record an anniversary for a home bought elsewhere. Confirm how No affects existing manual reminders.
- **11:40–12:40 · Keep.** He looks for a way to find lawyers, considers icons, colours or a report, then discovers the existing role filter and accepts it. Role tags and A–D labels are separate.
- **12:40–13:06 · Keep.** He finds the way to edit a role, save the contact and see the updated classification. No extra role editor requested.

## 3. Connect the private CRM contact to the agent's files

- **13:06–13:18 · Keep.** Updating a contact to Lead already updates the CRM correctly.
- [ ] **13:18–13:40** Let an agent create a file or attach an existing one from a contact profile without starting over in Files. Reuse the existing new-file flow.
- [ ] **13:40–14:05 and 14:30–14:50** On a status change to Lead, Customer or Closed, prompt about assignment. For a person without a file, ask whether to assign one. It is a choice. He repeats this after a phone interruption.
- [ ] **14:05–14:25 and 15:40–15:55** If Yes, search by property address inside the popup. Show the agent's own current and past transactions across statuses, within their existing access.
- [ ] **14:50–15:29** If the person already has a file, ask whether this is a new deal with the same client. Previous business should not suppress the prompt.
- [ ] **15:29–15:40** Keep the history of multiple transactions so the agent can see repeat business over a year or other time period. No separate report design specified.
- [ ] **15:55–16:30** Warn when the agent selects an already linked file. Show the previous Buyer/Seller role and ask if the role is changing.
- [ ] **16:30–17:10** Avoid accidental duplicate links for the same person, property, file and role. The client describes a reminder, not a blanket address ban.
- [ ] **17:10–18:09** Ask a friendly question such as “They bought this home through you. Are they now selling it?” On Yes, associate them as Seller for the new transaction. Preserve the original purchase history. Builders and investors are examples. Confirm how to choose a new sale file if the selected file is historical.

## 4. Final CRM overview decision

- [ ] **18:10–18:43** Use **All Contacts** as the entry point. The separate Contact card is unnecessary. Keep filtering available inside the list.
- [ ] **18:43–19:18** A person can currently be a Lead or a Customer and have many completed transactions. Remove Closed and Cancelled from the overview as permanent person-status counts.
- [ ] **19:18–19:30 and 20:34–20:42** Final top row — **All Contacts · Lead · Customer · Closed This Year**. Show the current year's figure only. He settles on this wording after considering “Complete This Year”.
- [ ] **19:30–19:59** Count qualifying files. He considers possession, then chooses billing time for now and refers to the offer and condition-removal record. Confirm the exact date field and unconditional-offer rule. This is a CRM count, with no instruction to change payout or financial closing rules.
- [ ] **20:00–20:15** Allow the same person to return for another deal in the same year without losing earlier deals.
- [ ] **20:15–20:34** Add **Investor** to the contact's role tags. It can coexist with other roles.
- **20:42–21:06 · Example.** He switches to New Draft and starts typing the property address.

## 5. Agent → My Files → New Draft

- [ ] **21:06–21:26** Investigate address suggestions. Typing “111 Nutley” returns “No matches” while the client finds the address in a web search. Verify the data source and whether new addresses should appear. He does not specify a mapping provider.
- [ ] **21:26–22:01** Check why the agent's own name appears next to Buyer. The agent is creating their own file. Hide redundant self-assignment if unnecessary, keep the underlying assignment and retain office controls. Keep the represented side.
- [ ] **22:01–22:18** Replace the condition removal symbol with a recognizable trash bin. He mistook the control for a dropdown and deleted a condition.
- [ ] **22:18–22:51** In Additional Details, typing a CRM name should expose selectable matching contacts directly. He sees a count but no dropdown and eventually finds the person in the separate selector.
- [ ] **22:51–23:06** On a Buyer file set the CRM person's role to Buyer automatically. On a Seller file set Seller automatically. Prevent contradictory selections.
- [ ] **23:06–23:16** Offer a Buyer/Seller choice per person only for Dual representation where applicable. This does not grant new permission to create Dual files.
- [ ] **23:16–23:36** Allow adding multiple CRM people on the same file, including several buyers or sellers. Two and four are examples, not stated limits.
- **23:36–24:10 · Demonstration.** Direct submission makes the file read-only, sends it to the office and shows Need Review. He notices that Offer accepted on is empty and the mortgage condition has no actual removal date. **Screen observation at 24:18.** The green all-removed line conflicts with the pending row. Check this separately.

## 6. Save first, follow up, then submit for review

- [ ] **24:10–24:58 and 26:04–26:20** New Draft should offer Save as the primary creation action. Remove immediate Submit for Review on the initial form. Save the information currently available in My Files without sending it to the office.
- **24:58–25:36 · Question.** He looks for a way to return a submitted file to the agent to fix, then discovers office Edit File and assignment of the file number. Check the existing correction route before adding a new one. He wants the agent to finish the work first.
- [ ] **25:36–25:54 and 32:30–32:56** Derive Conditions from the actual rows. A condition means Yes. No conditions means No. Remove the redundant required Yes/No prompt that prevents saving a populated condition. Allow deletion of a mistaken row.
- [ ] **25:54–26:04 and 27:30–27:41** Let the agent enter Offer accepted on. Keep the admin's ability to enter or correct it. Offer written date and acceptance date are distinct.
- [ ] **26:20–26:45** Start reminders when the draft is saved. Include possession and condition deadlines in the calendar. No explicit authorization here for unattended writes to an external Google calendar.
- [ ] **26:45–27:09** Make overdue conditions visible in My Files. He suggests a status or exclamation mark with hover/click details identifying the expired date and asking about an extension.
- [ ] **27:09–27:30** Let the agent record an agreed extension and edit the due date. His mortgage example moves from December 11 to December 25. Passing the old date alone does not grant an extension.
- [ ] **27:40–28:20** Before sending a saved file to review, interrupt incomplete submission with a popup. Identify missing acceptance and outstanding actual condition removal dates and offer to add them. The purpose is to avoid days of office follow-up.
- [ ] **28:20–28:39** Include offer written date and possession date in the readiness check. Distinguish an overdue unanswered condition from a recorded extension. Deadlines and actual removal dates are separate.
- [ ] **28:39–28:51** Agents need to add, remove and edit conditions while preparing the file, including a later condition and the date it was fulfilled.
- **28:51–29:00 · Scope.** He wants the above file changes addressed before continuing the rest of his testing. The review prompt should stop silent submission. He does not fully define an override or the submission rule for an active extension.

## 7. File conversation and the KeyDocket example

- **29:00–29:24 · Example.** He shows an existing e-signature system with checklist progress, outstanding tasks, recent rooms and messages.
- [ ] **29:24–29:55 and 31:11–31:36** Move File review conversation into a compact side chat, around 20–25% of the desktop screen. Make updates visible. Bring file details up so they start near the top of the admin page. Keep messages distinct from private Internal Notes.
- **29:55–31:10 · Example / Later.** He tours Active, Review and Closed rooms, documents, template folders, access, office forms, inbox, tasks, colours and icons. He says that system is already set up. Logos and graphics can be revisited. No request to rebuild those modules, add e-signatures or copy the whole dashboard.

## 8. Office review, extensions and errors

- [ ] **31:40–32:05** Flag late completion visibly beside the condition, for example in orange. A December 11 deadline with actual removal December 12 or later needs attention even if the condition is now fulfilled.
- [ ] **32:05–32:29** Ask for the extension record when the date is exceeded. He mentions an extension form and a log such as “further extension requested”. Show the office when evidence is missing so the agent can be reminded. Confirm whether a document is compulsory.
- [ ] **32:30–32:56** Reproduce the office save failure. The form asks for Conditions Yes/No despite a mortgage row and removal date. This repeats the earlier request to infer the answer.
- [ ] **32:56–33:10** Highlight only the invalid area. A missing condition answer turned all the otherwise valid fields red. Check against the later user-approved field-level error fix.
- **33:10–33:40 · Demonstration.** He corrects dates, retries finalization and gets a bottom-of-screen message asking him to correct office review fields. No specific replacement for the message is dictated.
- [ ] **33:40–33:55** In Review & Finalize for Billing, he expects Expected Agent Payout to support a fixed amount or percentage. He tries 2% and types 8,000 as a workaround. Neither number is a default.
- [ ] **33:55–34:05** Present Multiple Offers as Yes or No in review. Remove the selectable “Not entered” option. Do not infer No for old unanswered records.
- **34:05–34:25 · Question.** He says he will review the preceding issue again. Confirm whether the expected figure belongs on this form at all, its percentage base, and how it relates to the earlier removal of duplicate commission entry. Keep it separate from actual payment.

## 9. Billing, GST and cap

- **34:25–34:45 · Example.** He enters 2% on each side and expects automatic calculation. The sale price on screen is $420,000.
- [ ] **34:45–35:05** Make the pre-GST office split easy to inspect alongside the inclusive total. He suggests hovering over the total.
- [ ] **35:05–35:55** Calculate the annual cap contribution from the brokerage percentage charge **before GST**. Check the preview, saved contribution and running balance against the example below. The $10,000 annual cap is the example plan.
- **36:00–36:15 · Demonstration.** He saves the billing draft. The screen reports $1,190.70 as the cap charge. The discrepancy concerns the saved value as well as the preview. This does not authorize rewriting historical entries.

| Walkthrough calculation | CAD |
|---|---:|
| Sale price × 2% per side | $8,400.00 |
| GST per side at 5% | $420.00 |
| Each side including GST | $8,820.00 |
| Combined total including GST | $17,640.00 |
| Represented side only, $8,400 × 13.5% | **$1,134.00** |
| GST on the office split | $56.70 |
| Office split including GST shown on screen | $1,190.70 |
| Agent final pay shown on screen | $7,629.30 |
| Cap before this example | $0.00 |
| Cap used after this file under the client's rule | **$1,134.00** |
| Difference from the recorded screen | **$56.70** |

The calculation above distinguishes the tax-inclusive split from the cap. The client does not request deleting GST from the commission invoice, both billing sides or the agent payout. The example describes the recording. Current production figures have not been audited here.

- **36:15–36:39 · Review pending.** He looks through saved Billing and says he needs time to read the new features sample by sample.
- **36:39–37:03.5 · Review pending.** He opens the Sample Cheque Voucher date selector and returns to Trust. He will review further and continue in another video. No new live cheque, Payload or trust posting instruction here.

## Implementation and testing notes

1. **Open houses** — In My CRM, schedule an event, open the sign-in page and try each answer. The agent must supervise the signed-in device. Only unrepresented visitors who request listings become private Contacts with Open House as the source and no A–D label. A unique exact contact match keeps its existing details. A completed No goes only in the log. Clearing an incomplete form discards it. Sign-in sends no emails.
2. **CRM** — Change an active contact to Lead, Customer or Closed. Skip the prompt, link an assigned file, or start a new draft. Selecting an existing purchase offers a new sale for the same property. Confirm the duplicate address and verify the earlier purchase remains linked. Closed This Year uses the current calendar year's billing handoff date on approved Finalized or Sold files. One person can have several qualifying files. Legacy person statuses remain filterable.
3. **Follow-ups** — Open Log Activity and save a completed interaction. Check Activity History and Last contacted. Check Later follow-ups for a manual date beyond seven days. Answering No to buying through the agent suppresses a manual house anniversary and preserves its previous date. Possession-based file anniversaries continue separately.
4. **Agent drafts** — Save with blank dates. Desktop and mobile users can see overdue conditions on My Files. The Calendar shows saved possession and outstanding condition dates even with Google disconnected. Google writes still require explicit confirmation. Type `111 Nut` and select `111 Nutley Circle`. Verify Winnipeg and R2N 1S2 fill in. Suggestions include Manitoba addresses and saved records available to the agent. New addresses can be entered manually.
5. **Review** — Enter written, acceptance and possession dates, then record actual removal for each remaining condition. Submission stops while any are missing. An agreed extension moves the deadline and leaves the condition open. Late removal and overdue rows prompt the office to check the extension record. Dates and notes record extensions without requiring a document. A review conversation stays separate from office-only notes.
6. **Office estimates** — Choose fixed CAD or a percentage of sale price. Review saves the resulting CAD estimate. Billing, trust and actual payment remain separate. Multiple Offers shows Yes and No and preserves an unanswered record until a choice is made.
7. **Cap** — Use the table above to verify the preview and saved amounts. The percentage portion before GST counts toward the annual cap. Existing postings and opening balances are preserved. No correction to a historical posting is implied.
8. **Local verification** — 460 targeted Django tests passed, including the ten scenarios in `tests/test_video4.py`. A Chrome walkthrough used an isolated database for the visitor, contact, draft, review and estimate screens. Access to live services was outside this check. Schema changes are `agents.0019`, `transactions.0044` and `crm.0006`. Apply them through the usual migration and backup process when releasing.
