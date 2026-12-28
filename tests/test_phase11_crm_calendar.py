"""Contact-first CRM, activity log, recurring reminders, open house and calendar actions."""
from datetime import date, time, timedelta
from unittest.mock import patch

from django.apps import apps
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from agents.reminders import agent_action_items
from contacts.models import Contact, FileContact
from core.models import AuditLog
from crm.models import (
    ContactRecurrenceAction, ContactRecurrenceRule, CrmActivity, CrmContact,
    Lead, OpenHouseLog,
)
from crm.services import (
    advance_recurrence_date, contact_reminder_box, process_recurrence_action,
)
from integrations.models import CalendarAction, CalendarConnection
from tests.helpers import create_admin, create_agent, create_file


class ContactLifecycleTests(TestCase):
    def setUp(self):
        self.agent = create_agent('lifecycle@cbelite.ca', 'Life', 'Agent')
        self.other = create_agent('other.lifecycle@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)

    def contact_payload(self, **extra):
        payload = {
            'name': 'Dhaval Contact',
            'email': 'dhaval@example.ca',
            'phone': '204-555-0123',
            'address': '12 Oak Street',
            'birthday': '1985-05-06',
            'house_anniversary': '2020-07-01',
            'marriage_anniversary': '2014-08-15',
            'classification': 'lead',
            'database_level': 'B',
            'source': 'referral',
            'referred_by': '',
            'last_contacted_at': '',
            'next_follow_up_date': '',
            'notes': 'Private note stays private.',
            'role_tags': ['customer', 'lawyer'],
        }
        payload.update(extra)
        return payload

    def test_levels_work_for_any_lifecycle_status_and_fields_save(self):
        response = self.client.post('/crm/contacts/add/', self.contact_payload())
        contact = CrmContact.objects.get(name='Dhaval Contact')
        self.assertRedirects(response, f'/crm/contacts/{contact.pk}/?link=1')
        self.assertEqual(contact.classification, 'lead')
        self.assertEqual(contact.database_level, 'B')
        self.assertEqual(contact.house_anniversary, date(2020, 7, 1))
        self.assertEqual(contact.marriage_anniversary, date(2014, 8, 15))
        self.assertEqual(contact.source, 'referral')
        self.assertEqual(contact.role_tags, ['customer', 'lawyer'])
        page = self.client.get(f'/crm/contacts/{contact.pk}/')
        self.assertContains(page, 'Marriage anniversary')
        self.assertContains(page, 'Label B')

        response = self.client.post('/crm/contacts/add/', self.contact_payload(
            name='Customer With Level', email='customer@example.ca',
            classification='customer', database_level='A',
        ))
        customer = CrmContact.objects.get(name='Customer With Level')
        self.assertEqual(customer.classification, 'customer')
        self.assertEqual(customer.database_level, 'A')

    def test_add_contact_defaults_to_contact_and_explicit_stages_save(self):
        page = self.client.get('/crm/contacts/add/')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['form'].initial['classification'], 'database')
        self.assertEqual(page.context['form'].initial['database_level'], '')
        self.assertNotIn('pipeline_status', page.context['form'].fields)
        self.assertContains(page, 'CRM Status')
        response = self.client.post('/crm/contacts/add/', self.contact_payload(
            name='Default Contact', email='default.contact@example.ca',
            classification='database', database_level='', role_tags=[],
        ))
        self.assertEqual(response.status_code, 302)
        default_contact = CrmContact.objects.get(name='Default Contact')
        self.assertEqual(default_contact.classification, 'database')
        self.assertEqual(default_contact.pipeline_status, 'active')
        self.assertEqual(default_contact.database_level, '')
        self.assertEqual(default_contact.get_classification_display(), 'Contact')

        self.client.post('/crm/contacts/add/', self.contact_payload(
            name='Explicit Lead', email='explicit.lead@example.ca',
            classification='lead', role_tags=[],
        ))
        self.assertEqual(
            CrmContact.objects.get(name='Explicit Lead').classification, 'lead',
        )
        self.client.post('/crm/contacts/add/', self.contact_payload(
            name='Explicit Customer', email='explicit.customer@example.ca',
            classification='customer', role_tags=[],
        ))
        self.assertEqual(
            CrmContact.objects.get(name='Explicit Customer').classification,
            'customer',
        )

    def test_prospect_label_migrates_to_lead_and_original_value_is_kept(self):
        contact = CrmContact.objects.create(
            agent=self.agent, name='Old Prospect', classification='lead',
        )
        CrmContact.objects.filter(pk=contact.pk).update(classification='prospect')
        legacy_lead = Lead.objects.create(
            agent=self.agent, name='Ambiguous active', status='active',
        )
        closed_lead = Lead.objects.create(
            agent=self.agent, name='Closed lead', status='closed',
        )
        from crm.migrations import __name__ as _unused  # noqa: F401
        from importlib import import_module
        migration = import_module('crm.migrations.0003_crmactivity_completed_at_crmactivity_completed_by_and_more')
        migration.migrate_legacy_crm_values(apps, None)
        contact.refresh_from_db()
        legacy_lead.refresh_from_db()
        closed_lead.refresh_from_db()
        self.assertEqual(contact.classification, 'lead')
        self.assertEqual(contact.legacy_classification, 'prospect')
        self.assertTrue(legacy_lead.lifecycle_mapping_flagged)
        self.assertFalse(closed_lead.lifecycle_mapping_flagged)
        # Legacy Lead rows are preserved, not deleted or merged.
        self.assertEqual(Lead.objects.filter(pk__in=[legacy_lead.pk, closed_lead.pk]).count(), 2)

    def test_referral_prevents_self_and_cross_agent_and_shows_referrer(self):
        self.client.post('/crm/contacts/add/', self.contact_payload(name='Shubham'))
        shubham = CrmContact.objects.get(name='Shubham')
        response = self.client.post('/crm/contacts/add/', self.contact_payload(
            name='Dhaval', email='dhaval2@example.ca', referred_by=shubham.pk,
        ))
        dhaval = CrmContact.objects.get(name='Dhaval')
        self.assertEqual(dhaval.referred_by, shubham)
        page = self.client.get(f'/crm/contacts/{dhaval.pk}/')
        self.assertContains(page, 'Referred by')
        self.assertContains(page, shubham.name)

        # Self-referral rejected.
        response = self.client.post(f'/crm/contacts/{dhaval.pk}/edit/', self.contact_payload(
            name='Dhaval', email='dhaval2@example.ca', referred_by=dhaval.pk,
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'own referrer')

        # Cross-agent referrer rejected and never exposed.
        other_contact = CrmContact.objects.create(agent=self.other, name='Other Secret')
        response = self.client.post('/crm/contacts/add/', self.contact_payload(
            name='Bad Referral', email='badref@example.ca',
            referred_by=other_contact.pk,
        ))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CrmContact.objects.filter(name='Bad Referral').exists())

    def test_status_change_from_profile_and_list_is_audited_without_private_content(self):
        self.client.post('/crm/contacts/add/', self.contact_payload())
        contact = CrmContact.objects.get(name='Dhaval Contact')
        file = create_file(self.agent, '10 Status Road', status='pending')
        response = self.client.post(f'/crm/contacts/{contact.pk}/status/', {
            'classification': 'customer',
        })
        self.assertRedirects(response, f'/crm/contacts/{contact.pk}/?link=1')
        contact.refresh_from_db()
        self.assertEqual(contact.classification, 'customer')
        self.assertEqual(contact.role_tags, ['customer', 'lawyer'])
        self.assertEqual(contact.database_level, 'B')
        file.refresh_from_db()
        self.assertEqual(file.status, 'pending')
        audit = AuditLog.objects.filter(action='CRM contact status changed').latest('pk')
        self.assertIn('lead to customer', audit.summary)
        for secret in ('Dhaval Contact', 'Private note', 'dhaval@example.ca'):
            self.assertNotIn(secret, audit.summary)

        response = self.client.post(f'/crm/contacts/{contact.pk}/status/', {
            'classification': 'database', 'return_to': 'list',
        })
        self.assertRedirects(response, '/crm/contacts/')
        contact.refresh_from_db()
        self.assertEqual(contact.classification, 'database')

    def test_contact_list_has_level_folders_no_separate_open_link_and_agent_privacy(self):
        self.client.post('/crm/contacts/add/', self.contact_payload())
        page = self.client.get('/crm/contacts/?level=B')
        self.assertContains(page, 'Dhaval Contact')
        self.assertContains(page, 'A–D Labels')
        self.assertContains(page, 'Optional A–D label, chosen by you')
        self.assertNotContains(page, 'highest priority')
        self.assertNotContains(page, 'newly met')
        self.assertContains(page, 'Prepare level calendar event')
        self.assertContains(page, 'data-row-href="/crm/contacts/')
        self.assertNotContains(page, '>Open</a>')
        self.assertContains(page, 'Log Activity')
        self.assertContains(page, 'Change A–D Label')

        other = Client()
        other.force_login(self.other.user)
        self.assertNotContains(other.get('/crm/contacts/'), 'Dhaval Contact')
        page = other.get('/crm/contacts/?level=B')
        self.assertNotContains(page, 'Dhaval Contact')

        admin = Client()
        admin.force_login(create_admin())
        self.assertRedirects(admin.get('/crm/contacts/'), '/', fetch_redirect_response=False)

    def test_admin_summary_is_aggregate_only_and_flags_legacy_mapping(self):
        self.client.post('/crm/contacts/add/', self.contact_payload())
        Lead.objects.create(agent=self.agent, name='Active Hidden', status='active')
        admin = Client()
        admin.force_login(create_admin())
        page = admin.get('/crm/summary/')
        self.assertContains(page, 'Contact lifecycle counts')
        self.assertContains(page, 'Dhaval Contact', count=0)
        self.assertContains(page, 'Private note', count=0)
        self.assertContains(page, 'Active Hidden', count=0)
        self.assertEqual(page.context['flagged_total'], 1)
        self.assertContains(page, 'Legacy leads')


