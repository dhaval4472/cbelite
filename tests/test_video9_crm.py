from datetime import date

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from crm.models import CrmContact, OpenHouseEvent
from tests.helpers import create_agent, create_file


class VideoNineCrmTests(TestCase):
    def setUp(self):
        self.agent = create_agent('host@example.test')
        self.client.force_login(self.agent.user)

    def test_monthly_chart_counts_only_my_approved_billed_deals(self):
        year = timezone.localdate().year
        january = date(year, 1, 1)
        create_file(self.agent, billing_pushed_on=january)
        create_file(self.agent, status='sold', billing_pushed_on=january)
        create_file(self.agent, billing_pushed_on=date(year, 12, 31))
        create_file(self.agent, billing_pushed_on=january, status='cancelled')
        create_file(self.agent, billing_pushed_on=january, review_status='draft')
        create_file(self.agent, billing_pushed_on=date(year - 1, 12, 31))
        create_file(create_agent('other@example.test'), billing_pushed_on=january)
        page = self.client.get(reverse('crm_home'))
        self.assertEqual(page.context['closed_year_count'], 3)
        self.assertEqual([count for _, count in page.context['closed_months']], [2] + [0] * 10 + [1])
        self.assertContains(page, 'aria-label="Monthly closed deals"')
        self.assertNotContains(page, '>Contacts (')

    def test_visitor_full_name_reuses_a_unique_private_contact(self):
        event = OpenHouseEvent.objects.create(
            agent=self.agent, property_address='10 Example Road', event_date=timezone.localdate(),
            start_time='13:00', end_time='15:00',
        )
        guest = dict(email='guest@example.test', phone='2045550123')
        contact = CrmContact.objects.create(
            agent=self.agent, name='Zoë Anne García', classification='customer', **guest,
        )
        CrmContact.objects.create(agent=create_agent('other@example.test'), name=contact.name, **guest)
        url = reverse('crm_visitor_sign_in', args=[event.pk])
        page = self.client.get(url, {'setup': '1'})
        self.assertContains(page, 'Skip to visitor log')
        self.assertNotContains(page, contact.name)
        response = self.client.post(url, dict(guest, name='  ZOË   ANNE GARCÍA  ', represented='no', listings='yes'))
        self.assertRedirects(response, url + '?done=1')
        visit = event.visitors.get()
        self.assertEqual(visit.visitor_name, 'ZOË ANNE GARCÍA')
        self.assertEqual(visit.crm_contact, contact)
        self.assertEqual(CrmContact.objects.filter(agent=self.agent).count(), 1)
        contact.refresh_from_db()
        self.assertEqual((contact.name, contact.classification), ('Zoë Anne García', 'customer'))
        page = self.client.get(reverse('crm_open_house_event', args=[event.pk]))
        self.assertContains(page, 'Have Realtor')
        self.assertContains(page, 'Wants more information')
