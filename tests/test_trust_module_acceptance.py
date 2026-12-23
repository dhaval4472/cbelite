"""Focused acceptance tests for the consolidated trust-account controls.

Exercises actual Django views/form submissions for the client's required
scenarios while keeping the test count compact.
"""
import io
import zipfile
from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.utils import timezone

from billing.models import BillingSide
from contacts.models import Contact, FileContact
from core.models import AuditLog, BusinessConfig
from core.money import from_cents, to_cents
from tests.helpers import (
    create_admin, create_agent, create_file, file_form_payload, push_file_payout_with_preview,
)
from transactions.models import (
    AgentPayout, BusinessHoliday, NonTrustReceipt, QuickBooksReconciliation,
    TrustBalancePayment, TrustDeposit, TrustFileProfile, TrustPayout,
)
from transactions.operations import push_file_payout, sync_file_assignments
from transactions.services import (
    commission_payout_summary, trust_current_balance_cents,
    trust_ledger_trial_balance, trust_transactions,
)
from transactions.trust_workflow import (
    actual_portal_trust_balance_cents, cleared_available_cents,
    deposit_deadline, outstanding_items, period_is_locked,
    post_trust_deposit, post_trust_payout, reverse_deposit_nsf,
    trust_profile_for,
)


def add_billing_side(file, side_name, commission, brokerage_contact=None):
    amount = Decimal(str(commission))
    gst = (amount * Decimal('0.05')).quantize(Decimal('0.01'))
    return BillingSide.objects.create(
        file=file, side=side_name, brokerage_contact=brokerage_contact,
        commission_mode='$', entered_value=amount,
        commission_amount_cents=to_cents(amount),
        gst_cents=to_cents(gst), total_cents=to_cents(amount + gst),
        calculation_state='draft',
    )


class TrustAcceptanceFormsTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('accept.trust@cbelite.ca', 'Accept', 'Agent')
        self.client = Client()
        self.client.force_login(self.admin)
        self.today = timezone.localdate()
        self.base = self.today - timedelta(days=40)

    # -- helpers ---------------------------------------------------------
    def make_file(self, address, representation='seller', **extra):
        return create_file(
            self.agent, address, representation=representation, status='active',
            **extra,
        )

    def add_commission_15000(self, file):
        add_billing_side(file, 'buyer', '0')
        add_billing_side(file, 'seller', '14285.71')

    def post_deposit(self, file, amount='10000', received=None, deposited=None,
                     cleared=None, payer='Original Depositor', reference='REF-1',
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

    def post_payout(self, file, payment_type='listing_brokerage', amount='1000',
                    paid_to='Payee', date_paid=None, reference='CHQ-1',
                    method='cheque', notes='', **extra):
        date_paid = date_paid or self.base + timedelta(days=5)
        payload = {
            'payment_type': payment_type, 'amount': amount, 'paid_to': paid_to,
            'date_paid': date_paid.isoformat(), 'method': method,
            'reference': reference, 'notes': notes,
        }
        payload.update(extra)
        return self.client.post(f'/files/{file.pk}/trust/payout/', payload)

    def post_profile(self, file, **overrides):
        profile = trust_profile_for(file)
        payload = {
            'side': profile.side or file.representation,
            'deal_type': profile.deal_type,
            'status': profile.status,
            'condition_status': profile.condition_status,
            'acceptance_date': (profile.acceptance_date.isoformat()
                                if profile.acceptance_date else ''),
            'buyer_lawyer': profile.buyer_lawyer,
            'seller_lawyer': profile.seller_lawyer,
            'other_brokerage': profile.other_brokerage,
            'initial_deposit_held_by_builder': (
                'on' if profile.initial_deposit_held_by_builder else ''
            ),
            'builder_deposit_reference': profile.builder_deposit_reference,
            'hold_reason': profile.hold_reason,
            'collapse_date': '', 'collapse_reason': '',
            'collapse_confirmed': '',
        }
        payload.update(overrides)
        return self.client.post(f'/files/{file.pk}/trust/profile/', payload)

    def clear_deposit(self, deposit, cleared_date=None):
        cleared_date = cleared_date or deposit.date_deposited
        return self.client.post(
            f'/files/{deposit.file.pk}/trust/deposit/{deposit.pk}/clear/',
            {'cleared_date': cleared_date.isoformat()},
        )

    def add_listing_brokerage(self, file, name='Listing Realty Ltd.'):
        contact = Contact.objects.create(company=name, first_name='Listing', last_name='Desk')
        FileContact.objects.create(file=file, contact=contact, role='opposite_brokerage')
        return name

    def set_acceptance(self, file, acceptance_date=None):
        acceptance_date = acceptance_date or (self.base - timedelta(days=2))
        profile = trust_profile_for(file)
        profile.acceptance_date = acceptance_date
        profile.save(update_fields=['acceptance_date'])
        return acceptance_date

    def create_balanced_reconciliation(self, month_end, notes='Balanced review'):
        actual = actual_portal_trust_balance_cents(month_end)
        upload = SimpleUploadedFile(
            f'recon-{month_end.isoformat()}.pdf',
            b'%PDF-1.4 reconciliation evidence',
            content_type='application/pdf',
        )
        response = self.client.post('/reports/trust-compliance/reconciliation/', {
            'month_end': month_end.strftime('%Y-%m'),
            'trust_account_balance': str(from_cents(actual)),
            'notes': notes,
            'uploaded_file': upload,
        })
        self.assertEqual(response.status_code, 302)
        return actual

    # -- scenarios 1-3: settlement comparison ---------------------------
    def test_01_03_shortfall_excess_and_matched_clear_distribution(self):
        short = self.make_file('1 Shortfall Road')
        self.add_commission_15000(short)
        self.post_deposit(short, '10000', cleared=self.base)
        page = self.client.get(f'/files/{short.pk}/?tab=trust')
        self.assertEqual(page.context['commission_payout']['shortfall_cents'], to_cents('5000'))
        self.assertContains(page, 'Shortfall $5,000.00')

        excess = self.make_file('2 Excess Road')
        self.add_commission_15000(excess)
        self.post_deposit(excess, '20000', cleared=self.base)
        page = self.client.get(f'/files/{excess.pk}/?tab=trust')
        self.assertEqual(page.context['commission_payout']['excess_cents'], to_cents('5000'))
        self.assertEqual(
            page.context['guided_next_action']['title'],
            "Pay $5,000.00 to the seller's lawyer",
        )

        matched = self.make_file('3 Matched Road')
        self.add_commission_15000(matched)
        self.post_deposit(matched, '15000', cleared=self.base)
        page = self.client.get(f'/files/{matched.pk}/?tab=trust')
        self.assertTrue(page.context['commission_payout']['can_start'])
        response = self.client.post(f'/files/{matched.pk}/trust/commission-payout/start/')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(commission_payout_summary(matched)['started'])

    # -- scenarios 4-6: deposit lifecycle and cleared funds -------------
    def test_04_06_pending_cheque_uncleared_and_available_cleared_funds(self):
        file = self.make_file('4 Pending Road')
        self.post_deposit(file, '5000', deposited='', reference='CHEQUE-RECV')
        self.assertEqual(trust_current_balance_cents(file), 0)
        pending = file.trust_deposits.get()
        self.assertFalse(pending.is_posted)
        self.assertEqual(pending.status_label, 'Received')
        self.assertEqual(outstanding_items()['undeposited'][0]['entry'], pending)

        uncleared = self.make_file('5 Uncleared Road')
        self.post_deposit(uncleared, '10000', cleared=None)
        deposit = uncleared.trust_deposits.get()
        self.assertEqual(trust_current_balance_cents(uncleared), to_cents('10000'))
        self.assertEqual(cleared_available_cents(uncleared), 0)
        response = self.post_payout(
            uncleared, payment_type='deposit_refund', amount='1000',
            paid_to='Original Depositor',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cleared')
        self.assertFalse(uncleared.trust_payouts.exists())
        self.clear_deposit(deposit)
        self.assertEqual(cleared_available_cents(uncleared), to_cents('10000'))

        # Example from the specification: 10,000 cleared buyer deposit,
        # 3,000 already transferred => 7,000 available; 8,000 must be blocked.
        file2 = self.make_file('6 Available Road', representation='buyer')
        listing_name = self.add_listing_brokerage(file2)
        self.set_acceptance(file2)
        self.post_deposit(file2, '10000', cleared=self.base, payer='Buyer Depositor')
        self.post_payout(
            file2, amount='3000', paid_to=listing_name, reference='CHQ-A',
        )
        self.assertEqual(cleared_available_cents(file2), to_cents('7000'))
        response = self.post_payout(
            file2, amount='8000', paid_to=listing_name, reference='CHQ-B',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Available buyer deposit for transfer')
        self.assertEqual(file2.trust_payouts.count(), 1)

    # -- scenarios 7-10: withdrawal restrictions ------------------------
    def test_07_10_outside_priority_agent_other_and_hold_restrictions(self):
        file = self.make_file('7 Outside Priority Road')
        add_billing_side(file, 'buyer', '4285.71')
        add_billing_side(file, 'seller', '10000')
        self.post_deposit(file, '15000', cleared=self.base)
        self.client.post(f'/files/{file.pk}/trust/commission-payout/start/')
        response = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'brokerage_account', 'amount': '10500',
                'paid_to': 'CB Elite', 'date_paid': self.base.isoformat(),
                'method': 'cheque', 'reference': 'TRF-1',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'outside brokerage share')
        self.assertFalse(file.trust_payouts.exists())

        response = self.post_payout(
            file, payment_type='agent_payout', amount='100', paid_to='Agent',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'not directly from trust')

        response = self.post_payout(
            file, payment_type='other', amount='100', paid_to='Office',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Unrestricted other payments are not allowed')
        self.assertFalse(file.trust_payouts.exists())

        # Hold blocks an otherwise valid cleared payment.
        held = self.make_file('10 Held Road')
        self.post_deposit(held, '5000', cleared=self.base)
        response = self.post_profile(held, status='on_hold', hold_reason='Disputed deposit')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(held.trust_profile.status, 'on_hold')
        response = self.post_payout(held, amount='1000', paid_to='Payee')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'on hold')
        self.assertFalse(held.trust_payouts.exists())

    # -- scenarios 11-13: closure and historical balances ---------------
    def test_11_12_close_blocked_with_balance_and_backdated_payment(self):
        close_file = self.make_file('11 Close Cent Road')
        self.post_deposit(
            close_file, '0.01', received=self.base - timedelta(days=1),
            deposited=self.base, cleared=self.base,
        )
        response = self.post_profile(close_file, status='closed')
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            'This trust file cannot be closed because it has a remaining balance of '
            '$0.01. Please settle all trust transactions before closing.',
        )
        self.assertEqual(close_file.trust_profile.status, 'open')

        close_file2 = self.make_file('12 Close Hundred Road')
        self.post_deposit(close_file2, '100', cleared=self.base)
        response = self.post_profile(close_file2, status='closed')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'remaining balance of $100.00')
        self.assertEqual(close_file2.trust_profile.status, 'open')

        back = self.make_file('13 Backdate Road', representation='buyer')
        listing_name = self.add_listing_brokerage(back)
        self.set_acceptance(back, self.base - timedelta(days=2))
        self.post_deposit(
            back, '10000', received=self.base, deposited=self.base, cleared=self.base,
            payer='Buyer Depositor',
        )
        self.post_payout(
            back, amount='9000', paid_to=listing_name,
            date_paid=self.base + timedelta(days=10), reference='CHQ-1',
        )
        self.post_deposit(
            back, '5000',
            received=self.base + timedelta(days=14),
            deposited=self.base + timedelta(days=15),
            cleared=self.base + timedelta(days=15),
            payer='Later Depositor', reference='REF-LATE',
        )
        response = self.post_payout(
            back, amount='5000', paid_to=listing_name,
            date_paid=self.base + timedelta(days=5), reference='CHQ-BACK',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'available cleared funds below zero')
        self.assertEqual(back.trust_payouts.count(), 1)

    # -- scenarios 14-17: holds, locked periods, future dates -----------
    def test_14_17_period_locks_future_dates_and_unlock_reason(self):
        locked_file = self.make_file('14 Locked Road')
        month = self.base.strftime('%Y-%m')
        from datetime import date as _date
        month_end = _date(self.base.year, self.base.month, 1)
        from calendar import monthrange
        month_end = _date(
            self.base.year, self.base.month,
            monthrange(self.base.year, self.base.month)[1],
        )
        self.create_balanced_reconciliation(month_end)
        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month, 'action': 'lock',
        })
        self.assertRedirects(response, '/reports/trust-compliance/')
        self.assertTrue(period_is_locked(self.base))
        response = self.post_deposit(
            locked_file, '1000', received=self.base - timedelta(days=1),
            deposited=self.base, cleared=self.base, reference='LOCKED-1',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'locked')
        self.assertFalse(locked_file.trust_deposits.exists())

        # Commission payout into a locked month is also blocked.
        payout_file = self.make_file('15 Locked Payout Road')
        self.add_commission_15000(payout_file)
        unlocked_base = self.today - timedelta(days=70)
        self.post_deposit(
            payout_file, '15000',
            received=unlocked_base - timedelta(days=1),
            deposited=unlocked_base, cleared=unlocked_base,
        )
        self.client.post(f'/files/{payout_file.pk}/trust/commission-payout/start/')
        payout_month = unlocked_base.strftime('%Y-%m')
        payout_month_end = _date(
            unlocked_base.year, unlocked_base.month,
            monthrange(unlocked_base.year, unlocked_base.month)[1],
        )
        self.create_balanced_reconciliation(payout_month_end)
        self.client.post('/reports/trust-compliance/period-lock/', {
            'month': payout_month, 'action': 'lock',
        })
        response = self.client.post(
            f'/files/{payout_file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'outside_brokerage', 'amount': '1',
                'paid_to': 'Outside', 'date_paid': unlocked_base.isoformat(),
                'method': 'cheque', 'reference': 'LOCK-PAY',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'locked')
        self.assertFalse(payout_file.trust_payouts.exists())

        response = self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month, 'action': 'unlock', 'reason': '',
        })
        self.assertTrue(period_is_locked(self.base))
        self.client.post('/reports/trust-compliance/period-lock/', {
            'month': month, 'action': 'unlock', 'reason': 'Reviewed by accountant',
        })
        self.assertFalse(period_is_locked(self.base))

        future_file = self.make_file('17 Future Road')
        response = self.post_deposit(
            future_file, '1000', received=self.today,
            deposited=self.today + timedelta(days=1), reference='FUTURE-1',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'future')
        self.assertFalse(future_file.trust_deposits.exists())

    # -- scenarios 18-20: deadlines and holidays ------------------------
    def test_18_20_late_deposit_and_friday_holiday_deadlines(self):
        late_file = self.make_file('18 Late Road')
        # Choose a past Friday and the following Tuesday (Monday is the deadline).
        days_since_friday = (self.today.weekday() - 4) % 7
        friday = self.today - timedelta(days=days_since_friday + 7)
        tuesday = friday + timedelta(days=4)
        response = self.post_deposit(
            late_file, '1000', received=friday, deposited=tuesday, reference='LATE-1',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'late deposit needs a note')
        self.assertFalse(late_file.trust_deposits.exists())
        response = self.post_deposit(
            late_file, '1000', received=friday, deposited=tuesday,
            reference='LATE-1', notes='Courier and bank processing delay',
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(late_file.trust_deposits.get().is_posted)

        friday = date(2026, 12, 18)
        self.assertEqual(deposit_deadline(friday), date(2026, 12, 21))
        response = self.client.post('/reports/trust-compliance/holidays/', {
            'action': 'add', 'date': '2026-12-21', 'name': 'Test Monday holiday',
        })
        self.assertRedirects(response, '/reports/trust-compliance/')
        self.assertEqual(deposit_deadline(friday), date(2026, 12, 22))

    # -- scenarios 21-23: refunds ---------------------------------------
    def test_21_23_refund_recipient_lawyer_instructions_and_over_refund(self):
        file = self.make_file('21 Conditional Refund Road')
        self.post_deposit(
            file, '5000', cleared=self.base, payer='ABC Holdings Ltd.',
            reference='ABC-1',
        )
        response = self.post_payout(
            file, payment_type='deposit_refund', amount='5000',
            paid_to='Unrelated Person', reference='REF-WRONG',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'original depositor')
        self.assertFalse(file.trust_payouts.exists())

        response = self.post_payout(
            file, payment_type='deposit_refund', amount='3000',
            paid_to='ABC Holdings Ltd.', reference='REF-OK',
        )
        self.assertEqual(response.status_code, 302)
        payout = file.trust_payouts.get()
        self.assertEqual(payout.refund_of_deposit, file.trust_deposits.get())
        response = self.post_payout(
            file, payment_type='deposit_refund', amount='3000',
            paid_to='ABC Holdings Ltd.', reference='REF-TOO-MUCH',
            date_paid=self.base + timedelta(days=6),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'exceeds the original refundable amount')
        self.assertEqual(file.trust_payouts.count(), 1)

        firm = self.make_file('22 Firm Refund Road')
        self.post_deposit(
            firm, '5000', cleared=self.base, payer='Firm Buyer', reference='FIRM-1',
        )
        lawyer_contact = Contact.objects.create(company='Seller Lawyer LLP')
        FileContact.objects.create(
            file=firm, contact=lawyer_contact, role='lawyer_seller',
        )
        self.post_profile(
            firm, condition_status='satisfied', seller_lawyer='Seller Lawyer LLP',
        )
        response = self.post_payout(
            firm, payment_type='deposit_refund', amount='5000',
            paid_to='Firm Buyer', reference='FIRM-REF',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'written instructions')
        self.assertFalse(firm.trust_payouts.exists())
        scan = SimpleUploadedFile(
            'lawyer-instructions.pdf', b'%PDF-1.4 instructions',
            content_type='application/pdf',
        )
        response = self.post_payout(
            firm, payment_type='deposit_refund', amount='5000',
            paid_to='Seller Lawyer LLP', reference='FIRM-REF', scan=scan,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(firm.trust_payouts.count(), 1)

    # -- scenarios 24-26: NSF, reversals and immutability ---------------
    def test_24_26_nsf_shortfall_duplicate_reversal_and_posted_history(self):
        file = self.make_file('24 NSF Road')
        self.post_deposit(file, '10000', cleared=self.base, payer='NSF Depositor')
        deposit = file.trust_deposits.get()
        self.post_payout(
            file, payment_type='deposit_refund', amount='9000',
            paid_to='NSF Depositor',
            date_paid=self.base + timedelta(days=2), reference='CHQ-NSF-PAY',
        )
        response = self.client.post(
            f'/files/{file.pk}/trust/deposit/{deposit.pk}/reverse/', {
                'reversal_date': (self.base + timedelta(days=3)).isoformat(),
                'reason': 'Bank returned cheque NSF',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(trust_current_balance_cents(file), to_cents('-9000'))
        profile = file.trust_profile
        profile.refresh_from_db()
        self.assertEqual(profile.status, 'on_hold')
        self.assertIn('urgent shortfall', profile.hold_reason.lower())
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Urgent NSF shortfall')
        self.assertTrue(AuditLog.objects.filter(action='Trust deposit reversed (NSF)').exists())
        # Reversing twice is prevented and does not create a second entry.
        self.client.post(
            f'/files/{file.pk}/trust/deposit/{deposit.pk}/reverse/', {
                'reversal_date': (self.base + timedelta(days=4)).isoformat(),
                'reason': 'Retry',
            },
        )
        self.assertEqual(
            TrustPayout.objects.filter(reverses_deposit=deposit).count(), 1,
        )
        # Posted entries cannot be edited or deleted through the ORM either.
        deposit.refresh_from_db()
        deposit.amount_cents = to_cents('1')
        with self.assertRaises(ValidationError):
            deposit.save()
        with self.assertRaises(ValidationError):
            deposit.delete()
        response = self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'deposit': deposit.pk, 'amount': '1',
            'date_received': (self.today - timedelta(days=1)).isoformat(),
            'date_deposited': self.today.isoformat(), 'reference': 'EDIT-POSTED',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(TrustDeposit.objects.filter(pk=deposit.pk).exists())
        deposit.refresh_from_db()
        self.assertEqual(deposit.amount_cents, to_cents('10000'))

    # -- scenario 27: buyer commission into chequing --------------------
    def test_27_buyer_commission_non_trust_receipt_excluded_from_trust(self):
        file = self.make_file('27 Buyer Commission Road', representation='buyer')
        response = self.client.post(f'/files/{file.pk}/trust/commission-receipt/', {
            'source': 'buyer_commission', 'amount': '5000',
            'received_on': self.today.isoformat(), 'payer': 'Listing Brokerage',
            'payment_method': 'e_transfer', 'reference': 'COM-27', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        receipt = NonTrustReceipt.objects.get(file=file)
        self.assertEqual(receipt.amount_cents, to_cents('5000'))
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertEqual(trust_transactions(file), [])
        trial = trust_ledger_trial_balance(as_of=self.today, include_zero=True)
        self.assertEqual(trial['all_total_cents'], 0)
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertNotContains(page, 'COM-27')
        billing = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertContains(billing, 'Buyer commission received into chequing')
        self.assertContains(billing, '$5,000.00')
        summary = self.client.get(f'/files/{file.pk}/financial-summary/')
        self.assertEqual(summary.status_code, 200)
        self.assertContains(summary, 'Commission received into chequing')

    # -- scenarios 28-29: Shay Homes ------------------------------------
    def test_28_29_shay_homes_builder_held_and_buyer_only_blocked(self):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='28 Shay Seller Road', representation='seller',
            deal_type='shay_homes', cheque_amount='5000',
            date_cheque_received=(self.base - timedelta(days=1)).isoformat(),
            date_cheque_deposited=self.base.isoformat(),
        ))
        self.assertEqual(response.status_code, 302)
        shay = self.client.get('/files/').context.get('files') if False else None
        from transactions.models import TransactionFile
        shay = TransactionFile.objects.get(address='28 Shay Seller Road')
        self.assertEqual(shay.deal_type, 'shay_homes')
        self.assertFalse(TrustDeposit.objects.filter(file=shay).exists())
        self.assertEqual(trust_current_balance_cents(shay), 0)
        profile = trust_profile_for(shay)
        self.assertTrue(profile.initial_deposit_held_by_builder)

        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='29 Shay Buyer Road', representation='buyer',
            deal_type='shay_homes',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Shay Homes is only available for Seller or Dual')
        self.assertFalse(TransactionFile.objects.filter(
            address='29 Shay Buyer Road').exists())
        profile_file = self.make_file('29b Profile Shay Road')
        response = self.post_profile(
            profile_file, side='buyer', deal_type='shay_homes',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Shay Homes is only available for Seller or Dual')

    # -- scenario 30: agent payout from chequing ------------------------
    def test_30_agent_payout_from_chequing_has_no_trust_debit(self):
        file = self.make_file('30 Agent Chequing Road')
        add_billing_side(file, 'buyer', '0')
        add_billing_side(file, 'seller', '14285.71')
        self.post_deposit(file, '15000', cleared=self.base)
        sync_file_assignments(file, actor=self.admin)
        # The commission must first transfer from trust to chequing.
        with self.assertRaisesRegex(ValueError, 'trust commission settlement'):
            push_file_payout_with_preview(
                file, actor=self.admin, payout_date=self.today - timedelta(days=1),
                reference='EFT-30', confirmed=True,
            )
        start = self.client.post(f'/files/{file.pk}/trust/commission-payout/start/')
        self.assertEqual(start.status_code, 302)
        transfer = self.client.post(
            f'/files/{file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'brokerage_account', 'amount': '15000',
                'paid_to': 'CB Elite Chequing', 'method': 'cheque',
                'date_paid': (self.base + timedelta(days=2)).isoformat(),
                'reference': 'TRF-30',
            },
        )
        self.assertEqual(transfer.status_code, 302)
        payout_count_before = file.trust_payouts.count()
        self.assertEqual(trust_current_balance_cents(file), 0)
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=self.today - timedelta(days=1),
            reference='EFT-30', confirmed=True,
        )
        self.assertFalse(result['already_posted'])
        self.assertTrue(AgentPayout.objects.filter(file=file, kind='payout').exists())
        # Payout Push itself adds no trust payout/debit.
        self.assertEqual(file.trust_payouts.count(), payout_count_before)
        self.assertEqual(trust_current_balance_cents(file), 0)

    # -- scenarios 31-34: receipts and report exports -------------------
    def test_31_34_receipt_numbers_views_and_csv_excel_pdf_exports(self):
        file = self.make_file('31 Receipts Road')
        self.post_deposit(file, '1000', reference='RCPT-1', payer='Payer One',
                          cleared=self.base)
        self.post_deposit(
            file, '500', received=self.base + timedelta(days=1),
            deposited=self.base + timedelta(days=2), cleared=None,
            reference='RCPT-2', payer='Payer Two',
        )
        deposits = list(file.trust_deposits.order_by('pk'))
        self.assertEqual([d.receipt_no for d in deposits], [1, 2])
        self.post_payout(
            file, amount='200', paid_to='Payee One', reference='CHQ-310',
            date_paid=self.base + timedelta(days=3),
        )
        receipt_page = self.client.get(
            f'/files/{file.pk}/trust/receipt/deposit/{deposits[0].pk}/'
        )
        self.assertEqual(receipt_page.status_code, 200)
        self.assertContains(receipt_page, 'Receipt number')
        self.assertContains(receipt_page, '1')
        self.assertContains(receipt_page, 'Print Receipt')
        pdf = self.client.get(
            f'/files/{file.pk}/trust/receipt/deposit/{deposits[0].pk}/pdf/'
        )
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf['Content-Type'], 'application/pdf')
        self.assertTrue(pdf.content.startswith(b'%PDF'))
        response = self.client.post(
            f'/files/{file.pk}/trust/receipt/deposit/{deposits[0].pk}/copy/', {
                'recipient': 'offeror', 'sent_on': self.today.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 302)
        deposits[0].refresh_from_db()
        self.assertEqual(deposits[0].receipt_sent_offeror_on, self.today)
        # Receipt number persists on reprint.
        self.assertEqual(TrustDeposit.objects.get(pk=deposits[0].pk).receipt_no, 1)

        # Legacy live 500 endpoints now download valid CSV.
        for export_name, expected_csv in (
            ('receipts', 'Receipt number'),
            ('disbursements', 'Date issued'),
        ):
            response = self.client.get(
                f'/reports/trust-compliance/?export={export_name}'
            )
            self.assertEqual(response.status_code, 200)
            self.assertIn('text/csv', response['Content-Type'])
            self.assertIn(expected_csv, response.content.decode('utf-8-sig'))
            self.assertIn('attachment;', response['Content-Disposition'])
            # Empty data range also works.
            empty = self.client.get(
                f'/reports/trust-compliance/?date_from=2020-01-01'
                f'&date_to=2020-01-31&export={export_name}'
            )
            self.assertEqual(empty.status_code, 200)
            self.assertIn('text/csv', empty['Content-Type'])
            # Actual Excel and PDF downloads with financial data.
            xlsx = self.client.get(
                f'/reports/trust-compliance/?export={export_name}&format=xlsx'
            )
            self.assertEqual(xlsx.status_code, 200)
            self.assertIn('spreadsheetml', xlsx['Content-Type'])
            self.assertTrue(xlsx.content.startswith(b'PK'))
            pdf_export = self.client.get(
                f'/reports/trust-compliance/?export={export_name}&format=pdf'
            )
            self.assertEqual(pdf_export.status_code, 200)
            self.assertEqual(pdf_export['Content-Type'], 'application/pdf')
            self.assertTrue(pdf_export.content.startswith(b'%PDF'))

        # Ledger and trial balance exports.
        ledger = self.client.get('/reports/trust-account/?export=xlsx')
        self.assertEqual(ledger.status_code, 200)
        self.assertTrue(ledger.content.startswith(b'PK'))
        ledger_pdf = self.client.get('/reports/trust-account/?export=pdf')
        self.assertEqual(ledger_pdf.status_code, 200)
        self.assertTrue(ledger_pdf.content.startswith(b'%PDF'))

    # -- scenario 35: trial balance matches individual ledgers ----------
    def test_35_trial_balance_matches_ledgers_as_of_date(self):
        file1 = self.make_file('35 Ledger One Road')
        file2 = self.make_file('35 Ledger Two Road')
        self.post_deposit(file1, '1000', received=self.base - timedelta(days=2),
                          deposited=self.base - timedelta(days=1),
                          cleared=self.base - timedelta(days=1), reference='L1')
        self.post_payout(file1, payment_type='deposit_refund', amount='200',
                         paid_to='Original Depositor',
                         date_paid=self.base, reference='CHQ-35')
        self.post_deposit(file2, '700', received=self.base - timedelta(days=2),
                          deposited=self.base - timedelta(days=1),
                          cleared=self.base - timedelta(days=1), reference='L2')
        as_of = self.base
        trial = trust_ledger_trial_balance(as_of=as_of, include_zero=True)
        ledger_sum = (
            trust_current_balance_cents(file1)
            + trust_current_balance_cents(file2)
        )
        self.assertEqual(trial['all_total_cents'], ledger_sum)
        self.assertEqual(trial['all_total_cents'], to_cents('1500'))
        response = self.client.get(
            f'/reports/trial-balance/?as_of={as_of.isoformat()}'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['displayed_total_cents'], to_cents('1500'))

    # -- scenario 36: historical outstanding items ----------------------
    def test_36_historical_outstanding_items_use_as_of_date(self):
        file = self.make_file('36 Historical Outstanding Road')
        as_of = self.today - timedelta(days=10)
        self.post_deposit(
            file, '1000',
            received=as_of - timedelta(days=2), deposited=as_of - timedelta(days=1),
            cleared=self.today, reference='HIST-DEP',
        )
        payout_file = self.make_file('36 Historical Payout Road')
        self.post_deposit(
            payout_file, '500',
            received=as_of - timedelta(days=5), deposited=as_of - timedelta(days=4),
            cleared=as_of - timedelta(days=3), reference='HIST-PAY-DEP',
        )
        self.post_payout(
            payout_file, payment_type='deposit_refund', amount='100',
            paid_to='Original Depositor',
            date_paid=as_of - timedelta(days=1), reference='CHQ-HIST',
        )
        report = outstanding_items(as_of=as_of)
        self.assertTrue(any(
            row['entry'].pk == file.trust_deposits.get().pk
            for row in report['uncleared_deposits']
        ))
        self.assertTrue(any(
            row['entry'].pk == payout_file.trust_payouts.get().pk
            for row in report['uncleared_payouts']
        ))
        later = self.make_file('36 Later Activity Road')
        self.post_deposit(
            later, '500', received=as_of + timedelta(days=1),
            deposited=as_of + timedelta(days=2), reference='AFTER',
        )
        report = outstanding_items(as_of=as_of)
        self.assertFalse(any(
            row['entry'].file_id == later.pk for row in report['uncleared_deposits']
        ))
        self.assertFalse(any(
            row['entry'].file_id == later.pk for row in report['undeposited']
        ))
        response = self.client.get(
            f'/reports/trust-compliance/?date_from={as_of.isoformat()}'
            f'&date_to={as_of.isoformat()}'
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            file.trust_deposits.get().pk,
            [row['entry'].pk for row in response.context['outstanding']['uncleared_deposits']],
        )

    # -- scenario 37: year-end package ----------------------------------
    def test_37_year_end_zip_package_contents_and_attachments(self):
        fy_end = date(2026, 5, 31)
        file = self.make_file('37 Year End Road')
        post_trust_deposit(
            file, amount_cents=to_cents('2000'),
            date_received=date(2026, 3, 2), date_deposited=date(2026, 3, 3),
            date_cleared=date(2026, 3, 4), payer='Historical Depositor',
            method='cheque', reference='YE-1', actor=self.admin,
        )
        upload = SimpleUploadedFile(
            'march-recon.pdf', b'%PDF-1.4 reconciliation',
            content_type='application/pdf',
        )
        response = self.client.post('/reports/trust-compliance/reconciliation/', {
            'month_end': '2026-03', 'trust_account_balance': '2000.00',
            'trial_balance': '2000.00', 'notes': 'March reconciliation',
            'uploaded_file': upload,
        })
        self.assertEqual(response.status_code, 302)
        recon = QuickBooksReconciliation.objects.get(month_end=date(2026, 3, 31))
        self.assertTrue(recon.uploaded_file)
        response = self.client.get(
            '/reports/trust-compliance/?fy_end=2026-05-31&export=year_end_zip'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/zip')
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = archive.namelist()
            prefix = 'trust-year-end-2025-06-01-to-2026-05-31'
            self.assertTrue(any('trial-balances.xlsx' in n for n in names))
            self.assertTrue(any('receipts-journal.xlsx' in n for n in names))
            self.assertTrue(any('disbursements-journal.pdf' in n for n in names))
            self.assertTrue(any('file-ledgers.csv' in n for n in names))
            self.assertEqual(
                len([n for n in names if '/month-end-trial-balances/' in n]), 12,
            )
            self.assertTrue(any(
                n.startswith(f'{prefix}/quickbooks-reconciliations/2026-03-31-')
                for n in names
            ))
            self.assertTrue(any('outstanding-items.csv' in n for n in names))

    # -- scenario 38: agent permissions ---------------------------------
    def test_38_agent_cannot_access_trust_reports_entries_or_documents(self):
        file = self.make_file('38 Agent Restricted Road')
        self.post_deposit(file, '1000', cleared=self.base)
        deposit = file.trust_deposits.get()
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get(f'/my-files/{file.pk}/?tab=trust')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['tab'], 'details')
        self.assertFalse(page.context['trust_visible'])
        self.assertNotContains(page, '$1,000.00')
        for url, payload in (
            (f'/files/{file.pk}/trust/deposit/', {'amount': '1'}),
            (f'/files/{file.pk}/trust/payout/', {'amount': '1'}),
            (f'/files/{file.pk}/trust/profile/', {'status': 'closed'}),
        ):
            response = agent_client.post(url, payload)
            self.assertRedirects(
                response, '/admin-login/', fetch_redirect_response=False,
            )
        response = agent_client.get(
            f'/files/{file.pk}/trust/receipt/deposit/{deposit.pk}/'
        )
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        response = agent_client.get('/reports/trust-account/')
        self.assertNotEqual(response.status_code, 200)
        response = agent_client.get('/reports/trust-compliance/?export=receipts')
        self.assertNotEqual(response.status_code, 200)
        response = agent_client.get(f'/files/{file.pk}/financial-summary/')
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)

    # -- scenario 39: duplicate submission ------------------------------
    def test_39_duplicate_financial_submission_posts_once(self):
        file = self.make_file('39 Duplicate Road')
        payload = dict(
            received=self.base - timedelta(days=1), deposited=self.base,
            cleared=self.base,
            payer='Duplicate Payer', reference='DUP-1', amount='2500',
        )
        first = self.post_deposit(file, **payload)
        self.assertEqual(first.status_code, 302)
        second = self.post_deposit(file, **payload)
        self.assertEqual(second.status_code, 200)
        self.assertContains(second, 'already recorded')
        self.assertEqual(file.trust_deposits.count(), 1)
        self.post_payout(
            file, payment_type='deposit_refund', amount='500',
            paid_to='Duplicate Payer',
            date_paid=self.base + timedelta(days=1), reference='DUP-PAY',
        )
        duplicate_payout = self.post_payout(
            file, payment_type='deposit_refund', amount='500',
            paid_to='Duplicate Payer',
            date_paid=self.base + timedelta(days=1), reference='DUP-PAY',
        )
        self.assertEqual(duplicate_payout.status_code, 200)
        self.assertEqual(file.trust_payouts.count(), 1)

    # -- scenario 40: completed file protection -------------------------
    def test_40_completed_financial_file_is_locked(self):
        file = self.make_file('40 Completed Road')
        self.post_deposit(file, '1000', cleared=self.base)
        deposit = file.trust_deposits.get()
        file.completed_at = timezone.now()
        file.completed_by = self.admin
        file.save(update_fields=['completed_at', 'completed_by', 'updated_at'])
        before = file.trust_deposits.count()
        response = self.post_deposit(
            file, '500', received=self.base, deposited=self.base,
            cleared=self.base, reference='AFTER-COMPLETE',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(file.trust_deposits.count(), before)
        response = self.post_payout(
            file, amount='100', paid_to='Payee', reference='CHQ-LATE',
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(file.trust_payouts.exists())
        response = self.client.get(f'/files/{file.pk}/edit/')
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        with self.assertRaises(ValidationError):
            deposit.delete()


class TrustAdditionalControlsTests(TestCase):
    """Extra server-side controls from the specification."""

    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('extra.trust@cbelite.ca', 'Extra', 'Agent')
        self.client = Client()
        self.client.force_login(self.admin)
        self.today = timezone.localdate()
        self.base = self.today - timedelta(days=30)
        self.file = create_file(
            self.agent, '90 Extra Controls Road', representation='seller',
            status='active',
        )

    def _deposit(self, **overrides):
        payload = {
            'amount': '1000', 'payer': 'Payer', 'method': 'cheque',
            'date_received': (self.base - timedelta(days=1)).isoformat(),
            'date_deposited': self.base.isoformat(), 'date_cleared': '',
            'reference': 'REF-EXTRA', 'notes': '',
        }
        payload.update(overrides)
        return self.client.post(f'/files/{self.file.pk}/trust/deposit/', payload)

    def test_mandatory_information_post_dated_cheque_and_clear_dates(self):
        missing = self._deposit(payer='', reference='')
        self.assertEqual(missing.status_code, 200)
        self.assertContains(missing, 'Enter the payer')
        self.assertContains(missing, 'cheque number or transaction reference')
        self.assertFalse(self.file.trust_deposits.exists())

        future_clear = self._deposit(
            date_cleared=(self.today + timedelta(days=2)).isoformat(),
        )
        self.assertEqual(future_clear.status_code, 200)
        self.assertContains(future_clear, 'future')
        self.assertFalse(self.file.trust_deposits.exists())

        early_clear = self._deposit(
            date_cleared=(self.base - timedelta(days=2)).isoformat(),
        )
        self.assertEqual(early_clear.status_code, 200)
        self.assertContains(early_clear, 'earlier than date deposited')
        self.assertFalse(self.file.trust_deposits.exists())

        post_dated = self._deposit(
            date_deposited='', cheque_date=(self.today + timedelta(days=5)).isoformat(),
            date_received=self.today.isoformat(), reference='POSTDATED-1',
        )
        self.assertEqual(post_dated.status_code, 302)
        entry = self.file.trust_deposits.get()
        self.assertFalse(entry.is_posted)
        self.assertEqual(trust_current_balance_cents(self.file), 0)
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertContains(page, 'Post-dated cheque')

    def test_payout_clearance_does_not_double_debit_and_requires_issue_date(self):
        self._deposit(amount='2000', date_cleared=self.base.isoformat(),
                      reference='CLEAR-1')
        deposit = self.file.trust_deposits.get()
        self.assertTrue(deposit.is_cleared)
        response = self.client.post(f'/files/{self.file.pk}/trust/payout/', {
            'payment_type': 'deposit_refund', 'amount': '500',
            'paid_to': 'Payer', 'method': 'cheque',
            'date_paid': (self.base + timedelta(days=1)).isoformat(),
            'reference': 'CHQ-CLR',
        })
        self.assertEqual(response.status_code, 302)
        payout = self.file.trust_payouts.get()
        self.assertEqual(trust_current_balance_cents(self.file), to_cents('1500'))
        response = self.client.post(
            f'/files/{self.file.pk}/trust/payout/{payout.pk}/clear/', {
                'cleared_date': (self.base + timedelta(days=2)).isoformat(),
            },
        )
        self.assertEqual(response.status_code, 302)
        payout.refresh_from_db()
        self.assertTrue(payout.is_cleared)
        self.assertEqual(trust_current_balance_cents(self.file), to_cents('1500'))
        # A second clearance cannot rewrite the posted date.
        response = self.client.post(
            f'/files/{self.file.pk}/trust/payout/{payout.pk}/clear/', {
                'cleared_date': (self.base + timedelta(days=3)).isoformat(),
            },
        )
        payout.refresh_from_db()
        self.assertEqual(payout.date_cleared, self.base + timedelta(days=2))

    def test_commission_snapshot_versions_and_migration_review_gate(self):
        from transactions.models import CommissionCalculationSnapshot
        from transactions.services import (
            capture_commission_snapshot, start_commission_payout,
        )
        from transactions.trust_workflow import record_migration_review
        add_billing_side(self.file, 'buyer', '0')
        add_billing_side(self.file, 'seller', '14285.71')
        self._deposit(amount='15000', date_cleared=self.base.isoformat(),
                      reference='SNAP-1')
        start_commission_payout(self.file, actor=self.admin)
        first = CommissionCalculationSnapshot.objects.get(file=self.file, version=1)
        self.assertEqual(first.total_commission_cents, to_cents('15000'))
        self.assertEqual(first.outside_brokerage_cents, 0)
        self.assertEqual(first.brokerage_entitlement_cents, to_cents('15000'))
        second = capture_commission_snapshot(self.file, actor=self.admin)
        self.assertEqual(second.version, 2)
        self.assertEqual(
            CommissionCalculationSnapshot.objects.filter(file=self.file).count(), 2,
        )
        actual_cutover = trust_ledger_trial_balance(
            as_of=self.base, include_zero=True,
        )['all_total_cents']
        with self.assertRaisesRegex(ValueError, 'cannot be marked complete'):
            record_migration_review(
                cutover_date=self.base,
                quickbooks_trust_balance_cents=actual_cutover - to_cents('100'),
                unresolved_issues='', approve=True, actor=self.admin,
            )
        approved = record_migration_review(
            cutover_date=self.base,
            quickbooks_trust_balance_cents=actual_cutover,
            unresolved_issues='', approve=True, actor=self.admin,
        )
        self.assertTrue(approved.approved)
        response = self.client.get('/reports/trust-compliance/')
        self.assertContains(response, 'Historical migration reconciliation')

    def test_reconciliation_discrepancy_is_not_marked_reconciled(self):
        post_trust_deposit(
            self.file, amount_cents=to_cents('150000'),
            date_received=self.base - timedelta(days=1),
            date_deposited=self.base, date_cleared=self.base,
            payer='Payer', method='cheque', reference='RECON-1',
            actor=self.admin,
        )
        month_end = date(
            self.base.year, self.base.month,
            __import__('calendar').monthrange(self.base.year, self.base.month)[1],
        )
        month_key = month_end.strftime('%Y-%m')
        response = self.client.post('/reports/trust-compliance/reconciliation/', {
            'month_end': month_key, 'trust_account_balance': '149500.00',
            'trial_balance': '0.00', 'notes': 'Discrepancy test',
            'uploaded_file': '',
        })
        self.assertEqual(response.status_code, 302)
        recon = QuickBooksReconciliation.objects.get(month_end=month_end)
        self.assertEqual(recon.trial_balance_cents, to_cents('150000'))
        self.assertEqual(recon.difference_cents, to_cents('500'))
        page = self.client.get('/reports/trust-compliance/')
        self.assertContains(page, 'Discrepancy — not reconciled')
        self.assertNotContains(page, 'Reconciled</span>')
        # Replacement keeps an audited history snapshot.
        response = self.client.post('/reports/trust-compliance/reconciliation/', {
            'month_end': month_key, 'trust_account_balance': '150000.00',
            'trial_balance': '0.00', 'notes': 'Corrected',
            'uploaded_file': '',
        })
        self.assertEqual(response.status_code, 302)
        from transactions.models import QuickBooksReconciliationHistory
        history = QuickBooksReconciliationHistory.objects.get(month_end=month_end)
        self.assertEqual(history.trust_account_balance_cents, to_cents('149500'))
        self.assertTrue(AuditLog.objects.filter(
            action='QuickBooks reconciliation replaced',
        ).exists())

    def test_collapsed_conditions_require_evidence(self):
        profile = trust_profile_for(self.file)
        response = self.client.post(f'/files/{self.file.pk}/trust/profile/', {
            'side': 'seller', 'deal_type': 'resale', 'status': 'open',
            'condition_status': 'collapsed', 'acceptance_date': '',
            'buyer_lawyer': '', 'seller_lawyer': '', 'other_brokerage': '',
            'initial_deposit_held_by_builder': '', 'hold_reason': '',
            'collapse_date': '', 'collapse_reason': '', 'collapse_confirmed': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter the cancellation or collapse date')
        self.assertContains(response, 'Confirm that the conditions were not satisfied')
        profile.refresh_from_db()
        self.assertEqual(profile.condition_status, 'subject')
        scan = SimpleUploadedFile(
            'conditions-not-satisfied.pdf', b'%PDF-1.4 confirmation',
            content_type='application/pdf',
        )
        response = self.client.post(f'/files/{self.file.pk}/trust/profile/', {
            'side': 'seller', 'deal_type': 'resale', 'status': 'open',
            'condition_status': 'collapsed',
            'collapse_date': self.base.isoformat(),
            'collapse_reason': 'Financing condition not satisfied',
            'collapse_confirmed': 'on', 'collapse_document': scan,
            'acceptance_date': '', 'buyer_lawyer': '', 'seller_lawyer': '',
            'other_brokerage': '', 'initial_deposit_held_by_builder': '',
            'hold_reason': '',
        })
        self.assertEqual(response.status_code, 302)
        profile.refresh_from_db()
        self.assertEqual(profile.condition_status, 'collapsed')
        self.assertTrue(profile.collapse_confirmed)

    def test_receipt_number_allocation_spans_deposit_and_balance_models(self):
        self._deposit(amount='100', payer='A', reference='GLOBAL-1')
        response = self.client.post(f'/files/{self.file.pk}/trust/balance/', {
            'amount': '200', 'received_from': 'Doe Law', 'method': 'cheque',
            'date_received': (self.base - timedelta(days=1)).isoformat(),
            'date_deposited': self.base.isoformat(), 'date_cleared': '',
            'reference': 'GLOBAL-2', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        deposit = TrustDeposit.objects.get(file=self.file)
        balance = TrustBalancePayment.objects.get(file=self.file)
        self.assertEqual(deposit.receipt_no, 1)
        self.assertEqual(balance.receipt_no, 2)
