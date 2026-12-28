"""CRM dashboard, contact-list quick editing and filtering regression tests."""
from datetime import timedelta

from django.test import Client, TestCase
from django.utils import timezone

from core.models import AuditLog
from crm.models import (
    ContactRecurrenceRule, CrmActivity, CrmContact, Lead,
)
from crm.services import contact_dashboard_counts
from tests.helpers import create_admin, create_agent, create_file


class CrmDashboardLayoutTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('dashboard.ui@cbelite.ca', 'Dash', 'Agent')
        self.other = create_agent('dashboard.other@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Dashboard Contact',
            classification='database', pipeline_status='active',
            database_level='A', notes='Private note',
        )
        self.lead = CrmContact.objects.create(
            agent=self.agent, name='Dashboard Lead',
            classification='lead', pipeline_status='active',
            database_level='B',
        )
        self.customer = CrmContact.objects.create(
            agent=self.agent, name='Dashboard Customer',
            classification='customer', pipeline_status='pending',
            database_level='',
        )
        self.closed = CrmContact.objects.create(
            agent=self.agent, name='Dashboard Closed',
            classification='closed', pipeline_status='closed',
        )
        self.cancelled = CrmContact.objects.create(
            agent=self.agent, name='Dashboard Cancelled',
            classification='cancelled', pipeline_status='cancelled',
        )
        # Voided and archived records must never appear in normal counts.
        self.voided = CrmContact.objects.create(
            agent=self.agent, name='Dashboard Voided',
            classification='database', pipeline_status='active',
            database_level='A', voided_at=timezone.now(),
        )
        self.archived = CrmContact.objects.create(
            agent=self.agent, name='Dashboard Archived',
            classification='database', pipeline_status='active',
            voided_at=timezone.now(), archived_at=timezone.now(),
        )
        CrmContact.objects.create(
            agent=self.other, name='Other Dashboard Secret',
            classification='lead', pipeline_status='active',
        )

    def test_dashboard_has_three_non_duplicated_sections_and_correct_counts(self):
        home = self.client.get('/crm/')
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, 'My CRM')
        self.assertContains(home, 'CRM Status')
        self.assertContains(home, 'A–D Labels')
        self.assertNotContains(home, 'My CRM pipeline')
        self.assertNotContains(home, 'Relationship Stage')
        self.assertNotContains(home, 'Pipeline Status')
        self.assertNotContains(home, '?pipeline=')
        self.assertNotContains(home, 'Active Contacts')
        self.assertNotContains(home, 'Active contacts')
        self.assertNotContains(home, 'mapping review needed')
        self.assertNotContains(home, 'Other Dashboard Secret')
        self.assertEqual(home.context['contact_total_count'], 5)
        # The saved CRM Status is the existing classification value; historical
        # Active/Pending pipeline data is preserved internally, not displayed.
        self.assertEqual(self.customer.pipeline_status, 'pending')
        self.assertContains(home, 'aria-label="All Contacts: 5 contacts"')
        self.assertContains(home, 'Closed This Year')
        self.assertNotContains(home, 'aria-label="Contact: 1 contact"')
        self.assertContains(home, 'aria-label="Lead: 1 contact"')
        self.assertContains(home, 'aria-label="Customer: 1 contact"')
        self.assertNotContains(home, 'aria-label="Closed: 1 contact"')
        self.assertNotContains(home, 'aria-label="Cancelled: 1 contact"')
        self.assertNotContains(home, 'aria-label="Pipeline')
        self.assertContains(home, 'aria-label="Label A: 1 contact"')
        self.assertContains(home, 'aria-label="Label B: 1 contact"')
        self.assertContains(home, 'aria-label="Label C: 0 contacts"')
        self.assertContains(home, 'aria-label="Label D: 0 contacts"')

    def test_dashboard_links_open_matching_filtered_contact_lists(self):
        for classification, name in (
            ('database', 'Dashboard Contact'),
            ('lead', 'Dashboard Lead'),
            ('customer', 'Dashboard Customer'),
            ('closed', 'Dashboard Closed'),
            ('cancelled', 'Dashboard Cancelled'),
        ):
            filtered = self.client.get(
                f'/crm/contacts/?classification={classification}',
            )
            self.assertContains(filtered, name)
            self.assertEqual(filtered.context['filtered_contact_count'], 1)
            self.assertNotContains(filtered, 'name="pipeline"')
            self.assertNotContains(filtered, 'Pipeline Status')
            for other_name in (
                'Dashboard Contact', 'Dashboard Lead', 'Dashboard Customer',
                'Dashboard Closed', 'Dashboard Cancelled',
            ):
                if other_name != name:
                    self.assertNotContains(filtered, other_name)

        labels = self.client.get('/crm/contacts/?level=A')
        self.assertContains(labels, 'Dashboard Contact')
        self.assertEqual(labels.context['filtered_contact_count'], 1)
        self.assertNotIn(
            self.voided.pk, [contact.pk for contact in labels.context['contacts']],
        )

        all_contacts = self.client.get('/crm/contacts/')
        self.assertEqual(all_contacts.context['filtered_contact_count'], 5)
        visible_pks = [contact.pk for contact in all_contacts.context['contacts']]
        self.assertNotIn(self.voided.pk, visible_pks)
        self.assertNotIn(self.archived.pk, visible_pks)

    def test_dashboard_counts_are_one_aggregate_query(self):
        with self.assertNumQueries(1):
            counts = contact_dashboard_counts(self.agent)
        self.assertEqual(counts['total'], 5)
        self.assertEqual(counts['classification']['database'], 1)
        # Internal compatibility counts remain available without invented mapping.
        self.assertEqual(counts['pipeline']['active'], 2)
        self.assertEqual(counts['pipeline']['pending'], 1)


class CrmContactQuickEditTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('quickedit@cbelite.ca', 'Quick', 'Edit')
        self.other = create_agent('quickedit.other@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Quick Edit Contact',
            email='quick@example.ca', phone='204-555-0190',
            address='12 Quick Road', birthday=self.today.replace(year=1985),
            classification='lead', pipeline_status='active',
            database_level='B', notes='Keep private notes',
            next_follow_up_date=self.today + timedelta(days=5),
            role_tags=['lawyer'],
        )
        self.rule = ContactRecurrenceRule.objects.create(
            contact=self.contact, agent=self.agent, interval_value=2,
            interval_unit='weeks', next_due_date=self.today + timedelta(days=5),
        )
        self.activity = CrmActivity.objects.create(
            agent=self.agent, crm_contact=self.contact, kind='call',
            subject='Existing activity',
        )
        self.file = create_file(
            self.agent, '12 Quick File Road', status='pending',
            review_status='draft', created_by=self.agent.user,
            primary_crm_contact=self.contact, primary_crm_contact_role='buyer',
        )

    def test_contact_list_shows_clean_columns_actions_and_quick_edit_dialog(self):
        page = self.client.get('/crm/contacts/')
        self.assertEqual(page.status_code, 200)
        for heading in (
            'Contact Name', 'Phone / Email', 'CRM Status',
            'A–D Label', 'Last Contacted', 'Next Follow-up', 'Actions',
        ):
            self.assertContains(page, heading)
        self.assertNotContains(page, 'Relationship Stage')
        self.assertNotContains(page, 'Pipeline Status')
        self.assertNotContains(page, 'name="pipeline"')
        self.assertNotContains(page, 'pipeline_status')
        self.assertNotContains(page, f'id="stage-{self.contact.pk}"')
        self.assertContains(page, f'data-open-dialog="contact-actions-{self.contact.pk}"')
        self.assertContains(page, 'Change CRM Status')
        self.assertContains(page, f'for="quick-status-{self.contact.pk}"')
        self.assertContains(page, f'id="quick-status-{self.contact.pk}"')
        self.assertContains(page, f'for="quick-label-{self.contact.pk}"')
        self.assertContains(page, f'id="quick-label-{self.contact.pk}"')
        self.assertContains(page, 'tabindex="0"')
        self.assertNotContains(page, 'Change Relationship Stage')
        self.assertNotContains(page, 'Change Pipeline Status')
        self.assertContains(page, 'Change A–D Label')
        self.assertContains(page, 'Save changes')
        self.assertContains(page, 'Log Activity')
        self.assertContains(page, 'View Contact')
        self.assertContains(page, 'Edit Contact')
        self.assertContains(page, 'Schedule Follow-up')
        self.assertContains(page, 'Delete Contact')
        self.assertContains(page, 'md:hidden')
        self.assertContains(page, 'CRM Status: Lead')
        self.assertNotContains(page, 'Create File')
        self.assertContains(page, 'data-row-href="/crm/contacts/')

    def test_quick_edit_label_changes_only_label_and_preserves_filters(self):
        target = '/crm/contacts/?classification=lead&level=C&sort=recent&page=1'
        response = self.client.post(
            f'/crm/contacts/{self.contact.pk}/status/', {
                'classification': 'lead',
                'database_level': 'C',
                'return_to': 'list',
                'next': target,
            },
        )
        self.assertRedirects(response, target)
        self.contact.refresh_from_db()
        self.file.refresh_from_db()
        self.activity.refresh_from_db()
        self.rule.refresh_from_db()
        self.assertEqual(self.contact.database_level, 'C')
        self.assertEqual(self.contact.classification, 'lead')
        self.assertEqual(self.contact.pipeline_status, 'active')
        self.assertEqual(self.contact.notes, 'Keep private notes')
        self.assertEqual(self.contact.email, 'quick@example.ca')
        self.assertEqual(self.contact.phone, '204-555-0190')
        self.assertEqual(self.contact.role_tags, ['lawyer'])
        self.assertEqual(self.file.primary_crm_contact_id, self.contact.pk)
        self.assertEqual(self.file.status, 'pending')
        self.assertEqual(self.activity.crm_contact_id, self.contact.pk)
        self.assertTrue(self.rule.active)
        self.assertTrue(AuditLog.objects.filter(
            action='CRM contact label changed', object_id=str(self.contact.pk),
        ).exists())
        self.assertFalse(AuditLog.objects.filter(
            action='CRM contact status changed', object_id=str(self.contact.pk),
        ).exists())

        filtered = self.client.get(target)
        self.assertContains(filtered, 'Quick Edit Contact')
        self.assertEqual(filtered.context['filtered_contact_count'], 1)

        # Label can be cleared without touching anything else.
        clear = self.client.post(
            f'/crm/contacts/{self.contact.pk}/status/', {
                'database_level': '',
                'return_to': 'list',
                'next': '/crm/contacts/',
            },
        )
        self.assertRedirects(clear, '/crm/contacts/')
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.database_level, '')
        self.assertEqual(self.contact.classification, 'lead')
        self.assertEqual(self.contact.pipeline_status, 'active')

    def test_quick_edit_status_uses_unified_lifecycle_and_keeps_label(self):
        # Only CRM Status is posted: Closed also closes the internal legacy pipeline.
        response = self.client.post(f'/crm/contacts/{self.contact.pk}/status/', {
            'classification': 'closed', 'return_to': 'list',
            'next': '/crm/contacts/?sort=name',
        })
        self.assertRedirects(response, f'/crm/contacts/{self.contact.pk}/?link=1')
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.classification, 'closed')
        self.assertEqual(self.contact.pipeline_status, 'closed')
        self.assertEqual(self.contact.database_level, 'B')
        self.assertEqual(self.contact.notes, 'Keep private notes')

        # Reopening through CRM Status uses the existing sync rule (Customer / Active).
        reopened = self.client.post(f'/crm/contacts/{self.contact.pk}/status/', {
            'classification': 'customer', 'return_to': 'list',
        }, follow=True)
        self.assertContains(reopened, 'CRM Status: Customer')
        self.assertNotContains(reopened, 'Pipeline:')
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.classification, 'customer')
        self.assertEqual(self.contact.pipeline_status, 'active')
        self.assertEqual(self.contact.database_level, 'B')

        # Cancelling via the one CRM Status cancels both internal fields.
        self.client.post(f'/crm/contacts/{self.contact.pk}/status/', {
            'classification': 'cancelled',
        })
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.classification, 'cancelled')
        self.assertEqual(self.contact.pipeline_status, 'cancelled')
        self.assertEqual(self.contact.database_level, 'B')

    def test_historical_pending_pipeline_is_preserved_without_changing_crm_status(self):
        legacy_pending = CrmContact.objects.create(
            agent=self.agent, name='Historical Pending Person',
            classification='lead', pipeline_status='pending',
            database_level='C', notes='Keep historical data',
        )
        page = self.client.get('/crm/contacts/?classification=lead')
        self.assertContains(page, 'Historical Pending Person')
        self.assertContains(page, 'CRM Status: Lead')
        self.assertNotContains(page, 'Pipeline Status')
        self.assertEqual(
            page.context['contacts'].get(pk=legacy_pending.pk).pipeline_status,
            'pending',
        )
        response = self.client.post(
            f'/crm/contacts/{legacy_pending.pk}/status/', {
                'classification': 'customer', 'return_to': 'list',
            },
        )
        self.assertRedirects(response, f'/crm/contacts/{legacy_pending.pk}/?link=1')
        legacy_pending.refresh_from_db()
        self.assertEqual(legacy_pending.classification, 'customer')
        self.assertEqual(legacy_pending.pipeline_status, 'pending')
        self.assertEqual(legacy_pending.database_level, 'C')
        self.assertEqual(legacy_pending.notes, 'Keep historical data')

    def test_pipeline_only_post_is_not_a_second_agent_status_control(self):
        response = self.client.post(
            f'/crm/contacts/{self.contact.pk}/status/', {
                'pipeline_status': 'cancelled',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.classification, 'lead')
        self.assertEqual(self.contact.pipeline_status, 'active')
        self.assertEqual(self.contact.database_level, 'B')

    def test_other_agent_cannot_quick_edit_or_change_label(self):
        self.client.force_login(self.other.user)
        response = self.client.post(f'/crm/contacts/{self.contact.pk}/status/', {
            'database_level': 'D', 'return_to': 'list',
        })
        self.assertEqual(response.status_code, 404)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.database_level, 'B')


class CrmFilteringPaginationTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('filters.ui@cbelite.ca', 'Filter', 'Agent')
        self.other = create_agent('filters.other@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)
        self.matching = CrmContact.objects.create(
            agent=self.agent, name='Alice Matching', email='alice@example.ca',
            phone='204-555-0111', classification='lead',
            pipeline_status='active', database_level='A',
            role_tags=['lawyer'],
        )
        self.wrong_stage = CrmContact.objects.create(
            agent=self.agent, name='Alice Wrong Stage',
            classification='customer', pipeline_status='active',
            database_level='A', role_tags=['lawyer'],
        )
        self.wrong_pipeline = CrmContact.objects.create(
            agent=self.agent, name='Alice Pending',
            classification='lead', pipeline_status='pending',
            database_level='A', role_tags=['lawyer'],
        )
        self.wrong_label = CrmContact.objects.create(
            agent=self.agent, name='Alice Label B',
            classification='lead', pipeline_status='active',
            database_level='B', role_tags=['lawyer'],
        )
        self.wrong_tag = CrmContact.objects.create(
            agent=self.agent, name='Alice No Tag',
            classification='lead', pipeline_status='active',
            database_level='A',
        )
        CrmContact.objects.create(
            agent=self.other, name='Alice Other Agent',
            classification='lead', pipeline_status='active',
            database_level='A', role_tags=['lawyer'],
        )

    def _create_many_contacts(self, count=27):
        for index in range(count):
            CrmContact.objects.create(
                agent=self.agent, name=f'Paged Lead {index:02d}',
                email=f'paged{index}@example.ca',
                classification='lead', pipeline_status='active',
                database_level='C',
            )

    def test_combined_search_and_filters_return_exact_records(self):
        page = self.client.get(
            '/crm/contacts/?q=alice&classification=lead&level=A&tag=lawyer',
        )
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Alice Matching')
        # Historical pipeline Pending does not create a separate visible status;
        # this person is a Lead and matches the Lead filter.
        self.assertContains(page, 'Alice Pending')
        for excluded in (
            'Alice Wrong Stage', 'Alice Label B',
            'Alice No Tag', 'Alice Other Agent',
        ):
            self.assertNotContains(page, excluded)
        self.assertEqual(page.context['filtered_contact_count'], 2)
        self.assertContains(page, 'Clear Filters')
        self.assertContains(page, 'aria-current="page"')
        self.assertNotContains(page, 'name="pipeline"')

    def test_search_matches_name_phone_and_email(self):
        for query in ('Alice Matching', 'alice@example.ca', '204-555-0111'):
            page = self.client.get(f'/crm/contacts/?q={query}')
            self.assertContains(page, 'Alice Matching')

    def test_pagination_and_sort_preserve_active_filters(self):
        self._create_many_contacts(27)
        url = '/crm/contacts/?classification=lead&sort=name'
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.context['page_obj'].number, 1)
        self.assertEqual(len(first.context['page_obj'].object_list), 25)
        self.assertEqual(first.context['page_obj'].paginator.count, 31)
        self.assertContains(first, 'classification=lead')
        self.assertNotContains(first, 'pipeline=')
        self.assertContains(first, 'sort=name')
        self.assertContains(first, 'page=2')

        self.assertContains(first, 'Alice Matching')
        second = self.client.get(f'{url}&page=2')
        self.assertEqual(second.context['page_obj'].number, 2)
        self.assertEqual(len(second.context['page_obj'].object_list), 6)
        self.assertContains(second, '<option value="lead" selected>')
        self.assertContains(second, 'Paged Lead 26')
        self.assertNotContains(second, 'Alice Wrong Stage')


