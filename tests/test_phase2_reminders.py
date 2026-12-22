"""Birthday, home-anniversary and MSC reminders, dashboard and preferences."""
from datetime import date
from io import StringIO

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from agents.models import AgentProfile, ReminderDispatch
from agents.reminders import month_events, today_events_for_agent
from contacts.models import Contact, FileContact
from crm.models import CrmContact
from core.models import AuditLog
from tests.helpers import (
    contact_form_payload, create_admin, create_agent, create_file,
)

TODAY = timezone.localdate()


def birthday_in_current_month(year=1990):
    return date(year, TODAY.month, TODAY.day)


class ReminderCalculationTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent(
            'reminder.agent@cbelite.ca', 'Remy', 'Reminder',
            dob=birthday_in_current_month(1985),
            date_joined_cb=birthday_in_current_month(2018),
            msc_renewal_month=TODAY.month,
            msc_renewal_day=TODAY.day,
        )
        self.other = create_agent(
            'other.reminder@cbelite.ca', 'Otto', 'Other',
            dob=birthday_in_current_month(1988),
            date_joined_cb=birthday_in_current_month(2021),
        )
        self.file = create_file(
            self.agent, '77 Anniversary Lane',
            representation='buyer', possession_date=birthday_in_current_month(2020),
        )
        self.contact = Contact.objects.create(
            first_name='Cara', last_name='Client',
            email='cara@example.ca', dob=birthday_in_current_month(1979),
        )
        link = FileContact(file=self.file, contact=self.contact, role='buyer')
        link.apply_snapshot()
        link.save()

        self.other_file = create_file(
            self.other, '88 Private Place',
            representation='buyer', possession_date=birthday_in_current_month(2021),
        )
        self.other_contact = Contact.objects.create(
            first_name='Priya', last_name='Private',
            email='priya@example.ca', dob=birthday_in_current_month(1980),
        )
        other_link = FileContact(file=self.other_file, contact=self.other_contact, role='buyer')
        other_link.apply_snapshot()
        other_link.save()

    def test_month_events_include_own_dates_contacts_and_home_anniversary(self):
        events = month_events(self.agent.user)
        kinds = {event['kind'] for event in events}
        self.assertIn('birthday', kinds)
        self.assertIn('home_anniversary', kinds)
        self.assertIn('work_anniversary', kinds)
        # MSC renewal dates are retained by administrators only.
        self.assertNotIn('msc_renewal', kinds)
        titles = ' '.join(event['title'] for event in events)
        self.assertIn('Cara Client', titles)
        self.assertIn('77 Anniversary Lane', titles)
        self.assertNotIn('Priya Private', titles)
        self.assertNotIn('88 Private Place', titles)

    def test_admin_month_events_cover_the_brokerage(self):
        events = month_events(self.admin)
        titles = ' '.join(event['title'] for event in events)
        self.assertIn('Remy Reminder', titles)
        self.assertIn('Otto Other', titles)
        self.assertIn('Cara Client', titles)
        self.assertIn('Priya Private', titles)
        self.assertIn('msc_renewal', {event['kind'] for event in events})

    def test_agent_home_shows_this_month_panel(self):
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-home/')
        self.assertContains(page, 'This month')
        self.assertContains(page, 'Home purchase anniversary')
        self.assertContains(page, 'Cara Client')
        self.assertNotContains(page, 'Priya Private')

    def test_admin_overview_shows_this_month_panel(self):
        self.client.force_login(self.admin)
        page = self.client.get('/overview/')
        self.assertContains(page, 'This month')
        self.assertContains(page, 'Remy Reminder')

    def test_today_digest_respects_preferences(self):
        events = today_events_for_agent(self.agent)
        kinds = {event['kind'] for event in events}
        self.assertEqual(kinds, {'birthday', 'home_anniversary', 'work_anniversary'})
        self.agent.notify_birthdays = False
        self.agent.notify_home_anniversaries = False
        self.agent.notify_work_anniversaries = False
        self.agent.save(update_fields=[
            'notify_birthdays', 'notify_home_anniversaries',
            'notify_work_anniversaries',
        ])
        self.assertEqual(today_events_for_agent(self.agent), [])
        self.agent.email_reminders = False
        self.agent.save(update_fields=['email_reminders'])
        self.assertEqual(today_events_for_agent(self.agent), [])


class CrmHouseAnniversaryHomeCountTests(TestCase):
    def test_agent_home_home_anniversary_count_matches_displayed_house_event(self):
        agent = create_agent('house.count@cbelite.ca', 'House', 'Count')
        today = timezone.localdate()
        anniversary = date(2018, today.month, min(today.day, 28))
        CrmContact.objects.create(
            agent=agent, name='House Anniversary Contact',
            house_anniversary=anniversary,
        )
        client = self.client
        client.force_login(agent.user)
        page = client.get('/my-home/')
        self.assertEqual(page.status_code, 200)
        events = page.context['this_month_events']
        house_events = [event for event in events if event['kind'] == 'house_anniversary']
        self.assertEqual(len(house_events), 1)
        self.assertEqual(house_events[0]['title'], 'House Anniversary Contact — house anniversary')
        displayed_home_events = [
            event for event in events
            if event['kind'] in {'home_anniversary', 'house_anniversary'}
        ]
        self.assertEqual(
            page.context['this_month_counts']['home_anniversary'],
            len(displayed_home_events),
        )
        self.assertEqual(page.context['this_month_counts']['home_anniversary'], 1)
        self.assertContains(page, 'House Anniversary Contact')
        self.assertContains(page, 'Home anniversaries')


class ContactBirthdayTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('birthday.file@cbelite.ca')
        self.file = create_file(self.agent, '12 Birthday Road')
        self.client.force_login(self.admin)

    def test_transaction_contact_form_omits_birthday_and_preserves_legacy_value(self):
        # Video 2 C11 removes Date of Birth from the transaction contact form.
        add_page = self.client.get(f'/files/{self.file.pk}/?tab=contacts&contact_add=1')
        self.assertNotContains(add_page, 'name="dob"')
        legacy = Contact.objects.create(
            first_name='Bday', last_name='Person', dob=date(1975, 4, 9),
            dob_year_known=True,
        )
        link = FileContact.objects.create(
            file=self.file, contact=legacy, role='buyer',
        )
        link.apply_snapshot()
        link.save()
        edit = self.client.get(
            f'/files/{self.file.pk}/?tab=contacts&contact_edit={link.pk}',
        )
        self.assertNotContains(edit, 'name="dob"')
        response = self.client.post(
            f'/files/{self.file.pk}/contacts/{link.pk}/edit/',
            contact_form_payload(
                first_name='Bday', last_name='Person', role='buyer',
                scope='this_file', dob='1980-01-01',
            ),
        )
        self.assertEqual(response.status_code, 302)
        link.contact.refresh_from_db()
        link.refresh_from_db()
        self.assertEqual(link.contact.dob, date(1975, 4, 9))
        self.assertEqual(link.snapshot_dob, date(1975, 4, 9))
        page = self.client.get(f'/files/{self.file.pk}/?tab=contacts')
        self.assertNotContains(page, 'Birthday Apr 9')


class NotificationPreferenceTests(TestCase):
    def setUp(self):
        self.agent = create_agent('prefs@cbelite.ca')

    def test_agent_saves_reminder_preferences_with_an_audit_entry(self):
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-profile/notifications/')
        self.assertContains(page, 'Reminder preferences')
        self.assertNotContains(page, 'notify_msc_renewals')
        self.assertNotContains(page, 'My MSC renewal date')
        response = self.client.post('/my-profile/notifications/', {
            'notify_birthdays': 'on',
        })
        self.assertRedirects(response, '/my-profile/notifications/')
        self.agent.refresh_from_db()
        self.assertFalse(self.agent.email_reminders)
        self.assertTrue(self.agent.notify_birthdays)
        self.assertFalse(self.agent.notify_work_anniversaries)
        self.assertTrue(AuditLog.objects.filter(action='Reminder preferences updated').exists())

    def test_admin_cannot_edit_an_agents_preferences_through_the_agent_page(self):
        admin = create_admin()
        self.client.force_login(admin)
        response = self.client.get('/my-profile/notifications/')
        self.assertRedirects(response, '/', fetch_redirect_response=False)


class DailyReminderCommandTests(TestCase):
    def setUp(self):
        self.agent = create_agent(
            'digest@cbelite.ca', 'Dana', 'Digest',
            dob=birthday_in_current_month(1980),
            msc_renewal_month=TODAY.month,
            msc_renewal_day=TODAY.day,
        )
        self.file = create_file(
            self.agent, '9 Digest Drive',
            representation='buyer', possession_date=birthday_in_current_month(2019),
        )
        contact = Contact.objects.create(
            first_name='Dina', last_name='Digest', dob=birthday_in_current_month(1970),
        )
        link = FileContact(file=self.file, contact=contact, role='buyer')
        link.apply_snapshot()
        link.save()

    def _run(self, *args):
        output = StringIO()
        call_command('send_daily_reminders', *args, stdout=output)
        return output.getvalue()

    def test_command_sends_one_digest_and_is_idempotent(self):
        output = self._run('--date', TODAY.isoformat())
        self.assertIn('Sent', output)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['digest@cbelite.ca'])
        self.assertIn('Dina Digest', mail.outbox[0].body)
        self.assertIn('9 Digest Drive', mail.outbox[0].body)
        self.assertEqual(ReminderDispatch.objects.filter(scope='agent').count(), 1)

        self._run('--date', TODAY.isoformat())
        self.assertEqual(len(mail.outbox), 1)
        self._run('--date', TODAY.isoformat(), '--force')
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(ReminderDispatch.objects.filter(scope='agent').count(), 1)

    def test_disabled_preferences_send_nothing(self):
        self.agent.email_reminders = False
        self.agent.save(update_fields=['email_reminders'])
        self._run('--date', TODAY.isoformat())
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(REMINDER_ADMIN_EMAIL='office@cbelite.ca')
    def test_admin_digest_goes_to_the_configured_address(self):
        self._run('--date', TODAY.isoformat())
        recipients = [message.to[0] for message in mail.outbox]
        self.assertIn('office@cbelite.ca', recipients)
        admin_mail = next(m for m in mail.outbox if m.to == ['office@cbelite.ca'])
        self.assertIn('brokerage reminders', admin_mail.body.lower())
        self.assertIn('Dana Digest', admin_mail.body)
        self.assertIn('MSC renewal', admin_mail.body)

    def test_dry_run_sends_nothing(self):
        output = self._run('--date', TODAY.isoformat(), '--dry-run')
        self.assertIn('[dry-run]', output)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(ReminderDispatch.objects.count(), 0)