class ContactActivityLogTests(TestCase):
    def setUp(self):
        self.agent = create_agent('activity.log@cbelite.ca', 'Act', 'Agent')
        self.other = create_agent('other.activity@cbelite.ca', 'Other', 'Agent')
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Activity Contact', email='act@example.ca',
        )
        self.file = create_file(self.agent, '5 Activity Road')
        self.client.force_login(self.agent.user)

    def test_simple_completed_activity_form_associates_contact_without_selectors_or_due_date(self):
        page = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertNotContains(page, 'name="due_date"')
        self.assertNotContains(page, 'name="lead"')
        self.assertNotContains(page, 'name="file"')
        response = self.client.post(f'/crm/contacts/{self.contact.pk}/activity/', {
            'kind': 'text', 'subject': 'Texted about showing',
            'notes': 'Client feedback visible on reveal.', 'completed_on': timezone.localdate().isoformat(),
        })
        self.assertRedirects(response, f'/crm/contacts/{self.contact.pk}/')
        activity = CrmActivity.objects.get(subject='Texted about showing')
        self.assertEqual(activity.agent, self.agent)
        self.assertEqual(activity.crm_contact, self.contact)
        self.assertIsNone(activity.lead_id)
        self.assertIsNone(activity.file_id)
        self.assertIsNone(activity.due_date)
        self.assertEqual(activity.completed_by, self.agent.user)
        self.assertIsNotNone(activity.completed_at)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.last_contacted_at, timezone.localdate())
        page = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertContains(page, 'Client feedback visible on reveal.')
        self.assertContains(page, 'data-note-reveal')

    def test_referral_kind_sets_referral_indicator_and_future_task_form_still_has_due_date(self):
        self.client.post(f'/crm/contacts/{self.contact.pk}/activity/', {
            'kind': 'referral', 'subject': 'Referred a friend',
            'notes': 'Referral note', 'completed_on': timezone.localdate().isoformat(),
        })
        activity = CrmActivity.objects.get(kind='referral')
        self.assertTrue(activity.is_referral)

        schedule_page = self.client.get(
            f'/crm/contacts/{self.contact.pk}/follow-up/add/',
        )
        self.assertEqual(schedule_page.status_code, 200)
        self.assertContains(schedule_page, 'name="due_date"')
        self.assertContains(schedule_page, 'name="subject"')
        self.assertContains(schedule_page, 'name="kind"')
        self.assertContains(schedule_page, 'name="notes"')
        self.assertContains(schedule_page, self.contact.name)
        self.assertNotContains(schedule_page, 'name="lead"')
        self.assertNotContains(schedule_page, 'name="file"')
        self.assertNotContains(schedule_page, 'name="crm_contact"')

    def test_other_agent_cannot_post_contact_activity(self):
        other_client = Client()
        other_client.force_login(self.other.user)
        response = other_client.post(f'/crm/contacts/{self.contact.pk}/activity/', {
            'kind': 'call', 'subject': 'Hack', 'completed_on': timezone.localdate().isoformat(),
        })
        self.assertEqual(response.status_code, 404)
        self.assertFalse(CrmActivity.objects.exists())


