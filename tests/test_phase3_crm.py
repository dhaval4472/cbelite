"""Private CRM pipeline, activity timeline and administrator aggregate report."""
from django.test import TestCase
from django.utils import timezone

from contacts.models import Contact, FileContact
from core.models import AuditLog
from crm.models import CrmActivity, CrmContact, Lead
from tests.helpers import create_admin, create_agent, create_file


class CrmTestBase(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('crm.agent@cbelite.ca', 'Cara', 'Crm')
        self.other = create_agent('crm.other@cbelite.ca', 'Owen', 'Other')
        self.file = create_file(self.agent, '40 Pipeline Road')
        self.other_file = create_file(self.other, '50 Private Place')
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Client Person', email='client@example.ca',
            phone='204-555-0100', classification='prospect',
        )
        self.other_contact = CrmContact.objects.create(
            agent=self.other, name='Other Person', email='other@example.ca',
            classification='prospect',
        )

    def lead_payload(self, **extra):
        payload = {
            'name': 'Secret Prospect',
            'company': 'Prospect Co',
            'email': 'secret@example.ca',
            'phone': '204-555-0199',
            'source': 'referral',
            'status': 'active',
            'value': '250000.00',
            'next_action': 'Call about listing',
            'next_action_date': timezone.localdate().isoformat(),
            'crm_contact': self.contact.pk,
            'file': self.file.pk,
            'notes': 'Private note that must not appear in the audit log.',
        }
        payload.update(extra)
        return payload

    def create_lead(self, **extra):
        return self.client.post('/crm/leads/add/', self.lead_payload(**extra))


class CrmContactPrivacyTests(CrmTestBase):
    def contact_payload(self, **extra):
        payload = {
            'name': 'Private Person',
            'email': 'private@example.ca',
            'phone': '204-555-0188',
            'address': '10 Private Road',
            'birthday': '1980-04-09',
            'classification': 'database',
            'database_level': 'A',
            'role_tags': ['customer', 'lawyer'],
            'last_contacted_at': '',
            'next_follow_up_date': '',
            'notes': 'Private note that must not enter the audit log.',
        }
        payload.update(extra)
        return payload

    def test_agent_can_create_search_and_filter_own_contacts(self):
        self.client.force_login(self.agent.user)
        response = self.client.post('/crm/contacts/add/', self.contact_payload())
        contact = CrmContact.objects.get(agent=self.agent, name='Private Person')
        self.assertRedirects(response, f'/crm/contacts/{contact.pk}/')
        self.assertEqual(contact.database_level, 'A')
        self.assertEqual(contact.role_tags, ['customer', 'lawyer'])
        self.assertContains(self.client.get('/crm/contacts/'), 'Private Person')
        self.assertContains(
            self.client.get('/crm/contacts/?q=private&classification=database&level=A&tag=lawyer'),
            'Private Person',
        )
        self.assertNotContains(
            self.client.get('/crm/contacts/?tag=insurance'), 'Private Person',
        )
        self.assertTrue(AuditLog.objects.filter(action='CRM contact created').exists())
        audit = AuditLog.objects.filter(action='CRM contact created').latest('pk')
        self.assertNotIn('Private note', audit.summary)
        self.assertNotIn('private@example.ca', audit.summary)

    def test_contact_can_be_saved_without_an_a_d_label(self):
        self.client.force_login(self.agent.user)
        response = self.client.post('/crm/contacts/add/', self.contact_payload(
            database_level='',
        ))
        self.assertEqual(response.status_code, 302)
        contact = CrmContact.objects.get(name='Private Person')
        self.assertEqual(contact.classification, 'database')
        self.assertEqual(contact.get_classification_display(), 'Contact')
        self.assertEqual(contact.database_level, '')

    def test_other_agent_and_admin_cannot_open_private_contact(self):
        self.client.force_login(self.agent.user)
        response = self.client.post('/crm/contacts/add/', self.contact_payload())
        contact = CrmContact.objects.get(agent=self.agent, name='Private Person')
        self.client.force_login(self.other.user)
        self.assertEqual(self.client.get(f'/crm/contacts/{contact.pk}/').status_code, 404)
        self.assertEqual(self.client.get(f'/crm/contacts/{contact.pk}/edit/').status_code, 404)
        self.client.force_login(self.admin)
        self.assertRedirects(
            self.client.get('/crm/contacts/'), '/', fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get(f'/crm/contacts/{contact.pk}/'), '/',
            fetch_redirect_response=False,
        )


