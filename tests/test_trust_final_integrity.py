"""Independent financial integrity regression tests for the final Trust release."""
import io
import zipfile
from datetime import date, timedelta
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.utils import timezone

from contacts.models import Contact, FileContact
from core.models import AuditLog
from core.money import to_cents
from tests.test_trust_six_fixes import SixFixesTestBase, add_billing_side
from transactions.models import (
    QuickBooksReconciliation, TrustBalancePayment, TrustDeposit,
    TrustFileProfile, TrustPayout, TrustPeriodLock, TrustRefundAllocation,
)
from transactions.services import (
    commission_payout_summary, transaction_workflow,
    trust_current_balance_cents, trust_ledger_trial_balance,
)
from transactions.trust_workflow import (
    _all_refund_sources, actual_portal_trust_balance_cents,
    adjustments_journal, buyer_deposit_transfer_figures,
    cleared_available_cents, disbursements_journal, journal_reconciliation,
    late_deposits, ledger_fingerprint, lock_period, mark_deposit_cleared,
    outstanding_items, post_trust_deposit, post_trust_payout,
    receipts_journal, reverse_deposit_nsf, reverse_payout,
    save_reconciliation_record, trust_profile_for, void_trust_entry,
    year_end_package,
)

NOV1 = date(2026, 11, 1)
NOV2 = date(2026, 11, 2)
NOV10 = date(2026, 11, 10)
NOV12 = date(2026, 11, 12)
NOV13 = date(2026, 11, 13)
NOV15 = date(2026, 11, 15)
NOV19 = date(2026, 11, 19)
NOV20 = date(2026, 11, 20)
NOV25 = date(2026, 11, 25)
NOV26 = date(2026, 11, 26)
NOV30 = date(2026, 11, 30)
DEC2 = date(2026, 12, 2)
DEC5 = date(2026, 12, 5)
DEC18 = date(2026, 12, 18)
JUN1 = date(2026, 6, 1)
JUN2 = date(2026, 6, 2)
JUN30 = date(2026, 6, 30)
JUL15 = date(2026, 7, 15)
MAY31_2027 = date(2027, 5, 31)


class FinalIntegrityBase(SixFixesTestBase):
    def setUp(self):
        super().setUp()
        self.assertGreaterEqual(self.today, DEC18)

    def _deposit(self, file, amount='1000', *, payer='Customer A',
                 received=NOV10, deposited=NOV10, cleared=NOV10,
                 reference='DEP-1'):
        return post_trust_deposit(
            file, amount_cents=to_cents(amount), date_received=received,
            date_deposited=deposited, date_cleared=cleared, payer=payer,
            method='cheque', reference=reference, actor=self.admin,
        )

    def _balance(self, file, amount='1000', *, payer='Lawyer LLP',
                 received=NOV10, deposited=NOV10, cleared=NOV10,
                 reference='BAL-1'):
        return TrustBalancePayment.objects.create(
            file=file, amount_cents=to_cents(amount), received_from=payer,
            payer=payer, method='cheque', reference=reference,
            date_received=received, date_deposited=deposited,
            date_cleared=cleared, created_by=self.admin,
        )

    def _adjustment(self, file, amount, *, effective=NOV12, received=None,
                    notes='Clerical correction', balance=False):
        model = TrustBalancePayment if balance else TrustDeposit
        kwargs = {
            'file': file, 'amount_cents': to_cents(amount),
            'date_received': received or effective, 'date_deposited': effective,
            'notes': notes, 'created_by': self.admin,
            'reference': 'ADJ-1',
        }
        if balance:
            kwargs.update(received_from='Office adjustment', payer='Office adjustment')
        else:
            kwargs.update(payer='Office adjustment')
        return model.objects.create(**kwargs)

    def _refund(self, file, amount, payee, *, date_paid, reference='REF-1',
                **extra):
        return post_trust_payout(
            file, payment_type='deposit_refund', amount_cents=to_cents(amount),
            date_paid=date_paid, paid_to=payee, method='cheque',
            reference=reference, actor=self.admin, **extra,
        )

    def _make_buyer_new_home(self, address='New Home Integrity Road'):
        file = self.make_file(address, representation='buyer', deal_type='new_home')
        add_billing_side(file, 'buyer', '14285.71')
        return file