class RecurringReminderTests(TestCase):
    def setUp(self):
        self.agent = create_agent('recurring@cbelite.ca', 'Recur', 'Agent')
        self.other = create_agent('other.recurring@cbelite.ca', 'Other', 'Agent')
        self.today = timezone.localdate()
        self.lead = CrmContact.objects.create(
            agent=self.agent, name='Lead Recurring', classification='lead',
            database_level='B', next_follow_up_date=self.today,
        )
        self.database = CrmContact.objects.create(
            agent=self.agent, name='Database Reminder', classification='database',
            database_level='A', next_follow_up_date=self.today + timedelta(days=3),
            birthday=self.today.replace(year=1990),
            marriage_anniversary=self.today.replace(year=2015),
            house_anniversary=self.today.replace(year=2018),
        )
        self.rule = ContactRecurrenceRule.objects.create(
            contact=self.lead, agent=self.agent, interval_value=2,
            interval_unit='weeks', next_due_date=self.today,
        )
        self.client.force_login(self.agent.user)

    def test_home_reminder_box_shows_multiple_reminders_with_distinct_labels(self):
        response = self.client.get('/my-home/')
        self.assertContains(response, 'Reminder box')
        self.assertContains(response, 'Contact reminder')
        self.assertContains(response, 'Lead reminder')
        self.assertContains(response, 'data-reminder-group="database"')
        self.assertContains(response, 'data-reminder-group="lead"')
        self.assertContains(response, 'Database Reminder')
        self.assertContains(response, 'Lead Recurring')
        self.assertContains(response, 'Birthday')
        self.assertContains(response, 'Marriage anniversary')
        box = response.context['reminder_box']
        kinds = {item['kind'] for item in box['current'] + box['upcoming']}
        self.assertIn('lead_recurrence', kinds)
        self.assertIn('contact_followup', kinds)
        self.assertIn('birthday', kinds)
        self.assertIn('marriage_anniversary', kinds)
        self.assertIn('house_anniversary', kinds)
        # Another agent's reminders never leak.
        CrmContact.objects.create(
            agent=self.other, name='Other Private Reminder',
            next_follow_up_date=self.today,
        )
        self.assertNotContains(self.client.get('/my-home/'), 'Other Private Reminder')

    def test_completed_action_logs_activity_schedules_next_and_is_idempotent(self):
        url = f'/crm/contacts/{self.lead.pk}/recurrence/action/'
        payload = {
            'action': 'completed', 'due_date': self.today.isoformat(),
            'note': 'Had a good conversation', 'next': '/my-home/',
        }
        response = self.client.post(url, payload)
        self.assertRedirects(response, '/my-home/')
        self.rule.refresh_from_db()
        self.assertEqual(self.rule.next_due_date, self.today + timedelta(days=14))
        activity = CrmActivity.objects.get(crm_contact=self.lead, completed_on=self.today)
        self.assertEqual(activity.completed_by, self.agent.user)
        self.assertEqual(activity.notes, 'Had a good conversation')
        self.assertEqual(ContactRecurrenceAction.objects.count(), 1)
        # Retry same occurrence does not create a duplicate activity or action.
        self.client.post(url, payload)
        self.assertEqual(ContactRecurrenceAction.objects.count(), 1)
        self.assertEqual(CrmActivity.objects.filter(crm_contact=self.lead).count(), 1)
        # Old occurrence date remains idempotent even after next date moved.
        self.client.post(url, payload)
        self.assertEqual(ContactRecurrenceAction.objects.count(), 1)
        self.assertEqual(self.rule.actions.count(), 1)

    def test_pass_renews_without_false_activity_and_opt_out_changes_status(self):
        url = f'/crm/contacts/{self.lead.pk}/recurrence/action/'
        response = self.client.post(url, {
            'action': 'passed', 'due_date': self.today.isoformat(),
        })
        self.assertEqual(response.status_code, 302)
        self.rule.refresh_from_db()
        self.assertEqual(self.rule.next_due_date, self.today + timedelta(days=14))
        self.assertFalse(CrmActivity.objects.filter(crm_contact=self.lead).exists())
        action = ContactRecurrenceAction.objects.get(rule=self.rule)
        self.assertEqual(action.action, 'passed')

        old_due = self.rule.next_due_date
        response = self.client.post(url, {
            'action': 'opt_out', 'due_date': old_due.isoformat(),
        })
        self.assertEqual(response.status_code, 302)
        self.rule.refresh_from_db()
        self.lead.refresh_from_db()
        self.assertFalse(self.rule.active)
        self.assertEqual(self.lead.classification, 'database')
        self.assertEqual(self.lead.database_level, 'B')
        self.assertEqual(self.lead.role_tags, [])
        self.assertTrue(AuditLog.objects.filter(
            action='CRM recurring reminder opted out',
        ).exists())
        # No false customer activity was created for pass or opt out.
        self.assertFalse(CrmActivity.objects.filter(crm_contact=self.lead).exists())

    def test_month_end_advance_and_lead_only_recurrence_validation(self):
        self.assertEqual(
            advance_recurrence_date(date(2025, 1, 31), 1, 'months'),
            date(2025, 2, 28),
        )
        self.assertEqual(
            advance_recurrence_date(date(2024, 1, 31), 1, 'months'),
            date(2024, 2, 29),
        )
        self.assertEqual(
            advance_recurrence_date(date(2025, 12, 28), 1, 'weeks'),
            date(2026, 1, 4),
        )
        response = self.client.post('/crm/contacts/add/', {
            'name': 'Customer No Recurrence', 'email': 'no-rec@example.ca',
            'phone': '', 'address': '', 'birthday': '',
            'house_anniversary': '', 'marriage_anniversary': '',
            'classification': 'customer', 'database_level': '',
            'source': 'personal', 'referred_by': '',
            'last_contacted_at': '', 'next_follow_up_date': '',
            'notes': '', 'role_tags': [],
        })
        customer = CrmContact.objects.get(name='Customer No Recurrence')
        response = self.client.post(f'/crm/contacts/{customer.pk}/recurrence/', {
            'interval_value': 1, 'interval_unit': 'days',
            'next_due_date': timezone.localdate().isoformat(),
        })
        self.assertRedirects(response, f'/crm/contacts/{customer.pk}/')
        self.assertFalse(ContactRecurrenceRule.objects.filter(contact=customer).exists())

    def test_manual_house_anniversary_not_duplicated_with_same_file_possession_date(self):
        create_file(
            self.agent, '77 Duplicate Anniversary Lane',
            primary_crm_contact=self.database,
            possession_date=self.database.house_anniversary,
            representation='buyer',
        )
        box = contact_reminder_box(self.agent, today=self.today)
        house_items = [
            item for item in box['current'] + box['upcoming']
            if item['kind'] == 'house_anniversary'
        ]
        self.assertEqual(house_items, [])

    def test_recurrence_action_rejects_other_agent_and_stale_due(self):
        other_client = Client()
        other_client.force_login(self.other.user)
        response = other_client.post(
            f'/crm/contacts/{self.lead.pk}/recurrence/action/',
            {'action': 'completed', 'due_date': self.today.isoformat()},
        )
        self.assertEqual(response.status_code, 404)
        response = self.client.post(
            f'/crm/contacts/{self.lead.pk}/recurrence/action/',
            {'action': 'completed', 'due_date': (self.today + timedelta(days=1)).isoformat()},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ContactRecurrenceAction.objects.count(), 0)