class LeadPrivacyTests(CrmTestBase):
    def test_agent_creates_and_reads_only_their_own_lead(self):
        self.client.force_login(self.agent.user)
        response = self.create_lead()
        lead = Lead.objects.get(agent=self.agent)
        self.assertRedirects(response, f'/crm/leads/{lead.pk}/')
        self.assertEqual(lead.value_cents, 25000000)
        self.assertContains(self.client.get('/crm/leads/'), 'Secret Prospect')
        self.assertContains(self.client.get(f'/crm/leads/{lead.pk}/'), 'Secret Prospect')

        self.client.force_login(self.other.user)
        self.assertNotContains(self.client.get('/crm/leads/'), 'Secret Prospect')
        self.assertEqual(self.client.get(f'/crm/leads/{lead.pk}/').status_code, 404)
        self.assertEqual(self.client.get(f'/crm/leads/{lead.pk}/edit/').status_code, 404)

    def test_lead_cannot_link_another_agents_contact_or_file(self):
        self.client.force_login(self.agent.user)
        response = self.create_lead(
            crm_contact=self.other_contact.pk, file=self.other_file.pk,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Select a valid choice')
        self.assertFalse(Lead.objects.exists())

    def test_pipeline_home_shows_counts_and_does_not_leak_other_agents_leads(self):
        self.client.force_login(self.agent.user)
        self.create_lead()
        self.client.post('/crm/leads/add/', self.lead_payload(
            name='Pending Prospect', status='pending',
        ))
        page = self.client.get('/crm/')
        self.assertContains(page, 'My CRM')
        self.assertContains(page, 'CRM Status')
        self.assertNotContains(page, 'Pipeline Status')
        self.assertContains(page, 'Secret Prospect')
        self.assertContains(page, 'Pending Prospect')
        self.assertNotContains(page, 'Other Person')

        self.client.force_login(self.other.user)
        self.assertNotContains(self.client.get('/crm/'), 'Secret Prospect')

    def test_status_change_is_audited_without_private_content(self):
        self.client.force_login(self.agent.user)
        self.create_lead()
        lead = Lead.objects.get(agent=self.agent)
        response = self.client.post(f'/crm/leads/{lead.pk}/edit/', self.lead_payload(
            status='closed', notes='Updated private note.',
        ))
        self.assertRedirects(response, f'/crm/leads/{lead.pk}/')
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'closed')
        audit = AuditLog.objects.filter(action='CRM lead status changed').latest('pk')
        self.assertIn('active to closed', audit.summary)
        for secret in ('Secret Prospect', 'secret@example.ca', 'Private note', 'Prospect Co'):
            self.assertNotIn(secret, audit.summary)

    def test_admin_cannot_open_a_lead(self):
        self.client.force_login(self.agent.user)
        self.create_lead()
        lead = Lead.objects.get(agent=self.agent)
        self.client.force_login(self.admin)
        response = self.client.get(f'/crm/leads/{lead.pk}/')
        self.assertRedirects(response, '/', fetch_redirect_response=False)
        self.assertRedirects(
            self.client.get('/crm/'), '/', fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get('/crm/leads/'), '/', fetch_redirect_response=False,
        )


class CrmHistoryDeletionTests(CrmTestBase):
    def test_deleting_an_agent_with_crm_history_marks_them_moved(self):
        Lead.objects.create(agent=self.agent, name='Keep this private lead')
        self.client.force_login(self.admin)
        response = self.client.post(f'/agents/{self.agent.pk}/delete/')
        self.assertRedirects(response, '/agents/')
        self.agent.refresh_from_db()
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.status, 'moved')
        self.assertFalse(self.agent.user.is_active)
        self.assertTrue(Lead.objects.filter(agent=self.agent).exists())