class ContactFollowupActionTests(TestCase):
    def setUp(self):
        self.agent = create_agent('followup.actions@cbelite.ca', 'Follow', 'Action')
        self.other = create_agent('followup.other@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Scheduled Followup Person',
            classification='customer', pipeline_status='active',
            database_level='A',
        )

    def test_schedule_postpone_complete_and_reopen_followup(self):
        due = self.today + timedelta(days=3)
        response = self.client.post(f'/crm/activities/add/?crm_contact={self.contact.pk}', {
            'lead': '', 'kind': 'task', 'subject': 'Call about listing',
            'due_date': due.isoformat(), 'completed_on': '',
            'crm_contact': self.contact.pk, 'file': '', 'notes': 'Call later',
        })
        self.assertRedirects(response, f'/crm/contacts/{self.contact.pk}/')
        activity = CrmActivity.objects.get(subject='Call about listing')
        self.assertEqual(activity.crm_contact_id, self.contact.pk)
        self.assertEqual(activity.due_date, due)
        self.assertIsNone(activity.completed_on)

        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertContains(profile, 'Call about listing')
        self.assertContains(profile, 'Complete')
        self.assertContains(profile, 'Postpone')
        self.assertContains(profile, f'/crm/activities/{activity.pk}/postpone/')
        home = self.client.get('/crm/')
        self.assertIn(activity.pk, [item.pk for item in home.context['upcoming']])

        new_due = self.today + timedelta(days=6)
        postponed = self.client.post(
            f'/crm/activities/{activity.pk}/postpone/', {
                'due_date': new_due.isoformat(),
                'next': f'/crm/contacts/{self.contact.pk}/',
            },
        )
        self.assertRedirects(postponed, f'/crm/contacts/{self.contact.pk}/')
        activity.refresh_from_db()
        self.assertEqual(activity.due_date, new_due)
        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertContains(profile, new_due.strftime('%b') + f' {new_due.day}, {new_due.year}')

        completed = self.client.post(
            f'/crm/activities/{activity.pk}/complete/', {
                'next': f'/crm/contacts/{self.contact.pk}/',
            },
        )
        self.assertRedirects(completed, f'/crm/contacts/{self.contact.pk}/')
        activity.refresh_from_db()
        self.assertEqual(activity.completed_on, self.today)
        profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertContains(profile, 'Reopen')
        home = self.client.get('/crm/')
        self.assertNotIn(activity.pk, [item.pk for item in home.context['upcoming']])

        reopened = self.client.post(
            f'/crm/activities/{activity.pk}/reopen/', {
                'next': f'/crm/contacts/{self.contact.pk}/',
            },
        )
        self.assertRedirects(reopened, f'/crm/contacts/{self.contact.pk}/')
        activity.refresh_from_db()
        self.assertIsNone(activity.completed_on)

        past = self.client.post(
            f'/crm/activities/{activity.pk}/postpone/', {
                'due_date': (self.today - timedelta(days=1)).isoformat(),
                'next': f'/crm/contacts/{self.contact.pk}/',
            },
        )
        self.assertRedirects(past, f'/crm/contacts/{self.contact.pk}/')
        activity.refresh_from_db()
        self.assertEqual(activity.due_date, new_due)


