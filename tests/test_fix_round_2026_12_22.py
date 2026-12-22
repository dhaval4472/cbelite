"""Verified-defect fixes from CB-Elite-Fixes-2026-12-22. Isolated fixtures only."""
from datetime import date, timedelta
from decimal import Decimal

from django.test import Client, TestCase
from django.utils import timezone

from billing.models import BillingSide
from contacts.models import Contact, FileContact
from core.money import to_cents
from tests.helpers import (
    create_admin, create_agent, create_file, ensure_broker_payout_approval,
    file_form_payload_for_side, make_policies, push_file_payout_with_preview,
)
from tests.test_client_financial_workflow import (
    make_billing_side, settle_trust_commission,
)
from transactions.models import AgentPayout, TransactionFile, TrustBalancePayment
from transactions.operations import complete_file
from transactions.services import change_file_status


class CreationRequirementTests(TestCase):
    """Section 1: creation must match the selected side and its visible inputs."""

    def setUp(self):
        self.admin = create_admin('fix.admin@cbelite.ca', first='Admin', last='Office')
        self.agent = create_agent('fix.agent@cbelite.ca', 'Fix', 'Agent')
        make_policies()
        self.client.force_login(self.admin)
        self.today = timezone.localdate()

    def _post(self, address, representation, **extra):
        payload = file_form_payload_for_side(
            self.agent, address=address, representation=representation, **extra,
        )
        return self.client.post('/files/add/', payload)

    def test_buyer_resale_creates_one_file_without_seller_keys(self):
        response = self._post(
            '600 Buyer Resale Road', 'buyer', deal_type='resale',
            buyer_commission_mode='%', buyer_commission_value='2.5',
        )
        self.assertEqual(response.status_code, 302, self._errors(response))
        file = TransactionFile.objects.get(address='600 Buyer Resale Road')
        self.assertEqual(file.representation, 'buyer')
        self.assertTrue(FileContact.objects.filter(file=file, role='buyer').exists())
        self.assertFalse(FileContact.objects.filter(file=file, role='seller').exists())
        side = BillingSide.objects.get(file=file, side='buyer')
        self.assertEqual(side.entered_value, Decimal('2.5'))
        self.assertEqual(TransactionFile.objects.filter(address='600 Buyer Resale Road').count(), 1)

    def test_new_home_buyer_creates_one_file_without_seller_keys(self):
        response = self._post(
            '601 New Home Road', 'buyer', deal_type='new_home',
            buyer_commission_mode='$', buyer_commission_value='12000',
        )
        self.assertEqual(response.status_code, 302, self._errors(response))
        file = TransactionFile.objects.get(address='601 New Home Road')
        self.assertEqual(file.deal_type, 'new_home')
        self.assertEqual(
            BillingSide.objects.get(file=file, side='buyer').commission_amount_cents,
            to_cents('12000'),
        )

    def test_seller_creates_one_file_without_buyer_keys(self):
        response = self._post(
            '602 Seller Road', 'seller', deal_type='resale',
            seller_commission_mode='%', seller_commission_value='2.5',
        )
        self.assertEqual(response.status_code, 302, self._errors(response))
        file = TransactionFile.objects.get(address='602 Seller Road')
        self.assertTrue(FileContact.objects.filter(file=file, role='seller').exists())
        self.assertFalse(FileContact.objects.filter(file=file, role='buyer').exists())

    def test_dual_same_agent_collects_both_parties(self):
        payload = file_form_payload_for_side(
            self.agent, address='603 Dual Road', representation='dual',
            dual_agent_mode='same', deal_type='resale',
            buyer_commission_mode='%', buyer_commission_value='2.5',
            seller_commission_mode='%', seller_commission_value='2.5',
        )
        payload.pop('buyer_agent', None)
        payload.pop('seller_agent', None)
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 302, self._errors(response))
        file = TransactionFile.objects.get(address='603 Dual Road')
        self.assertTrue(FileContact.objects.filter(file=file, role='buyer').exists())
        self.assertTrue(FileContact.objects.filter(file=file, role='seller').exists())

    def test_dual_rejects_missing_seller_party_once(self):
        payload = file_form_payload_for_side(
            self.agent, address='604 Dual Missing Road', representation='dual',
            deal_type='resale', seller_name='', seller_commission_value='2.5',
            seller_commission_mode='%', buyer_commission_value='2.5',
            buyer_commission_mode='%',
        )
        payload.pop('buyer_agent', None)
        payload.pop('seller_agent', None)
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 200)
        errors = response.context['form'].errors
        self.assertEqual(errors.get('seller_name'), ['Enter the seller name.'])
        self.assertEqual(len(errors.get('seller_name', [])), 1)
        self.assertFalse(TransactionFile.objects.filter(address='604 Dual Missing Road').exists())

    def test_buyer_without_buyer_name_reports_one_error(self):
        response = self._post('605 Missing Buyer Road', 'buyer', buyer_name='')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['form'].errors.get('buyer_name'),
            ["Enter the buyer name."],
        )
        self.assertFalse(TransactionFile.objects.filter(address='605 Missing Buyer Road').exists())

    def test_switching_sides_before_submit_keeps_one_file(self):
        """A seller POST after a buyer attempt must create exactly one file."""
        first = self._post('606 Switch Road', 'buyer', buyer_name='')
        self.assertEqual(first.status_code, 200)
        second = self._post('606 Switch Road', 'seller')
        self.assertEqual(second.status_code, 302, self._errors(second))
        self.assertEqual(TransactionFile.objects.filter(address='606 Switch Road').count(), 1)

    def test_agent_draft_remains_saveable_without_party_fields(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        response = agent_client.post('/my-files/add/', {
            'agent': self.agent.pk, 'type': 'residential', 'mls_no': '',
            'address': '607 Agent Draft Road', 'city': 'Winnipeg', 'postal_code': '',
            'representation': 'seller', 'multiple_offers': '', 'offer_date': '',
            'possession_date': '', 'list_date': '', 'sale_price': '',
            'deal_type': 'resale', 'primary_crm_contact': '', 'primary_crm_contact_role': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            TransactionFile.objects.get(address='607 Agent Draft Road').review_status, 'draft',
        )

    def _errors(self, response):
        if response.status_code == 200 and 'form' in response.context:
            return response.context['form'].errors.as_json()
        return response.status_code


class UnnumberedFilePopupTests(TestCase):
    """Section 1 / F03: opening Edit on an unnumbered file must not 500 or assign a number."""

    def setUp(self):
        self.admin = create_admin('fix.popup.admin@cbelite.ca', first='Admin', last='Office')
        self.agent = create_agent('fix.popup.agent@cbelite.ca', 'Popup', 'Agent')
        make_policies()
        self.client.force_login(self.admin)

    def test_popup_opens_for_unnumbered_file_under_review_without_numbering_it(self):
        file = create_file(
            self.agent, '700 Unnumbered Road', file_number=None,
            review_status='under_review', representation='buyer', status='pending',
            sale_price_cents=to_cents('500000'),
        )
        response = self.client.get(f'/files/{file.pk}/?tab=details&file_edit=1')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="file_number"')
        file.refresh_from_db()
        self.assertIsNone(file.file_number)

    def test_popup_opens_for_numbered_file_without_file_number_input(self):
        file = create_file(self.agent, '701 Numbered Road', representation='buyer')
        response = self.client.get(f'/files/{file.pk}/?tab=details&file_edit=1')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="file-edit-modal-form"')
        self.assertNotContains(response, 'name="file_number"')

    def test_unnumbered_file_saves_from_popup_with_optional_number(self):
        file = create_file(
            self.agent, '702 Assign Road', file_number=None,
            review_status='under_review', representation='buyer', status='pending',
            sale_price_cents=to_cents('500000'),
            offer_date=timezone.localdate() - timedelta(days=3),
        )
        from tests.helpers import file_form_payload
        payload = file_form_payload(
            self.agent, address=file.address, representation='buyer',
            file_number='', mls_no='UNNUM1', sale_price='500000',
            status='pending',
        )
        payload.update({
            'next': f'{file.get_absolute_url()}?tab=details',
            'return_to': 'details',
            'conditions-TOTAL_FORMS': '0', 'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0', 'conditions-MAX_NUM_FORMS': '1000',
        })
        response = self.client.post(f'/files/{file.pk}/edit/', payload)
        self.assertEqual(response.status_code, 302)
        file.refresh_from_db()
        self.assertIsNone(file.file_number)
        self.assertEqual(file.mls_no, 'UNNUM1')



class FixtureBase(TestCase):
    def setUp(self):
        self.admin = create_admin('fix2.admin@cbelite.ca', first='Admin', last='Office')
        self.broker = create_admin(
            'fix2.broker@cbelite.ca', first='Bianca', last='Broker', designation='broker',
        )
        self.agent = create_agent('fix2.agent@cbelite.ca', 'Fix', 'Agent')
        self.other = create_agent('fix2.other@cbelite.ca', 'Other', 'Agent')
        make_policies()
        self.client.force_login(self.admin)
        self.today = timezone.localdate()

    def _buyer_resale(self, address, **extra):
        file = create_file(
            self.agent, address, representation='buyer', deal_type='resale',
            status='active', review_status='approved',
            sale_price_cents=to_cents('500000'), **extra,
        )
        make_billing_side(file, 'buyer', '10000', agent=self.agent)
        return file

    def _attach(self, file, contact, role):
        link = FileContact(file=file, contact=contact, role=role)
        link.apply_snapshot()
        link.save()
        return link


class PaymentEvidenceTests(FixtureBase):
    """Section 2: agent progress, per-agent payout and payer selection."""

    def test_agent_billing_hides_office_receivable_and_keeps_own_progress(self):
        file = self._buyer_resale('700 Receivable Road')
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get(f'/my-files/{file.pk}/?tab=billing')
        self.assertNotContains(page, 'Buyer commission receivable')
        self.assertNotContains(page, 'data-buyer-commission-summary')
        self.assertContains(page, 'Commission not yet received by the brokerage')
        admin_page = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertContains(admin_page, 'Buyer commission receivable')

    def test_partial_receipt_and_other_agents_payout_do_not_show_as_this_agents_payment(self):
        file = self._buyer_resale('701 Partial Road')
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        record_non_trust(file, '4000', self.today, reference='PART-1', actor=self.admin)
        page = agent_client.get(f'/my-files/{file.pk}/')
        self.assertContains(page, 'Part of your commission has been received')
        self.assertNotContains(page, 'Brokerage has received your commission')
        AgentPayout.objects.create(
            file=file, agent=self.other, kind='payout',
            net_payout_cents=to_cents('1000'), payout_date=self.today,
            payment_method='e_transfer', idempotency_key='fix-other-paid',
            created_by=self.admin,
        )
        page = agent_client.get(f'/my-files/{file.pk}/')
        self.assertNotContains(page, 'Payout recorded')

    def test_reversed_agent_payout_does_not_count_as_paid(self):
        file = self._buyer_resale('702 Reversal Road')
        record_non_trust(file, '10500', self.today, reference='FULL-1', actor=self.admin)
        payout = AgentPayout.objects.create(
            file=file, agent=self.agent, kind='payout',
            net_payout_cents=to_cents('9000'), payout_date=self.today,
            payment_method='e_transfer', idempotency_key='fix-agent-paid',
            created_by=self.admin,
        )
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        self.assertContains(agent_client.get(f'/my-files/{file.pk}/'), 'Payout recorded')
        AgentPayout.objects.create(
            file=file, agent=self.agent, kind='adjustment', adjusts=payout,
            net_payout_cents=-to_cents('9000'), payout_date=self.today,
            payment_method='e_transfer', idempotency_key='fix-agent-reversal',
            created_by=self.admin,
        )
        page = agent_client.get(f'/my-files/{file.pk}/')
        self.assertNotContains(page, 'Payout recorded')
        self.assertContains(page, 'Brokerage has received your commission')

    def test_payer_starts_blank_as_plain_text_without_file_contact_suggestions(self):
        file = self._buyer_resale('703 Payer Road')
        buyer = Contact.objects.create(first_name='Dana', last_name='Buyer')
        office = Contact.objects.create(first_name='Office', last_name='Agent')
        self._attach(file, buyer, 'buyer')
        self._attach(file, office, 'office_buyer')
        page = self.client.get(f'/files/{file.pk}/?tab=trust&deposit=add')
        self.assertIsNone(page.context['trust_deposit_form'].initial.get('payer'))
        self.assertNotContains(page, 'deposit-payer-suggestions')
        self.assertNotContains(page, 'A single buyer is prefilled')
        self.assertContains(page, 'placeholder="Enter payer name"')
        self.assertNotContains(page, 'value="Office Agent"')

    def test_multiple_buyers_also_start_with_a_blank_payer(self):
        file = self._buyer_resale('704 Two Buyers Road')
        self._attach(file, Contact.objects.create(first_name='Ann', last_name='One'), 'buyer')
        self._attach(file, Contact.objects.create(first_name='Ben', last_name='Two'), 'buyer')
        page = self.client.get(f'/files/{file.pk}/?tab=trust&deposit=add')
        self.assertIsNone(page.context['trust_deposit_form'].initial.get('payer'))


def record_non_trust(file, amount, received_on, *, reference, actor):
    from transactions.trust_workflow import record_non_trust_receipt
    return record_non_trust_receipt(
        file, source='buyer_commission', amount_cents=to_cents(amount),
        received_on=received_on, payer='Listing Brokerage', method='e_transfer',
        reference=reference, actor=actor,
    )


class ReceiptPayerTests(FixtureBase):
    """Section 2 / B03, T08: one payer value across ledger, receipt and export."""

    def _conflicting_balance(self, file):
        return TrustBalancePayment.objects.create(
            file=file, amount_cents=to_cents('2500'),
            received_from='Randall Homes', payer='Coldwell Banker Elite Realty',
            method='cheque', reference='1235', notes='Randall Homes deposit',
            date_received=self.today, date_deposited=self.today,
            date_cleared=self.today, created_by=self.admin,
        )

    def test_conflicting_payer_is_flagged_on_ledger_and_receipt(self):
        file = self._buyer_resale('705 Receipt Road')
        payment = self._conflicting_balance(file)
        receipt = self.client.get(
            f'/files/{file.pk}/trust/receipt/balance/{payment.pk}/',
        )
        self.assertEqual(receipt.status_code, 200)
        self.assertContains(receipt, 'office review required')
        self.assertContains(receipt, 'Purpose')
        self.assertContains(receipt, 'Randall Homes deposit')
        ledger = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(ledger, 'Randall Homes')
        self.assertContains(ledger, 'office review required')
        payment.refresh_from_db()
        self.assertEqual(payment.payer, 'Coldwell Banker Elite Realty')
        self.assertEqual(payment.received_from, 'Randall Homes')

    def test_matching_payer_shows_plain_name_without_flag(self):
        file = self._buyer_resale('706 Plain Receipt Road')
        payment = TrustBalancePayment.objects.create(
            file=file, amount_cents=to_cents('2500'), received_from='Lawyer LLP',
            payer='Lawyer LLP', method='cheque', reference='LLP-1',
            date_received=self.today, date_deposited=self.today,
            date_cleared=self.today, created_by=self.admin,
        )
        from transactions.services import trust_entry_payer_display
        self.assertEqual(trust_entry_payer_display(payment), 'Lawyer LLP')


class FileLifecycleTests(FixtureBase):
    """Section 2 / F17, A03, A04: Sold read-only, Pending date, Close Today."""

    def test_sold_billing_is_read_only_history_without_pending_lock_notice(self):
        file = create_file(
            self.agent, '800 Sold Road', representation='buyer', deal_type='resale',
            status='sold', review_status='approved', sale_price_cents=to_cents('500000'),
        )
        make_billing_side(file, 'buyer', '10000', agent=self.agent)
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get(f'/my-files/{file.pk}/?tab=billing')
        self.assertContains(page, 'Read-only financial history')
        self.assertNotContains(page, 'Billing locked until this file is Finalized.')

    def test_pending_change_stamps_pending_date_once(self):
        file = create_file(
            self.agent, '801 Pending Stamp Road', status='draft',
            review_status='approved', sale_price_cents=to_cents('400000'),
        )
        self.assertIsNone(file.pending_date)
        change_file_status(file, 'pending', actor=self.admin)
        file.refresh_from_db()
        self.assertEqual(file.pending_date, self.today)

    def test_close_today_sets_close_date_and_reopen_keeps_it(self):
        file = create_file(
            self.agent, '802 Close Road', representation='buyer', deal_type='resale',
            status='active', review_status='approved',
            sale_price_cents=to_cents('500000'),
            close_date=date(2026, 1, 1),
        )
        make_billing_side(file, 'buyer', '10000', agent=self.agent)
        record_non_trust(file, '10500', self.today, reference='CLOSE-1', actor=self.admin)
        AgentPayout.objects.create(
            file=file, agent=self.agent, kind='payout',
            net_payout_cents=to_cents('9082.50'), payout_date=self.today,
            payment_method='e_transfer', idempotency_key='fix-close-paid',
            created_by=self.admin,
        )
        complete_file(file, actor=self.admin)
        file.refresh_from_db()
        self.assertTrue(file.is_completed)
        self.assertEqual(file.close_date, self.today)
        from transactions.operations import reopen_file_completion
        reopen_file_completion(file, actor=self.admin, reason='Correction after closing')
        file.refresh_from_db()
        self.assertFalse(file.is_completed)
        self.assertEqual(file.close_date, self.today)


class CreationConditionGuardTests(FixtureBase):
    """Section 2 / F12: Finalized and Sold files need resolved condition status."""

    def _condition_post(self, rows, **extra):
        data = {
            'conditions-TOTAL_FORMS': str(len(rows)),
            'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0',
            'conditions-MAX_NUM_FORMS': '1000',
        }
        for index, row in enumerate(rows):
            for key, value in row.items():
                data[f'conditions-{index}-{key}'] = value
        return data

    def _row(self, removal=''):
        return {
            'condition_type': 'mortgage', 'custom_label': '',
            'deadline': (self.today + timedelta(days=10)).isoformat(),
            'notes': 'Financing', 'actual_removal_date': removal,
        }

    def test_finalized_creation_with_open_condition_is_rejected(self):
        payload = file_form_payload_for_side(
            self.agent, address='810 Open Condition Road', representation='buyer',
            status='active', conditions_status='yes',
        )
        payload.update(self._condition_post([self._row()]))
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            TransactionFile.objects.filter(address='810 Open Condition Road').exists(),
        )
        self.assertContains(response, 'Record the actual removal date')

    def test_pending_creation_with_open_condition_is_allowed(self):
        payload = file_form_payload_for_side(
            self.agent, address='811 Pending Condition Road', representation='buyer',
            status='pending', conditions_status='yes',
        )
        payload.update(self._condition_post([self._row()]))
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='811 Pending Condition Road')
        self.assertEqual(file.conditions.count(), 1)
        self.assertEqual(file.pending_date, self.today)

    def test_edit_to_no_conditions_rejects_remaining_rows(self):
        file = create_file(
            self.agent, '812 Edit Condition Road', representation='buyer',
            status='pending', review_status='approved',
            conditions_status='yes', sale_price_cents=to_cents('500000'),
        )
        file.conditions.create(
            condition_type='mortgage', deadline=self.today + timedelta(days=5),
            notes='Financing',
        )
        make_billing_side(file, 'buyer', '10000', agent=self.agent)
        payload = file_form_payload_for_side(
            self.agent, address='812 Edit Condition Road', representation='buyer',
            status='pending', conditions_status='no',
        )
        payload.update(self._condition_post([self._row()]))
        response = self.client.post(f'/files/{file.pk}/edit/', payload)
        self.assertEqual(response.status_code, 200)
        file.refresh_from_db()
        self.assertEqual(file.conditions_status, 'yes')
        self.assertContains(response, 'Remove the condition rows or choose Yes.')


class ReviewFinalizeFieldTests(FixtureBase):
    """Section 3: Review & Finalize only asks for review inputs."""

    def test_review_form_hides_pending_close_payout_and_note_fields(self):
        file = create_file(
            self.agent, '820 Review Fields Road', status='pending',
            review_status='under_review', sale_price_cents=to_cents('400000'),
            created_by=self.agent.user,
        )
        page = self.client.get(f'/files/{file.pk}/review-finalize/')
        self.assertEqual(page.status_code, 200)
        form = page.context['review_finalize_form']
        for name in ['pending_date', 'close_date', 'expected_payout_date',
                     'payout_date', 'comments', 'commission_note']:
            self.assertNotIn(name, form.fields)
        self.assertIn('sale_price', form.fields)