class ActivityTimelineTests(CrmTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.agent.user)
        self.create_lead()
        self.lead = Lead.objects.get(agent=self.agent)
        self.activity = CrmActivity.objects.create(
            agent=self.agent, lead=self.lead, kind='call',
            subject='Secret follow-up call', due_date=timezone.localdate(),
            notes='Private call notes.',
        )

    def test_lead_detail_shows_the_activity_timeline(self):
        page = self.client.get(f'/crm/leads/{self.lead.pk}/')
        self.assertContains(page, 'Activity timeline')
        self.assertContains(page, 'Secret follow-up call')
        self.assertContains(page, 'Private call notes.')

    def test_completing_an_activity_is_audited_without_the_subject(self):
        response = self.client.post(f'/crm/activities/{self.activity.pk}/complete/')
        self.assertRedirects(response, f'/crm/leads/{self.lead.pk}/')
        self.activity.refresh_from_db()
        self.assertEqual(self.activity.completed_on, timezone.localdate())
        audit = AuditLog.objects.filter(action='CRM activity completed').latest('pk')
        self.assertNotIn('Secret follow-up call', audit.summary)
        self.assertNotIn('Private call notes', audit.summary)

        self.client.post(f'/crm/activities/{self.activity.pk}/reopen/')
        self.activity.refresh_from_db()
        self.assertIsNone(self.activity.completed_on)

    def test_other_agent_cannot_touch_the_activity(self):
        self.client.force_login(self.other.user)
        self.assertEqual(
            self.client.get(f'/crm/activities/{self.activity.pk}/edit/').status_code, 404,
        )
        self.assertEqual(
            self.client.post(f'/crm/activities/{self.activity.pk}/complete/').status_code, 404,
        )

    def test_activity_form_limits_links_to_the_agents_records(self):
        response = self.client.post('/crm/activities/add/', {
            'lead': self.lead.pk,
            'kind': 'meeting',
            'subject': 'Meeting',
            'due_date': '',
            'completed_on': '',
            'crm_contact': self.other_contact.pk,
            'file': self.other_file.pk,
            'notes': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CrmActivity.objects.filter(subject='Meeting').exists())


class AdminCrmSummaryTests(CrmTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.agent.user)
        self.create_lead(name='First Secret Lead')
        self.create_lead(name='Second Secret Lead', status='pending')
        Lead.objects.create(
            agent=self.other, name='Other Secret Lead', status='closed',
            notes='Other private notes',
        )
        self.client.force_login(self.admin)

    def test_summary_shows_counts_by_agent_and_status_only(self):
        page = self.client.get('/crm/summary/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'CRM summary')
        self.assertContains(page, 'Cara Crm')
        self.assertContains(page, 'Owen Other')
        self.assertContains(page, 'First Secret Lead', count=0)
        self.assertContains(page, 'Other Secret Lead', count=0)
        self.assertContains(page, 'Private note', count=0)
        self.assertContains(page, 'Other private notes', count=0)
        self.assertEqual(page.context['grand_total'], 3)
        self.assertEqual(page.context['totals']['active'], 1)
        self.assertEqual(page.context['totals']['pending'], 1)
        self.assertEqual(page.context['totals']['closed'], 1)

    def test_summary_date_filter_limits_the_period(self):
        page = self.client.get('/crm/summary/', {
            'start': '2000-01-01', 'end': '2000-01-31',
        })
        self.assertEqual(page.context['grand_total'], 0)
        self.assertContains(page, 'No leads were created in this period')

    def test_invalid_dates_show_an_error_and_no_rows(self):
        page = self.client.get('/crm/summary/', {'start': 'not-a-date'})
        self.assertContains(page, 'Enter dates as YYYY-MM-DD')
        self.assertEqual(page.context['grand_total'], 0)
