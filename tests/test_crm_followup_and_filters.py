"""Regression coverage for CRM next follow-up, filter counts and focused scheduling."""
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from django.test import Client, TestCase
from django.utils import timezone

from core.models import AuditLog
from crm.models import (
    ContactRecurrenceRule, CrmActivity, CrmContact, Lead,
)
from crm.services import next_follow_up_map
from tests.helpers import create_agent, create_file


def date_text(value):
    return f'{value:%b} {value.day}, {value.year}'


class NextFollowUpDisplayTests(TestCase):
    def setUp(self):
        self.agent = create_agent(
            'followup.display@cbelite.ca', 'Followup', 'Display',
        )
        self.other = create_agent(
            'followup.other@cbelite.ca', 'Other', 'Followup',
        )
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Follow Display Person',
            email='follow.display@example.ca', classification='customer',
            pipeline_status='active', database_level='B', notes='Keep note',
        )

    def _schedule(self, due_date, *, subject='Follow-up call', kind='call'):
        return self.client.post(
            f'/crm/contacts/{self.contact.pk}/follow-up/add/', {
                'kind': kind,
                'subject': subject,
                'due_date': due_date.isoformat(),
                'notes': 'Scheduled follow-up notes',
            },
        )

    def test_single_followup_shows_on_profile_list_and_dashboard(self):
        due = self.today + timedelta(days=3)
        response = self._schedule(due, subject='Call about showing')
        self.assertRedirects(response, f'/crm/contacts/{self.contact.pk}/')
        activity = CrmActivity.objects.get(subject='Call about showing')
        self.assertEqual(activity.agent, self.agent)
        self.assertEqual(activity.crm_contact, self.contact)
        self.assertIsNone(activity.lead_id)
        self.assertIsNone(activity.file_id)
        self.assertIsNone(activity.completed_on)
        self.assertEqual(activity.due_date, due)
        self.contact.refresh_from_db()
        self.assertIsNone(self.contact.next_follow_up_date)

        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertEqual(profile.context['next_follow_up_date'], due)
        self.assertContains(profile, date_text(due))
        listing = self.client.get('/crm/contacts/')
        listed = listing.context['page_obj'].object_list[0]
        self.assertEqual(listed.next_follow_up_display, due)
        self.assertContains(listing, date_text(due))
        home = self.client.get('/crm/')
        self.assertContains(home, f'Next follow-up {date_text(due)}')
        self.assertEqual(next_follow_up_map([self.contact])[self.contact.pk], due)

    def test_multiple_followups_earliest_updates_on_postpone_complete_and_empty(self):
        due_late = self.today + timedelta(days=5)
        due_early = self.today + timedelta(days=2)
        self._schedule(due_late, subject='Later call')
        self._schedule(due_early, subject='Earlier call')
        late = CrmActivity.objects.get(subject='Later call')
        early = CrmActivity.objects.get(subject='Earlier call')
        profile_url = f'/crm/contacts/{self.contact.pk}/'

        profile = self.client.get(profile_url)
        self.assertEqual(profile.context['next_follow_up_date'], due_early)
        listing = self.client.get('/crm/contacts/')
        self.assertEqual(
            listing.context['page_obj'].object_list[0].next_follow_up_display,
            due_early,
        )
        self.assertContains(listing, date_text(due_early))
        self.assertNotContains(listing, date_text(due_late))

        postponed_due = self.today + timedelta(days=7)
        response = self.client.post(
            f'/crm/activities/{early.pk}/postpone/', {
                'due_date': postponed_due.isoformat(), 'next': profile_url,
            },
        )
        self.assertRedirects(response, profile_url)
        profile = self.client.get(profile_url)
        self.assertEqual(profile.context['next_follow_up_date'], due_late)
        listing = self.client.get('/crm/contacts/')
        self.assertEqual(
            listing.context['page_obj'].object_list[0].next_follow_up_display,
            due_late,
        )
        self.assertContains(listing, date_text(due_late))
        self.assertNotContains(listing, date_text(postponed_due))

        response = self.client.post(
            f'/crm/activities/{late.pk}/complete/', {'next': profile_url},
        )
        self.assertRedirects(response, profile_url)
        profile = self.client.get(profile_url)
        self.assertEqual(profile.context['next_follow_up_date'], postponed_due)
        listing = self.client.get('/crm/contacts/')
        self.assertEqual(
            listing.context['page_obj'].object_list[0].next_follow_up_display,
            postponed_due,
        )
        self.assertContains(listing, date_text(postponed_due))

        response = self.client.post(
            f'/crm/activities/{early.pk}/complete/', {'next': profile_url},
        )
        self.assertRedirects(response, profile_url)
        profile = self.client.get(profile_url)
        self.assertIsNone(profile.context['next_follow_up_date'])
        listing = self.client.get('/crm/contacts/')
        self.assertIsNone(
            listing.context['page_obj'].object_list[0].next_follow_up_display,
        )
        self.assertNotContains(listing, date_text(postponed_due))
        self.contact.refresh_from_db()
        self.assertIsNone(self.contact.next_follow_up_date)

    def test_manual_followup_date_is_preserved_and_earliest_is_displayed(self):
        manual = self.today + timedelta(days=4)
        self.contact.next_follow_up_date = manual
        self.contact.save(update_fields=['next_follow_up_date', 'updated_at'])
        due = self.today + timedelta(days=2)
        self._schedule(due, subject='Activity before manual')
        activity = CrmActivity.objects.get(subject='Activity before manual')
        profile_url = f'/crm/contacts/{self.contact.pk}/'

        self.contact.refresh_from_db()
        self.assertEqual(self.contact.next_follow_up_date, manual)
        profile = self.client.get(profile_url)
        self.assertEqual(profile.context['next_follow_up_date'], due)
        self.assertContains(profile, f'Manual date saved: {date_text(manual)}')
        self.assertContains(profile, 'never overwrites the manual date')
        listing = self.client.get('/crm/contacts/')
        self.assertEqual(
            listing.context['page_obj'].object_list[0].next_follow_up_display,
            due,
        )
        self.assertContains(listing, date_text(due))

        postponed_due = self.today + timedelta(days=6)
        self.client.post(
            f'/crm/activities/{activity.pk}/postpone/', {
                'due_date': postponed_due.isoformat(), 'next': profile_url,
            },
        )
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.next_follow_up_date, manual)
        profile = self.client.get(profile_url)
        self.assertEqual(profile.context['next_follow_up_date'], manual)
        listing = self.client.get('/crm/contacts/')
        self.assertEqual(
            listing.context['page_obj'].object_list[0].next_follow_up_display,
            manual,
        )
        self.assertContains(listing, date_text(manual))

        self.client.post(
            f'/crm/activities/{activity.pk}/complete/', {'next': profile_url},
        )
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.next_follow_up_date, manual)
        profile = self.client.get(profile_url)
        self.assertEqual(profile.context['next_follow_up_date'], manual)

    def test_completed_voided_and_linked_legacy_followups_and_recurrence(self):
        completed_due = self.today + timedelta(days=1)
        CrmActivity.objects.create(
            agent=self.agent, crm_contact=self.contact, kind='call',
            subject='Already done', due_date=completed_due,
            completed_on=self.today,
        )
        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertIsNone(profile.context['next_follow_up_date'])

        linked_lead = Lead.objects.create(
            agent=self.agent, name='Linked Legacy Lead', status='active',
            crm_contact=self.contact,
        )
        legacy_due = self.today + timedelta(days=3)
        CrmActivity.objects.create(
            agent=self.agent, lead=linked_lead, kind='call',
            subject='Legacy lead follow-up', due_date=legacy_due,
        )
        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertEqual(profile.context['next_follow_up_date'], legacy_due)

        rule_due = self.today + timedelta(days=2)
        self.contact.classification = 'lead'
        self.contact.save(update_fields=['classification', 'updated_at'])
        rule = ContactRecurrenceRule.objects.create(
            contact=self.contact, agent=self.agent, interval_value=2,
            interval_unit='weeks', next_due_date=rule_due,
        )
        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertEqual(profile.context['next_follow_up_date'], rule_due)
        rule.active = False
        rule.save(update_fields=['active', 'updated_at'])
        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertEqual(profile.context['next_follow_up_date'], legacy_due)

        # Voided Contacts retain DB manual data but expose no active upcoming date.
        self.contact.classification = 'database'
        self.contact.next_follow_up_date = self.today + timedelta(days=8)
        self.contact.save(update_fields=[
            'classification', 'next_follow_up_date', 'updated_at',
        ])
        CrmContact.objects.filter(pk=self.contact.pk).update(voided_at=timezone.now())
        self.contact.refresh_from_db()
        self.assertIsNotNone(self.contact.voided_at)
        self.assertEqual(
            self.contact.next_follow_up_date, self.today + timedelta(days=8),
        )
        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertIsNone(profile.context['next_follow_up_date'])

    def test_follow_up_sort_uses_derived_dates_and_puts_empty_last(self):
        manual_earlier = CrmContact.objects.create(
            agent=self.agent, name='Manual Early',
            classification='database',
            next_follow_up_date=self.today + timedelta(days=1),
        )
        no_followup = CrmContact.objects.create(
            agent=self.agent, name='No Followup', classification='database',
        )
        self._schedule(self.today + timedelta(days=3), subject='Activity Later')
        page = self.client.get('/crm/contacts/?sort=follow_up')
        self.assertEqual(page.status_code, 200)
        ordered = list(page.context['page_obj'].object_list)
        self.assertEqual(
            [contact.pk for contact in ordered],
            [manual_earlier.pk, self.contact.pk, no_followup.pk],
        )
        self.assertEqual(
            [contact.next_follow_up_display for contact in ordered],
            [manual_earlier.next_follow_up_date,
             self.today + timedelta(days=3), None],
        )

    def test_other_agent_cannot_see_contact_followups(self):
        other_contact = CrmContact.objects.create(
            agent=self.other, name='Other Followup Person',
            classification='customer',
        )
        CrmActivity.objects.create(
            agent=self.other, crm_contact=other_contact, kind='call',
            subject='Other private follow-up',
            due_date=self.today + timedelta(days=2),
        )
        other = Client()
        other.force_login(self.other.user)
        other_profile = other.get(f'/crm/contacts/{other_contact.pk}/')
        self.assertEqual(other_profile.context['next_follow_up_date'],
                         self.today + timedelta(days=2))
        self.client.force_login(self.agent.user)
        listing = self.client.get('/crm/contacts/')
        self.assertNotContains(listing, 'Other Followup Person')
        self.assertNotContains(listing, date_text(self.today + timedelta(days=2)))
        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertIsNone(profile.context['next_follow_up_date'])