class CrmDefaultAndTransitionTests(TestCase):
    def setUp(self):
        self.agent = create_agent('transitions.ui@cbelite.ca', 'Trans', 'Agent')
        self.other = create_agent('transitions.other@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()

    def contact_payload(self, **extra):
        payload = {
            'name': 'Transition Person', 'email': 'trans@example.ca',
            'phone': '204-555-0123', 'address': '14 Transition Road',
            'birthday': self.today.replace(year=1990),
            'house_anniversary': self.today.replace(year=2020),
            'marriage_anniversary': self.today.replace(year=2015),
            'classification': 'database',
            'database_level': '', 'source': 'personal', 'referred_by': '',
            'last_contacted_at': '', 'next_follow_up_date': '',
            'notes': 'Private transition note', 'role_tags': ['customer'],
        }
        payload.update(extra)
        return payload

    def test_add_contact_defaults_and_invalid_rerender_preserves_explicit_values(self):
        page = self.client.get('/crm/contacts/add/')
        self.assertEqual(page.context['form'].initial['classification'], 'database')
        self.assertEqual(page.context['form'].initial['database_level'], '')
        self.assertNotIn('pipeline_status', page.context['form'].fields)
        self.assertContains(page, 'value="database" selected')
        self.assertContains(page, 'CRM Status')
        self.assertContains(page, 'for="id_classification"')
        self.assertContains(page, 'Contact: in your database')
        self.assertNotContains(page, 'name="pipeline_status"')

        invalid = self.client.post('/crm/contacts/add/', self.contact_payload(
            name='', email='not-an-email', classification='lead',
            database_level='C',
        ))
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, 'value="lead" selected')
        self.assertContains(invalid, 'value="C" selected')
        self.assertNotContains(invalid, 'name="pipeline_status"')
        self.assertFalse(CrmContact.objects.filter(email='not-an-email').exists())

        # A legacy/hidden pipeline_status POST cannot create a second status.
        response = self.client.post('/crm/contacts/add/', self.contact_payload(
            name='One Status Person', email='one.status@example.ca',
            classification='lead', pipeline_status='pending',
        ))
        self.assertEqual(response.status_code, 302)
        created = CrmContact.objects.get(email='one.status@example.ca')
        self.assertEqual(created.classification, 'lead')
        self.assertEqual(created.pipeline_status, 'active')

    def test_contact_to_lead_to_customer_updates_same_record_everywhere(self):
        self.client.post('/crm/contacts/add/', self.contact_payload(
            name='Dhaval Lifecycle', email='dhaval.lifecycle@example.ca',
            database_level='B',
        ))
        contact = CrmContact.objects.get(email='dhaval.lifecycle@example.ca')
        contact_pk = contact.pk
        self.assertEqual(contact.classification, 'database')
        self.assertEqual(contact.database_level, 'B')
        self.assertEqual(contact.notes, 'Private transition note')
        for status, display in (('lead', 'Lead'), ('customer', 'Customer')):
            response = self.client.post(
                f'/crm/contacts/{contact_pk}/status/',
                {'classification': status}, follow=True,
            )
            self.assertRedirects(response, f'/crm/contacts/{contact_pk}/?link=1')
            self.assertContains(response, f'CRM Status: {display}')
            contact.refresh_from_db()
            self.assertEqual(contact.pk, contact_pk)
            self.assertEqual(contact.classification, status)
            self.assertEqual(contact.pipeline_status, 'active')
            self.assertEqual(contact.database_level, 'B')
            self.assertEqual(contact.notes, 'Private transition note')
            self.assertEqual(CrmContact.objects.filter(
                agent=self.agent, name='Dhaval Lifecycle',
            ).count(), 1)

            home = self.client.get('/crm/')
            expected_counts = {
                'database': 0, 'lead': 0, 'customer': 0, 'closed': 0, 'cancelled': 0,
            }
            expected_counts[status] = 1
            self.assertEqual(home.context['lifecycle_counts'], expected_counts)
            self.assertContains(
                home, f'aria-label="{display}: 1 contact"',
            )

            listing = self.client.get(f'/crm/contacts/?classification={status}')
            self.assertContains(listing, 'Dhaval Lifecycle')
            self.assertContains(listing, f'CRM Status: {display}')
            self.assertEqual(listing.context['filtered_contact_count'], 1)
        profile = self.client.get(f'/crm/contacts/{contact_pk}/')
        self.assertContains(profile, f'/my-files/add/?crm_contact={contact_pk}')
        self.assertContains(profile, 'CRM Status &amp; A–D Label')
        self.assertContains(profile, 'for="profile-status">CRM Status')
        self.assertContains(profile, 'name="classification"')
        self.assertNotContains(profile, 'name="pipeline_status"')
        self.assertNotContains(profile, 'Pipeline:')
        self.assertContains(profile, 'Label B')
        self.assertContains(profile, 'Void is separate')

    def test_stage_transitions_preserve_data_and_label(self):
        referrer = CrmContact.objects.create(
            agent=self.agent, name='Referrer', classification='database',
        )
        self.client.post('/crm/contacts/add/', self.contact_payload(
            referred_by=referrer.pk, classification='database',
        ))
        contact = CrmContact.objects.get(name='Transition Person')
        self.assertEqual(contact.classification, 'database')
        self.assertEqual(contact.pipeline_status, 'active')
        self.assertEqual(contact.database_level, '')
        self.client.post(f'/crm/contacts/{contact.pk}/edit/', self.contact_payload(
            database_level='B', referred_by=referrer.pk,
        ))
        contact.refresh_from_db()
        self.assertEqual(contact.database_level, 'B')
        file = create_file(
            self.agent, '14 Transition File Road', status='pending',
            review_status='draft', created_by=self.agent.user,
            primary_crm_contact=contact, primary_crm_contact_role='buyer',
        )
        activity = CrmActivity.objects.create(
            agent=self.agent, crm_contact=contact, kind='call',
            subject='Transition activity',
        )
        self.client.post(f'/crm/contacts/{contact.pk}/activity/', {
            'kind': 'note', 'subject': 'Logged note',
            'completed_on': self.today.isoformat(),
        })
        contact.refresh_from_db()
        contact_pk = contact.pk

        transitions = [
            ('lead', 'active'),
            ('customer', 'active'),
            ('closed', 'closed'),
        ]
        for stage, expected_pipeline in transitions:
            self.client.post(
                f'/crm/contacts/{contact.pk}/status/', {'classification': stage},
            )
            contact.refresh_from_db()
            self.assertEqual(contact.pk, contact_pk)
            self.assertEqual(contact.classification, stage)
            self.assertEqual(contact.pipeline_status, expected_pipeline)
            self.assertEqual(contact.database_level, 'B')
            self.assertEqual(contact.email, 'trans@example.ca')
            self.assertEqual(contact.phone, '204-555-0123')
            self.assertEqual(contact.address, '14 Transition Road')
            self.assertEqual(contact.notes, 'Private transition note')
            self.assertEqual(contact.referred_by, referrer)
            self.assertEqual(contact.birthday, self.today.replace(year=1990))
            self.assertEqual(contact.house_anniversary, self.today.replace(year=2020))
            self.assertEqual(contact.marriage_anniversary, self.today.replace(year=2015))
            self.assertEqual(file.primary_crm_contact_id, contact.pk)
            self.assertTrue(CrmActivity.objects.filter(pk=activity.pk, crm_contact=contact).exists())
            self.assertEqual(CrmContact.objects.filter(name='Transition Person').count(), 1)

        # Cancellation from the unified CRM Status keeps both linked fields in sync.
        response = self.client.post(
            f'/crm/contacts/{contact.pk}/status/', {'classification': 'cancelled'},
            follow=True,
        )
        self.assertContains(response, 'CRM Status: Cancelled')
        contact.refresh_from_db()
        self.assertEqual(contact.classification, 'cancelled')
        self.assertEqual(contact.pipeline_status, 'cancelled')
        self.assertEqual(contact.database_level, 'B')
        self.assertEqual(contact.pk, contact_pk)

    def test_contact_to_lead_to_customer_to_cancelled_paths(self):
        for start_stage in ('database', 'lead', 'customer'):
            contact = CrmContact.objects.create(
                agent=self.agent, name=f'Path {start_stage}',
                classification=start_stage, pipeline_status='active',
                database_level='A', notes='Keep',
            )
            self.client.post(
                f'/crm/contacts/{contact.pk}/status/', {'classification': 'cancelled'},
            )
            contact.refresh_from_db()
            self.assertEqual(contact.classification, 'cancelled')
            self.assertEqual(contact.pipeline_status, 'cancelled')
            self.assertEqual(contact.database_level, 'A')
            self.assertEqual(contact.notes, 'Keep')

    def test_voided_and_archived_contacts_stay_out_of_dashboard_counts(self):
        contact = CrmContact.objects.create(
            agent=self.agent, name='Dashboard Excluded',
            classification='database', pipeline_status='active',
            database_level='A',
        )
        CrmContact.objects.filter(pk=contact.pk).update(voided_at=timezone.now())
        self.assertEqual(contact_dashboard_counts(self.agent)['total'], 0)
        CrmContact.objects.filter(pk=contact.pk).update(archived_at=timezone.now())
        self.assertEqual(contact_dashboard_counts(self.agent)['total'], 0)
        page = self.client.get('/crm/contacts/')
        self.assertEqual(page.context['filtered_contact_count'], 0)
        self.assertEqual(page.context['voided_contact_count'], 0)
        self.assertContains(page, 'No matching contacts')
