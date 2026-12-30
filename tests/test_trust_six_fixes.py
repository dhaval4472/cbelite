"""Focused regression tests for the six remaining trust-module fixes."""
import io
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from billing.models import BillingSide
from contacts.models import Contact, FileContact
from core.models import AuditLog
from core.money import from_cents, to_cents
from tests.helpers import (
    create_admin, create_agent, create_file, push_file_payout_with_preview,
)
from transactions.models import (
    BusinessHoliday, QuickBooksReconciliation,
    QuickBooksReconciliationHistory, TrustDeposit, TrustFileProfile,
    TrustMigrationReview, TrustPayout,
)
from transactions.operations import push_file_payout, sync_file_assignments
from transactions.services import (
    commission_payout_summary, listing_brokerage_transfer_applies,
    payout_applies, transaction_workflow, trust_ledger_trial_balance,
)
from transactions.trust_workflow import (
    actual_portal_trust_balance_cents, deposit_deadline,
    holiday_configuration_warnings, lock_period, period_is_locked,
    post_trust_deposit, post_trust_payout, unlock_period,
)


def add_billing_side(file, side_name, commission):
    amount = Decimal(str(commission))
    gst = (amount * Decimal('0.05')).quantize(Decimal('0.01'))
    return BillingSide.objects.create(
        file=file, side=side_name, commission_mode='$', entered_value=amount,
        commission_amount_cents=to_cents(amount), gst_cents=to_cents(gst),
        total_cents=to_cents(amount + gst), calculation_state='draft',
    )


def month_end_for(day):
    return date(day.year, day.month, monthrange(day.year, day.month)[1])


class SixFixesTestBase(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('sixfixes@cbelite.ca', 'Six', 'Fixes')
        self.client = Client()
        self.client.force_login(self.admin)
        self.today = timezone.localdate()
        self.base = self.today - timedelta(days=45)

    def make_file(self, address, representation='seller', **extra):
        return create_file(
            self.agent, address, representation=representation,
            status='active', **extra,
        )

    def post_deposit(self, file, amount='1000', received=None, deposited=None,
                     cleared=None, payer='Depositor', reference='REF-1',
                     method='e_transfer', notes='', **extra):
        received = received or (self.base - timedelta(days=1))
        deposited = self.base if deposited is None else deposited
        payload = {
            'amount': amount, 'payer': payer, 'method': method,
            'date_received': received.isoformat() if received else '',
            'date_deposited': deposited.isoformat() if deposited else '',
            'date_cleared': cleared.isoformat() if cleared else '',
            'reference': reference, 'notes': notes,
        }
        payload.update(extra)
        return self.client.post(f'/files/{file.pk}/trust/deposit/', payload)

    def post_builder_balance(self, file, amount, *, cleared, reference,
                             received=None, deposited=None):
        response = self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': amount, 'received_from': 'Builder Corp', 'source_type': 'builder',
            'date_received': received or self.base, 'date_deposited': deposited or self.base,
            'date_cleared': cleared or '', 'method': 'cheque', 'reference': reference,
        })
        self.assertEqual(response.status_code, 302)

    def post_payout(self, file, payment_type='deposit_refund', amount='100',
                    paid_to='Depositor', date_paid=None, reference='CHQ-1',
                    method='cheque', notes='', **extra):
        date_paid = date_paid or self.base + timedelta(days=2)
        payload = {
            'payment_type': payment_type, 'amount': amount, 'paid_to': paid_to,
            'date_paid': date_paid.isoformat(), 'method': method,
            'reference': reference, 'notes': notes,
        }
        payload.update(extra)
        return self.client.post(f'/files/{file.pk}/trust/payout/', payload)

    def post_profile(self, file, **overrides):
        from transactions.trust_workflow import trust_profile_for
        profile = trust_profile_for(file)
        payload = {
            'side': profile.side or file.representation,
            'deal_type': profile.deal_type,
            'status': profile.status,
            'condition_status': profile.condition_status,
            'acceptance_date': profile.acceptance_date.isoformat() if profile.acceptance_date else '',
            'buyer_lawyer': profile.buyer_lawyer,
            'seller_lawyer': profile.seller_lawyer,
            'other_brokerage': profile.other_brokerage,
            'initial_deposit_held_by_builder': '',
            'builder_deposit_reference': profile.builder_deposit_reference,
            'hold_reason': profile.hold_reason,
            'collapse_date': '', 'collapse_reason': '', 'collapse_confirmed': '',
        }
        payload.update(overrides)
        return self.client.post(f'/files/{file.pk}/trust/profile/', payload)

    def add_listing_contact(self, file, name='Listing Realty Ltd.'):
        contact = Contact.objects.create(
            company=name, first_name='Listing', last_name='Desk',
        )
        FileContact.objects.create(
            file=file, contact=contact, role='opposite_brokerage',
        )
        return name

    def set_acceptance(self, file, acceptance_date=None):
        from transactions.trust_workflow import trust_profile_for
        profile = trust_profile_for(file)
        profile.acceptance_date = acceptance_date or (self.base - timedelta(days=2))
        profile.save(update_fields=['acceptance_date'])
        return profile.acceptance_date

    def post_reconciliation(self, month_end, quickbooks, uploaded=True, **extra):
        payload = {
            'month_end': month_end.strftime('%Y-%m'),
            'trust_account_balance': '' if quickbooks is None else str(from_cents(quickbooks)),
            'notes': extra.pop('notes', 'Reconciliation review'),
        }
        if uploaded:
            payload['uploaded_file'] = SimpleUploadedFile(
                f'recon-{month_end.isoformat()}.pdf',
                b'%PDF-1.4 reconciliation evidence',
                content_type='application/pdf',
            )
        payload.update(extra)
        return self.client.post('/reports/trust-compliance/reconciliation/', payload)