class FilterCountAndActiveFilterTests(TestCase):
    def setUp(self):
        self.agent = create_agent(
            'filtercounts@cbelite.ca', 'Filter', 'Counts',
        )
        self.other = create_agent(
            'filtercounts.other@cbelite.ca', 'Other', 'Counts',
        )
        self.client.force_login(self.agent.user)
        self.lead_b = CrmContact.objects.create(
            agent=self.agent, name='Lead Beatrix', classification='lead',
            pipeline_status='active', database_level='B', role_tags=['lawyer'],
        )
        self.customer_a = CrmContact.objects.create(
            agent=self.agent, name='Customer Alex', classification='customer',
            pipeline_status='active', database_level='A', role_tags=['lawyer'],
        )
        self.lead_c = CrmContact.objects.create(
            agent=self.agent, name='Lead Charlie', classification='lead',
            pipeline_status='active', database_level='C',
        )
        self.voided = CrmContact.objects.create(
            agent=self.agent, name='Voided Customer B', classification='customer',
            pipeline_status='active', database_level='B',
            voided_at=timezone.now(),
        )
        self.archived = CrmContact.objects.create(
            agent=self.agent, name='Archived Lead B', classification='lead',
            pipeline_status='active', database_level='B',
            voided_at=timezone.now(), archived_at=timezone.now(),
        )
        self.other_contact = CrmContact.objects.create(
            agent=self.other, name='Other Customer B', classification='customer',
            pipeline_status='active', database_level='B', role_tags=['lawyer'],
        )
        self.linked_legacy = Lead.objects.create(
            agent=self.agent, name='Lead Beatrix Historical', status='active',
            crm_contact=self.lead_b,
        )

    def _assert_link_counts_match_results(self, page):
        for link in (
            page.context['classification_filter_links']
            + page.context['level_filter_links']
        ):
            target = self.client.get(link['url'])
            self.assertEqual(
                target.context['filtered_contact_count'], link['count'], link['url'],
            )
        all_contacts = self.client.get(page.context['all_classification_url'])
        self.assertEqual(
            all_contacts.context['filtered_contact_count'],
            page.context['contact_total_count'],
        )
        all_labels = self.client.get(page.context['all_level_url'])
        self.assertEqual(
            all_labels.context['filtered_contact_count'],
            page.context['all_labels_count'],
        )

    def test_filter_counts_match_filtered_results_for_combinations(self):
        for url in (
            '/crm/contacts/',
            '/crm/contacts/?classification=customer',
            '/crm/contacts/?classification=lead&level=B',
            '/crm/contacts/?q=Lead&classification=lead',
            '/crm/contacts/?q=Customer&level=A',
            '/crm/contacts/?tag=lawyer&classification=lead',
            '/crm/contacts/?tag=lawyer&level=B',
            '/crm/contacts/?q=lead&classification=lead&level=B&tag=lawyer',
        ):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200)
            self._assert_link_counts_match_results(page)

        all_page = self.client.get('/crm/contacts/')
        self.assertEqual(all_page.context['filtered_contact_count'], 3)
        self.assertEqual(
            {contact.pk for contact in all_page.context['contacts']},
            {self.lead_b.pk, self.customer_a.pk, self.lead_c.pk},
        )
        self.assertNotIn(
            self.voided.pk, [contact.pk for contact in all_page.context['contacts']],
        )
        self.assertNotContains(all_page, 'Archived Lead B')
        self.assertNotContains(all_page, 'Other Customer B')
        self.assertNotContains(all_page, 'Lead Beatrix Historical')

    def test_active_filters_can_be_cleared_individually_and_show_match_counts(self):
        url = (
            '/crm/contacts/?q=lead&classification=lead&level=B'
            '&tag=lawyer&sort=name'
        )
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Active filters:')
        self.assertContains(page, 'Search: lead')
        self.assertContains(page, 'CRM Status: Lead')
        self.assertContains(page, 'Label B')
        self.assertContains(page, 'Role tag: Lawyer')
        self.assertEqual(
            parse_qs(urlparse(page.context['all_classification_url']).query), {
                'q': ['lead'], 'level': ['B'], 'tag': ['lawyer'], 'sort': ['name'],
            },
        )
        self.assertEqual(
            parse_qs(urlparse(page.context['all_level_url']).query), {
                'q': ['lead'], 'classification': ['lead'],
                'tag': ['lawyer'], 'sort': ['name'],
            },
        )
        self.assertEqual(
            parse_qs(urlparse(page.context['clear_q_url']).query), {
                'classification': ['lead'], 'level': ['B'],
                'tag': ['lawyer'], 'sort': ['name'],
            },
        )
        self.assertEqual(
            parse_qs(urlparse(page.context['clear_tag_url']).query), {
                'q': ['lead'], 'classification': ['lead'],
                'level': ['B'], 'sort': ['name'],
            },
        )
        self.assertEqual(page.context['clear_filters_url'], '/crm/contacts/')
        self.assertEqual(page.context['filtered_contact_count'], 1)
        self.assertContains(page, 'Lead Beatrix')

    def test_counts_refresh_after_status_and_label_changes(self):
        response = self.client.post(
            f'/crm/contacts/{self.lead_b.pk}/status/', {
                'classification': 'customer', 'database_level': 'D',
                'return_to': 'list',
            },
        )
        self.assertRedirects(response, f'/crm/contacts/{self.lead_b.pk}/?link=1')
        self.lead_b.refresh_from_db()
        self.assertEqual(self.lead_b.classification, 'customer')
        self.assertEqual(self.lead_b.database_level, 'D')

        old_filter = self.client.get(
            '/crm/contacts/?classification=lead&level=B',
        )
        self.assertEqual(old_filter.context['filtered_contact_count'], 0)
        self.assertEqual(old_filter.context['lifecycle_counts']['lead'], 0)
        self.assertEqual(old_filter.context['level_counts']['B'], 0)
        self.assertNotContains(old_filter, 'Lead Beatrix')
        self._assert_link_counts_match_results(old_filter)

        new_filter = self.client.get(
            '/crm/contacts/?classification=customer&level=D',
        )
        self.assertEqual(new_filter.context['filtered_contact_count'], 1)
        self.assertContains(new_filter, 'Lead Beatrix')
        self.assertEqual(new_filter.context['level_counts']['D'], 1)
        self._assert_link_counts_match_results(new_filter)

        old_b = self.client.get('/crm/contacts/?classification=lead&level=B')
        self.assertNotContains(old_b, 'Lead Beatrix')

    def test_voided_and_linked_lead_rows_do_not_inflate_counts(self):
        page = self.client.get('/crm/contacts/?classification=lead')
        self.assertEqual(page.context['filtered_contact_count'], 2)
        self.assertEqual(page.context['lifecycle_counts']['lead'], 2)
        self.assertContains(page, 'Lead Beatrix')
        self.assertContains(page, 'Lead Charlie')
        # Voided records stay in their separate read-only section, never in active counts.
        self.assertContains(page, 'Voided Customer B', count=1)
        self.assertNotContains(page, 'Lead Beatrix Historical')

    def test_next_follow_up_map_uses_fixed_queries(self):
        non_lead = self.customer_a
        self.customer_a.classification = 'database'
        self.customer_a.save(update_fields=['classification', 'updated_at'])
        with self.assertNumQueries(1):
            next_follow_up_map([non_lead])
        lead_contacts = [self.lead_b, self.lead_c]
        with self.assertNumQueries(2):
            next_follow_up_map(lead_contacts)


