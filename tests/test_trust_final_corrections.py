from tests.helpers import push_file_payout_with_preview
"""Focused regression tests for the final six trust-module corrections."""
from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

from core.models import AuditLog, BusinessConfig
from core.money import from_cents, to_cents
from tests.test_trust_six_fixes import (
    SixFixesTestBase, add_billing_side, month_end_for,
)
from transactions.models import (
    BusinessHoliday, BusinessHolidayCalendarReview, NonTrustReceipt,
    QuickBooksReconciliation, QuickBooksReconciliationHistory, TrustDeposit,
    TrustMigrationReview, TrustPayout,
)
from transactions.operations import (
    payout_push_preview, push_file_payout, sync_file_assignments,
)
from transactions.services import commission_payout_summary
from transactions.trust_workflow import (
    actual_portal_trust_balance_cents, correct_deadline, deposit_deadline,
    entry_deadline_info, holiday_configuration_warnings, is_late_deposit,
    late_deposits, ledger_fingerprint, lock_period, period_is_locked,
    post_trust_deposit, record_migration_review,
    save_reconciliation_record, trust_profile_for,
)


class LockedReconciliationProtectionTests(SixFixesTestBase):
    def _create_reconciled_month(self, amount='225', address='Lock Recon Road'):
        file = self.make_file(address)
        self.post_deposit(file, amount, cleared=self.base)
        month_end = month_end_for(self.base)
        response = self.post_reconciliation(month_end, to_cents(amount))
        self.assertEqual(response.status_code, 302)
        return file, month_end

    def test_locked_reconciliation_rejects_post_service_and_model_changes(self):
        file, month_end = self._create_reconciled_month()
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        original = {
            'qb': recon.trust_account_balance_cents,
            'portal': recon.trial_balance_cents,
            'fingerprint': recon.ledger_fingerprint,
            'notes': recon.notes,
            'reviewed_by': recon.reviewed_by_id,
            'reviewed_at': recon.reviewed_at,
            'evidence': recon.uploaded_file.name,
        }
        lock_period(month_end, actor=self.admin)
        self.assertTrue(period_is_locked(month_end))

        response = self.post_reconciliation(
            month_end, to_cents('0'), uploaded=False, notes='Bypass attempt',
        )
        self.assertEqual(response.status_code, 302)
        recon.refresh_from_db()
        self.assertEqual(recon.trust_account_balance_cents, original['qb'])
        self.assertEqual(recon.trial_balance_cents, original['portal'])
        self.assertEqual(recon.ledger_fingerprint, original['fingerprint'])
        self.assertEqual(recon.notes, original['notes'])
        self.assertEqual(recon.reviewed_by_id, original['reviewed_by'])
        self.assertEqual(recon.reviewed_at, original['reviewed_at'])
        self.assertEqual(recon.uploaded_file.name, original['evidence'])
        self.assertFalse(QuickBooksReconciliationHistory.objects.exists())

        with self.assertRaisesRegex(ValueError, 'locked'):
            save_reconciliation_record(
                month_end=month_end, trust_account_balance_cents=0,
                notes='Service bypass', actor=self.admin,
            )
        recon.trust_account_balance_cents = 0
        with self.assertRaises(ValidationError):
            recon.save()
        with self.assertRaises(ValidationError):
            recon.delete()

    def test_unlock_reason_renewed_evidence_and_relock_workflow(self):
        file, month_end = self._create_reconciled_month(address='Unlock Recon Road')
        lock_period(month_end, actor=self.admin)
        # Unlock requires a reason.
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'unlock', 'reason': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(period_is_locked(month_end))
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'unlock',
            'reason': 'Correcting reconciliation evidence',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(period_is_locked(month_end))
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        self.assertTrue(recon.requires_review)
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(month_end)),
            'Review Required',
        )
        # Renewed reconciliation saves history and clears old evidence from active record.
        response = self.post_reconciliation(
            month_end, to_cents('225'), uploaded=True, notes='Renewed review',
        )
        self.assertEqual(response.status_code, 302)
        recon.refresh_from_db()
        self.assertFalse(recon.requires_review)
        self.assertTrue(recon.uploaded_file)
        self.assertEqual(recon.ledger_fingerprint, ledger_fingerprint(month_end))
        history = QuickBooksReconciliationHistory.objects.get(month_end=month_end)
        self.assertEqual(history.trust_account_balance_cents, to_cents('225'))
        self.assertTrue(history.uploaded_file)
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(month_end)),
            'Reconciled',
        )
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'lock',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(period_is_locked(month_end))
        self.assertTrue(AuditLog.objects.filter(
            action='QuickBooks reconciliation replaced',
        ).exists())