class QuickBooksReconciliationFixTests(SixFixesTestBase):
    def test_actual_portal_balance_overrides_submitted_zero_and_detects_discrepancy(self):
        file = self.make_file('QB 225 Road')
        self.post_deposit(file, '225', cleared=self.base)
        month_end = month_end_for(self.base)
        self.assertEqual(actual_portal_trust_balance_cents(month_end), to_cents('225'))
        response = self.post_reconciliation(
            month_end, to_cents('0'),
            trial_balance='0.00',  # must be ignored by the backend
        )
        self.assertEqual(response.status_code, 302)
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        self.assertEqual(recon.trial_balance_cents, to_cents('225'))
        self.assertEqual(recon.difference_cents, to_cents('225'))
        self.assertEqual(recon.status_for(to_cents('225')), 'Discrepancy')
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Discrepancy — not reconciled')
        self.assertNotContains(page, '>Reconciled</span>')

    def test_matching_actual_portal_and_quickbooks_is_reconciled(self):
        file = self.make_file('QB Match Road')
        self.post_deposit(file, '225', cleared=self.base)
        month_end = month_end_for(self.base)
        response = self.post_reconciliation(month_end, to_cents('225'))
        self.assertEqual(response.status_code, 302)
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        self.assertEqual(recon.status_for(to_cents('225')), 'Reconciled')
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Reconciled')
        self.assertContains(page, 'Ready to Lock')

    def test_missing_quickbooks_is_incomplete_not_zero_and_requires_complete_rejection(self):
        file = self.make_file('QB Missing Road')
        self.post_deposit(file, '225', cleared=self.base)
        month_end = month_end_for(self.base)
        response = self.post_reconciliation(
            month_end, None, mark_reconciled='1',
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(QuickBooksReconciliation.objects.filter(month_end=month_end).exists())
        response = self.post_reconciliation(month_end, None)
        self.assertEqual(response.status_code, 302)
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        self.assertIsNone(recon.trust_account_balance_cents)
        self.assertIsNone(recon.difference_for_portal(to_cents('225')))
        self.assertEqual(recon.status_for(to_cents('225')), 'Incomplete')
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Incomplete')

    def test_changing_month_calculates_correct_historical_portal_balance(self):
        file = self.make_file('QB Historical Road')
        older = self.base - timedelta(days=40)
        self.post_deposit(
            file, '100', received=older - timedelta(days=1),
            deposited=older, cleared=older, reference='OLD-1',
        )
        self.post_deposit(file, '225', cleared=self.base, reference='NEW-1')
        older_month_end = month_end_for(older)
        current_month_end = month_end_for(self.base)
        self.assertEqual(actual_portal_trust_balance_cents(older_month_end), to_cents('100'))
        self.assertEqual(actual_portal_trust_balance_cents(current_month_end), to_cents('325'))
        response = self.client.get(
            f'/reports/trust-compliance/portal-balance/?date={older_month_end.isoformat()}'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['portal_balance_cents'], to_cents('100'))
        self.post_reconciliation(older_month_end, to_cents('100'), uploaded=False)
        self.post_reconciliation(current_month_end, to_cents('325'), uploaded=False)
        self.assertEqual(
            QuickBooksReconciliation.objects.get(month_end=older_month_end).trial_balance_cents,
            to_cents('100'),
        )
        self.assertEqual(
            QuickBooksReconciliation.objects.get(month_end=current_month_end).trial_balance_cents,
            to_cents('325'),
        )

    def test_historical_manual_portal_mismatch_is_flagged_without_rewriting_snapshot(self):
        file = self.make_file('QB Legacy Mismatch Road')
        self.post_deposit(file, '225', cleared=self.base)
        month_end = month_end_for(self.base)
        legacy = QuickBooksReconciliation.objects.create(
            month_end=month_end, trial_balance_cents=0,
            trust_account_balance_cents=0, notes='Old manual record',
        )
        page = self.client.get('/reports/trust-compliance/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Review Required')
        legacy.refresh_from_db()
        self.assertEqual(legacy.trial_balance_cents, 0)
        self.assertEqual(legacy.trust_account_balance_cents, 0)
        self.assertEqual(
            legacy.status_for(actual_portal_trust_balance_cents(month_end)),
            'Review Required',
        )

    def test_portal_balance_preview_endpoint_is_admin_only(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        response = agent_client.get('/reports/trust-compliance/portal-balance/')
        self.assertEqual(response.status_code, 403)


class MigrationApprovalFixTests(SixFixesTestBase):
    def _post_migration(self, **payload):
        base_payload = {
            'cutover_date': self.base.isoformat(),
            'portal_trust_balance': '0.00',  # ignored
            'quickbooks_trust_balance': '',
            'unresolved_issues': '',
            'notes': 'Migration review',
        }
        base_payload.update(payload)
        return self.client.post('/reports/trust-compliance/migration-review/', base_payload)

    def _setup_225(self):
        file = self.make_file('Migration 225 Road')
        self.post_deposit(file, '225', cleared=self.base)
        return to_cents('225')

    def test_submitted_zero_portal_does_not_approve_when_actual_is_225(self):
        self._setup_225()
        response = self._post_migration(
            portal_trust_balance='0.00', quickbooks_trust_balance='0.00',
            approve='1',
        )
        self.assertEqual(response.status_code, 302)
        review = TrustMigrationReview.objects.order_by('-pk').first()
        self.assertIsNotNone(review)
        self.assertFalse(review.approved)
        self.assertEqual(review.portal_trust_balance_cents, to_cents('225'))
        self.assertFalse(TrustMigrationReview.objects.filter(approved=True).exists())

    def test_matching_actual_balance_with_unresolved_issues_blocks_approval(self):
        actual = self._setup_225()
        self._post_migration(
            quickbooks_trust_balance=str(from_cents(actual)),
            unresolved_issues='Outstanding historical cheque',
            approve='1',
        )
        review = TrustMigrationReview.objects.order_by('-pk').first()
        self.assertFalse(review.approved)

    def test_matching_actual_balance_without_issues_allows_approval(self):
        actual = self._setup_225()
        response = self._post_migration(
            quickbooks_trust_balance=str(from_cents(actual)),
            unresolved_issues='', approve='1',
        )
        self.assertEqual(response.status_code, 302)
        review = TrustMigrationReview.objects.order_by('-pk').first()
        self.assertTrue(review.approved)
        self.assertEqual(review.approved_by, self.admin)
        self.assertIsNotNone(review.approved_at)
        self.assertEqual(review.portal_trust_balance_cents, actual)
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Approved')

    def test_blank_balance_values_do_not_create_false_approval(self):
        actual = self._setup_225()
        response = self._post_migration(
            quickbooks_trust_balance='', portal_trust_balance='0.00',
            approve='1',
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(TrustMigrationReview.objects.filter(approved=True).exists())
        from transactions.trust_workflow import record_migration_review
        with self.assertRaisesRegex(ValueError, 'cannot be marked complete'):
            record_migration_review(
                cutover_date=self.base,
                portal_trust_balance_cents=0,
                quickbooks_trust_balance_cents=None,
                approve=True, actor=self.admin,
            )
        self.assertFalse(TrustMigrationReview.objects.filter(approved=True).exists())

    def test_future_cutover_date_cannot_be_final_approved(self):
        actual = self._setup_225()
        future = self.today + timedelta(days=5)
        response = self._post_migration(
            cutover_date=future.isoformat(),
            quickbooks_trust_balance=str(from_cents(actual)),
            approve='1',
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(TrustMigrationReview.objects.filter(approved=True).exists())

    def test_migration_form_has_readonly_calculated_portal_balance(self):
        page = self.client.get('/reports/trust-compliance/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="cutover-portal"')
        self.assertContains(page, 'readonly')
        self.assertNotContains(page, 'name="portal_trust_balance"')
        self.assertContains(page, 'name="quickbooks_trust_balance"')


class ListingBrokerageFixTests(SixFixesTestBase):
    def _buyer_resale(self, address, deposit='1000', cleared=True, acceptance=True,
                      contact=True):
        file = self.make_file(address, representation='buyer')
        listing = self.add_listing_contact(file) if contact else ''
        if acceptance:
            self.set_acceptance(file)
        self.post_deposit(
            file, deposit, cleared=self.base if cleared else None,
            payer='Buyer Depositor',
        )
        return file, listing

    def test_buyer_resale_without_acceptance_is_blocked(self):
        file, listing = self._buyer_resale(
            'Listing No Acceptance Road', acceptance=False,
        )
        response = self.post_payout(
            file, payment_type='listing_brokerage', amount='250', paid_to=listing,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Record the offer acceptance date')
        self.assertFalse(file.trust_payouts.exists())

    def test_buyer_resale_with_acceptance_and_cleared_deposit_allows_transfer(self):
        file, listing = self._buyer_resale('Listing Allowed Road')
        response = self.post_payout(
            file, payment_type='listing_brokerage', amount='250', paid_to=listing,
        )
        self.assertEqual(response.status_code, 302)
        payout = file.trust_payouts.get()
        self.assertEqual(payout.payment_type, 'listing_brokerage')
        self.assertEqual(payout.paid_to, listing)

    def test_seller_resale_and_buyer_new_home_reject_listing_transfer(self):
        for representation, deal_type, address in (
            ('seller', 'resale', 'Listing Seller Reject Road'),
            ('buyer', 'new_home', 'Listing Buyer New Home Reject Road'),
            ('dual', 'resale', 'Listing Dual Reject Road'),
        ):
            with self.subTest(representation=representation, deal_type=deal_type):
                file = self.make_file(
                    address, representation=representation, deal_type=deal_type,
                )
                listing = self.add_listing_contact(file)
                self.set_acceptance(file)
                self.post_deposit(file, '100', cleared=self.base)
                response = self.post_payout(
                    file, payment_type='listing_brokerage', amount='25',
                    paid_to=listing,
                )
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'only available for eligible Buyer Resale')
                self.assertFalse(file.trust_payouts.exists())

    def test_transfer_exceeding_remaining_buyer_deposit_is_blocked(self):
        file, listing = self._buyer_resale(
            'Listing Cap Road', deposit='10000',
        )
        first = self.post_payout(
            file, payment_type='listing_brokerage', amount='4000', paid_to=listing,
            reference='TR-1',
        )
        self.assertEqual(first.status_code, 302)
        response = self.post_payout(
            file, payment_type='listing_brokerage', amount='6000.01',
            paid_to=listing, reference='TR-2',
            date_paid=self.base + timedelta(days=3),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Available buyer deposit for transfer: $6,000.00')
        self.assertEqual(file.trust_payouts.count(), 1)
        allowed = self.post_payout(
            file, payment_type='listing_brokerage', amount='6000',
            paid_to=listing, reference='TR-3',
            date_paid=self.base + timedelta(days=3),
        )
        self.assertEqual(allowed.status_code, 302)
        self.assertEqual(file.trust_payouts.count(), 2)

    def test_unauthorized_recipient_and_missing_listing_brokerage_are_blocked(self):
        file, listing = self._buyer_resale('Listing Unauthorized Road')
        response = self.post_payout(
            file, payment_type='listing_brokerage', amount='250',
            paid_to='Unrelated Brokerage',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'authorized Listing Brokerage')
        self.assertFalse(file.trust_payouts.exists())

        no_contact_file = self.make_file(
            'Listing Missing Contact Road', representation='buyer',
        )
        self.set_acceptance(no_contact_file)
        self.post_deposit(no_contact_file, '1000', cleared=self.base)
        response = self.post_payout(
            no_contact_file, payment_type='listing_brokerage', amount='25',
            paid_to='Anyone',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Please add the Listing Brokerage in Contacts')
        self.assertFalse(no_contact_file.trust_payouts.exists())

    def test_unrelated_balance_payments_do_not_increase_transferable_deposit(self):
        file, listing = self._buyer_resale('Listing Exclusion Road', deposit='1000')
        response = self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': '5000', 'received_from': 'Lawyer Trust', 'method': 'cheque',
            'date_received': (self.base - timedelta(days=1)).isoformat(),
            'date_deposited': self.base.isoformat(),
            'date_cleared': self.base.isoformat(),
            'reference': 'LAWYER-1', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(
            page.context['buyer_trust_summary']['remaining_transferable_cents'],
            to_cents('1000'),
        )
        response = self.post_payout(
            file, payment_type='listing_brokerage', amount='1001',
            paid_to=listing,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Available buyer deposit for transfer: $1,000.00')

    def test_deadline_uses_business_holiday_calendar(self):
        friday = date(2026, 12, 18)
        monday = date(2026, 12, 21)
        self.assertEqual(deposit_deadline(friday), monday)
        BusinessHoliday.objects.create(
            date=monday, name='Test Monday holiday', confirmed=True,
        )
        self.assertEqual(deposit_deadline(friday), monday + timedelta(days=1))
        file, listing = self._buyer_resale('Listing Holiday Deadline Road')
        profile = file.trust_profile
        profile.acceptance_date = friday
        profile.save(update_fields=['acceptance_date'])
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(
            page.context['buyer_trust_summary']['listing_transfer_deadline'],
            date(2026, 12, 22),
        )


class BuyerNewHomeWorkflowFixTests(SixFixesTestBase):
    def _new_home_file(self, address='Buyer New Home Road', expected='14285.71'):
        file = self.make_file(address, representation='buyer', deal_type='new_home')
        add_billing_side(file, 'buyer', expected)
        return file

    def test_buyer_new_home_is_eligible_and_shortfall_excess_and_matched(self):
        file = self._new_home_file()
        self.assertEqual(transaction_workflow(file), 'buyer_new_home')
        self.assertTrue(payout_applies(file))
        self.assertFalse(listing_brokerage_transfer_applies(file))
        summary = commission_payout_summary(file)
        self.assertTrue(summary['applies'])
        self.assertTrue(summary['complete'])
        self.assertEqual(summary['expected_cents'], to_cents('15000'))
        self.assertEqual(summary['shortfall_cents'], to_cents('15000'))
        self.assertEqual(summary['outside_required_cents'], 0)

        # Received but uncleared: deposited increases trust, not available.
        self.post_builder_balance(
            file, '10000', cleared=None,
            reference='BUILDER-1',
        )
        summary = commission_payout_summary(file)
        self.assertEqual(summary['current_cents'], to_cents('10000'))
        self.assertEqual(summary['shortfall_cents'], to_cents('5000'))
        self.assertEqual(summary['cleared_available_cents'], 0)
        self.assertEqual(summary['pending_clearance_cents'], to_cents('10000'))
        self.assertFalse(summary['can_start'])
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Expected commission')
        self.assertContains(page, 'Outstanding commission')
        self.assertContains(page, 'Awaiting clearance')

        # A commission payout attempt against uncleared money is blocked.
        response = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/start/',
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(hasattr(file, 'payout_state'))

        # Clear the builder payment: still short $5,000.
        deposit = file.trust_balance_payments.get()
        self.client.post(
            f'/files/{file.pk}/trust/balance/{deposit.pk}/clear/', {
                'cleared_date': self.base.isoformat(),
            },
        )
        summary = commission_payout_summary(file)
        self.assertEqual(summary['cleared_available_cents'], to_cents('10000'))
        self.assertEqual(summary['shortfall_cents'], to_cents('5000'))
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Outstanding commission')

        # Add excess so total cleared is 20,000 -> excess 5,000.
        self.post_builder_balance(
            file, '10000', received=self.base,
            deposited=self.base + timedelta(days=1),
            cleared=self.base + timedelta(days=1),
            reference='BUILDER-2',
        )
        summary = commission_payout_summary(file)
        self.assertEqual(summary['current_cents'], to_cents('20000'))
        self.assertEqual(summary['excess_cents'], to_cents('5000'))
        self.assertTrue(summary['can_record_lawyer'])
        self.assertFalse(summary['can_start'])

        # Excess return is restricted to an explicitly linked Builder's Lawyer
        # contact; seller/buyer lawyer profile text is never an automatic fallback.
        self.post_profile(file, seller_lawyer='Builder Lawyer LLP')
        for payee in ('Someone Else', 'Builder Lawyer LLP'):
            response = self.client.post(
                f'/files/{file.pk}/trust/commission-payout/payment/', {
                    'payment_type': 'seller_lawyer', 'amount': '5000',
                    'paid_to': payee, 'method': 'cheque',
                    'date_paid': (self.base + timedelta(days=1)).isoformat(), 'reference': 'EX-1',
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Please add the builder's lawyer under the Contacts tab")
        self.assertFalse(file.trust_payouts.exists())
        builder_lawyer_contact = Contact.objects.create(company='Builder Lawyer LLP')
        FileContact.objects.create(
            file=file, contact=builder_lawyer_contact, role='lawyer_builder',
        )
        response = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'seller_lawyer', 'amount': '5000',
                'paid_to': 'Someone Else', 'method': 'cheque',
                'date_paid': (self.base + timedelta(days=1)).isoformat(), 'reference': 'EX-1',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "authorized builder&#x27;s lawyer")
        response = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'seller_lawyer', 'amount': '5000',
                'paid_to': 'Builder Lawyer LLP', 'method': 'cheque',
                'date_paid': (self.base + timedelta(days=1)).isoformat(), 'reference': 'EX-1',
            },
        )
        self.assertEqual(response.status_code, 302)
        summary = commission_payout_summary(file)
        self.assertEqual(summary['status'], 'matched')
        # The lawyer's cheque reserves the excess. Clearance must precede payout.
        self.assertFalse(summary['can_start'])
        cheque = file.trust_payouts.get()
        self.assertEqual(summary['waiting_cheque'], cheque)
        cleared = self.client.post(
            reverse('trust_payout_clear', args=[file.pk, cheque.pk]),
            {'cleared_date': self.base + timedelta(days=1)},
        )
        self.assertEqual(cleared.status_code, 302)
        summary = commission_payout_summary(file)
        self.assertTrue(summary['can_start'])
        start = self.client.post(f'/files/{file.pk}/trust/commission-payout/start/')
        self.assertEqual(start.status_code, 302)
        self.assertTrue(commission_payout_summary(file)['started'])
        transfer = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'brokerage_account', 'amount': '15000',
                'paid_to': 'CB Elite Chequing', 'method': 'cheque',
                'date_paid': (self.base + timedelta(days=2)).isoformat(),
                'reference': 'BT-1',
            },
        )
        self.assertEqual(transfer.status_code, 302)
        self.assertEqual(commission_payout_summary(file)['current_cents'], 0)
        self.assertEqual(commission_payout_summary(file)['workflow'], 'completed')

    def test_buyer_new_home_agent_payout_from_chequing_no_trust_debit(self):
        file = self._new_home_file('Buyer New Home Agent Road')
        self.post_builder_balance(
            file, '15000', cleared=self.base,
            reference='BUILDER-AGENT',
        )
        sync_file_assignments(file, actor=self.admin)
        # Agent payout cannot be recorded while commission is still in trust.
        with self.assertRaisesRegex(ValueError, 'trust commission settlement'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=self.today - timedelta(days=1),
                reference='AGENT-1', confirmed=True,
            )
        self.assertFalse(file.agent_payouts.exists())
        start = self.client.post(f'/files/{file.pk}/trust/commission-payout/start/')
        self.assertEqual(start.status_code, 302)
        transfer = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'brokerage_account', 'amount': '15000',
                'paid_to': 'CB Elite Chequing', 'method': 'cheque',
                'date_paid': (self.base + timedelta(days=2)).isoformat(),
                'reference': 'BT-AGENT',
            },
        )
        self.assertEqual(transfer.status_code, 302)
        transfer_count = file.trust_payouts.count()
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=self.today - timedelta(days=1),
            reference='AGENT-1', confirmed=True,
        )
        self.assertFalse(result['already_posted'])
        self.assertTrue(file.agent_payouts.filter(kind='payout').exists())
        # The payout Push creates no additional trust debit.
        self.assertEqual(file.trust_payouts.count(), transfer_count)
        self.assertEqual(commission_payout_summary(file)['current_cents'], 0)

    def test_buyer_resale_workflow_remains_buyer_resale(self):
        file = self.make_file('Buyer Resale Still Works Road', representation='buyer')
        self.assertEqual(transaction_workflow(file), 'buyer_resale')
        self.assertFalse(payout_applies(file))
        self.assertTrue(listing_brokerage_transfer_applies(file))


class HolidayCalendarFixTests(SixFixesTestBase):
    def test_friday_deadlines_with_and_without_holiday(self):
        friday = date(2026, 12, 18)
        self.assertEqual(deposit_deadline(friday), date(2026, 12, 21))
        BusinessHoliday.objects.create(
            date=date(2026, 12, 21), name='Monday holiday', confirmed=True,
        )
        self.assertEqual(deposit_deadline(friday), date(2026, 12, 22))

    def test_seed_is_idempotent_preserves_manual_and_confirms_official(self):
        manual = BusinessHoliday.objects.create(
            date=date(2026, 1, 2), name='Manually maintained', confirmed=True,
            source='Administrator entry',
        )
        out = io.StringIO()
        call_command('seed_business_holidays', year=2026, stdout=out)
        self.assertTrue(BusinessHoliday.objects.filter(
            date=date(2026, 12, 25), name='Christmas Day', confirmed=True,
        ).exists())
        manual.refresh_from_db()
        self.assertEqual(manual.name, 'Manually maintained')
        count = BusinessHoliday.objects.count()
        call_command('seed_business_holidays', year=2026, stdout=io.StringIO())
        self.assertEqual(BusinessHoliday.objects.count(), count)
        self.assertEqual(
            BusinessHoliday.objects.filter(confirmed=True).count(),
            count,
        )

    def test_dry_run_and_unconfirmed_2028_do_not_affect_deadlines_until_confirmed(self):
        call_command(
            'seed_business_holidays', year=2027, dry_run=True, stdout=io.StringIO(),
        )
        self.assertFalse(BusinessHoliday.objects.filter(date__year=2027).exists())
        call_command('seed_business_holidays', year=2027, stdout=io.StringIO())
        self.assertEqual(BusinessHoliday.objects.filter(date__year=2027).count(), 9)
        self.assertTrue(all(
            BusinessHoliday.objects.filter(date__year=2027).values_list(
                'confirmed', flat=True,
            )
        ))
        call_command('seed_business_holidays', year=2028, stdout=io.StringIO())
        candidates = BusinessHoliday.objects.filter(date__year=2028)
        self.assertTrue(candidates.exists())
        self.assertFalse(candidates.filter(confirmed=True).exists())
        # Unconfirmed Louis Riel Day doesn't change Friday->Monday deadline.
        friday = date(2028, 2, 18)
        self.assertEqual(deposit_deadline(friday), date(2028, 2, 21))
        holiday = candidates.get(date=date(2028, 2, 21))
        response = self.client.post('/reports/trust-compliance/holidays/', {
            'action': 'confirm', 'holiday': holiday.pk,
        })
        self.assertEqual(response.status_code, 302)
        holiday.refresh_from_db()
        self.assertTrue(holiday.confirmed)
        self.assertEqual(deposit_deadline(friday), date(2028, 2, 22))

    def test_missing_calendar_warning_visible_on_compliance_and_trust_tab(self):
        page = self.client.get('/reports/trust-compliance/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Business holiday calendar is not configured')
        file = self.make_file('Holiday Warning Road')
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Business holiday calendar is not configured')
        from transactions.models import BusinessHolidayCalendarReview
        BusinessHoliday.objects.create(
            date=date(self.today.year, 1, 1), name="New Year's Day",
            confirmed=True, source='Administrator entry',
        )
        BusinessHoliday.objects.create(
            date=date(self.today.year + 1, 1, 1), name="New Year's Day",
            confirmed=True, source='Administrator entry',
        )
        # A year is complete only after explicit administrator review.
        self.assertTrue(holiday_configuration_warnings(self.today))
        BusinessHolidayCalendarReview.objects.create(year=self.today.year)
        BusinessHolidayCalendarReview.objects.create(year=self.today.year + 1)
        warnings = holiday_configuration_warnings(self.today)
        self.assertEqual(warnings, [])


class PeriodLockingFixTests(SixFixesTestBase):
    def _file_with_actual_deposit(self, amount='150000', address='Lock Road'):
        file = self.make_file(address)
        self.post_deposit(
            file, amount, received=self.base - timedelta(days=1),
            deposited=self.base, cleared=self.base, payer='Depositor',
            reference=f'LOCK-{amount}',
        )
        return file, month_end_for(self.base)

    def test_missing_reconciliation_blocks_lock_with_message(self):
        month_end = month_end_for(self.base)
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'lock',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(period_is_locked(month_end))
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(
            page,
            'Complete the QuickBooks reconciliation before locking this accounting period.',
        )

    def test_discrepancy_blocks_lock_with_exact_difference_message(self):
        file, month_end = self._file_with_actual_deposit(amount='150000')
        self.post_reconciliation(month_end, to_cents('149500'))
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'lock',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(period_is_locked(month_end))
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(
            page,
            'This month cannot be locked because a reconciliation difference of $500.00 remains.',
        )

    def test_changed_position_after_reconciliation_requires_renewed_review(self):
        file, month_end = self._file_with_actual_deposit(amount='150000')
        self.post_reconciliation(month_end, to_cents('150000'))
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        self.assertEqual(recon.status_for(to_cents('150000')), 'Reconciled')
        # Additional posting in the same open period changes actual portal total.
        self.post_deposit(
            file, '50', received=self.base,
            deposited=self.base + timedelta(days=1),
            cleared=self.base + timedelta(days=1),
            payer='Depositor', reference='EXTRA-50',
        )
        actual_now = actual_portal_trust_balance_cents(month_end)
        self.assertEqual(actual_now, to_cents('150050'))
        recon.refresh_from_db()
        self.assertEqual(recon.status_for(actual_now), 'Review Required')
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'lock',
        })
        self.assertFalse(period_is_locked(month_end))
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Review Required')
        # Renewed reconciliation at the new actual balance permits locking.
        self.post_reconciliation(month_end, actual_now)
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'lock',
        })
        self.assertTrue(period_is_locked(month_end))

    def test_balanced_reconciliation_allows_lock_and_locked_month_rejects_posting(self):
        file, month_end = self._file_with_actual_deposit(amount='150000')
        self.post_reconciliation(month_end, to_cents('150000'))
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'lock',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(period_is_locked(month_end))
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Locked')
        before = TrustDeposit.objects.filter(file=file).count()
        response = self.post_deposit(
            file, '100', received=self.base,
            deposited=self.base, cleared=self.base, reference='LOCKED-DEP',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'locked')
        self.assertEqual(TrustDeposit.objects.filter(file=file).count(), before)
        # Unlock without reason remains blocked; valid reason preserves history.
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'unlock', 'reason': '',
        })
        self.assertTrue(period_is_locked(month_end))
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month_end.strftime('%Y-%m'), 'action': 'unlock',
            'reason': 'Accountant review correction',
        })
        self.assertFalse(period_is_locked(month_end))
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        self.assertTrue(recon.requires_review)
        self.assertEqual(recon.status_for(actual_portal_trust_balance_cents(month_end)), 'Review Required')

    def test_backdated_entry_cannot_invalidate_later_locked_period(self):
        later_date = self.base
        later_month_end = month_end_for(later_date)
        later_file = self.make_file('Later Locked Road')
        self.post_deposit(
            later_file, '100', received=later_date - timedelta(days=1),
            deposited=later_date, cleared=later_date, reference='LATER-1',
        )
        self.post_reconciliation(later_month_end, to_cents('100'))
        lock_period(later_month_end, actor=self.admin)
        self.assertTrue(period_is_locked(later_month_end))
        earlier_file = self.make_file('Backdated Earlier Road')
        earlier_date = self.base - timedelta(days=40)
        response = self.post_deposit(
            earlier_file, '50', received=earlier_date - timedelta(days=1),
            deposited=earlier_date, cleared=earlier_date, reference='EARLY-1',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'earlier accounting period')
        self.assertFalse(earlier_file.trust_deposits.exists())

    def test_current_month_cannot_be_locked(self):
        current_end = month_end_for(self.today)
        with self.assertRaisesRegex(ValueError, 'has not ended'):
            lock_period(current_end, actor=self.admin)
