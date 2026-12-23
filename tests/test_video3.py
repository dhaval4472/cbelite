from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from billing.services import billing_preview_sides, office_breakdown_summary
from contacts.models import Contact
from tests.helpers import (
    contact_form_payload, create_admin, create_agent, create_file, file_form_payload, make_policies,
)
from transactions.models import TransactionFile
from transactions.operations import payout_collection_prerequisites, payout_push_preview
from transactions.services import commission_payout_summary, trust_current_balance_cents


class SellerResaleTests(TestCase):
    def setUp(self):
        make_policies()
        self.admin = create_admin()
        self.agent = create_agent('seller@example.test')
        self.client.force_login(self.admin)
        self.file = create_file(self.agent, representation='seller', sale_price_cents=65000000)
        self.url = self.file.get_absolute_url()

    def billing(self):
        data = {
            'buyer-commission_mode': '%', 'buyer-entered_value': '1.5',
            'seller-commission_mode': '%', 'seller-entered_value': '1.7',
            'seller-office_split_rate': '10',
        }
        preview = billing_preview_sides(self.file, data)
        self.assertEqual(office_breakdown_summary(self.file, preview)['office_split_cents'], 116025)
        response = self.client.post(self.url + 'billing/edit/', data)
        self.assertEqual(response.status_code, 302)
        self.file.refresh_from_db()

    def test_video_figures_and_one_file_split(self):
        self.billing()
        self.assertEqual(commission_payout_summary(self.file)['expected_cents'], 2184000)
        breakdown = office_breakdown_summary(self.file)
        self.assertEqual(breakdown['office_split_cents'], 116025)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, 116025)
        self.assertEqual(self.agent.split_percentage, Decimal('13.5'))
        response = self.client.post(self.url + 'trust/deposit/', {
            'amount': '10000', 'method': 'cheque', 'reference': '001', 'payer': 'Buyer',
            'date_received': '2026-05-01', 'date_deposited': '2026-05-01', 'date_cleared': '2026-05-01',
        })
        self.assertEqual(response.status_code, 302)
        page = self.client.get(self.url + '?tab=trust&balance=add')
        self.assertEqual(page.context['trust_balance_form'].initial['amount'], Decimal('11840'))
        self.assertEqual(page.context['commission_payout']['shortfall_cents'], 1184000)

    def test_postdated_balance_is_pending_until_confirmed_and_match_stops_receipts(self):
        self.billing()
        tomorrow = timezone.localdate() + timedelta(days=1)
        payload = {
            'received_from': 'Law Office', 'amount': '21840', 'method': 'cheque', 'reference': '003',
            'date_received': tomorrow, 'date_deposited': tomorrow, 'cheque_date': tomorrow,
        }
        response = self.client.post(self.url + 'trust/balance/', payload)
        self.assertEqual(response.status_code, 302)
        entry = self.file.trust_balance_payments.get()
        self.assertFalse(entry.is_posted)
        self.assertEqual(entry.planned_deposit, tomorrow)
        self.assertEqual(trust_current_balance_cents(self.file), 0)
        payload.update(payment=entry.pk, date_received='2026-06-01', date_deposited='2026-06-01',
                       cheque_date='2026-06-01')
        self.client.post(self.url + 'trust/balance/', payload)
        entry.refresh_from_db()
        self.assertIsNone(entry.planned_deposit)
        self.assertTrue(entry.is_posted)
        self.assertEqual(entry.date_cleared, entry.date_deposited)
        payload.pop('payment')
        payload.update(reference='004', amount='1')
        self.assertContains(self.client.post(self.url + 'trust/balance/', payload), 'already matches')
        self.assertEqual(trust_current_balance_cents(self.file), 2184000)

    def test_copy_after_posting_only_once_and_only_by_office(self):
        data = file_form_payload(
            self.agent, representation='seller', opening_payer='Casey Example', cheque_amount='10000',
            opening_cheque_date='2026-04-01', date_cheque_received='2026-04-01',
            date_cheque_deposited='2026-04-01',
        )
        self.assertEqual(self.client.post('/files/add/', data).status_code, 302)
        file = TransactionFile.objects.get(address=data['address'])
        deposit = file.trust_deposits.get()
        self.assertEqual(deposit.payer, 'Casey Example')
        self.assertEqual(deposit.cheque_date.isoformat(), '2026-04-01')
        path = reverse('trust_attach_copy', args=[file.pk, 'deposit', deposit.pk])
        for user, name in [(self.agent.user, 'agent'), (self.admin, 'first'), (self.admin, 'again')]:
            self.client.force_login(user)
            self.client.post(path, {'scan': SimpleUploadedFile(name + '.pdf', b'%PDF-example')})
        deposit.refresh_from_db()
        self.assertIn('first', deposit.scan.name)
        self.addCleanup(deposit.scan.storage.delete, deposit.scan.name)
        self.assertEqual(trust_current_balance_cents(file), 1000000)
        self.assertContains(self.client.get(file.get_absolute_url() + '?tab=trust'), 'Casey Example')

    def test_unlink_does_not_duplicate_or_delete_saved_person(self):
        person = Contact.objects.create(first_name='Alex', last_name='Example')
        data = contact_form_payload(first_name='Alex', last_name='Example', role='seller',
                                    source_contact=person.pk, link_mode='new')
        self.client.post(self.url + 'contacts/add/', data)
        link = self.file.file_contacts.get(contact=person)
        path = reverse('file_contact_remove', args=[self.file.pk, link.pk])
        self.client.force_login(self.agent.user)
        self.client.post(path)
        self.assertTrue(self.file.file_contacts.filter(pk=link.pk).exists())
        self.client.force_login(self.admin)
        self.client.post(path)
        self.assertFalse(self.file.file_contacts.filter(pk=link.pk).exists())
        self.assertEqual(Contact.objects.filter(first_name='Alex').count(), 1)

    def test_issue_blocks_payout_and_only_office_can_resolve(self):
        self.client.post(self.url + 'payout-issue/', {'comment': 'Check signature'})
        issue = self.file.review_comments.get()
        from transactions.services import change_file_status
        with self.assertRaisesMessage(ValueError, 'outstanding file issue'):
            change_file_status(self.file, 'sold', actor=self.admin)
        self.assertIn('outstanding file issue', str(payout_collection_prerequisites(self.file)['blockers']))
        self.assertIn('outstanding file issue', str(payout_push_preview(self.file)['blockers']))
        self.client.force_login(self.agent.user)
        page = self.client.get(reverse('agent_file_detail', args=[self.file.pk]))
        self.assertContains(page, 'Check Docket')
        self.assertContains(page, 'Check signature')
        path = reverse('file_review_comment_resolve', args=[self.file.pk, issue.pk])
        self.client.post(path)
        self.assertTrue(self.file.review_comments.filter(is_resolved=False).exists())
        self.client.force_login(self.admin)
        self.client.post(path)
        self.assertNotIn('outstanding file issue', str(payout_collection_prerequisites(self.file)['blockers']))