class ReportedFilterCountScenarioTests(TestCase):
    def setUp(self):
        self.agent = create_agent(
            'reported.filter@cbelite.ca', 'Reported', 'Filter',
        )
        self.client.force_login(self.agent.user)
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Moving Person', classification='customer',
            pipeline_status='active', database_level='B',
        )

    def test_customer_to_lead_updates_status_and_label_filter_counts(self):
        self.client.post(f'/crm/contacts/{self.contact.pk}/status/', {
            'classification': 'lead',
        })
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.database_level, 'B')

        customer_page = self.client.get('/crm/contacts/?classification=customer')
        self.assertEqual(customer_page.context['filtered_contact_count'], 0)
        self.assertContains(customer_page, '0 contacts found')
        self.assertEqual(customer_page.context['lifecycle_counts']['customer'], 0)
        self.assertEqual(customer_page.context['lifecycle_counts']['lead'], 1)
        # Label B count now reflects the active Customer status filter.
        self.assertEqual(customer_page.context['level_counts']['B'], 0)
        self.assertContains(customer_page, 'Label B (0)')
        level_b = next(
            link for link in customer_page.context['level_filter_links']
            if link['value'] == 'B'
        )
        self.assertEqual(level_b['count'], 0)
        self.assertEqual(
            parse_qs(urlparse(level_b['url']).query)['classification'],
            ['customer'],
        )
        combined = self.client.get(level_b['url'])
        self.assertEqual(combined.context['filtered_contact_count'], 0)

        cleared = self.client.get(customer_page.context['all_level_url'])
        # all_level_url clears the label but keeps Customer, still 0.
        self.assertEqual(cleared.context['filtered_contact_count'], 0)
        clear_status = self.client.get(
            customer_page.context['all_classification_url'],
        )
        self.assertEqual(clear_status.context['filtered_contact_count'], 1)
        self.assertContains(clear_status, 'Moving Person')

        lead_b = self.client.get('/crm/contacts/?classification=lead&level=B')
        self.assertEqual(lead_b.context['filtered_contact_count'], 1)
        self.assertEqual(lead_b.context['level_counts']['B'], 1)
        self.assertContains(lead_b, 'Moving Person')