class LedgerRevisionInvalidationTests(SixFixesTestBase):
    def test_offsetting_deposit_and_refund_invalidates_reconciliation(self):
        file = self.make_file('Offsetting Recon Road')
        self.post_deposit(file, '225', cleared=self.base, payer='Depositor')
        month_end = month_end_for(self.base)
        self.post_reconciliation(month_end, to_cents('225'))
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        self.assertEqual(recon.status_for(actual_portal_trust_balance_cents(month_end)), 'Reconciled')
        original_fp = recon.ledger_fingerprint

        # Additional +$50 deposit and -$50 refund inside the reviewed month.
        self.post_deposit(
            file, '50', received=self.base, deposited=self.base,
            cleared=self.base, payer='Depositor', reference='OFFSET-50',
        )
        offset_deposit = file.trust_deposits.get(reference='OFFSET-50')
        response = self.post_payout(
            file, payment_type='deposit_refund', amount='50',
            paid_to='Depositor', date_paid=self.base, reference='REFUND-50',
            refund_of_deposit=offset_deposit.pk,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(actual_portal_trust_balance_cents(month_end), to_cents('225'))
        recon.refresh_from_db()
        self.assertNotEqual(recon.ledger_fingerprint, ledger_fingerprint(month_end))
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(month_end)),
            'Review Required',
        )
        self.assertEqual(recon.ledger_fingerprint, original_fp)
        with self.assertRaisesRegex(ValueError, 'Financial activity has changed'):
            lock_period(month_end, actor=self.admin)
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Financial activity changed since review')

    def test_transaction_after_reviewed_month_does_not_invalidate_review(self):
        file = self.make_file('Future Activity Recon Road')
        self.post_deposit(file, '225', cleared=self.base, payer='Depositor')
        month_end = month_end_for(self.base)
        self.post_reconciliation(month_end, to_cents('225'))
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        # Post dated after month end (and not in the future).
        after_date = month_end + timedelta(days=1)
        if after_date > self.today:
            after_date = self.today
        self.post_deposit(
            file, '40', received=after_date - timedelta(days=1),
            deposited=after_date, cleared=after_date, payer='Later Depositor',
            reference='AFTER-MONTH',
        )
        recon.refresh_from_db()
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(month_end)),
            'Reconciled',
        )