class GroupABackdatedRefundTimelineTests(FinalIntegrityBase):
    def test_refund_cheque_sample_requires_matching_source(self):
        file = self.make_file('Trust refund sample')
        deposit = self._deposit(file, '1000', payer='Customer A', reference='A-1')
        self.admin.designation = 'broker'
        self.admin.save(update_fields=['designation'])
        url = f'/files/{file.pk}/trust/cheque-preview/'
        data = {
            'payment_type': 'deposit_refund', 'amount': '1000', 'method': 'cheque',
            'paid_to': 'Customer A', 'date_paid': NOV15, 'cheque_date': NOV15,
            'reference': 'REF-1', 'refund_of_deposit': deposit.pk,
        }
        self.assertEqual(self.client.post(url, dict(data, paid_to='Unknown')).status_code, 400)
        self.assertEqual(self.client.post(url, data)['Content-Type'], 'application/pdf')
        self.assertFalse(file.trust_payouts.exists())

    def test_a1_backdated_double_refund_same_deposit_is_rejected(self):
        file = self.make_file('A1 Backdated Double Refund Road')
        deposit_a = self._deposit(file, '1000', payer='Customer A', reference='A-1')
        self._deposit(file, '1000', payer='Customer B', reference='B-1')
        first = self._refund(
            file, '1000', 'Customer A', date_paid=NOV20, reference='REF-A-N20',
        )
        self.assertEqual(first.refund_of_deposit, deposit_a)
        with self.assertRaisesRegex(ValueError, 'already been fully refunded'):
            self._refund(
                file, '1000', 'Customer A', date_paid=NOV15,
                reference='REF-A-N15',
            )
        # The invoice/deposit-specific authorization still fails via the UI too.
        response = self.client.post(f'/files/{file.pk}/trust/payout/', {
            'payment_type': 'deposit_refund', 'amount': '1000',
            'paid_to': 'Customer A', 'method': 'cheque',
            'date_paid': NOV15.isoformat(), 'reference': 'REF-A-UI',
            'notes': 'Backdated duplicate attempt',
            'refund_of_deposit': str(deposit_a.pk),
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already been fully refunded')
        refunds = TrustPayout.objects.filter(
            file=file, payment_type='deposit_refund',
        )
        self.assertEqual(refunds.count(), 1)
        self.assertEqual(
            sum(a.amount_cents for a in refunds.get().refund_allocations.all()),
            to_cents('1000'),
        )

    def test_a2_partial_backdated_refund_over_allocation_rejected(self):
        file = self.make_file('A2 Partial Over Allocate Road')
        deposit = self._deposit(file, '5000', payer='Customer A')
        self._refund(file, '2000', 'Customer A', date_paid=NOV20, reference='PART-1')
        with self.assertRaisesRegex(ValueError, 'exceeds the original refundable amount'):
            self._refund(
                file, '3500', 'Customer A', date_paid=NOV15, reference='PART-2',
            )
        self.assertEqual(file.trust_payouts.count(), 1)
        self.assertEqual(
            sum(
                allocation.amount_cents
                for allocation in TrustRefundAllocation.objects.filter(deposit=deposit)
            ),
            to_cents('2000'),
        )

    def test_a3_partial_backdated_refund_within_remaining_allowed(self):
        file = self.make_file('A3 Partial Within Limit Road')
        deposit = self._deposit(file, '5000', payer='Customer A')
        self._refund(file, '2000', 'Customer A', date_paid=NOV20, reference='PART-1')
        second = self._refund(
            file, '3000', 'Customer A', date_paid=NOV15, reference='PART-2',
        )
        self.assertEqual(second.amount_cents, to_cents('3000'))
        self.assertEqual(file.trust_payouts.count(), 2)
        self.assertEqual(
            sum(
                allocation.amount_cents
                for allocation in TrustRefundAllocation.objects.filter(deposit=deposit)
            ),
            to_cents('5000'),
        )
        source = next(
            item for item in _all_refund_sources(file)
            if item['kind'] == 'deposit' and item['entry'].pk == deposit.pk
        )
        self.assertEqual(source['remaining_cents'], 0)
        self.assertEqual(trust_current_balance_cents(file), 0)

    def test_a4_replacement_refund_before_reversal_effective_date_rejected(self):
        file = self.make_file('A4 Overlap Reversal Road')
        deposit = self._deposit(file, '5000', payer='Customer A')
        first = self._refund(
            file, '5000', 'Customer A', date_paid=NOV15, reference='REF-ORIG',
        )
        reverse_payout(
            first, reversal_date=NOV25, actor=self.admin,
            reason='Refund cheque returned before replacement',
        )
        with self.assertRaisesRegex(
            ValueError, 'already been fully refunded|over-allocat|exceeds',
        ):
            self._refund(
                file, '5000', 'Customer A', date_paid=NOV20,
                reference='REF-OVERLAP',
            )
        self.assertEqual(
            TrustPayout.objects.filter(
                file=file, payment_type='deposit_refund',
            ).count(), 1,
        )
        # Source history is preserved; reversal restores exactly once.
        source = next(
            item for item in _all_refund_sources(file)
            if item['kind'] == 'deposit' and item['entry'].pk == deposit.pk
        )
        self.assertEqual(source['remaining_cents'], to_cents('5000'))
        self.assertEqual(source['reversed_cents'], to_cents('5000'))

    def test_a5_replacement_after_reversal_effective_date_allowed(self):
        file = self.make_file('A5 Replacement After Reversal Road')
        deposit = self._deposit(file, '5000', payer='Customer A')
        first = self._refund(
            file, '5000', 'Customer A', date_paid=NOV15, reference='REF-ORIG',
        )
        reverse_payout(
            first, reversal_date=NOV25, actor=self.admin,
            reason='Original refund returned',
        )
        replacement = self._refund(
            file, '5000', 'Customer A', date_paid=NOV26, reference='REF-REPL',
        )
        self.assertEqual(replacement.amount_cents, to_cents('5000'))
        self.assertEqual(
            TrustPayout.objects.filter(
                file=file, payment_type='deposit_refund',
            ).exclude(reverses_deposit__isnull=False).count(), 2,
        )
        active_allocations = TrustRefundAllocation.objects.filter(
            deposit=deposit, payout__isnull=False,
            payout__is_void=False,
        ).exclude(
            payout__pk__in=TrustDeposit.objects.filter(
                reverses_payout__isnull=False,
            ).values_list('reverses_payout_id', flat=True),
        )
        self.assertEqual(
            sum(row.amount_cents for row in active_allocations),
            to_cents('5000'),
        )
        self.assertEqual(trust_current_balance_cents(file), 0)

    def test_a6_identical_depositor_names_require_explicit_source_selection(self):
        file = self.make_file('A6 Identical Names Road')
        first_source = self._deposit(
            file, '1000', payer='John Smith', reference='JS-1',
        )
        second_source = self._deposit(
            file, '1000', payer='John Smith', reference='JS-2',
        )
        with self.assertRaisesRegex(ValueError, 'Choose the original refund source'):
            self._refund(file, '1000', 'John Smith', date_paid=NOV20, reference='AUTO')
        self.assertEqual(file.trust_payouts.count(), 0)
        response = self.client.post(f'/files/{file.pk}/trust/payout/', {
            'payment_type': 'deposit_refund', 'amount': '1000',
            'paid_to': 'John Smith', 'method': 'cheque',
            'date_paid': NOV20.isoformat(), 'reference': 'UI-AMBIG',
            'notes': 'Ambiguous attempt',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Choose the original refund source')
        explicit = self._refund(
            file, '1000', 'John Smith', date_paid=NOV20, reference='EXPLICIT',
            refund_deposit_id=second_source.pk,
        )
        self.assertEqual(explicit.refund_of_deposit, second_source)
        allocation = explicit.refund_allocations.get()
        self.assertEqual(allocation.deposit_id, second_source.pk)
        self.assertFalse(
            TrustRefundAllocation.objects.filter(deposit=first_source).exists()
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('1000'))

    def test_a7_duplicate_submission_creates_one_transaction_and_allocation(self):
        file = self.make_file('A7 Duplicate Submission Road')
        deposit = self._deposit(file, '1000', payer='Customer A')
        payload = {
            'payment_type': 'deposit_refund', 'amount': '1000',
            'paid_to': 'Customer A', 'method': 'cheque',
            'date_paid': NOV20.isoformat(), 'reference': 'DUP-A7',
            'notes': 'Duplicate request',
            'refund_of_deposit': str(deposit.pk),
        }
        first = self.client.post(f'/files/{file.pk}/trust/payout/', payload)
        second = self.client.post(f'/files/{file.pk}/trust/payout/', payload)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(file.trust_payouts.filter(payment_type='deposit_refund').count(), 1)
        self.assertEqual(
            TrustRefundAllocation.objects.filter(deposit=deposit).count(), 1,
        )


class GroupBNegativeAdjustmentClearedFundsTests(FinalIntegrityBase):
    def test_b1_b2_b3_b4_b5_negative_adjustment_reduces_available_and_blocks_overpayout(self):
        file = self.make_file('B1-B5 Adjustment Road')
        deposit = self._deposit(file, '1000', payer='Customer A', cleared=NOV10)
        adjustment = self._adjustment(file, '-250', effective=NOV12)
        self.assertEqual(trust_current_balance_cents(file), to_cents('750'))
        self.assertEqual(cleared_available_cents(file), to_cents('750'))
        self.assertEqual(cleared_available_cents(file, as_of=NOV12), to_cents('750'))

        uncleared = self._deposit(
            file, '250', payer='Customer B', received=NOV13, deposited=NOV13,
            cleared=None, reference='DEP-UNCLEARED',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('1000'))
        self.assertEqual(cleared_available_cents(file), to_cents('750'))
        summary = commission_payout_summary(file)
        self.assertEqual(summary['pending_clearance_cents'], to_cents('250'))

        with self.assertRaisesRegex(ValueError, 'cleared funds|available'):
            self._refund(
                file, '1000', 'Customer A', date_paid=NOV15, reference='TOO-MUCH',
                refund_deposit_id=deposit.pk,
            )
        self.assertEqual(file.trust_payouts.count(), 0)

        allowed = self._refund(
            file, '750', 'Customer A', date_paid=NOV15, reference='EXACT-AVAILABLE',
            refund_deposit_id=deposit.pk,
        )
        self.assertEqual(allowed.amount_cents, to_cents('750'))
        self.assertEqual(cleared_available_cents(file), 0)
        self.assertEqual(trust_current_balance_cents(file), to_cents('250'))

        mark_deposit_cleared(uncleared, DEC2, actor=self.admin)
        self.assertEqual(cleared_available_cents(file), to_cents('250'))
        self.assertEqual(trust_current_balance_cents(file), to_cents('250'))

    def test_b6_live_style_adjustment_and_uncleared_payment_figures_and_ui(self):
        file = self.make_file('B6 Live Style Road')
        self._deposit(file, '5000', payer='Customer A', cleared=NOV10)
        self._adjustment(
            file, '-4999', effective=NOV12, notes='Clerk correction for duplicate receipt',
        )
        self._balance(
            file, '14279', payer='Lawyer LLP', received=NOV13, deposited=NOV13,
            cleared=None, reference='BAL-14279',
        )
        self.assertEqual(trust_current_balance_cents(file), to_cents('14280'))
        self.assertEqual(cleared_available_cents(file), to_cents('1'))
        summary = commission_payout_summary(file)
        self.assertEqual(summary['pending_clearance_cents'], to_cents('14279'))
        self.assertEqual(summary['cleared_available_cents'], to_cents('1'))
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['trust_current_cents'], to_cents('14280'))
        self.assertEqual(page.context['trust_cleared_available_cents'], to_cents('1'))
        self.assertEqual(page.context['trust_awaiting_clearance_cents'], to_cents('14279'))
        self.assertContains(
            page, 'Only $1.00 is currently available for payment. $14,279.00 is awaiting bank clearance.',
        )
        with self.assertRaises(ValueError):
            self._refund(
                file, '2', 'Customer A', date_paid=NOV15, reference='OVER-AVAIL',
                refund_deposit_id=file.trust_deposits.filter(
                    amount_cents__gt=0,
                ).first().pk,
            )
        self.assertEqual(file.trust_payouts.count(), 0)

    def test_b7_negative_balance_payment_adjustment_consistent_for_transfers(self):
        file = self.make_file(
            'B7 Balance Adjustment Road', representation='buyer',
        )
        contact = Contact.objects.create(company='Listing Realty Ltd.')
        FileContact.objects.create(
            file=file, contact=contact, role='opposite_brokerage',
        )
        profile = trust_profile_for(file)
        profile.acceptance_date = NOV1
        profile.save(update_fields=['acceptance_date'])
        self._deposit(file, '1000', payer='Buyer Depositor', cleared=NOV10)
        self._adjustment(file, '-250', effective=NOV12, balance=True)
        self.assertEqual(trust_current_balance_cents(file), to_cents('750'))
        self.assertEqual(cleared_available_cents(file), to_cents('750'))
        figures = buyer_deposit_transfer_figures(file)
        self.assertEqual(figures['cleared_buyer_deposit_cents'], to_cents('750'))
        self.assertEqual(figures['remaining_transferable_cents'], to_cents('750'))
        with self.assertRaises(ValueError):
            post_trust_payout(
                file, payment_type='listing_brokerage', amount_cents=to_cents('1000'),
                date_paid=NOV15, paid_to='Listing Realty Ltd.', method='cheque',
                reference='LIST-OVER', actor=self.admin,
            )
        self.assertFalse(file.trust_payouts.exists())
        payout = post_trust_payout(
            file, payment_type='listing_brokerage', amount_cents=to_cents('750'),
            date_paid=NOV15, paid_to='Listing Realty Ltd.', method='cheque',
            reference='LIST-EXACT', actor=self.admin,
        )
        self.assertEqual(payout.amount_cents, to_cents('750'))
        self.assertEqual(cleared_available_cents(file), 0)

    def test_b8_historical_reports_before_and_after_adjustment_date(self):
        file = self.make_file('B8 Historical Adjustment Road')
        self._deposit(file, '1000', payer='Customer A', cleared=NOV10)
        self._adjustment(file, '-250', effective=NOV20)
        self.assertEqual(cleared_available_cents(file, as_of=NOV15), to_cents('1000'))
        self.assertEqual(cleared_available_cents(file, as_of=NOV20), to_cents('750'))
        self.assertEqual(
            trust_ledger_trial_balance(as_of=NOV15)['all_total_cents'],
            to_cents('1000'),
        )
        self.assertEqual(
            trust_ledger_trial_balance(as_of=NOV20)['all_total_cents'],
            to_cents('750'),
        )


class GroupCJournalReconciliationTests(FinalIntegrityBase):
    def test_c1_c2_live_example_reconciles_and_adjustment_not_late_deposit(self):
        file = self.make_file('C1 Live Example Road')
        self._deposit(file, '5000', payer='Customer A', cleared=NOV10)
        self._balance(
            file, '14279', payer='Lawyer LLP', cleared=NOV10, reference='BAL-14279',
        )
        adjustment = self._adjustment(
            file, '-4999', effective=NOV12, received=NOV2,
            notes='Clerk correction for duplicate receipt',
        )
        reconciliation = journal_reconciliation(NOV1, NOV30, as_of=NOV30)
        self.assertEqual(reconciliation['opening_cents'], 0)
        self.assertEqual(reconciliation['receipts_total_cents'], to_cents('19279'))
        self.assertEqual(reconciliation['disbursements_total_cents'], 0)
        self.assertEqual(reconciliation['adjustments_net_cents'], to_cents('-4999'))
        self.assertEqual(reconciliation['calculated_closing_cents'], to_cents('14280'))
        self.assertEqual(reconciliation['ledger_closing_cents'], to_cents('14280'))
        self.assertEqual(reconciliation['trial_balance_closing_cents'], to_cents('14280'))
        self.assertEqual(reconciliation['difference_cents'], 0)
        self.assertTrue(reconciliation['reconciled'])
        self.assertEqual(reconciliation['status_label'], 'Ledger totals matched')
        self.assertEqual(
            trust_ledger_trial_balance(as_of=NOV30)['all_total_cents'],
            to_cents('14280'),
        )
        late = late_deposits(NOV1, NOV30, as_of=NOV30)
        self.assertEqual(late['count'], 0)
        self.assertNotIn(adjustment.pk, [row['entry'].pk for row in late['rows']])
        adjustments = adjustments_journal(NOV1, NOV30, as_of=NOV30)
        self.assertEqual(adjustments['count'], 1)
        self.assertEqual(adjustments['net_cents'], to_cents('-4999'))
        self.assertEqual(adjustments['rows'][0]['reason'], 'Clerk correction for duplicate receipt')
        self.assertEqual(
            adjustments['rows'][0]['administrator'],
            self.admin.get_full_name() or self.admin.username,
        )

    def test_c3_ordinary_nsf_reversal_counted_once(self):
        file = self.make_file('C3 NSF Double Count Road')
        deposit = self._deposit(file, '5000', payer='Customer A', cleared=NOV10)
        reverse_deposit_nsf(
            deposit, reversal_date=DEC5, actor=self.admin,
            reason='Bank returned cheque NSF',
        )
        reconciliation = journal_reconciliation(NOV1, DEC5, as_of=DEC5)
        self.assertEqual(reconciliation['receipts_total_cents'], to_cents('5000'))
        self.assertEqual(reconciliation['disbursements_total_cents'], to_cents('5000'))
        self.assertEqual(reconciliation['adjustments_net_cents'], 0)
        self.assertEqual(reconciliation['calculated_closing_cents'], 0)
        self.assertEqual(reconciliation['ledger_closing_cents'], 0)
        self.assertEqual(reconciliation['difference_cents'], 0)
        self.assertTrue(reconciliation['reconciled'])
        receipts = receipts_journal(NOV1, DEC5, as_of=NOV30)
        row = next(row for row in receipts['rows'] if row['entry'].pk == deposit.pk)
        self.assertEqual(row['status'], 'Cleared')
        receipts_dec = receipts_journal(NOV1, DEC5, as_of=DEC5)
        row_dec = next(row for row in receipts_dec['rows'] if row['entry'].pk == deposit.pk)
        self.assertEqual(row_dec['status'], 'Returned / NSF')

    def test_c4_payout_reversal_credit_represented_once(self):
        file = self.make_file('C4 Payout Reversal Road')
        self._deposit(file, '5000', payer='Customer A', cleared=NOV10)
        refund = self._refund(file, '1000', 'Customer A', date_paid=NOV15, reference='REF-C4')
        reverse_payout(
            refund, reversal_date=NOV20, actor=self.admin, reason='Refund returned',
        )
        reconciliation = journal_reconciliation(NOV1, NOV30, as_of=NOV30)
        self.assertEqual(reconciliation['ordinary_receipts_cents'], to_cents('5000'))
        self.assertEqual(reconciliation['payout_reversal_credit_cents'], to_cents('1000'))
        self.assertEqual(reconciliation['receipts_total_cents'], to_cents('6000'))
        self.assertEqual(reconciliation['ordinary_disbursements_cents'], to_cents('1000'))
        self.assertEqual(reconciliation['credit_reversal_debits_cents'], 0)
        self.assertEqual(reconciliation['adjustments_net_cents'], 0)
        self.assertEqual(reconciliation['calculated_closing_cents'], to_cents('5000'))
        self.assertEqual(reconciliation['ledger_closing_cents'], to_cents('5000'))
        self.assertTrue(reconciliation['reconciled'])
        receipts = receipts_journal(NOV1, NOV30, as_of=NOV30)
        credit_rows = [row for row in receipts['rows'] if row['is_reversal']]
        self.assertEqual(len(credit_rows), 1)
        self.assertEqual(credit_rows[0]['classification'], 'payout_reversal_credit')
        self.assertEqual(credit_rows[0]['amount_cents'], to_cents('1000'))

    def test_c5_opening_balance_only_file_in_year_end_and_reconciliation(self):
        file = self.make_file('C5 Year End Opening Only Road')
        early = date(2026, 5, 15)
        self._deposit(
            file, '5000', payer='Opening Depositor', received=early,
            deposited=early, cleared=early, reference='YE-OPEN',
        )
        package = year_end_package(MAY31_2027, today=DEC18)
        ledger = next(item for item in package['file_ledgers'] if item['file'].pk == file.pk)
        self.assertEqual(ledger['opening_cents'], to_cents('5000'))
        self.assertEqual(ledger['closing_cents'], to_cents('5000'))
        self.assertTrue(ledger['carried_forward_only'])
        recon = package['journal_reconciliation']
        self.assertEqual(recon['opening_cents'], to_cents('5000'))
        self.assertEqual(recon['receipts_total_cents'], 0)
        self.assertEqual(recon['adjustments_net_cents'], 0)
        self.assertEqual(recon['ledger_closing_cents'], to_cents('5000'))
        self.assertEqual(recon['difference_cents'], 0)
        self.assertTrue(recon['reconciled'])
        self.assertTrue(package['validation']['journal_reconciliation_matched'])

    def test_c6_screen_and_exports_agree_for_adjustments(self):
        file = self.make_file('C6 Exports Road')
        self._deposit(file, '5000', payer='Customer A', cleared=NOV10)
        self._adjustment(file, '-4999', effective=NOV12, notes='Adjustment reason visible')
        page = self.client.get(
            '/reports/trust-compliance/?date_from=2026-11-01&date_to=2026-11-30',
        )
        self.assertEqual(page.status_code, 200)
        self.assertEqual(
            page.context['journal_reconciliation']['adjustments_net_cents'],
            to_cents('-4999'),
        )
        self.assertEqual(
            page.context['journal_reconciliation']['calculated_closing_cents'],
            to_cents('1'),
        )
        self.assertContains(page, 'Ledger totals matched')
        self.assertContains(page, 'Adjustment reason visible')
        for export_format, content_type in (
            ('csv', 'text/csv'),
            ('xlsx', 'spreadsheetml'),
            ('pdf', 'application/pdf'),
        ):
            response = self.client.get(
                '/reports/trust-compliance/?date_from=2026-11-01'
                f'&date_to=2026-11-30&export=adjustments&format={export_format}',
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn(content_type, response['Content-Type'])
            if export_format == 'csv':
                text = response.content.decode('utf-8-sig')
                self.assertIn('Adjustment reason visible', text)
                self.assertIn('-4999.00', text)
        response = self.client.get(
            '/reports/trust-compliance/?fy_end=2027-05-31&export=year_end_zip',
        )
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = archive.namelist()
            prefix = 'trust-year-end-2026-06-01-to-2027-05-31'
            self.assertIn(f'{prefix}/adjustments-journal.csv', names)
            self.assertIn(f'{prefix}/journal-reconciliation.csv', names)
            csv_text = archive.read(f'{prefix}/adjustments-journal.csv').decode('utf-8-sig')
            self.assertIn('Adjustment reason visible', csv_text)
            recon_text = archive.read(f'{prefix}/journal-reconciliation.csv').decode(
                'utf-8-sig',
            )
            self.assertIn('Ledger totals matched', recon_text)

    def test_c7_multi_file_reconciliation_matches_trial_balance(self):
        file1 = self.make_file('C7 Multi File One Road')
        file2 = self.make_file('C7 Multi File Two Road')
        self._deposit(file1, '1000', payer='Customer A', cleared=NOV10)
        self._deposit(file2, '500', payer='Customer B', cleared=NOV10, reference='D2')
        self._adjustment(file2, '-100', effective=NOV12)
        reconciliation = journal_reconciliation(NOV1, NOV30, as_of=NOV30)
        expected = to_cents('1400')
        self.assertEqual(reconciliation['receipts_total_cents'], to_cents('1500'))
        self.assertEqual(reconciliation['adjustments_net_cents'], to_cents('-100'))
        self.assertEqual(reconciliation['calculated_closing_cents'], expected)
        self.assertEqual(reconciliation['ledger_closing_cents'], expected)
        self.assertEqual(reconciliation['trial_balance_closing_cents'], expected)
        self.assertEqual(reconciliation['difference_cents'], 0)
        self.assertEqual(
            trust_current_balance_cents(file1) + trust_current_balance_cents(file2),
            expected,
        )


class GroupDHistoricalReversalStatusTests(FinalIntegrityBase):
    def _issued_payout(self, file, paid_to='Customer A', date_paid=NOV10,
                       reference='CHQ-HIST'):
        self._deposit(file, '5000', payer='Customer A', cleared=NOV10)
        return self._refund(
            file, '1000', paid_to, date_paid=date_paid, reference=reference,
        )

    def test_d1_d2_d3_disbursement_status_uses_as_of_effective_date(self):
        file = self.make_file('D1 D2 D3 Historical Status Road')
        payout = self._issued_payout(file)
        on_nov15 = disbursements_journal(NOV1, NOV15)
        row = next(row for row in on_nov15['rows'] if row['entry'].pk == payout.pk)
        self.assertEqual(row['clearance_status'], 'Issued / outstanding')
        self.assertIsNone(row['date_cleared'])
        reverse_payout(
            payout, reversal_date=NOV20, actor=self.admin, reason='Cheque returned',
        )
        before_reversal = disbursements_journal(NOV1, NOV19)
        row_before = next(
            row for row in before_reversal['rows'] if row['entry'].pk == payout.pk
        )
        self.assertEqual(row_before['clearance_status'], 'Issued / outstanding')
        on_reversal = disbursements_journal(NOV1, NOV20)
        row_after = next(
            row for row in on_reversal['rows'] if row['entry'].pk == payout.pk
        )
        self.assertEqual(row_after['clearance_status'], 'Reversed')

        cleared_file = self.make_file('D3 Cleared Before Reversal Road')
        payout2 = self._issued_payout(cleared_file, reference='CHQ-CLEARED')
        payout2.date_cleared = NOV12
        payout2.save(update_fields=['date_cleared', 'updated_at'])
        reverse_payout(
            payout2, reversal_date=NOV20, actor=self.admin, reason='Cheque returned',
        )
        nov15 = disbursements_journal(NOV1, NOV15)
        row_cleared = next(row for row in nov15['rows'] if row['entry'].pk == payout2.pk)
        self.assertEqual(row_cleared['clearance_status'], 'Cleared')
        self.assertEqual(row_cleared['date_cleared'], NOV12)
        nov20 = disbursements_journal(NOV1, NOV20)
        row_reversed = next(row for row in nov20['rows'] if row['entry'].pk == payout2.pk)
        self.assertEqual(row_reversed['clearance_status'], 'Reversed')

    def test_d4_deposit_nsf_in_december_preserves_november_status(self):
        file = self.make_file('D4 Historical Deposit NSF Road')
        cleared_deposit = self._deposit(
            file, '5000', payer='Customer A', cleared=NOV12, reference='DEP-CLR',
        )
        uncleared_deposit = self._deposit(
            file, '1000', payer='Customer B', received=NOV10, deposited=NOV10,
            cleared=None, reference='DEP-UNC',
        )
        reverse_deposit_nsf(
            cleared_deposit, reversal_date=DEC5, actor=self.admin,
            reason='Bank returned cheque NSF',
        )
        reverse_deposit_nsf(
            uncleared_deposit, reversal_date=DEC5, actor=self.admin,
            reason='Bank returned cheque NSF',
        )
        november_receipts = receipts_journal(NOV1, NOV30, as_of=NOV30)
        cleared_row = next(
            row for row in november_receipts['rows'] if row['entry'].pk == cleared_deposit.pk
        )
        uncleared_row = next(
            row for row in november_receipts['rows'] if row['entry'].pk == uncleared_deposit.pk
        )
        self.assertEqual(cleared_row['status'], 'Cleared')
        self.assertEqual(cleared_row['date_cleared'], NOV12)
        self.assertEqual(uncleared_row['status'], 'Deposited / uncleared')
        self.assertEqual(
            trust_ledger_trial_balance(as_of=NOV30)['all_total_cents'],
            to_cents('6000'),
        )
        december_receipts = receipts_journal(NOV1, DEC5, as_of=DEC5)
        dec_cleared = next(
            row for row in december_receipts['rows'] if row['entry'].pk == cleared_deposit.pk
        )
        dec_uncleared = next(
            row for row in december_receipts['rows'] if row['entry'].pk == uncleared_deposit.pk
        )
        self.assertEqual(dec_cleared['status'], 'Returned / NSF')
        self.assertEqual(dec_uncleared['status'], 'Returned / NSF')
        self.assertEqual(
            trust_ledger_trial_balance(as_of=DEC5)['all_total_cents'], 0,
        )

    def test_d5_void_pending_entry_preserves_prior_pending_status(self):
        file = self.make_file('D5 Pending Void Historical Road')
        pending = TrustDeposit.objects.create(
            file=file, amount_cents=to_cents('500'), date_received=NOV10,
            payer='Pending Depositor', method='cheque', reference='PENDING-1',
            created_by=self.admin,
        )
        outstanding_nov = outstanding_items(as_of=NOV30)
        self.assertIn(
            pending.pk,
            [row['entry'].pk for row in outstanding_nov['undeposited']],
        )
        overdue_nov = late_deposits(NOV1, NOV30, as_of=NOV30)
        self.assertIn(
            pending.pk,
            [row['entry'].pk for row in overdue_nov['pending_overdue']],
        )
        void_trust_entry(pending, reason='Cheque cancelled by client', actor=self.admin)
        pending.refresh_from_db()
        void_date = timezone.localdate(pending.voided_at)
        outstanding_nov_after = outstanding_items(as_of=NOV30)
        self.assertIn(
            pending.pk,
            [row['entry'].pk for row in outstanding_nov_after['undeposited']],
        )
        outstanding_after_void = outstanding_items(as_of=void_date)
        self.assertNotIn(
            pending.pk,
            [row['entry'].pk for row in outstanding_after_void['undeposited']],
        )
        overdue_after_void = late_deposits(NOV1, void_date, as_of=void_date)
        self.assertNotIn(
            pending.pk,
            [row['entry'].pk for row in overdue_after_void['pending_overdue']],
        )

    def test_d6_later_reversal_does_not_rewrite_locked_november_snapshot(self):
        file = self.make_file('D6 Protected Snapshot Road')
        payout = self._issued_payout(file)
        payout.date_cleared = NOV12
        payout.save(update_fields=['date_cleared', 'updated_at'])
        actual = actual_portal_trust_balance_cents(NOV30)
        save_reconciliation_record(
            month_end=NOV30, trust_account_balance_cents=actual,
            upload=SimpleUploadedFile(
                'november-evidence.pdf', b'%PDF-1.4 evidence',
                content_type='application/pdf',
            ),
            actor=self.admin,
        )
        lock_period(NOV30, actor=self.admin)
        recon = QuickBooksReconciliation.objects.get(month_end=NOV30)
        fingerprint_before = ledger_fingerprint(NOV30)
        status_before = recon.status_for(actual)
        reverse_payout(
            payout, reversal_date=DEC5, actor=self.admin,
            reason='December reversal after November close',
        )
        recon.refresh_from_db()
        self.assertEqual(ledger_fingerprint(NOV30), fingerprint_before)
        self.assertEqual(recon.ledger_fingerprint, fingerprint_before)
        self.assertEqual(
            recon.status_for(actual_portal_trust_balance_cents(NOV30)),
            status_before,
        )
        self.assertEqual(actual_portal_trust_balance_cents(NOV30), actual)


class GroupEBuilderLawyerAuthorizationTests(FinalIntegrityBase):
    def _excess_new_home(self, address):
        file = self._make_buyer_new_home(address)
        TrustBalancePayment.objects.create(
            file=file, amount_cents=to_cents('20000'), source_type='builder',
            received_from='Builder Corp', payer='Builder Corp', method='cheque',
            reference='BLD-EXCESS', date_received=NOV10, date_deposited=NOV10,
            date_cleared=NOV10, created_by=self.admin,
        )
        self.assertEqual(commission_payout_summary(file)['excess_cents'], to_cents('5000'))
        return file

    def test_e1_new_home_excess_return_without_builder_lawyer_is_blocked(self):
        file = self._excess_new_home('E1 No Builder Lawyer Road')
        response = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'seller_lawyer', 'amount': '5000',
                'paid_to': 'Anyone', 'method': 'cheque',
                'date_paid': NOV15.isoformat(), 'reference': 'EX-1',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Please add the builder's lawyer under the Contacts tab")
        self.assertFalse(file.trust_payouts.exists())
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, "Please add the builder's lawyer under the Contacts tab")
        self.assertContains(page, '?tab=contacts')

    def test_e2_unrelated_buyer_or_seller_lawyer_not_authorized(self):
        file = self._excess_new_home('E2 Buyer Lawyer Not Builder Road')
        buyer_lawyer = Contact.objects.create(company='Buyer Lawyer LLP')
        FileContact.objects.create(file=file, contact=buyer_lawyer, role='lawyer_buyer')
        seller_lawyer = Contact.objects.create(company='Seller Lawyer LLP')
        FileContact.objects.create(file=file, contact=seller_lawyer, role='lawyer_seller')
        profile = trust_profile_for(file)
        profile.buyer_lawyer = 'Buyer Lawyer LLP'
        profile.seller_lawyer = 'Seller Lawyer LLP'
        profile.save(update_fields=['buyer_lawyer', 'seller_lawyer'])
        for payee in ('Buyer Lawyer LLP', 'Seller Lawyer LLP'):
            response = self.client.post(
                f'/files/{file.pk}/trust/commission-payout/payment/', {
                    'payment_type': 'seller_lawyer', 'amount': '5000',
                    'paid_to': payee, 'method': 'cheque',
                    'date_paid': NOV15.isoformat(), 'reference': 'EX-BAD',
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Please add the builder's lawyer under the Contacts tab")
        self.assertFalse(file.trust_payouts.exists())

    def test_builder_cheque_sample_requires_the_authorized_lawyer(self):
        file = self._excess_new_home('Builder Lawyer Sample')
        self.admin.designation = 'broker'
        self.admin.save(update_fields=['designation'])
        url = f'/files/{file.pk}/trust/cheque-preview/'
        data = {
            'payment_type': 'seller_lawyer', 'amount': '5000', 'method': 'cheque',
            'paid_to': 'Builder Lawyer LLP', 'reference': 'EX-1', 'cheque_date': NOV15,
            'date_paid': NOV15,
        }
        self.assertEqual(self.client.post(url, data).status_code, 400)
        FileContact.objects.create(
            file=file, contact=Contact.objects.create(company='Builder Lawyer LLP'),
            role='lawyer_builder',
        )
        self.assertContains(self.client.get(f'/files/{file.pk}/?tab=trust'), 'Print Cheque (Sample)')
        self.assertEqual(self.client.post(url, data)['Content-Type'], 'application/pdf')
        self.assertFalse(file.trust_payouts.exists())

    def test_e3_e4_explicit_builder_lawyer_allowed_and_over_excess_blocked(self):
        file = self._excess_new_home('E3 E4 Explicit Builder Lawyer Road')
        builder_lawyer = Contact.objects.create(company='Builder Lawyer LLP')
        FileContact.objects.create(
            file=file, contact=builder_lawyer, role='lawyer_builder',
        )
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(
            page.context['commission_payout_form'].initial.get('paid_to'),
            'Builder Lawyer LLP',
        )
        over = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'seller_lawyer', 'amount': '5000.01',
                'paid_to': 'Builder Lawyer LLP', 'method': 'cheque',
                'date_paid': NOV15.isoformat(), 'reference': 'EX-OVER',
            },
        )
        self.assertEqual(over.status_code, 200)
        self.assertContains(over, 'cannot exceed the authorized excess')
        self.assertFalse(file.trust_payouts.exists())
        allowed = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'seller_lawyer', 'amount': '5000',
                'paid_to': 'Builder Lawyer LLP', 'method': 'cheque',
                'date_paid': NOV15.isoformat(), 'reference': 'EX-OK',
            },
        )
        self.assertEqual(allowed.status_code, 302)
        payout = file.trust_payouts.get(payment_type='seller_lawyer')
        self.assertEqual(payout.paid_to, 'Builder Lawyer LLP')
        self.assertEqual(payout.amount_cents, to_cents('5000'))
        self.assertEqual(commission_payout_summary(file)['status'], 'matched')

    def test_e5_resale_and_shay_workflows_preserved(self):
        resale = self.make_file('E5 Resale Preserved Road', representation='seller')
        shay = self.make_file(
            'E5 Shay Preserved Road', representation='dual', deal_type='shay_homes',
        )
        self.assertEqual(transaction_workflow(resale), 'seller_resale')
        self.assertEqual(transaction_workflow(shay), 'shay_dual')
        add_billing_side(resale, 'buyer', '0')
        add_billing_side(resale, 'seller', '14285.71')
        self._deposit(resale, '20000', payer='Resale Depositor', cleared=NOV10)
        payout = post_trust_payout(
            resale, payment_type='seller_lawyer', amount_cents=to_cents('5000'),
            date_paid=NOV15, paid_to='Resale Seller Lawyer', method='cheque',
            reference='RESALE-EX', actor=self.admin,
        )
        self.assertEqual(payout.amount_cents, to_cents('5000'))
        # Shay Homes seller/dual resale settlement does not require the New Home
        # builder-lawyer authorization branch.
        add_billing_side(shay, 'buyer', '0')
        add_billing_side(shay, 'seller', '14285.71')
        self._deposit(shay, '20000', payer='Builder Corp', cleared=NOV10)
        shay_payout = post_trust_payout(
            shay, payment_type='seller_lawyer', amount_cents=to_cents('5000'),
            date_paid=NOV15, paid_to='Shay Seller Lawyer', method='cheque',
            reference='SHAY-EX', actor=self.admin,
        )
        self.assertEqual(shay_payout.amount_cents, to_cents('5000'))


class GroupFAccountingPeriodsTerminologyAuditTests(FinalIntegrityBase):
    def test_f1_future_months_are_in_progress_and_not_due_yet(self):
        file = self.make_file('F1 Future Months Road')
        self._deposit(file, '1000', payer='Customer A', cleared=NOV10)
        with patch('django.utils.timezone.localdate', return_value=DEC18):
            package = year_end_package(MAY31_2027)
        months = {
            item['month_end']: item
            for item in package['reconciliation_completeness']['months']
        }
        self.assertEqual(months[date(2026, 11, 30)]['status'], 'Reconciliation required')
        self.assertEqual(months[date(2026, 12, 31)]['status'], 'In progress')
        for future_month_end in (
            date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31),
            date(2027, 4, 30), date(2027, 5, 31),
        ):
            self.assertEqual(months[future_month_end]['status'], 'Not due yet')
            self.assertEqual(months[future_month_end]['period_state'], 'future')
            self.assertIsNone(months[future_month_end]['actual_portal_cents'])
        completeness = package['reconciliation_completeness']
        self.assertFalse(completeness['complete'])
        self.assertEqual(completeness['status_label'], 'In progress')
        self.assertIn(date(2026, 11, 30), completeness['missing_reconciliation_months'])
        self.assertNotIn(date(2026, 12, 31), completeness['missing_reconciliation_months'])
        self.assertEqual(completeness['in_progress_months'], [date(2026, 12, 31)])
        self.assertEqual(len(completeness['future_months']), 5)
        joined = ' '.join(completeness['messages'])
        self.assertNotIn('January 2027', joined)
        self.assertNotIn('December 2026', joined)
        self.assertIn('November 2026', joined)
        with patch('django.utils.timezone.localdate', return_value=DEC18):
            page = self.client.get('/reports/trust-compliance/?fy_end=2027-05-31')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Fiscal year in progress.')
        self.assertContains(page, 'In progress')
        self.assertContains(page, 'Not due yet')
        self.assertContains(page, 'December 2026')
        self.assertContains(page, 'January 2027')

    def test_f2_ledger_matched_quickbooks_pending_and_package_incomplete_are_separate(self):
        file = self.make_file('F2 Terminology Road')
        self._deposit(
            file, '1000', payer='Customer A', received=JUN1, deposited=JUN2,
            cleared=JUN2, reference='F2-DEP',
        )
        actual = actual_portal_trust_balance_cents(JUN30)
        save_reconciliation_record(
            month_end=JUN30, trust_account_balance_cents=actual,
            upload=None, actor=self.admin,
        )
        with patch('django.utils.timezone.localdate', return_value=JUL15):
            package = year_end_package(MAY31_2027)
            page = self.client.get('/reports/trust-compliance/?fy_end=2027-05-31')
        completeness = package['reconciliation_completeness']
        self.assertTrue(package['journal_reconciliation']['reconciled'])
        self.assertEqual(package['journal_reconciliation']['status_label'], 'Ledger totals matched')
        self.assertTrue(completeness['quickbooks_reconciliation_pending'])
        self.assertEqual(completeness['quickbooks_status_code'], 'supporting_evidence_required')
        self.assertEqual(completeness['quickbooks_status_label'], 'Supporting evidence required')
        self.assertFalse(completeness['complete'])
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Ledger totals matched')
        self.assertContains(page, 'QuickBooks reconciliation pending')
        self.assertContains(page, 'Supporting evidence required')
        self.assertContains(page, 'Year-end package incomplete')
        self.assertContains(page, 'Fiscal year in progress.')

    def test_f3_internal_discrepancy_shows_actual_difference_not_success(self):
        file = self.make_file('F3 Legacy Discrepancy Road')
        file.trust_balance_cents = to_cents('5000')
        file.date_cheque_received = JUN1
        file.date_cheque_deposited = JUN2
        file.save(update_fields=[
            'trust_balance_cents', 'date_cheque_received',
            'date_cheque_deposited', 'updated_at',
        ])
        page = self.client.get(
            '/reports/trust-compliance/?date_from=2026-06-01&date_to=2026-06-30',
        )
        self.assertEqual(page.status_code, 200)
        recon = page.context['journal_reconciliation']
        self.assertFalse(recon['reconciled'])
        self.assertNotEqual(recon['difference_cents'], 0)
        self.assertEqual(recon['difference_cents'], to_cents('-5000'))
        self.assertIn('Ledger discrepancy', recon['status_label'])
        self.assertContains(page, 'Ledger discrepancy')
        self.assertContains(page, '-$5,000.00')
        self.assertNotContains(page, '>Ledger totals matched</span>')

    def test_f4_f5_admin_access_and_agent_restriction(self):
        self.assertEqual(self.client.get('/reports/trust-compliance/').status_code, 200)
        from django.test import Client
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        response = agent_client.get('/reports/trust-compliance/')
        self.assertRedirects(response, '/', fetch_redirect_response=False)
        file = self.make_file('F5 Agent Mutation Road')
        self._deposit(file, '1000', payer='Customer A', cleared=NOV10)
        deposit = file.trust_deposits.get()
        for url in (
            f'/files/{file.pk}/trust/deposit/',
            f'/files/{file.pk}/trust/payout/',
            f'/files/{file.pk}/trust/profile/',
            f'/files/{file.pk}/trust/deposit/{deposit.pk}/reverse/',
        ):
            response = agent_client.post(url, {})
            self.assertIn(response.status_code, {302, 403})

    def test_f6_audit_trust_integrity_is_read_only_filters_and_detects_issues(self):
        file = self.make_file('F6 Audit Read Only Road')
        deposit = self._deposit(file, '1000', payer='Private Customer Name', cleared=NOV10)
        # Intentionally create an over-allocated historical refund source
        # directly to prove the diagnostic detects existing issues without repair.
        payout_one = TrustPayout.objects.create(
            file=file, payment_type='deposit_refund', amount_cents=to_cents('1000'),
            paid_to='Private Customer Name', date_paid=NOV15, method='cheque',
            reference='OLD-1', created_by=self.admin,
        )
        payout_two = TrustPayout.objects.create(
            file=file, payment_type='deposit_refund', amount_cents=to_cents('1000'),
            paid_to='Private Customer Name', date_paid=NOV20, method='cheque',
            reference='OLD-2', created_by=self.admin,
        )
        TrustRefundAllocation.objects.create(
            payout=payout_one, deposit=deposit, amount_cents=to_cents('1000'),
        )
        TrustRefundAllocation.objects.create(
            payout=payout_two, deposit=deposit, amount_cents=to_cents('1000'),
        )
        profile_count_before = TrustFileProfile.objects.count()
        models_to_count = (
            TrustDeposit, TrustBalancePayment, TrustPayout,
            TrustRefundAllocation, TrustFileProfile,
            QuickBooksReconciliation, TrustPeriodLock, AuditLog,
        )
        counts_before = {model: model.objects.count() for model in models_to_count}
        deposit_values_before = list(
            TrustDeposit.objects.order_by('pk').values_list(
                'pk', 'amount_cents', 'date_received', 'date_deposited',
                'date_cleared', 'payer', 'reference', 'is_void', 'date_cleared',
            )
        )
        payout_values_before = list(
            TrustPayout.objects.order_by('pk').values_list(
                'pk', 'amount_cents', 'paid_to', 'date_paid', 'reference',
                'is_void', 'date_cleared',
            )
        )
        out = io.StringIO()
        call_command(
            'audit_trust_integrity', file=str(file.pk), as_of=NOV30.isoformat(),
            from_date=NOV1.isoformat(), to_date=NOV30.isoformat(), stdout=out,
        )
        output = out.getvalue()
        self.assertEqual(
            counts_before,
            {model: model.objects.count() for model in models_to_count},
        )
        self.assertEqual(
            deposit_values_before,
            list(TrustDeposit.objects.order_by('pk').values_list(
                'pk', 'amount_cents', 'date_received', 'date_deposited',
                'date_cleared', 'payer', 'reference', 'is_void', 'date_cleared',
            )),
        )
        self.assertEqual(
            payout_values_before,
            list(TrustPayout.objects.order_by('pk').values_list(
                'pk', 'amount_cents', 'paid_to', 'date_paid', 'reference',
                'is_void', 'date_cleared',
            )),
        )
        self.assertEqual(TrustFileProfile.objects.count(), profile_count_before)
        self.assertIn('Files checked: 1', output)
        self.assertIn('Passed checks:', output)
        self.assertIn('Warnings:', output)
        self.assertIn('Critical issues:', output)
        self.assertIn('Affected file numbers:', output)
        self.assertIn('Suggested administrative review:', output)
        self.assertIn('Over-allocated refund source', output)
        self.assertNotIn('Private Customer Name', output)
        self.assertIn('READ-ONLY', output)
