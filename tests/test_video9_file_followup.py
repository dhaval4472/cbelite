"""File, contact and payment visibility across the Video 9 workflow."""
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from contacts.models import Contact, FileContact
from tests.helpers import contact_form_payload, create_admin, create_agent, create_file, make_policies
from transactions.models import CommissionPayoutState, TrustDeposit


class FileFollowupTests(TestCase):
    def setUp(self):
        make_policies()
        self.admin = create_admin()
        self.office = Client()
        self.office.force_login(self.admin)
        self.agent = create_agent('member@example.test')
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()
        self.file = create_file(self.agent, representation='seller', possession_date=self.today,
                                sale_price_cents=45000000)
        self.picker = reverse('contact_picker', args=[self.file.pk])

    def test_payer_name_only_office_and_only_on_request(self):
        for name, void in [('Jamie Ann Guest', False), ('Jamie Old', True)]:
            TrustDeposit.objects.create(file=self.file, amount_cents=10000, date_received=self.today,
                                        date_deposited=self.today, payer=name, is_void=void)
        query = {'role': 'buyer', 'q': 'Jamie'}
        response = self.office.get(self.picker, query)
        self.assertContains(response, 'data-first-name="Jamie Ann"')
        self.assertContains(response, 'data-last-name="Guest"')
        self.assertNotContains(response, 'Jamie Old')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotContains(self.office.get(self.picker, dict(query, role='lawyer')), 'data-use-payer')
        self.assertNotContains(self.client.get(self.picker, query), 'Jamie Ann')
        self.assertFalse(self.file.file_contacts.exists())
        Contact.objects.create(first_name='Jamie Ann', last_name='Guest')
        response = self.office.get(self.picker, dict(query, q='Jamie  Ann Guest'))
        self.assertContains(response, 'data-select-contact')
        self.assertNotContains(response, 'data-use-payer')

    def test_agent_cannot_write_closed_or_cancelled_contacts(self):
        add = reverse('file_contact_add', args=[self.file.pk])
        for status, closed in [('cancelled', None), ('active', timezone.now())]:
            self.file.status, self.file.completed_at = status, closed
            self.file.save(update_fields=['status', 'completed_at'])
            data = contact_form_payload(role='buyer', first_name='No', last_name='Change')
            self.assertEqual(self.client.post(add, data).status_code, 404)
            self.assertEqual(self.client.get(self.picker, {'q': 'No'}).status_code, 404)
            page = self.client.get(reverse('agent_file_detail', args=[self.file.pk]),
                                   {'tab': 'contacts', 'contact_add': 1})
            self.assertNotContains(page, 'data-contact-picker-input')
        self.assertFalse(self.file.file_contacts.exists())

    def test_wrong_broker_cannot_be_substituted_after_payout_start(self):
        url = self.file.get_absolute_url() + 'billing/edit/'
        data = {
            'buyer-commission_mode': '%', 'buyer-entered_value': '1.5',
            'seller-commission_mode': '%', 'seller-entered_value': '1.7',
            'buyer-outside_company': 'One Realty', 'buyer-outside_agent': 'Ben James',
        }
        self.assertEqual(self.office.post(url, data).status_code, 302)
        link = self.file.file_contacts.get(role='opposite_brokerage')
        CommissionPayoutState.objects.create(file=self.file, expected_total_cents=1512000,
                                             trust_at_start_cents=1512000)
        data.update({'buyer-outside_company': 'Other Realty', 'buyer-outside_agent': 'Other Agent'})
        self.assertEqual(self.office.post(url, dict(data, contact_side='buyer')).status_code, 403)
        self.assertEqual(self.office.post(url, data).status_code, 302)
        self.assertEqual(FileContact.objects.get(file=self.file, role='opposite_brokerage'), link)
        self.assertFalse(Contact.objects.filter(company='Other Realty').exists())

    def test_unit_suggestion_respects_scope_and_does_not_guess_between_units(self):
        url = reverse('address_suggestions')
        other = create_agent('other@example.test')
        create_file(other, '5-8888 Sample Heights Rd', postal_code='R0B0B0')
        create_file(self.agent, '3-8888 Sample Heights Rd', postal_code='R0A0A0')
        query = {'q': '5 - 8888 Sample Heights Road'}
        self.assertEqual(self.client.get(url, query).json()['results'], [])
        create_file(self.agent, 'Unit 5, 8888 Sample Heights Rd', postal_code='R0C0C0')
        results = self.client.get(url, query).json()['results']
        self.assertEqual([row['postal_code'] for row in results], ['R0C 0C0'])
        self.assertEqual(self.office.get(url, query).json()['results'], [])

    def test_possession_badge_matches_page_and_live_update(self):
        response = self.client.get(reverse('agent_file_detail', args=[self.file.pk]))
        self.assertContains(response, '>Possession complete</span>')
        update = self.client.get(reverse('file_message_updates'), {'file': self.file.pk, 'payment': 1}).json()
        self.assertIn('>Possession complete</span>', update['payment_badge'])
        self.assertNotIn('>Paid</span>', update['payment_badge'])