class AgentPayoutPrerequisiteTests(SixFixesTestBase):
    def _new_home(self, address='Agent New Home Road'):
        file = self.make_file(address, representation='buyer', deal_type='new_home')
        add_billing_side(file, 'buyer', '14285.71')
        self.post_deposit(
            file, '15000', cleared=self.base, payer='Builder Corp',
            reference='BUILDER-PAY',
        )
        sync_file_assignments(file, actor=self.admin)
        return file

    def test_buyer_new_home_agent_payout_blocked_until_transfer_then_allowed(self):
        file = self._new_home()
        preview = payout_push_preview(file)
        self.assertFalse(preview['can_push'])
        self.assertTrue(any('trust commission settlement' in b.lower() for b in preview['blockers']))
        with self.assertRaisesRegex(ValueError, 'trust commission settlement'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=self.today - timedelta(days=1),
                reference='AGENT-BLOCK', confirmed=True,
            )
        page = self.client.get(f'/files/{file.pk}/payout-push/')
        self.assertContains(page, 'Payout Push is blocked')
        self.assertContains(page, 'Open the Trust tab')

        start = self.client.post(f'/files/{file.pk}/trust/commission-payout/start/')
        self.assertEqual(start.status_code, 302)
        transfer_date = self.base + timedelta(days=2)
        transfer = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'brokerage_account', 'amount': '15000',
                'paid_to': 'CB Elite Chequing', 'method': 'cheque',
                'date_paid': transfer_date.isoformat(), 'reference': 'TRF-1',
            },
        )
        self.assertEqual(transfer.status_code, 302)
        self.assertEqual(commission_payout_summary(file)['workflow'], 'completed')
        preview = payout_push_preview(file)
        self.assertTrue(preview['can_push'])
        self.assertEqual(preview['required_collection_date'], transfer_date)
        with self.assertRaisesRegex(ValueError, 'cannot be earlier'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=transfer_date - timedelta(days=1),
                reference='AGENT-EARLY', confirmed=True,
            )
        self.assertFalse(file.agent_payouts.exists())
        trust_payout_count = file.trust_payouts.count()
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=self.today - timedelta(days=1),
            reference='AGENT-OK', confirmed=True,
        )
        self.assertFalse(result['already_posted'])
        self.assertTrue(file.agent_payouts.filter(kind='payout').exists())
        self.assertEqual(file.trust_payouts.count(), trust_payout_count)

    def test_buyer_resale_requires_commission_received_into_chequing(self):
        file = self.make_file('Buyer Resale Payout Road', representation='buyer')
        add_billing_side(file, 'buyer', '14285.71')
        add_billing_side(file, 'seller', '0')
        preview = payout_push_preview(file)
        self.assertFalse(preview['can_push'])
        self.assertTrue(any('buyer-side commission received' in b.lower() for b in preview['blockers']))
        receipt = NonTrustReceipt.objects.create(
            file=file, source='buyer_commission', amount_cents=to_cents('15000'),
            received_on=self.base, payer='Listing Brokerage',
            payment_method='e_transfer', reference='COM-1', created_by=self.admin,
        )
        preview = payout_push_preview(file)
        self.assertTrue(preview['can_push'], preview['blockers'])
        self.assertEqual(preview['required_collection_date'], receipt.received_on)
        with self.assertRaisesRegex(ValueError, 'cannot be earlier'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=self.base - timedelta(days=1),
                reference='BUYER-EARLY', confirmed=True,
            )
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=self.base + timedelta(days=1),
            reference='BUYER-OK', confirmed=True,
        )
        self.assertFalse(result['already_posted'])
        self.assertTrue(file.agent_payouts.filter(kind='payout').exists())