class CalendarActionTests(TestCase):
    def setUp(self):
        self.agent = create_agent('calendar.action@cbelite.ca', 'Cal', 'Agent')
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Calendar Contact',
            next_follow_up_date=timezone.localdate(),
        )
        self.file = create_file(
            self.agent, '123 Main St', representation='buyer',
            mortgage_condition_date=date(2026, 12, 20),
            lawyer_condition_date=date(2026, 12, 22),
            possession_date=date(2027, 1, 15),
        )
        self.client.force_login(self.agent.user)

    def test_level_folder_calendar_confirmation_and_ics_deduplicates(self):
        response = self.client.get('/crm/levels/A/calendar/')
        self.assertContains(response, 'Level A folder action')
        response = self.client.post('/crm/levels/A/calendar/', {
            'title': 'Level A – Diwali party',
            'event_date': '2026-11-08',
            'start_time': '18:30',
            'description': 'Agent event only',
        })
        self.assertContains(response, 'Confirm this calendar event?')
        self.assertContains(response, 'Level A – Diwali party')
        self.assertContains(response, 'Nov 8, 2026')
        self.assertContains(response, 'Download calendar file (.ics)')
        self.assertNotContains(response, 'Add to Google Calendar')
        self.assertFalse(CalendarAction.objects.exists())

        payload = {
            'confirmed': '1', 'title': 'Level A – Diwali party',
            'event_date': '2026-11-08', 'start_time': '18:30',
            'description': 'Agent event only', 'action': 'ics',
        }
        response = self.client.post('/crm/levels/A/calendar/', payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/calendar; charset=utf-8')
        self.assertIn(b'BEGIN:VEVENT', response.content)
        self.assertIn(b'Level A', response.content)
        self.assertEqual(CalendarAction.objects.count(), 1)
        action = CalendarAction.objects.get()
        self.assertEqual(action.status, 'prepared')
        self.assertEqual(action.source_type, 'level_event')
        # Repeated submission is idempotent and creates no duplicate row.
        self.client.post('/crm/levels/A/calendar/', payload)
        self.assertEqual(CalendarAction.objects.count(), 1)

    def test_birthday_reminder_calendar_link_is_clear_and_works_without_google(self):
        birthday_contact = CrmContact.objects.create(
            agent=self.agent, name='Birthday Calendar Person',
            birthday=timezone.localdate().replace(year=1990),
        )
        box = contact_reminder_box(self.agent, today=timezone.localdate())
        for item in box['current'] + box['upcoming']:
            if item['can_calendar']:
                self.assertTrue(item['calendar_url'], item['title'])
        item = next(
            entry for entry in box['current'] + box['upcoming']
            if entry['kind'] == 'birthday'
            and entry['contact'].pk == birthday_contact.pk
        )
        self.assertTrue(item['can_calendar'])
        self.assertIn('kind=birthday', item['calendar_url'])
        page = self.client.get(item['calendar_url'])
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'not connected')
        self.assertContains(page, 'Download calendar file')
        self.assertContains(page, 'Google connection settings')
        self.assertNotContains(page, 'Add to Google Calendar')
        response = self.client.post(item['calendar_url'], {
            'confirmed': '1', 'action': 'ics',
            'title': 'Birthday Calendar Person — birthday',
            'event_date': timezone.localdate().isoformat(),
            'kind': 'birthday',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/calendar; charset=utf-8')
        self.assertIn(b'Birthday Calendar Person', response.content)
        self.assertIn(b'birthday', response.content)

    def test_contact_reminder_calendar_disconnected_is_graceful_and_uses_ics(self):
        page = self.client.get(f'/crm/contacts/{self.contact.pk}/calendar/')
        self.assertContains(page, 'not connected')
        self.assertContains(page, 'Download calendar file')
        self.assertContains(page, 'Google connection settings')
        self.assertNotContains(page, 'Add to Google Calendar')
        response = self.client.post(f'/crm/contacts/{self.contact.pk}/calendar/', {
            'confirmed': '1', 'action': 'google',
            'title': 'Follow up', 'event_date': timezone.localdate().isoformat(),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CalendarAction.objects.count(), 0)
        response = self.client.post(f'/crm/contacts/{self.contact.pk}/calendar/', {
            'confirmed': '1', 'action': 'ics',
            'title': 'Follow up', 'event_date': timezone.localdate().isoformat(),
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CalendarAction.objects.count(), 1)
        self.assertEqual(CalendarAction.objects.get().status, 'prepared')

    def test_readonly_connection_cannot_create_google_event_without_write_scope(self):
        connection = CalendarConnection.objects.create(
            user=self.agent.user, status='connected',
            scopes='https://www.googleapis.com/auth/calendar.readonly',
        )
        connection.set_refresh_token('refresh')
        connection.save()
        self.assertFalse(connection.has_calendar_write_scope)
        with patch('integrations.services.create_google_calendar_event') as google_create:
            response = self.client.post(f'/crm/contacts/{self.contact.pk}/calendar/', {
                'confirmed': '1', 'action': 'google',
                'title': 'Follow up', 'event_date': timezone.localdate().isoformat(),
            })
        self.assertEqual(response.status_code, 302)
        google_create.assert_not_called()
        self.assertEqual(CalendarAction.objects.count(), 0)

    @override_settings(
        GOOGLE_OAUTH_CLIENT_ID='client-id',
        GOOGLE_OAUTH_CLIENT_SECRET='client-secret',
    )
    def test_google_write_scope_creates_one_event_and_is_idempotent(self):
        connection = CalendarConnection.objects.create(
            user=self.agent.user, status='connected',
            scopes=(
                'https://www.googleapis.com/auth/calendar.readonly '
                'https://www.googleapis.com/auth/calendar.events'
            ),
        )
        connection.set_refresh_token('refresh')
        connection.save()
        self.assertTrue(connection.has_calendar_write_scope)
        payload = {
            'confirmed': '1', 'action': 'google',
            'title': 'Follow up with Calendar Contact',
            'event_date': timezone.localdate().isoformat(),
            'start_time': '09:00',
        }
        with patch(
            'integrations.services.create_google_calendar_event',
            return_value={'id': 'google-event-123'},
        ) as google_create:
            response = self.client.post(f'/crm/contacts/{self.contact.pk}/calendar/', payload)
            self.assertEqual(response.status_code, 302)
            self.client.post(f'/crm/contacts/{self.contact.pk}/calendar/', payload)
        self.assertEqual(google_create.call_count, 1)
        action = CalendarAction.objects.get()
        self.assertEqual(action.status, 'added')
        self.assertEqual(action.google_event_id, 'google-event-123')

    def test_file_dates_confirm_prevent_duplicates_and_keep_old_event_on_date_change(self):
        page = self.client.get(f'/my-files/{self.file.pk}/')
        self.assertContains(page, 'Add dates to calendar')
        self.assertContains(page, 'Mortgage approval condition')
        self.assertContains(page, "Lawyer's approval condition")
        page = self.client.get(f'/my-files/{self.file.pk}/calendar-dates/')
        self.assertContains(page, 'Mortgage condition due – 123 Main St')
        self.assertContains(page, "Lawyer&#x27;s approval due – 123 Main St")
        self.assertContains(page, 'Possession – 123 Main St')
        keys = [
            event['source_key'] for event in page.context['events']
            if event['kind'] in {'mortgage_condition_date', 'lawyer_condition_date'}
        ]
        response = self.client.post(f'/my-files/{self.file.pk}/calendar-dates/', {
            'confirmed': '1', 'action': 'ics', 'event_key': keys,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(CalendarAction.objects.count(), 2)
        old_keys = set(CalendarAction.objects.values_list('source_key', flat=True))
        # Repeat creates no duplicates.
        self.client.post(f'/my-files/{self.file.pk}/calendar-dates/', {
            'confirmed': '1', 'action': 'ics', 'event_key': keys,
        })
        self.assertEqual(CalendarAction.objects.count(), 2)
        # Date change creates a new key, leaving old event/action untouched.
        self.file.mortgage_condition_date = date(2026, 12, 21)
        self.file.save(update_fields=['mortgage_condition_date'])
        page = self.client.get(f'/my-files/{self.file.pk}/calendar-dates/')
        new_key = next(
            event['source_key'] for event in page.context['events']
            if event['kind'] == 'mortgage_condition_date'
        )
        self.assertNotIn(new_key, old_keys)
        self.client.post(f'/my-files/{self.file.pk}/calendar-dates/', {
            'confirmed': '1', 'action': 'ics', 'event_key': [new_key],
        })
        self.assertEqual(CalendarAction.objects.count(), 3)
        self.assertTrue(CalendarAction.objects.filter(source_key__in=old_keys).count() == 2)
        # Deleted date is no longer offered, and no action/event is silently removed.
        self.file.mortgage_condition_date = None
        self.file.save(update_fields=['mortgage_condition_date'])
        page = self.client.get(f'/my-files/{self.file.pk}/calendar-dates/')
        self.assertFalse(any(
            event['kind'] == 'mortgage_condition_date'
            for event in page.context['events']
        ))
        self.assertEqual(CalendarAction.objects.count(), 3)

    def test_other_agent_cannot_use_file_calendar_action_or_contact_calendar(self):
        other = create_agent('other.calendar@cbelite.ca', 'Other', 'Agent')
        other_client = Client()
        other_client.force_login(other.user)
        self.assertEqual(
            other_client.get(f'/my-files/{self.file.pk}/calendar-dates/').status_code, 404,
        )
        self.assertEqual(
            other_client.get(f'/crm/contacts/{self.contact.pk}/calendar/').status_code, 404,
        )


class OpenHouseLogTests(TestCase):
    def setUp(self):
        self.agent = create_agent('openhouse@cbelite.ca', 'Open', 'Agent')
        self.other = create_agent('other.openhouse@cbelite.ca', 'Other', 'Agent')
        self.file = create_file(self.agent, '88 Open House Road')
        self.other_file = create_file(self.other, '99 Other House Road')
        self.client.force_login(self.agent.user)

    def payload(self, **extra):
        data = {
            'event_date': '2026-10-17', 'file': self.file.pk,
            'property_address': '', 'source': 'open_house',
            'existing_contact': '', 'visitor_name': 'New Visitor',
            'email': 'visitor@example.ca', 'phone': '204-555-0111',
            'notes': 'Walked in from the sign.',
        }
        data.update(extra)
        return data

    def test_new_visitor_creates_log_and_private_crm_contact_with_open_house_source(self):
        response = self.client.post('/crm/open-houses/add/', self.payload())
        self.assertRedirects(response, '/crm/open-houses/')
        log = OpenHouseLog.objects.get(agent=self.agent)
        self.assertEqual(log.file, self.file)
        self.assertEqual(log.property_address, '88 Open House Road')
        contact = log.crm_contact
        self.assertIsNotNone(contact)
        self.assertEqual(contact.agent, self.agent)
        self.assertEqual(contact.source, 'open_house')
        self.assertEqual(contact.classification, 'lead')
        # A–D labels are agent-chosen only; open house creation assigns none.
        self.assertEqual(contact.database_level, '')
        page = self.client.get('/crm/open-houses/')
        self.assertContains(page, 'New Visitor')

        other_client = Client()
        other_client.force_login(self.other.user)
        page = other_client.get('/crm/open-houses/')
        self.assertNotContains(page, 'New Visitor')
        admin = Client()
        admin.force_login(create_admin())
        self.assertRedirects(admin.get('/crm/open-houses/'), '/', fetch_redirect_response=False)

    def test_duplicate_review_blocks_silent_duplicate_and_confirm_creates(self):
        existing = CrmContact.objects.create(
            agent=self.agent, name='Existing Visitor', email='visitor@example.ca',
            phone='204-555-0111', classification='lead',
        )
        response = self.client.post('/crm/open-houses/add/', self.payload())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Possible duplicate contact')
        self.assertFalse(OpenHouseLog.objects.exists())
        self.assertEqual(CrmContact.objects.filter(agent=self.agent).count(), 1)

        response = self.client.post('/crm/open-houses/add/', self.payload(
            confirm_duplicate_contact='1',
        ))
        self.assertRedirects(response, '/crm/open-houses/')
        self.assertEqual(CrmContact.objects.filter(agent=self.agent).count(), 2)
        self.assertEqual(OpenHouseLog.objects.count(), 1)

        response = self.client.post('/crm/open-houses/add/', self.payload(
            existing_contact=existing.pk, visitor_name='', email='', phone='',
        ))
        self.assertRedirects(response, '/crm/open-houses/')
        self.assertEqual(CrmContact.objects.filter(agent=self.agent).count(), 2)
        log = OpenHouseLog.objects.order_by('-pk').first()
        self.assertEqual(log.crm_contact, existing)

    def test_agent_cannot_attach_another_agents_file_or_contact(self):
        response = self.client.post('/crm/open-houses/add/', self.payload(
            file=self.other_file.pk,
        ))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(OpenHouseLog.objects.exists())
        other_contact = CrmContact.objects.create(
            agent=self.other, name='Other Secret Contact', email='secret@example.ca',
        )
        response = self.client.post('/crm/open-houses/add/', self.payload(
            existing_contact=other_contact.pk, visitor_name='', email='', phone='',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(OpenHouseLog.objects.exists())
        self.assertNotContains(response, 'Other Secret Contact')


class FileContactCrmLinkTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('filecontact@cbelite.ca', 'File', 'Agent')
        self.other = create_agent('other.filecontact@cbelite.ca', 'Other', 'Agent')
        self.file = create_file(self.agent, '33 File Contact Road')
        self.crm = CrmContact.objects.create(
            agent=self.agent, name='Private CRM Buyer', email='private.buyer@example.ca',
            phone='204-555-0122', address='9 Private Address',
            notes='SUPER PRIVATE CRM NOTE', role_tags=['lawyer'],
        )
        self.client.force_login(self.agent.user)

    def test_agent_can_link_private_crm_contact_without_copying_notes_to_office(self):
        response = self.client.post(f'/files/{self.file.pk}/contacts/add/', {
            'role': 'buyer', 'link_mode': 'link_crm',
            'crm_source_contact': self.crm.pk,
            'source_contact': '',
            'first_name': '', 'last_name': '', 'company': '', 'address': '',
            'city': '', 'country': '', 'province': '', 'postal_code': '',
            'phone': '', 'mobile': '', 'email': '', 'dob': '',
        })
        self.assertRedirects(response, f'/my-files/{self.file.pk}/?tab=contacts')
        link = FileContact.objects.get(file=self.file)
        self.assertEqual(link.role, 'buyer')
        self.assertEqual(link.snapshot_email, 'private.buyer@example.ca')
        shared = Contact.objects.get(pk=link.contact_id)
        self.assertEqual(shared.email, 'private.buyer@example.ca')
        self.assertFalse(hasattr(shared, 'notes'))
        self.crm.refresh_from_db()
        self.assertEqual(self.crm.linked_contact, shared)
        self.assertEqual(self.crm.notes, 'SUPER PRIVATE CRM NOTE')

        # Office/admin views see transaction contact info but never CRM notes.
        admin_client = Client()
        admin_client.force_login(self.admin)
        admin_page = admin_client.get(f'/files/{self.file.pk}/?tab=contacts')
        self.assertContains(admin_page, 'Private CRM Buyer')
        self.assertNotContains(admin_page, 'SUPER PRIVATE CRM NOTE')
        admin_add_page = admin_client.get(f'/files/{self.file.pk}/contacts/add/')
        self.assertNotContains(admin_add_page, 'SUPER PRIVATE CRM NOTE')
        self.assertNotContains(admin_add_page, 'crm_source_contact')

    def test_new_entered_person_is_added_to_agent_crm_with_duplicate_review(self):
        payload = {
            'role': 'seller', 'link_mode': 'new',
            'source_contact': '', 'crm_source_contact': '',
            'first_name': 'New', 'last_name': 'Person', 'company': '', 'save_to_crm': '1',
            'address': '1 New Road', 'city': '', 'country': '', 'province': '',
            'postal_code': '', 'phone': '204-555-0199', 'mobile': '',
            'email': 'new.person@example.ca', 'dob': '',
        }
        response = self.client.post(f'/files/{self.file.pk}/contacts/add/', payload)
        self.assertRedirects(response, f'/my-files/{self.file.pk}/?tab=contacts')
        created = CrmContact.objects.get(agent=self.agent, email='new.person@example.ca')
        self.assertEqual(created.linked_contact.email, 'new.person@example.ca')
        self.assertEqual(created.classification, 'lead')
        self.assertEqual(FileContact.objects.filter(file=self.file).count(), 1)

        # Existing CRM contact with same email triggers duplicate review.
        response = self.client.post(f'/files/{self.file.pk}/contacts/add/', dict(
            payload, email='new.person@example.ca', first_name='Duplicate',
            last_name='Entered',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Possible duplicate in your private CRM.')
        self.assertEqual(FileContact.objects.filter(file=self.file).count(), 1)
        self.assertEqual(
            CrmContact.objects.filter(agent=self.agent, email='new.person@example.ca').count(), 1,
        )
        response = self.client.post(f'/files/{self.file.pk}/contacts/add/', dict(
            payload, email='new.person@example.ca', first_name='Duplicate',
            last_name='Entered', confirm_duplicate_crm_contact='1',
        ))
        self.assertRedirects(response, f'/my-files/{self.file.pk}/?tab=contacts')
        self.assertEqual(FileContact.objects.filter(file=self.file).count(), 2)
        self.assertEqual(
            CrmContact.objects.filter(agent=self.agent, email='new.person@example.ca').count(), 2,
        )

    def test_agent_cannot_select_another_agents_crm_contact(self):
        other_crm = CrmContact.objects.create(
            agent=self.other, name='Other Secret', email='other.secret@example.ca',
        )
        response = self.client.post(f'/files/{self.file.pk}/contacts/add/', {
            'role': 'buyer', 'link_mode': 'link_crm',
            'crm_source_contact': other_crm.pk, 'source_contact': '',
            'first_name': 'X', 'last_name': 'Y', 'company': '', 'address': '',
            'city': '', 'country': '', 'province': '', 'postal_code': '',
            'phone': '', 'mobile': '', 'email': '', 'dob': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(FileContact.objects.filter(file=self.file).exists())


class FileDateFieldsTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('filedates@cbelite.ca', 'Date', 'Agent')
        self.file = create_file(
            self.agent, '55 Date Street', representation='buyer',
            condition_removal_date=date(2026, 12, 1),
            mortgage_condition_date=date(2026, 12, 10),
            inspection_condition_date=date(2026, 12, 11),
            lawyer_condition_date=date(2026, 12, 12),
            other_condition_date=date(2026, 12, 13),
            possession_date=date(2026, 12, 20),
        )

    def test_admin_and_agent_forms_support_category_dates_and_legacy_date_is_preserved(self):
        self.client.force_login(self.admin)
        page = self.client.get(f'/files/{self.file.pk}/edit/')
        for field_id in (
            'id_mortgage_condition_date', 'id_inspection_condition_date',
            'id_lawyer_condition_date', 'id_other_condition_date',
            'id_condition_removal_date', 'id_possession_date',
        ):
            self.assertContains(page, field_id)
        detail = self.client.get(f'/files/{self.file.pk}/?tab=details')
        self.assertContains(detail, 'Mortgage approval condition')
        self.assertContains(detail, 'Condition removal date')
        self.assertEqual(self.file.condition_removal_date, date(2026, 12, 1))

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        draft_page = agent_client.get(f'/my-files/{self.file.pk}/')
        self.assertContains(draft_page, 'Lawyer&#x27;s approval condition')

    def test_condition_reminders_include_new_categories_without_duplicating_legacy(self):
        today = timezone.localdate()
        self.file.status = 'pending'
        self.file.mortgage_condition_date = today + timedelta(days=1)
        self.file.save(update_fields=['status', 'mortgage_condition_date'])
        items = {
            item['key']: item
            for item in agent_action_items(self.agent, today=today, horizon_days=7)
        }
        condition_items = [
            item for item in items.values() if item['kind'] == 'condition_removal'
        ]
        keys = {item['key'] for item in condition_items}
        self.assertIn(
            f'condition:{self.file.pk}:mortgage_condition:{self.file.mortgage_condition_date.isoformat()}',
            keys,
        )
        titles = ' '.join(item['title'] for item in condition_items)
        self.assertIn('Mortgage approval condition', titles)

    def test_agent_draft_form_accepts_category_dates_and_submitted_draft_is_read_only(self):
        agent = create_agent('draftdates@cbelite.ca', 'Draft', 'Agent')
        client = Client()
        client.force_login(agent.user)
        page = client.get('/my-files/add/')
        for field_id in (
            'id_mortgage_condition_date', 'id_inspection_condition_date',
            'id_lawyer_condition_date', 'id_other_condition_date',
        ):
            self.assertContains(page, field_id)
        response = client.post('/my-files/add/', {
            'type': 'residential', 'mls_no': 'ML-DATE', 'agent': agent.pk,
            'address': '99 Draft Date Road', 'city': 'Winnipeg', 'postal_code': '',
            'representation': 'buyer', 'primary_crm_contact': '',
            'primary_crm_contact_role': '', 'offer_date': '2026-11-01',
            'condition_removal_date': '2026-11-20',
            'mortgage_condition_date': '2026-12-01',
            'inspection_condition_date': '2026-12-02',
            'lawyer_condition_date': '2026-12-03',
            'other_condition_date': '2026-12-04', 'other_condition_text': 'Survey',
            'conditions_status': 'yes', 'conditions-TOTAL_FORMS': '1',
            'conditions-INITIAL_FORMS': '0', 'conditions-0-condition_type': 'mortgage',
            'conditions-0-deadline': '2026-12-01', 'conditions-0-actual_removal_date': '2026-11-28',
            'acceptance_date': '2026-11-02', 'possession_date': '2026-12-15', 'list_date': '',
        })
        self.assertEqual(response.status_code, 302)
        draft = self.file.__class__.objects.get(address='99 Draft Date Road')
        self.assertEqual(draft.mortgage_condition_date, date(2026, 12, 1))
        self.assertEqual(draft.lawyer_condition_date, date(2026, 12, 3))
        self.assertEqual(draft.condition_removal_date, date(2026, 11, 20))
        client.post(f'/my-files/{draft.pk}/submit/')
        edit = client.get(f'/my-files/{draft.pk}/edit/')
        self.assertEqual(edit.status_code, 302)
