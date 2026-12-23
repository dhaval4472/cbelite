"""Expanded trust-module reviewable services, safety tests and reports."""
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.utils import timezone

from core.money import to_cents
from core.models import BusinessConfig, AuditLog
from tests.helpers import create_admin, create_agent, create_file
from transactions.models import (
    BusinessHoliday, NonTrustReceipt, QuickBooksReconciliation, TrustDeposit,
    TrustFileProfile, TrustPeriodLock, TrustPayout,
)
from transactions.services import (
    commission_payout_summary, trust_current_balance_cents,
    trust_ledger_trial_balance, trust_transactions,
)
from transactions.trust_workflow import (
    cleared_available_cents, close_trust_file, deposit_deadline,
    disbursements_journal,
    file_trust_summary, fiscal_year_bounds, is_late_deposit, late_deposits,
    lock_period, mark_deposit_cleared, outstanding_items, period_is_locked,
    post_trust_deposit, post_trust_payout, receipts_journal,
    record_non_trust_receipt, reverse_deposit_nsf, reverse_payout,
    save_reconciliation_record, set_trust_hold, stale_balances,
    trust_profile_for, unlock_period, year_end_package,
)


def add_billing_side(file, side_name, commission, brokerage_contact=None):
    amount = Decimal(str(commission))
    gst = (amount * Decimal('0.05')).quantize(Decimal('0.01'))
    from billing.models import BillingSide
    return BillingSide.objects.create(
        file=file, side=side_name, brokerage_contact=brokerage_contact,
        commission_mode='$', entered_value=amount,
        commission_amount_cents=to_cents(amount),
        gst_cents=to_cents(gst),
        total_cents=to_cents(amount + gst),
        calculation_state='draft',
    )


def set_commission_total_15000(file):
    add_billing_side(file, 'buyer', '0')
    add_billing_side(file, 'seller', '14285.71')


class TrustAcceptanceTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('trust.spec@cbelite.ca', 'Trust', 'Spec')
        self.today = timezone.localdate()
        self.base = self.today - timedelta(days=20)
        self.file = create_file(
            self.agent, '10 Trust Spec Street', representation='seller',
            status='active',
        )
        set_commission_total_15000(self.file)

    def _deposit(self, amount='10000', received=None, deposited=None,
                 cleared=None, payer='Original Depositor', **extra):
        received = received or self.base
        deposited = deposited or self.base + timedelta(days=1)
        return post_trust_deposit(
            self.file, amount_cents=to_cents(amount),
            date_received=received, date_deposited=deposited,
            date_cleared=cleared, payer=payer, method='e_transfer',
            reference='REF-1', notes=extra.pop('notes', ''),
            actor=self.admin, **extra,
        )

    def _payout(self, payment_type='listing_brokerage', amount='1000', paid_to='Payee',
                date_paid=None, reference='CHQ-1', **extra):
        return post_trust_payout(
            self.file, payment_type=payment_type,
            amount_cents=to_cents(amount),
            date_paid=date_paid or self.base + timedelta(days=5),
            paid_to=paid_to, method='cheque', reference=reference,
            notes=extra.pop('notes', ''), actor=self.admin, **extra,
        )

    def test_cleared_deposit_10000_against_expected_15000_shows_5000_needed(self):
        deposit = self._deposit(cleared=self.base + timedelta(days=2))
        self.assertEqual(deposit.receipt_no, 1)
        self.assertEqual(deposit.status_label, 'Cleared')
        self.assertEqual(cleared_available_cents(self.file), to_cents('10000'))
        summary = commission_payout_summary(self.file)
        self.assertEqual(summary['expected_cents'], to_cents('15000'))
        self.assertEqual(summary['shortfall_cents'], to_cents('5000'))
        self.assertEqual(summary['status'], 'shortfall')
        self.assertEqual(self.file.trust_profile.status, 'open')

    def test_cleared_deposit_20000_shows_5000_excess_without_auto_return(self):
        self._deposit('20000', cleared=self.base + timedelta(days=2))
        summary = commission_payout_summary(self.file)
        self.assertEqual(summary['excess_cents'], to_cents('5000'))
        self.assertEqual(summary['status'], 'excess')
        self.assertTrue(summary['can_record_lawyer'])
        self.assertEqual(TrustPayout.objects.count(), 0)
        # No automatic return/payment entry was created.
        self.assertEqual(trust_current_balance_cents(self.file), to_cents('20000'))

    def test_payout_before_funds_clear_is_blocked(self):
        self._deposit('10000', cleared=None)
        self.assertEqual(cleared_available_cents(self.file), 0)
        # Legacy-style posted balance sees funds, but strict reviewed service
        # blocks because the deposit is not marked cleared.
        self.assertEqual(trust_current_balance_cents(self.file), to_cents('10000'))
        with self.assertRaisesRegex(ValueError, 'cleared funds'):
            self._payout(
                'deposit_refund', '1000', paid_to='Original Depositor',
                reference='CHQ-UNCLR',
            )
        self.assertEqual(TrustPayout.objects.count(), 0)
        mark_deposit_cleared(
            TrustDeposit.objects.get(), self.base + timedelta(days=2), actor=self.admin,
        )
        self.assertEqual(cleared_available_cents(self.file), to_cents('10000'))
        self._payout(
            'deposit_refund', '1000', paid_to='Original Depositor',
            reference='CHQ-UNCLR',
        )
        with self.assertRaisesRegex(ValueError, 'matching trust payment was already recorded'):
            self._payout(
                'deposit_refund', '1000', paid_to='Original Depositor',
                reference='CHQ-UNCLR',
            )
        self.assertEqual(TrustPayout.objects.count(), 1)

    def test_brokerage_transfer_blocked_before_required_outside_brokerage_paid(self):
        file = create_file(
            self.agent, '11 Outside First Street', representation='seller',
            status='active',
        )
        # Opposite side 4,285.71 + GST = 4,500; our side 10,000 + GST = 10,500.
        add_billing_side(file, 'buyer', '4285.71')
        add_billing_side(file, 'seller', '10000')
        post_trust_deposit(
            file, amount_cents=to_cents('15000'),
            date_received=self.base, date_deposited=self.base + timedelta(days=1),
            date_cleared=self.base + timedelta(days=2), payer='Seller Lawyer',
            method='cheque', reference='DEP-1', actor=self.admin,
        )
        profile = trust_profile_for(file)
        profile.condition_status = 'satisfied'
        profile.save(update_fields=['condition_status'])
        from transactions.services import start_commission_payout
        start_commission_payout(file, actor=self.admin)
        with self.assertRaisesRegex(ValueError, 'outside brokerage share'):
            post_trust_payout(
                file, payment_type='brokerage_account',
                amount_cents=to_cents('10500'),
                date_paid=self.base + timedelta(days=5),
                paid_to='CB Elite', reference='TRF-1', actor=self.admin,
            )
        self.assertEqual(file.trust_payouts.count(), 0)
        post_trust_payout(
            file, payment_type='outside_brokerage',
            amount_cents=to_cents('4500'),
            date_paid=self.base + timedelta(days=5),
            paid_to='Other Brokerage', reference='CHQ-OUT-1', actor=self.admin,
            date_cleared=self.base + timedelta(days=6),
        )
        post_trust_payout(
            file, payment_type='brokerage_account',
            amount_cents=to_cents('10500'),
            date_paid=self.base + timedelta(days=6),
            paid_to='CB Elite', reference='TRF-1', actor=self.admin,
        )
        self.assertEqual(trust_current_balance_cents(file), 0)
        profile.refresh_from_db()
        profile.status = 'open'
        profile.save(update_fields=['status'])
        closed = close_trust_file(file, actor=self.admin)
        self.assertEqual(closed.status, 'closed')

    def test_conditional_refund_to_unauthorized_recipient_is_blocked(self):
        self._deposit('5000', cleared=self.base + timedelta(days=2), payer='Buyer One')
        with self.assertRaisesRegex(ValueError, 'original depositor'):
            self._payout('deposit_refund', '5000', paid_to='Someone Else',
                         date_paid=self.base + timedelta(days=5))
        self.assertEqual(TrustPayout.objects.count(), 0)
        self._payout('deposit_refund', '5000', paid_to='Buyer One',
                     date_paid=self.base + timedelta(days=5))
        self.assertEqual(trust_current_balance_cents(self.file), 0)

    def test_friday_deadline_and_holiday_calendar(self):
        friday = date(2026, 12, 18)
        self.assertEqual(friday.weekday(), 4)
        self.assertEqual(deposit_deadline(friday), date(2026, 12, 21))
        BusinessHoliday.objects.create(date=date(2026, 12, 21), name='Test holiday')
        self.assertEqual(deposit_deadline(friday), date(2026, 12, 22))
        # Late deposit requires a note and is flagged.
        late_received = self.today - timedelta(days=10)
        late_deposited = late_received + timedelta(days=5)
        with self.assertRaisesRegex(ValueError, 'late deposit needs a note'):
            self._deposit('100', received=late_received, deposited=late_deposited)
        entry = self._deposit(
            '100', received=late_received, deposited=late_deposited,
            notes='Bank delay explained by branch.',
        )
        self.assertTrue(is_late_deposit(entry))
        self.assertEqual(late_deposits()['count'], 1)

    def test_file_with_cent_balance_cannot_close_zero_balance_can(self):
        self._deposit('0.01', received=self.today - timedelta(days=2),
                      deposited=self.today - timedelta(days=1),
                      cleared=self.today)
        with self.assertRaisesRegex(ValueError, 'close only at zero balance'):
            close_trust_file(self.file, actor=self.admin)
        self.assertEqual(self.file.trust_profile.status, 'open')
        other = create_file(self.agent, '12 Zero Close Road', representation='buyer')
        profile = close_trust_file(other, actor=self.admin)
        self.assertEqual(profile.status, 'closed')

    def test_nsf_after_payout_records_reversal_urgent_shortfall_once(self):
        deposit = self._deposit('10000', cleared=self.base + timedelta(days=2))
        self._payout('deposit_refund', '9000', paid_to='Original Depositor',
                     date_paid=self.base + timedelta(days=5))
        reversal, already = reverse_deposit_nsf(
            deposit, reversal_date=self.base + timedelta(days=8),
            actor=self.admin, reason='Bank returned cheque NSF',
        )
        self.assertFalse(already)
        self.assertEqual(reversal.payment_type, 'nsf_reversal')
        self.assertEqual(trust_current_balance_cents(self.file), to_cents('-9000'))
        profile = self.file.trust_profile
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        self.assertIn('urgent shortfall', profile.hold_reason.lower())
        self.assertIn('$9,000.00', profile.hold_reason)
        # Second attempt never creates a second reversal.
        again, already_again = reverse_deposit_nsf(
            deposit, reversal_date=self.base + timedelta(days=9),
            actor=self.admin, reason='Retry',
        )
        self.assertTrue(already_again)
        self.assertEqual(again.pk, reversal.pk)
        self.assertEqual(TrustPayout.objects.filter(reverses_deposit=deposit).count(), 1)
        # Original posted deposit remains immutable.
        deposit.refresh_from_db()
        self.assertEqual(deposit.amount_cents, to_cents('10000'))

    def test_backdated_entry_creating_historical_negative_balance_is_blocked(self):
        self._deposit('10000', cleared=self.base + timedelta(days=2))
        self._payout('deposit_refund', '8000', paid_to='Original Depositor',
                     date_paid=self.base + timedelta(days=10))
        # Add later cleared funds so current total is enough, while a backdated
        # payout before the earlier payout would make the historical position negative.
        self._deposit(
            '5000', received=self.base + timedelta(days=11),
            deposited=self.base + timedelta(days=11),
            cleared=self.base + timedelta(days=12), payer='Later Depositor',
        )
        # A backdated refund cannot draw on a later depositor's uncleared/future
        # funds; the earlier approved refund remains the only payout.
        with self.assertRaisesRegex(ValueError, 'original depositor|cleared funds|remaining'):
            self._payout('deposit_refund', '5000', paid_to='Later Depositor',
                         date_paid=self.base + timedelta(days=5), reference='CHQ-BACK')
        self.assertEqual(self.file.trust_payouts.count(), 1)

    def test_reversal_is_immutable_and_cannot_post_twice(self):
        deposit = self._deposit('5000', cleared=self.base + timedelta(days=2))
        payout = self._payout('deposit_refund', '1000', paid_to='Original Depositor')
        reversal_payout, first = reverse_deposit_nsf(
            deposit, reversal_date=self.base + timedelta(days=6),
            actor=self.admin, reason='Returned',
        )
        self.assertFalse(first)
        self.assertTrue(reverse_deposit_nsf(
            deposit, reversal_date=self.base + timedelta(days=6),
            actor=self.admin, reason='Returned again',
        )[1])
        credit, first_credit = reverse_payout(
            payout, reversal_date=self.base + timedelta(days=7),
            actor=self.admin, reason='Wrong payee',
        )
        self.assertFalse(first_credit)
        credit_again, second_credit = reverse_payout(
            payout, reversal_date=self.base + timedelta(days=7),
            actor=self.admin, reason='Retry',
        )
        self.assertTrue(second_credit)
        self.assertEqual(credit.pk, credit_again.pk)
        self.assertEqual(TrustDeposit.objects.filter(reverses_payout=payout).count(), 1)
        payout.refresh_from_db()
        self.assertEqual(payout.amount_cents, to_cents('1000'))

    def test_deposit_held_by_builder_and_non_trust_receipt_do_not_inflate_trust(self):
        profile = trust_profile_for(self.file)
        profile.deal_type = 'shay_homes'
        profile.initial_deposit_held_by_builder = True
        profile.save(update_fields=['deal_type', 'initial_deposit_held_by_builder'])
        self.assertEqual(trust_current_balance_cents(self.file), 0)
        self.assertEqual(cleared_available_cents(self.file), 0)
        self.assertEqual(trust_transactions(self.file), [])

        receipt = record_non_trust_receipt(
            self.file, amount_cents=to_cents('5000'), received_on=self.today,
            source='buyer_commission', reference='CHEQ-1', actor=self.admin,
        )
        self.assertEqual(receipt.source, 'buyer_commission')
        self.assertEqual(trust_current_balance_cents(self.file), 0)
        self.assertEqual(receipts_journal()['count'], 0)
        summary = file_trust_summary(self.file)
        self.assertEqual(len(summary['non_trust_receipts']), 1)
        self.assertEqual(summary['current_balance_cents'], 0)

    def test_agent_actor_cannot_post_trust_entries(self):
        with self.assertRaisesRegex(PermissionError, 'authorized office administrator'):
            post_trust_deposit(
                self.file, amount_cents=1000, date_received=self.base,
                date_deposited=self.base, date_cleared=self.base,
                payer='Buyer', actor=self.agent.user,
            )
        with self.assertRaisesRegex(PermissionError, 'authorized office administrator'):
            post_trust_payout(
                self.file, payment_type='listing_brokerage', amount_cents=100,
                date_paid=self.base, paid_to='X', reference='1',
                actor=self.agent.user,
            )
        self.assertEqual(TrustDeposit.objects.count(), 0)
        self.assertEqual(TrustPayout.objects.count(), 0)

    def test_migrated_historical_entries_keep_individual_dates_and_scans(self):
        d1 = date(2019, 3, 1)
        d2 = date(2019, 5, 1)
        e1 = post_trust_deposit(
            self.file, amount_cents=to_cents('3000'), date_received=d1,
            date_deposited=d1, date_cleared=None, payer='Historical Buyer',
            method='cheque', reference='OLD-1', notes='Migrated entry 1',
            migrated=True, actor=self.admin,
        )
        e2 = post_trust_deposit(
            self.file, amount_cents=to_cents('2000'), date_received=d2,
            date_deposited=d2, date_cleared=None, payer='Historical Buyer',
            method='cheque', reference='OLD-2', notes='Migrated entry 2',
            migrated=True, actor=self.admin,
        )
        self.assertTrue(e1.migrated and e2.migrated)
        self.assertEqual(e1.date_received, d1)
        self.assertEqual(e2.date_received, d2)
        self.assertEqual(TrustDeposit.objects.filter(migrated=True).count(), 2)
        self.assertEqual(trust_current_balance_cents(self.file), to_cents('5000'))

    def test_period_lock_blocks_posting_and_unlock_needs_reason(self):
        # Use the last completed month so the lock rule is date-independent.
        month_end = self.base.replace(day=1) - timedelta(days=1)
        self.base = month_end
        save_reconciliation_record(
            month_end=month_end,
            trust_account_balance_cents=0,
            upload=SimpleUploadedFile(
                'period-lock-evidence.pdf', b'%PDF-1.4 evidence',
                content_type='application/pdf',
            ),
            actor=self.admin,
        )
        lock_period(self.base, actor=self.admin)
        self.assertTrue(period_is_locked(self.base))
        with self.assertRaisesRegex(ValueError, 'locked'):
            self._deposit('1000', received=self.base, deposited=self.base,
                          cleared=self.base + timedelta(days=1))
        with self.assertRaisesRegex(ValueError, 'requires a reason'):
            unlock_period(self.base, actor=self.admin, reason='')
        unlock_period(self.base, actor=self.admin, reason='QuickBooks checked')
        self.assertFalse(period_is_locked(self.base))
        self._deposit('1000', received=self.base, deposited=self.base,
                      cleared=self.base + timedelta(days=1))
        self.assertTrue(AuditLog.objects.filter(action='Trust period unlocked').exists())


class TrustReportTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('trust.report@cbelite.ca', 'Trust', 'Report')
        self.base = date(2026, 6, 1)
        self.file = create_file(
            self.agent, '20 Report Trust Road', representation='seller',
            status='active',
        )
        self.file2 = create_file(
            self.agent, '21 Second Trust Road', representation='buyer',
            status='active',
        )
        # My TZ current date is Dec 2026 so June 2026 is in the past.
        self.d1 = post_trust_deposit(
            self.file, amount_cents=to_cents('10000'),
            date_received=date(2026, 6, 1), date_deposited=date(2026, 6, 2),
            date_cleared=date(2026, 6, 3), payer='Buyer A', method='e_transfer',
            reference='R-1', actor=self.admin,
        )
        self.d2 = post_trust_deposit(
            self.file2, amount_cents=to_cents('2500'),
            date_received=date(2026, 6, 5), date_deposited=date(2026, 6, 8),
            date_cleared=None, payer='Buyer B', method='cheque',
            reference='R-2', actor=self.admin,
        )
        self.p1 = post_trust_payout(
            self.file, payment_type='deposit_refund', amount_cents=to_cents('1000'),
            date_paid=date(2026, 6, 4), paid_to='Buyer A', method='cheque',
            reference='CHQ-0001', date_cleared=date(2026, 6, 5), actor=self.admin,
        )
        self.p2 = post_trust_payout(
            self.file, payment_type='deposit_refund', amount_cents=to_cents('500'),
            date_paid=date(2026, 6, 6), paid_to='Buyer A', method='cheque',
            reference='CHQ-0003', date_cleared=None, actor=self.admin,
        )

    def test_receipts_disbursements_outstanding_reports_reconcile(self):
        receipts = receipts_journal(date(2026, 6, 1), date(2026, 6, 30))
        self.assertEqual(receipts['count'], 2)
        self.assertEqual(receipts['total_cents'], to_cents('12500'))
        self.assertEqual(receipts['rows'][0]['receipt_no'], 1)
        self.assertEqual(receipts['rows'][0]['method'], 'E-transfer')
        self.assertEqual(receipts['total_cents'], sum(
            row['credit_cents'] or 0 for row in trust_transactions(self.file)
        ) + sum(
            row['credit_cents'] or 0 for row in trust_transactions(self.file2)
        ))

        disb = disbursements_journal(date(2026, 6, 1), date(2026, 6, 30))
        self.assertEqual(disb['count'], 2)
        self.assertEqual(disb['total_cents'], to_cents('1500'))
        self.assertEqual([row['reference'] for row in disb['rows']], ['CHQ-0001', 'CHQ-0003'])
        self.assertEqual(disb['gap_count'], 1)
        self.assertIn('not necessarily an error', disb['gap_note'])

        outstanding = outstanding_items()
        self.assertTrue(any(row['entry'].pk == self.p2.pk for row in outstanding['uncleared_payouts']))
        self.assertTrue(any(row['entry'].pk == self.d2.pk for row in outstanding['uncleared_deposits']))
        # An undeposited cheque stays outstanding, not posted.
        undeposited = TrustDeposit.objects.create(
            file=self.file2, amount_cents=to_cents('300'),
            date_received=date(2026, 6, 20), payer='Buyer C',
        )
        outstanding = outstanding_items()
        self.assertTrue(any(row['entry'].pk == undeposited.pk for row in outstanding['undeposited']))
        self.assertEqual(trust_current_balance_cents(self.file2), to_cents('2500'))

    def test_late_stale_year_end_fiscal_and_filed_summary(self):
        # Late deposit: received Friday 2026-06-05, deposited Monday 2026-06-08 is
        # on time actually; create a clearly late one in another file.
        late_file = create_file(self.agent, '22 Late File Road', representation='seller')
        late = post_trust_deposit(
            late_file, amount_cents=to_cents('100'), date_received=date(2026, 6, 1),
            date_deposited=date(2026, 6, 10), date_cleared=date(2026, 6, 11),
            payer='Buyer Late', reference='R-LATE', notes='Late for report test',
            actor=self.admin,
        )
        late_report = late_deposits(date(2026, 6, 1), date(2026, 6, 30))
        self.assertEqual(late_report['count'], 1)
        self.assertEqual(late_report['rows'][0]['entry'], late)
        self.assertGreater(late_report['rows'][0]['days_late'], 0)

        stale = stale_balances(days=30, as_of=date(2026, 8, 1))
        self.assertTrue(any(row['file'].pk == self.file.pk for row in stale['rows']))

        start, end = fiscal_year_bounds(date(2026, 12, 17))
        self.assertEqual(start, date(2026, 6, 1))
        self.assertEqual(end, date(2027, 5, 31))
        package = year_end_package(date(2027, 5, 31))
        self.assertEqual(package['fiscal_year_start'], date(2026, 6, 1))
        self.assertEqual(package['fiscal_year_end'], date(2027, 5, 31))
        self.assertEqual(len(package['trial_balances']), 12)
        self.assertEqual(package['trial_balances'][0]['month_end'], date(2026, 6, 30))
        self.assertEqual(package['trial_balances'][-1]['month_end'], date(2027, 5, 31))
        self.assertEqual(package['receipts']['count'], 3)
        self.assertEqual(package['disbursements']['count'], 2)

        # Trial balance report agrees with underlying posted entries.
        tb = trust_ledger_trial_balance(as_of=date(2026, 6, 30))
        total_rows = sum(row['balance_cents'] for row in tb['all_rows'])
        self.assertEqual(tb['all_total_cents'], total_rows)
        self.assertEqual(tb['all_total_cents'], to_cents('10000') + to_cents('2500') + to_cents('100') - to_cents('1500'))

        summary = file_trust_summary(late_file)
        self.assertEqual(summary['current_balance_cents'], to_cents('100'))
        self.assertEqual(summary['cleared_available_cents'], to_cents('100'))
        self.assertEqual(summary['paid_out_cents'], 0)
        self.assertTrue(summary['attachments'] == [])

    def test_compliance_report_view_permissions_lock_and_reconciliation_upload(self):
        admin_client = Client()
        admin_client.force_login(self.admin)
        response = admin_client.get('/reports/trust-compliance/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Trust compliance reports')
        self.assertContains(response, 'June 1 – May 31')
        self.assertContains(response, 'Receipts journal')
        self.assertContains(response, 'Year-end package')
        self.assertContains(response, 'Buyer A')

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        self.assertRedirects(agent_client.get('/reports/trust-compliance/'), '/', fetch_redirect_response=False)

        # Locking requires a balanced reconciliation of the ended month.
        reconciled = admin_client.post('/reports/trust-compliance/reconciliation/', {
            'month_end': '2026-06',
            'trust_account_balance': '11000.00', 'trial_balance': '0.00',
            'notes': 'June balance review',
            'uploaded_file': SimpleUploadedFile(
                'june-recon.pdf', b'%PDF-1.4 evidence',
                content_type='application/pdf',
            ),
        })
        self.assertRedirects(reconciled, '/reports/trust-compliance/')
        response = admin_client.post('/reports/trust-compliance/period-lock/', {
            'month': '2026-06', 'action': 'lock',
        })
        self.assertRedirects(response, '/reports/trust-compliance/')
        self.assertTrue(period_is_locked(date(2026, 6, 1)))
        response = admin_client.post('/reports/trust-compliance/period-lock/', {
            'month': '2026-06', 'action': 'unlock', 'reason': '',
        })
        self.assertRedirects(response, '/reports/trust-compliance/')
        self.assertTrue(period_is_locked(date(2026, 6, 1)))
        response = admin_client.post('/reports/trust-compliance/period-lock/', {
            'month': '2026-06', 'action': 'unlock', 'reason': 'Reviewed',
        })
        self.assertRedirects(response, '/reports/trust-compliance/')
        self.assertFalse(period_is_locked(date(2026, 6, 1)))

        invalid = admin_client.post('/reports/trust-compliance/reconciliation/', {
            'month_end': '2026-06',
            'trust_account_balance': '12500.00', 'trial_balance': '12500.00',
            'notes': 'June QuickBooks check',
            'uploaded_file': SimpleUploadedFile('bad.txt', b'not allowed', content_type='text/plain'),
        })
        self.assertRedirects(invalid, '/reports/trust-compliance/')
        self.assertEqual(QuickBooksReconciliation.objects.count(), 1)
        valid = admin_client.post('/reports/trust-compliance/reconciliation/', {
            'month_end': '2026-06',
            'trust_account_balance': '11000.00', 'trial_balance': '0.00',
            'notes': 'June QuickBooks check', 'uploaded_file': '',
        })
        self.assertRedirects(valid, '/reports/trust-compliance/')
        recon = QuickBooksReconciliation.objects.get()
        self.assertEqual(recon.trust_account_balance_cents, to_cents('11000'))
        self.assertEqual(recon.trial_balance_cents, to_cents('11000'))
        self.assertEqual(recon.difference_cents, 0)
        # Agents cannot use reconciliation/lock endpoints.
        for url in (
            '/reports/trust-compliance/period-lock/',
            '/reports/trust-compliance/reconciliation/',
        ):
            response = agent_client.post(url, {})
            self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)

    def test_trust_profile_and_reversal_ui_endpoints_admin_only(self):
        config = BusinessConfig.get_singleton()
        config.trust_reviewed_workflow_enabled = True
        config.save(update_fields=['trust_reviewed_workflow_enabled'])
        admin_client = Client()
        admin_client.force_login(self.admin)
        response = admin_client.post(f'/files/{self.file.pk}/trust/profile/', {
            'side': 'seller', 'deal_type': 'new_home', 'status': 'open',
            'condition_status': 'satisfied', 'acceptance_date': '2026-06-01',
            'buyer_lawyer': 'Buyer Law', 'seller_lawyer': 'Seller Law',
            'other_brokerage': '', 'initial_deposit_held_by_builder': '',
            'hold_reason': '',
        })
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=trust')
        profile = self.file.trust_profile
        profile.refresh_from_db()
        self.assertEqual(profile.deal_type, 'new_home')
        self.assertEqual(profile.condition_status, 'satisfied')
        # Hold toggle blocks payout and reopen restores.
        response = admin_client.post(f'/files/{self.file.pk}/trust/hold/', {
            'action': 'hold', 'hold_reason': 'Disputed deposit',
        })
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=trust')
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        admin_client.post(f'/files/{self.file.pk}/trust/hold/', {
            'action': 'open', 'reason': 'Dispute resolved with written instructions',
        })
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'open')
        # Clear deposit endpoint is admin-only and does not alter amount.
        response = admin_client.post(
            f'/files/{self.file.pk}/trust/deposit/{self.d1.pk}/clear/',
            {'cleared_date': '2026-06-03'},
        )
        self.assertRedirects(
            response,
            f'/files/{self.file.pk}/?tab=trust#trust-row-deposit-{self.d1.pk}',
        )
        # Reverse a posted payout via UI endpoint with reason.
        response = admin_client.post(
            f'/files/{self.file.pk}/trust/payout/{self.p1.pk}/reverse/',
            {'reversal_date': '2026-06-07', 'reason': 'Wrong payee'},
        )
        reversal = TrustDeposit.objects.get(reverses_payout=self.p1)
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=trust#trust-row-deposit-{reversal.pk}')

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        response = agent_client.post(f'/files/{self.file.pk}/trust/hold/', {'action': 'hold'})
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