class ContactSpecificFollowupSchedulingTests(TestCase):
    def setUp(self):
        self.admin = None
        self.agent = create_agent(
            'schedule.focused@cbelite.ca', 'Schedule', 'Focused',
        )
        self.other = create_agent(
            'schedule.focused.other@cbelite.ca', 'Other', 'Agent',
        )
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Focused Schedule Person',
            email='focused@example.ca', classification='lead',
            pipeline_status='active', database_level='B',
        )
        self.other_contact = CrmContact.objects.create(
            agent=self.other, name='Other Schedule Secret',
            classification='customer',
        )
        self.other_lead = Lead.objects.create(
            agent=self.other, name='Other Secret Lead', status='active',
        )
        self.other_file = create_file(
            self.other, '90 Other Schedule Road', status='pending',
            review_status='draft', created_by=self.other.user,
        )

    def test_profile_uses_focused_form_without_lead_or_file_selectors(self):
        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        followup_url = f'/crm/contacts/{self.contact.pk}/follow-up/add/'
        self.assertContains(profile, followup_url)
        page = self.client.get(followup_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Focused Schedule Person')
        self.assertContains(page, 'name="subject"')
        self.assertContains(page, 'name="kind"')
        self.assertContains(page, 'name="due_date"')
        self.assertContains(page, 'name="notes"')
        self.assertNotContains(page, 'name="lead"')
        self.assertNotContains(page, 'name="file"')
        self.assertNotContains(page, 'name="crm_contact"')
        self.assertContains(page, f'href="/crm/contacts/{self.contact.pk}/"')

        # Old contact-first URL also uses the focused form; general form keeps its fields.
        legacy_contact_url = self.client.get(
            f'/crm/activities/add/?crm_contact={self.contact.pk}',
        )
        self.assertEqual(legacy_contact_url.status_code, 200)
        self.assertNotContains(legacy_contact_url, 'name="lead"')
        self.assertNotContains(legacy_contact_url, 'name="file"')
        general = self.client.get('/crm/activities/add/')
        self.assertEqual(general.status_code, 200)
        self.assertContains(general, 'name="lead"')
        self.assertContains(general, 'name="file"')
        self.assertContains(general, 'name="crm_contact"')

    def test_focused_scheduling_ignores_forged_associations_and_preserves_history(self):
        own_file = create_file(
            self.agent, '91 Own History Road', status='pending',
            review_status='draft', created_by=self.agent.user,
            primary_crm_contact=self.contact, primary_crm_contact_role='buyer',
        )
        legacy_lead = Lead.objects.create(
            agent=self.agent, name='Own Linked Legacy Lead', status='active',
            crm_contact=self.contact,
        )
        existing = CrmActivity.objects.create(
            agent=self.agent, crm_contact=self.contact, lead=legacy_lead,
            file=own_file, kind='call', subject='Existing history activity',
        )
        due = self.today + timedelta(days=3)
        response = self.client.post(
            f'/crm/contacts/{self.contact.pk}/follow-up/add/', {
                'kind': 'meeting',
                'subject': 'Focused follow-up',
                'due_date': due.isoformat(),
                'notes': 'Keep it focused',
                'lead': self.other_lead.pk,
                'file': self.other_file.pk,
                'crm_contact': self.other_contact.pk,
                'completed_on': self.today.isoformat(),
                'is_referral': 'on',
            },
        )
        self.assertRedirects(response, f'/crm/contacts/{self.contact.pk}/')
        activity = CrmActivity.objects.get(subject='Focused follow-up')
        self.assertEqual(activity.agent, self.agent)
        self.assertEqual(activity.crm_contact, self.contact)
        self.assertIsNone(activity.lead_id)
        self.assertIsNone(activity.file_id)
        self.assertIsNone(activity.contact_id)
        self.assertIsNone(activity.completed_on)
        self.assertFalse(activity.is_referral)
        self.assertEqual(activity.due_date, due)
        self.assertTrue(AuditLog.objects.filter(
            action='CRM activity created', object_id=str(activity.pk),
        ).exists())
        audit = AuditLog.objects.filter(
            action='CRM activity created', object_id=str(activity.pk),
        ).latest('pk')
        self.assertNotIn('Focused follow-up', audit.summary)
        self.assertNotIn('Keep it focused', audit.summary)

        existing.refresh_from_db()
        self.assertEqual(existing.crm_contact_id, self.contact.pk)
        self.assertEqual(existing.lead_id, legacy_lead.pk)
        self.assertEqual(existing.file_id, own_file.pk)
        self.assertEqual(existing.subject, 'Existing history activity')

        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertContains(profile, 'Focused follow-up')
        self.assertEqual(profile.context['next_follow_up_date'], due)

    def test_ownership_voided_restrictions_and_validation(self):
        other_url = f'/crm/contacts/{self.other_contact.pk}/follow-up/add/'
        self.assertEqual(self.client.get(other_url).status_code, 404)
        self.assertEqual(self.client.post(other_url, {
            'kind': 'call', 'subject': 'Hack', 'due_date': self.today.isoformat(),
        }).status_code, 404)
        self.assertFalse(CrmActivity.objects.filter(subject='Hack').exists())
        self.assertEqual(
            self.client.get(
                f'/crm/activities/add/?crm_contact={self.other_contact.pk}',
            ).status_code,
            404,
        )

        invalid = self.client.post(
            f'/crm/contacts/{self.contact.pk}/follow-up/add/', {
                'kind': 'call', 'subject': 'Past follow-up',
                'due_date': (self.today - timedelta(days=1)).isoformat(),
                'notes': '',
            },
        )
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, 'Choose today or a future date')
        missing = self.client.post(
            f'/crm/contacts/{self.contact.pk}/follow-up/add/', {
                'kind': 'call', 'subject': 'No due date',
                'due_date': '', 'notes': '',
            },
        )
        self.assertEqual(missing.status_code, 200)
        self.assertContains(missing, 'This field is required')
        self.assertFalse(CrmActivity.objects.filter(
            subject__in=['Past follow-up', 'No due date'],
        ).exists())

        voidable = CrmContact.objects.create(
            agent=self.agent, name='Voidable Followup Contact',
            classification='database',
        )
        CrmContact.objects.filter(pk=voidable.pk).update(voided_at=timezone.now())
        voidable.refresh_from_db()
        self.assertIsNotNone(voidable.voided_at)
        blocked = self.client.get(
            f'/crm/contacts/{voidable.pk}/follow-up/add/', follow=True,
        )
        self.assertEqual(
            blocked.redirect_chain[-1][0],
            f'/crm/contacts/{voidable.pk}/',
        )
        self.assertContains(blocked, 'voided Contact is read-only')
        blocked_post = self.client.post(
            f'/crm/contacts/{voidable.pk}/follow-up/add/', {
                'kind': 'call', 'subject': 'Void follow-up',
                'due_date': self.today.isoformat(),
            }, follow=True,
        )
        self.assertEqual(
            blocked_post.redirect_chain[-1][0],
            f'/crm/contacts/{voidable.pk}/',
        )
        self.assertContains(blocked_post, 'voided Contact is read-only')
        self.assertFalse(CrmActivity.objects.filter(subject='Void follow-up').exists())