class MigrationInvalidationTests(SixFixesTestBase):
    def _approve_migration(self, cutover=None):
        cutover = cutover or self.base
        actual = actual_portal_trust_balance_cents(cutover)
        return record_migration_review(
            cutover_date=cutover,
            quickbooks_trust_balance_cents=actual,
            unresolved_issues='', approve=True, actor=self.admin,
        )

    def test_backdated_posting_marks_approved_migration_review_required(self):
        file = self.make_file('Migration Backdate Road')
        self.post_deposit(file, '225', cleared=self.base, payer='Depositor')
        review = self._approve_migration()
        self.assertTrue(review.approved)
        self.assertEqual(review.approved_status, 'Approved')
        original_portal = review.portal_trust_balance_cents
        original_qb = review.quickbooks_trust_balance_cents
        original_approver = review.approved_by_id

        self.post_deposit(
            file, '50', received=self.base - timedelta(days=1),
            deposited=self.base, cleared=self.base, payer='Backdated Depositor',
            reference='BACK-50',
        )
        review.refresh_from_db()
        self.assertTrue(review.approved)  # original record not silently rewritten
        self.assertIn('Review Required', review.approved_status)
        self.assertEqual(review.portal_trust_balance_cents, original_portal)
        self.assertEqual(review.quickbooks_trust_balance_cents, original_qb)
        self.assertEqual(review.approved_by_id, original_approver)
        self.assertEqual(review.current_portal_balance_cents(), to_cents('275'))
        self.assertEqual(review.current_difference_cents(), to_cents('50'))
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Review Required')
        self.assertContains(page, 'Backdated or changed ledger activity affects this cut-over')

    def test_offsetting_entries_on_cutover_also_invalidate_and_future_does_not(self):
        file = self.make_file('Migration Offset Road')
        self.post_deposit(file, '225', cleared=self.base, payer='Depositor')
        review = self._approve_migration()
        # Offsetting entries preserve $225 balance but change ledger revision.
        self.post_deposit(
            file, '50', received=self.base, deposited=self.base,
            cleared=self.base, payer='Depositor', reference='M-OFFSET',
        )
        offset_deposit = file.trust_deposits.get(reference='M-OFFSET')
        self.post_payout(
            file, payment_type='deposit_refund', amount='50',
            paid_to='Depositor', date_paid=self.base, reference='M-REFUND',
            refund_of_deposit=offset_deposit.pk,
        )
        review.refresh_from_db()
        self.assertEqual(review.current_portal_balance_cents(), to_cents('225'))
        self.assertIn('Review Required', review.approved_status)

        # A separate later transaction after cut-over does not invalidate.
        later = self.make_file('Migration Future Road')
        self.post_deposit(later, '80', received=self.base, cleared=self.base,
                          payer='Later', reference='M-LATER')
        other_cutover = self.base
        other_actual = actual_portal_trust_balance_cents(other_cutover)
        later_review = record_migration_review(
            cutover_date=other_cutover,
            quickbooks_trust_balance_cents=other_actual,
            unresolved_issues='', approve=True, actor=self.admin,
        )
        after_date = self.base + timedelta(days=2)
        if after_date > self.today:
            after_date = self.today
        self.post_deposit(
            later, '20', received=after_date - timedelta(days=1),
            deposited=after_date, cleared=after_date, payer='After Cutover',
            reference='M-AFTER',
        )
        later_review.refresh_from_db()
        self.assertEqual(later_review.approved_status, 'Approved')

    def test_legacy_approved_migration_without_fingerprint_requires_review(self):
        file = self.make_file('Migration Legacy Road')
        self.post_deposit(file, '225', cleared=self.base, payer='Depositor')
        actual = actual_portal_trust_balance_cents(self.base)
        legacy = TrustMigrationReview.objects.create(
            cutover_date=self.base, portal_trust_balance_cents=actual,
            quickbooks_trust_balance_cents=actual, approved=True,
            approved_by=self.admin, approved_at=timezone.now(),
        )
        self.assertIn('Review Required', legacy.approved_status)
        self.assertIn('ledger snapshot missing', legacy.approved_status)


class EvidenceRequirementTests(SixFixesTestBase):
    def _deposit_225(self, address='Evidence Road'):
        file = self.make_file(address)
        self.post_deposit(file, '225', cleared=self.base, payer='Depositor')
        return file, month_end_for(self.base)

    def test_matching_reconciliation_without_evidence_cannot_lock(self):
        file, month_end = self._deposit_225()
        self.post_reconciliation(month_end, to_cents('225'), uploaded=False)
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        actual = actual_portal_trust_balance_cents(month_end)
        self.assertEqual(recon.status_for(actual), 'Supporting Document Required')
        page = self.client.get('/reports/trust-compliance/')
        row = next(r for r in page.context['month_end_statuses'] if r['month_end'] == month_end)
        self.assertEqual(row['status_label'], 'Supporting Document Required')
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'lock',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(period_is_locked(month_end))
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Upload the required reconciliation supporting document')

        self.post_reconciliation(month_end, to_cents('225'), uploaded=True)
        recon.refresh_from_db()
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(month_end)),
            'Reconciled',
        )
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'lock',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(period_is_locked(month_end))

    def test_legacy_reconciliation_without_review_metadata_requires_review(self):
        file, month_end = self._deposit_225('Legacy Recon Metadata Road')
        actual = actual_portal_trust_balance_cents(month_end)
        legacy = QuickBooksReconciliation.objects.create(
            month_end=month_end,
            trust_account_balance_cents=actual,
            trial_balance_cents=actual,
            uploaded_file=SimpleUploadedFile(
                'legacy.pdf', b'%PDF-1.4 evidence', content_type='application/pdf',
            ),
        )
        self.assertEqual(legacy.status_for(actual), 'Review Required')
        with self.assertRaisesRegex(ValueError, 'reviewer or ledger revision'):
            lock_period(month_end, actor=self.admin)

    def test_disabled_evidence_configuration_shows_warning_but_still_blocks_lock(self):
        file, month_end = self._deposit_225('Evidence Config Road')
        config = BusinessConfig.get_singleton()
        config.trust_reconciliation_evidence_required = False
        config.save(update_fields=['trust_reconciliation_evidence_required'])
        self.post_reconciliation(month_end, to_cents('225'), uploaded=False)
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Configuration warning')
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'lock',
        })
        self.assertFalse(period_is_locked(month_end))
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Upload the required reconciliation supporting document')


