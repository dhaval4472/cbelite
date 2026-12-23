"""Regression coverage for the video follow-up using isolated Django fixtures."""
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from billing.services import ensure_billing_sides
from contacts.models import Contact, FileContact
from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file, make_policies
from tests.test_client_financial_workflow import make_billing_side, settle_trust_commission
from transactions.operations import payout_collection_prerequisites


class VideoFollowupTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('followup@example.test', 'Sample', 'Agent')
        self.client.force_login(self.admin)
        make_policies()
        self.today = timezone.localdate()

    def test_quick_edit_is_scoped_to_one_side_and_preserves_saved_modes(self):
        file = create_file(self.agent, representation='seller', sale_price_cents=to_cents('500000'))
        ensure_billing_sides(file)
        seller = file.billing_sides.get(side='seller')
        self.assertEqual(seller.commission_mode, '%')
        buyer = make_billing_side(file, 'buyer', '2500')
        url = f'/files/{file.pk}/billing/edit/?tab=billing'
        page = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertContains(page, 'data-edit-commission="commission-seller"')
        self.assertEqual(page.context['billing_sides']['buyer']['commission_form'].initial['commission_mode'], '$')
        data = {'quick_side': 'seller', 'seller-commission_mode': '%',
                'seller-entered_value': 'bad', 'buyer-entered_value': '12345'}
        invalid = self.client.post(url, data)
        self.assertContains(invalid, 'Check the commission fields below.')
        self.assertContains(invalid, 'value="bad"')
        data['seller-entered_value'] = '2'
        self.assertRedirects(self.client.post(url, data), f'/files/{file.pk}/?tab=billing')
        seller.refresh_from_db()
        buyer.refresh_from_db()
        self.assertEqual(seller.total_cents, to_cents('10500'))
        self.assertEqual(buyer.total_cents, to_cents('2625'))
        self.client.force_login(self.agent.user)
        data['seller-entered_value'] = '5'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.client.force_login(self.admin)
        file.status = 'sold'
        file.save()
        self.assertEqual(self.client.post(url, data).status_code, 302)
        seller.refresh_from_db()
        self.assertEqual(seller.total_cents, to_cents('10500'))

    def test_new_home_follows_settlement_before_payout(self):
        for side in ('seller', 'dual'):
            with self.subTest(side=side):
                file = create_file(self.agent, representation=side, deal_type='new_home',
                                   sale_price_cents=to_cents('500000'))
                make_billing_side(file, 'seller', '10000', agent=self.agent)
                before = payout_collection_prerequisites(file)
                self.assertIn('Trust commission settlement not started', before['prerequisite_status'])
                self.assertTrue(before['blockers'])
                settle_trust_commission(file, self.admin, to_cents('10500'), self.today, self.today)
                after = payout_collection_prerequisites(file)
                self.assertEqual(after['blockers'], [])
                self.assertEqual(after['required_collection_date'], self.today)
                self.assertFalse(file.agent_payouts.exists())

    def test_builder_names_do_not_prefill_the_issuer(self):
        file = create_file(self.agent, deal_type='new_home')
        for name in ('North Builder', 'West Builder'):
            contact = Contact.objects.create(company=name)
            link = FileContact(file=file, contact=contact, role='builder')
            link.apply_snapshot()
            link.save()
        page = self.client.get(f'/files/{file.pk}/?tab=trust&balance=add')
        form = page.context['trust_balance_form']
        self.assertIsNone(form['received_from'].value())
        self.assertEqual(form.fields['received_from'].widget.input_type, 'text')
        self.assertEqual(form['source_type'].value(), 'builder')

    def test_scan_validation_and_receipt_attribution(self):
        file = create_file(self.agent, representation='seller')
        url = f'/files/{file.pk}/trust/deposit/'
        data = {'amount': '500', 'method': 'cheque', 'date_received': self.today,
                'date_deposited': self.today, 'payer': ''}
        for valid in (False, True):
            data['scan'] = SimpleUploadedFile('cheque.pdf', b'%PDF-1.4 test')
            if valid:
                data['payer'] = 'Buyer'
            response = self.client.post(url, data, HTTP_X_TRUST_UPLOAD='1')
            if not valid:
                self.assertEqual(response.status_code, 422)
                self.assertIn('payer', response.json()['errors'])
                self.assertFalse(file.trust_deposits.exists())
        deposit = file.trust_deposits.get()
        self.addCleanup(deposit.scan.delete, save=False)
        self.assertIn('#trust-row-deposit-', response.json()['redirect'])
        with patch('transactions.views.build_pdf_bytes', return_value=b'pdf') as pdf:
            self.client.get(f'/files/{file.pk}/trust/receipt/deposit/{deposit.pk}/pdf/')
            self.assertNotIn('Recorded by', [row[0] for row in pdf.call_args.args[2]])
        self.assertEqual(deposit.created_by, self.admin)
