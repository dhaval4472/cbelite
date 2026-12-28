"""Voided/archived Contact activity history stays linked and read-only."""
from datetime import timedelta

from django.test import Client, TestCase
from django.utils import timezone

from agents.reminders import agent_action_items
from core.models import AuditLog
from crm.models import CrmActivity, CrmContact, Lead
from tests.helpers import create_admin, create_agent


class CrmActivityHistoryLockTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('activitylock@cbelite.ca', 'Activity', 'Lock')
        self.other = create_agent('other.activitylock@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()

    def _activity(self, contact, **extra):
        defaults = {
            'agent': self.agent,
            'crm_contact': contact,
            'kind': 'call',
            'subject': 'Original activity subject',
            'notes': 'Original private activity notes.',
            'completed_on': self.today,
        }
        defaults.update(extra)
        return CrmActivity.objects.create(**defaults)

    def _edit_payload(self, **extra):
        data = {
            'lead': '',
            'kind': 'note',
            'subject': 'Changed subject',
            'due_date': '',
            'completed_on': self.today.isoformat(),
            'crm_contact': '',
            'file': '',
            'notes': 'Changed notes',
        }
        data.update(extra)
        return data

    def test_voided_contact_activity_stays_linked_visible_and_read_only(self):
        contact = CrmContact.objects.create(
            agent=self.agent, name='Void History Contact',
            classification='database', database_level='B',
            pipeline_status='active',
        )
        activity = self._activity(contact)
        open_activity = self._activity(
            contact, subject='Open history activity', completed_on=None,
            due_date=self.today - timedelta(days=1),
        )
        CrmContact.objects.filter(pk=contact.pk).update(voided_at=timezone.now())
        contact.refresh_from_db()
        self.assertIsNotNone(contact.voided_at)

        profile = self.client.get(f'/crm/contacts/{contact.pk}/')
        self.assertEqual(profile.status_code, 200)
        self.assertContains(profile, 'Original activity subject')
        self.assertContains(profile, 'Read-only history')
        self.assertNotContains(
            profile, f'/crm/activities/{activity.pk}/edit/',
        )
        self.assertNotContains(
            profile, f'/crm/activities/{open_activity.pk}/edit/',
        )

        # The locked open activity is not offered as an actionable reminder.
        home = self.client.get('/crm/')
        self.assertNotIn(
            open_activity.pk,
            [item.pk for item in home.context['overdue']],
        )
        item_keys = {
            item['key'] for item in agent_action_items(self.agent)
        }
        self.assertNotIn(
            f'activity:{open_activity.pk}:{open_activity.due_date.isoformat()}',
            item_keys,
        )

        # Direct GET/POST edit, complete and reopen attempts are blocked.
        edit_url = f'/crm/activities/{activity.pk}/edit/'
        contact_url = f'/crm/contacts/{contact.pk}/'
        get_edit = self.client.get(edit_url, follow=True)
        self.assertEqual(get_edit.redirect_chain[-1][0], contact_url)
        self.assertContains(get_edit, 'read-only history')
        self.assertContains(get_edit, 'cannot be edited')

        post_edit = self.client.post(
            edit_url, self._edit_payload(crm_contact=''), follow=True,
        )
        self.assertEqual(post_edit.redirect_chain[-1][0], contact_url)
        self.assertContains(post_edit, 'read-only history')
        activity.refresh_from_db()
        self.assertEqual(activity.subject, 'Original activity subject')
        self.assertEqual(activity.notes, 'Original private activity notes.')
        self.assertEqual(activity.crm_contact_id, contact.pk)
        self.assertFalse(AuditLog.objects.filter(
            action='CRM activity updated', object_id=str(activity.pk),
        ).exists())

        complete = self.client.post(
            f'/crm/activities/{open_activity.pk}/complete/', follow=True,
        )
        self.assertEqual(complete.redirect_chain[-1][0], contact_url)
        self.assertContains(complete, 'cannot be completed')
        open_activity.refresh_from_db()
        self.assertIsNone(open_activity.completed_on)
        self.assertEqual(open_activity.crm_contact_id, contact.pk)
        original_due = open_activity.due_date
        postpone = self.client.post(
            f'/crm/activities/{open_activity.pk}/postpone/', {
                'due_date': (self.today + timedelta(days=5)).isoformat(),
            }, follow=True,
        )
        self.assertEqual(postpone.redirect_chain[-1][0], contact_url)
        self.assertContains(postpone, 'cannot be postponed')
        open_activity.refresh_from_db()
        self.assertEqual(open_activity.due_date, original_due)
        self.assertEqual(open_activity.crm_contact_id, contact.pk)

        reopen = self.client.post(
            f'/crm/activities/{activity.pk}/reopen/', follow=True,
        )
        self.assertEqual(reopen.redirect_chain[-1][0], contact_url)
        self.assertContains(reopen, 'cannot be reopened')
        activity.refresh_from_db()
        self.assertEqual(activity.completed_on, self.today)
        self.assertEqual(activity.crm_contact_id, contact.pk)

        # History remains visible and linked after the attempts.
        profile = self.client.get(contact_url)
        self.assertContains(profile, 'Original activity subject')
        self.assertContains(profile, 'Open history activity')
        self.assertEqual(
            CrmActivity.objects.get(pk=activity.pk).crm_contact_id, contact.pk,
        )
        self.assertFalse(AuditLog.objects.filter(
            action__in=['CRM activity completed', 'CRM activity reopened'],
            object_id__in=[str(activity.pk), str(open_activity.pk)],
        ).exists())

    def test_archived_contact_activity_has_the_same_read_only_protection(self):
        contact = CrmContact.objects.create(
            agent=self.agent, name='Archived History Contact',
            classification='database', database_level='A',
            pipeline_status='active',
        )
        activity = self._activity(contact, subject='Archived contact call')
        CrmContact.objects.filter(pk=contact.pk).update(voided_at=timezone.now())
        CrmContact.objects.filter(pk=contact.pk).update(archived_at=timezone.now())
        contact.refresh_from_db()
        self.assertIsNotNone(contact.archived_at)

        profile = self.client.get(f'/crm/contacts/{contact.pk}/')
        self.assertEqual(profile.status_code, 200)
        self.assertContains(profile, 'Archived contact call')
        self.assertContains(profile, 'Read-only history')
        self.assertNotContains(profile, f'/crm/activities/{activity.pk}/edit/')

        edit_url = f'/crm/activities/{activity.pk}/edit/'
        contact_url = f'/crm/contacts/{contact.pk}/'
        get_edit = self.client.get(edit_url, follow=True)
        self.assertEqual(get_edit.redirect_chain[-1][0], contact_url)
        self.assertContains(get_edit, 'deleted Contact')
        post_edit = self.client.post(
            edit_url, self._edit_payload(crm_contact=''), follow=True,
        )
        self.assertEqual(post_edit.redirect_chain[-1][0], contact_url)
        activity.refresh_from_db()
        self.assertEqual(activity.subject, 'Archived contact call')
        self.assertEqual(activity.crm_contact_id, contact.pk)
        self.assertEqual(contact.database_level, 'A')

    def test_active_contact_activity_can_still_be_edited_and_keeps_its_link(self):
        contact = CrmContact.objects.create(
            agent=self.agent, name='Active History Contact',
            classification='customer', pipeline_status='active',
            database_level='C',
        )
        activity = self._activity(contact, subject='Active call subject')
        edit_url = f'/crm/activities/{activity.pk}/edit/'
        page = self.client.get(edit_url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['form'].initial['crm_contact'], contact.pk)

        response = self.client.post(edit_url, self._edit_payload(
            subject='Updated active subject',
            crm_contact=contact.pk,
            notes='Updated active notes',
        ))
        self.assertRedirects(response, f'/crm/contacts/{contact.pk}/')
        activity.refresh_from_db()
        self.assertEqual(activity.subject, 'Updated active subject')
        self.assertEqual(activity.notes, 'Updated active notes')
        self.assertEqual(activity.crm_contact_id, contact.pk)
        self.assertEqual(contact.database_level, 'C')
        self.assertEqual(contact.classification, 'customer')

    def test_contact_timeline_includes_confirmed_linked_legacy_lead_activity_once(self):
        contact = CrmContact.objects.create(
            agent=self.agent, name='TEST ONLY CRM Review',
            email='review@example.ca', classification='database',
            pipeline_status='active',
        )
        linked_lead = Lead.objects.create(
            agent=self.agent, name='TEST ONLY CRM Lead', status='active',
            email='review@example.ca', crm_contact=contact,
        )
        direct = self._activity(contact, subject='Direct contact activity')
        legacy = self._activity(
            None, lead=linked_lead, subject='Legacy lead follow-up',
            notes='Legacy follow-up notes preserved.',
        )
        shared = self._activity(
            contact, lead=linked_lead, subject='Shared contact and lead activity',
        )
        # Same name/email alone must never infer a legacy lead match.
        lookalike_lead = Lead.objects.create(
            agent=self.agent, name='TEST ONLY CRM Review',
            email='review@example.ca', status='active',
        )
        self._activity(
            None, lead=lookalike_lead, subject='Unlinked lookalike activity',
        )
        other_lead = Lead.objects.create(
            agent=self.other, name='Other agent lead', status='active',
            crm_contact=contact,
        )
        self._activity(
            None, lead=other_lead, subject='Other agent linked activity',
        )

        page = self.client.get(f'/crm/contacts/{contact.pk}/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Direct contact activity')
        self.assertContains(page, 'Legacy lead follow-up')
        self.assertContains(page, 'Legacy follow-up notes preserved.')
        self.assertContains(page, 'From Linked Lead')
        self.assertContains(page, 'Shared contact and lead activity', count=1)
        self.assertContains(page, f'?tab=activity&amp;edit={legacy.pk}')
        edit = self.client.get(f'/crm/contacts/{contact.pk}/?tab=activity&edit={legacy.pk}')
        self.assertContains(edit, f'/crm/activities/{legacy.pk}/edit/')
        self.assertNotContains(page, 'Unlinked lookalike activity')
        self.assertNotContains(page, 'Other agent linked activity')
        self.assertNotContains(page, 'No activity logged for this contact yet.')
        self.assertEqual(page.context['activities'].count(), 3)
        self.assertEqual(legacy.crm_contact_id, None)
        self.assertEqual(legacy.lead_id, linked_lead.pk)
        self.assertEqual(shared.lead_id, linked_lead.pk)
        self.assertEqual(shared.crm_contact_id, contact.pk)

    def test_archived_contact_legacy_lead_activity_stays_visible_and_read_only(self):
        contact = CrmContact.objects.create(
            agent=self.agent, name='Archived legacy Contact',
            classification='database', pipeline_status='active',
        )
        lead = Lead.objects.create(
            agent=self.agent, name='Linked legacy lead', status='active',
            crm_contact=contact,
        )
        activity = self._activity(
            None, lead=lead, subject='Legacy history subject',
            notes='Legacy private note.',
        )
        open_activity = self._activity(
            None, lead=lead, subject='Open legacy history', completed_on=None,
            due_date=self.today - timedelta(days=1),
        )
        CrmContact.objects.filter(pk=contact.pk).update(voided_at=timezone.now())
        CrmContact.objects.filter(pk=contact.pk).update(archived_at=timezone.now())
        contact.refresh_from_db()
        self.assertIsNotNone(contact.archived_at)

        profile = self.client.get(f'/crm/contacts/{contact.pk}/')
        self.assertContains(profile, 'Legacy history subject')
        self.assertContains(profile, 'Open legacy history')
        self.assertContains(profile, 'Linked legacy lead')
        self.assertContains(profile, 'Read-only history')
        self.assertNotContains(profile, f'/crm/activities/{activity.pk}/edit/')
        self.assertNotContains(profile, f'/crm/activities/{open_activity.pk}/edit/')

        contact_url = f'/crm/contacts/{contact.pk}/'
        edit_url = f'/crm/activities/{activity.pk}/edit/'
        get_edit = self.client.get(edit_url, follow=True)
        self.assertEqual(get_edit.redirect_chain[-1][0], contact_url)
        self.assertContains(get_edit, 'deleted Contact')
        post_edit = self.client.post(
            edit_url, self._edit_payload(crm_contact=''), follow=True,
        )
        self.assertEqual(post_edit.redirect_chain[-1][0], contact_url)
        activity.refresh_from_db()
        self.assertEqual(activity.subject, 'Legacy history subject')
        self.assertEqual(activity.notes, 'Legacy private note.')
        self.assertIsNone(activity.crm_contact_id)
        self.assertEqual(activity.lead_id, lead.pk)

        complete = self.client.post(
            f'/crm/activities/{open_activity.pk}/complete/', follow=True,
        )
        self.assertEqual(complete.redirect_chain[-1][0], contact_url)
        self.assertContains(complete, 'cannot be completed')
        open_activity.refresh_from_db()
        self.assertIsNone(open_activity.completed_on)
        home = self.client.get('/crm/')
        self.assertNotIn(
            open_activity.pk, [item.pk for item in home.context['overdue']],
        )

    def test_other_agent_cannot_mutate_a_locked_activity(self):
        contact = CrmContact.objects.create(
            agent=self.agent, name='Private Locked Contact',
            classification='database', pipeline_status='active',
        )
        activity = self._activity(contact)
        CrmContact.objects.filter(pk=contact.pk).update(voided_at=timezone.now())
        other = Client()
        other.force_login(self.other.user)
        edit_url = f'/crm/activities/{activity.pk}/edit/'
        self.assertEqual(other.get(edit_url).status_code, 404)
        self.assertEqual(other.post(edit_url, self._edit_payload()).status_code, 404)
        self.assertEqual(
            other.post(f'/crm/activities/{activity.pk}/complete/').status_code, 404,
        )
        self.assertEqual(
            other.post(f'/crm/activities/{activity.pk}/reopen/').status_code, 404,
        )
        self.assertEqual(
            other.post(f'/crm/activities/{activity.pk}/postpone/', {
                'due_date': (self.today + timedelta(days=5)).isoformat(),
            }).status_code,
            404,
        )
        activity.refresh_from_db()
        self.assertEqual(activity.subject, 'Original activity subject')
        self.assertEqual(activity.crm_contact_id, contact.pk)