class HistoricalDeadlineTests(SixFixesTestBase):
    def test_deposit_deadline_preserved_when_holiday_added_later(self):
        friday = date(2026, 10, 9)      # confirmed Friday
        monday = date(2026, 10, 12)
        self.assertEqual(friday.weekday(), 4)
        file = self.make_file('Historical Deadline Road')
        self.assertEqual(deposit_deadline(friday), monday)
        entry = post_trust_deposit(
            file, amount_cents=to_cents('1000'), date_received=friday,
            date_deposited=monday, date_cleared=monday, payer='Historical Buyer',
            method='cheque', reference='HIST-DEP', actor=self.admin,
        )
        self.assertEqual(entry.deadline_date, monday)
        self.assertEqual(entry.deadline_source_date, friday)
        self.assertTrue(entry.deadline_holiday_revision)
        info = entry_deadline_info(entry)
        self.assertEqual(info['deadline'], monday)
        self.assertEqual(info['basis'], 'Recorded')
        self.assertFalse(is_late_deposit(entry))

        # Add the holiday later: new calculations move, preserved one does not.
        BusinessHoliday.objects.create(
            date=monday, name='Thanksgiving Day', confirmed=True,
            source='Official test calendar',
        )
        self.assertEqual(deposit_deadline(friday), date(2026, 10, 13))
        entry.refresh_from_db()
        info = entry_deadline_info(entry)
        self.assertEqual(info['deadline'], monday)
        self.assertEqual(info['basis'], 'Recorded')
        self.assertFalse(is_late_deposit(entry))
        report = late_deposits(date(2026, 10, 1), date(2026, 10, 31))
        self.assertFalse(any(row['entry'].pk == entry.pk for row in report['rows']))

    def test_listing_transfer_deadline_preserved_and_correction_is_audited(self):
        friday = date(2026, 10, 9)
        monday = date(2026, 10, 12)
        file = self.make_file('Historical Listing Deadline Road', representation='buyer')
        profile = trust_profile_for(file)
        profile.acceptance_date = friday
        profile.save(update_fields=['acceptance_date'])
        self.assertEqual(profile.listing_transfer_deadline, monday)
        self.assertEqual(profile.listing_transfer_deadline_source_date, friday)
        BusinessHoliday.objects.create(
            date=monday, name='Thanksgiving Day', confirmed=True,
            source='Official test calendar',
        )
        profile.refresh_from_db()
        self.assertEqual(profile.listing_transfer_deadline, monday)
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(
            page.context['buyer_trust_summary']['listing_transfer_deadline'], monday,
        )
        # Changing unrelated profile fields does not recalculate the deadline.
        profile.condition_status = 'satisfied'
        profile.save(update_fields=['condition_status'])
        profile.refresh_from_db()
        self.assertEqual(profile.listing_transfer_deadline, monday)

        # Authorized correction preserves the original date and audits the change.
        correct_deadline(
            profile, corrected_date=date(2026, 10, 13),
            reason='Bank confirmed observed closure correction', actor=self.admin,
        )
        profile.refresh_from_db()
        self.assertEqual(profile.listing_transfer_deadline, monday)
        self.assertEqual(profile.listing_transfer_deadline_corrected_date, date(2026, 10, 13))
        self.assertTrue(AuditLog.objects.filter(action='Trust deadline corrected').exists())
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(
            page.context['buyer_trust_summary']['listing_transfer_deadline'],
            date(2026, 10, 13),
        )
        with self.assertRaises(PermissionError):
            correct_deadline(
                profile, corrected_date=date(2026, 10, 14),
                reason='Agent attempted correction', actor=self.agent.user,
            )

    def test_deposit_deadline_correction_endpoint_and_inferred_legacy_label(self):
        friday = date(2026, 10, 9)
        file = self.make_file('Deadline Correction Endpoint Road')
        entry = post_trust_deposit(
            file, amount_cents=to_cents('500'), date_received=friday,
            date_deposited=friday, date_cleared=friday, payer='Payer',
            method='cheque', reference='CORR-1', actor=self.admin,
        )
        response = self.client.post('/reports/trust-compliance/deadline-correction/', {
            'kind': 'deposit', 'target_id': entry.pk,
            'corrected_date': '2026-10-13', 'reason': 'Approved correction',
        })
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        self.assertEqual(entry.deadline_date, date(2026, 10, 12))
        self.assertEqual(entry.deadline_corrected_date, date(2026, 10, 13))
        self.assertEqual(entry_deadline_info(entry)['basis'], 'Corrected')
        # Unauthorized agent cannot submit the correction.
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        response = agent_client.post('/reports/trust-compliance/deadline-correction/', {
            'kind': 'deposit', 'target_id': entry.pk,
            'corrected_date': '2026-10-14', 'reason': 'Unauthorized',
        })
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        entry.refresh_from_db()
        self.assertEqual(entry.deadline_corrected_date, date(2026, 10, 13))

        # Legacy row without stored deadline is explicitly inferred.
        legacy_entry = post_trust_deposit(
            file, amount_cents=to_cents('100'), date_received=friday,
            date_deposited=friday, date_cleared=friday, payer='Legacy',
            method='cheque', reference='LEG-1', actor=self.admin,
        )
        TrustDeposit.objects.filter(pk=legacy_entry.pk).update(
            deadline_date=None, deadline_source_date=None,
            deadline_holiday_revision='', deadline_calculated_at=None,
        )
        legacy_entry.refresh_from_db()
        self.assertEqual(entry_deadline_info(legacy_entry)['basis'], 'Inferred (legacy)')

    def test_holiday_year_review_completeness_and_warnings(self):
        today = self.today
        BusinessHoliday.objects.create(
            date=date(today.year, 1, 1), name="New Year's Day", confirmed=True,
            source='Official',
        )
        warnings = holiday_configuration_warnings(today)
        self.assertTrue(any('has not been reviewed' in w for w in warnings))
        self.assertTrue(any(str(today.year + 1) in w for w in warnings))
        # Single confirmed holiday does not make the year complete.
        response = self.client.post('/reports/trust-compliance/holidays/', {
            'action': 'review_year', 'year': today.year, 'notes': 'Reviewed',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(BusinessHolidayCalendarReview.objects.filter(year=today.year).exists())
        warnings = holiday_configuration_warnings(today)
        self.assertFalse(any(str(today.year) in w and 'has not been reviewed' in w for w in warnings))
        # Unconfirmed candidates block review completion and show warnings.
        candidate = BusinessHoliday.objects.create(
            date=date(today.year + 1, 1, 1), name="New Year's Day",
            confirmed=False, source='Candidate',
        )
        warnings = holiday_configuration_warnings(today)
        self.assertTrue(any('unconfirmed candidate' in w for w in warnings))
        response = self.client.post('/reports/trust-compliance/holidays/', {
            'action': 'review_year', 'year': today.year + 1,
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(BusinessHolidayCalendarReview.objects.filter(year=today.year + 1).exists())
        self.assertFalse(candidate.confirmed)
