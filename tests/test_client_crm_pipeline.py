"""Client video-note requirements: CRM pipeline, quick follow-up and Create File."""
from datetime import date, timedelta

from django.test import Client, TestCase
from django.utils import timezone

from contacts.models import Contact
from core.models import AuditLog
from crm.models import CrmActivity, CrmContact, Lead
from crm.services import (
    active_contact_count, contact_pipeline_counts, set_contact_status,
)
from tests.helpers import create_admin, create_agent, create_file


class CrmPipelineStatusTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('crm.pipeline@cbelite.ca', 'Crm', 'Agent')
        self.other = create_agent('crm.other@cbelite.ca', 'Other', 'Agent')
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Alice Buyer', email='alice@example.ca',
            phone='204-555-0111', classification='lead', database_level='B',
            role_tags=['customer'], notes='PRIVATE CRM NOTE',
        )
        self.client.force_login(self.agent.user)

    def test_stage_and_pipeline_stay_independent_and_sync_only_when_closed(self):
        # Changing only the relationship stage keeps an Active/Pending pipeline.
        response = self.client.post(
            f'/crm/contacts/{self.contact.pk}/status/', {'classification': 'customer'},
        )
        self.assertEqual(response.status_code, 302)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.classification, 'customer')
        self.assertEqual(self.contact.pipeline_status, 'active')
        self.assertEqual(self.contact.database_level, 'B')
        self.assertEqual(self.contact.role_tags, ['customer'])

        # Changing only the pipeline status leaves Customer in place.
        self.client.post(
            f'/crm/contacts/{self.contact.pk}/status/', {'pipeline_status': 'pending'},
        )
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.classification, 'customer')
        self.assertEqual(self.contact.pipeline_status, 'pending')

        # Closing either field closes both.
        self.client.post(
            f'/crm/contacts/{self.contact.pk}/status/', {'classification': 'closed'},
        )
        self.contact.refresh_from_db()
        self.assertEqual((self.contact.classification, self.contact.pipeline_status),
                         ('closed', 'closed'))

        # Reopening through the pipeline moves the relationship stage to Customer.
        self.client.post(
            f'/crm/contacts/{self.contact.pk}/status/', {'pipeline_status': 'active'},
        )
        self.contact.refresh_from_db()
        self.assertEqual((self.contact.classification, self.contact.pipeline_status),
                         ('customer', 'active'))

        # Cancelling either field cancels both, and changing stage away reopens.
        self.client.post(
            f'/crm/contacts/{self.contact.pk}/status/', {'pipeline_status': 'cancelled'},
        )
        self.contact.refresh_from_db()
        self.assertEqual((self.contact.classification, self.contact.pipeline_status),
                         ('cancelled', 'cancelled'))
        self.client.post(
            f'/crm/contacts/{self.contact.pk}/status/', {'classification': 'database'},
        )
        self.contact.refresh_from_db()
        self.assertEqual((self.contact.classification, self.contact.pipeline_status),
                         ('database', 'active'))

        # No duplicate contact is created by status changes.
        self.assertEqual(CrmContact.objects.filter(agent=self.agent).count(), 1)
        audits = AuditLog.objects.filter(
            action='CRM contact status changed', object_id=str(self.contact.pk),
        )
        self.assertGreaterEqual(audits.count(), 5)
        for audit in audits:
            self.assertNotIn('PRIVATE CRM NOTE', audit.summary)
            self.assertNotIn('Alice Buyer', audit.summary)

    def test_agent_has_single_crm_sidebar_entry_and_legacy_leads_stay_accessible(self):
        legacy = Lead.objects.create(
            agent=self.agent, name='Alice Buyer Legacy', email='alice@example.ca',
            status='active', crm_contact=self.contact, notes='Legacy private note',
        )
        home = self.client.get('/crm/')
        self.assertEqual(home.status_code, 200)
        # One primary CRM sidebar entry; standalone CRM Contacts item removed.
        self.assertContains(home, 'aria-label="CRM" title="CRM"')
        self.assertNotContains(home, 'aria-label="CRM Contacts"')
        self.assertContains(home, 'side-rail-link side-rail-link-active" aria-label="CRM"')
        # Contact-first actions/navigation and search/filter access remain clear.
        self.assertContains(home, 'Add Contact')
        self.assertContains(home, 'Search contacts')
        self.assertContains(home, '/crm/contacts/?pipeline=active')
        # Previous leads remain accessible without a second CRM workflow.
        self.assertNotContains(home, 'Legacy lead pipeline')
        self.assertNotContains(home, 'Add legacy lead')
        self.assertNotContains(home, 'href="/crm/leads/add/"')
        self.assertContains(home, 'Previous Leads')
        self.assertContains(home, 'Alice Buyer Legacy')

        # Existing legacy lead stays accessible to its owner and isn't duplicated/removed.
        lead_list = self.client.get('/crm/leads/')
        self.assertContains(lead_list, 'Alice Buyer Legacy')
        self.assertContains(lead_list, 'Add Contact')
        self.assertNotContains(lead_list, 'href="/crm/leads/add/"')
        detail = self.client.get(f'/crm/leads/{legacy.pk}/')
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Alice Buyer Legacy')
        self.assertEqual(Lead.objects.filter(agent=self.agent).count(), 1)
        self.assertEqual(CrmContact.objects.filter(agent=self.agent).count(), 1)

        # Contact page uses the same single active CRM sidebar entry.
        contacts_page = self.client.get('/crm/contacts/')
        self.assertContains(contacts_page, 'id="q"')
        self.assertContains(contacts_page, 'Search contacts')
        self.assertContains(contacts_page, 'side-rail-link side-rail-link-active" aria-label="CRM"')
        self.assertNotContains(contacts_page, 'aria-label="CRM Contacts"')

        # Another agent still cannot see the legacy lead or its contact.
        other_client = Client()
        other_client.force_login(self.other.user)
        self.assertEqual(other_client.get(f'/crm/leads/{legacy.pk}/').status_code, 404)
        self.assertEqual(other_client.get(f'/crm/contacts/{self.contact.pk}/').status_code, 404)

    def test_contact_edit_form_also_synchronizes_stage_and_pipeline(self):
        payload = {
            'name': 'Alice Buyer', 'email': 'alice@example.ca', 'phone': '204-555-0111',
            'address': '', 'birthday': '', 'house_anniversary': '',
            'marriage_anniversary': '', 'classification': 'customer',
            'pipeline_status': 'cancelled', 'database_level': 'B',
            'source': 'personal', 'referred_by': '',
            'last_contacted_at': '', 'next_follow_up_date': '', 'notes': '',
        }
        response = self.client.post(f'/crm/contacts/{self.contact.pk}/edit/', payload)
        self.assertRedirects(response, f'/crm/contacts/{self.contact.pk}/')
        self.contact.refresh_from_db()
        self.assertEqual((self.contact.classification, self.contact.pipeline_status),
                         ('cancelled', 'cancelled'))

    def test_dashboard_and_list_share_counts_and_active_count_does_not_double_count_leads(self):
        CrmContact.objects.create(
            agent=self.agent, name='Bob Database', classification='database',
            database_level='A', pipeline_status='active',
        )
        CrmContact.objects.create(
            agent=self.agent, name='Cara Pending', classification='lead',
            pipeline_status='pending',
        )
        CrmContact.objects.create(
            agent=self.agent, name='Dan Closed', classification='closed',
            pipeline_status='closed',
        )
        CrmContact.objects.create(
            agent=self.other, name='Other Agent Secret', pipeline_status='active',
        )
        # Legacy Lead linked to Alice does not add another active contact.
        legacy = Lead.objects.create(
            agent=self.agent, name='Alice Legacy Lead', status='active',
            crm_contact=self.contact, notes='PRIVATE LEAD',
        )
        self.assertTrue(legacy.lifecycle_mapping_flagged)

        home = self.client.get('/crm/')
        self.assertEqual(home.status_code, 200)
        self.assertEqual(home.context['active_contact_count'], 2)
        self.assertEqual(home.context['pipeline_counts']['active'], 2)
        self.assertEqual(home.context['pipeline_counts']['pending'], 1)
        self.assertEqual(home.context['pipeline_counts']['closed'], 1)
        self.assertEqual(home.context['contact_total_count'], 4)
        self.assertContains(home, 'Relationship Stage')
        self.assertContains(home, 'Pipeline Status')
        self.assertContains(home, 'A–D Labels')
        self.assertContains(home, 'aria-label="All Contacts: 4 contacts"')
        self.assertContains(home, 'aria-label="Contact: 1 contact"')
        self.assertContains(home, 'aria-label="Lead: 2 contacts"')
        self.assertContains(home, 'aria-label="Customer: 0 contacts"')
        self.assertContains(home, 'aria-label="Closed: 1 contact"')
        self.assertContains(home, 'aria-label="Cancelled: 0 contacts"')
        self.assertContains(home, 'aria-label="Pipeline Active: 2 contacts"')
        self.assertContains(home, 'aria-label="Pipeline Pending: 1 contact"')
        self.assertContains(home, 'aria-label="Pipeline Closed: 1 contact"')
        self.assertContains(home, 'aria-label="Pipeline Cancelled: 0 contacts"')
        self.assertContains(home, 'aria-label="Label A: 1 contact"')
        self.assertContains(home, 'aria-label="Label B: 1 contact"')
        self.assertContains(home, 'aria-label="Label C: 0 contacts"')
        self.assertContains(home, 'aria-label="Label D: 0 contacts"')
        self.assertNotContains(home, 'Active Contacts')
        self.assertNotContains(home, 'CRM contacts, not legacy leads')
        for filter_url in (
            '/crm/contacts/?pipeline=active',
            '/crm/contacts/?pipeline=pending',
            '/crm/contacts/?pipeline=closed',
            '/crm/contacts/?pipeline=cancelled',
            '/crm/contacts/?classification=database',
            '/crm/contacts/?classification=lead',
            '/crm/contacts/?classification=customer',
            '/crm/contacts/?classification=closed',
            '/crm/contacts/?classification=cancelled',
            '/crm/contacts/?level=A',
            '/crm/contacts/?level=B',
            '/crm/contacts/?level=C',
            '/crm/contacts/?level=D',
        ):
            self.assertContains(home, f'href="{filter_url}"')
        self.assertNotContains(home, 'Other Agent Secret')

        listing = self.client.get('/crm/contacts/?pipeline=active')
        self.assertEqual(listing.context['active_contact_count'], 2)
        self.assertContains(listing, 'Alice Buyer')
        self.assertContains(listing, 'Bob Database')
        self.assertNotContains(listing, 'Cara Pending')
        self.assertNotContains(listing, 'Other Agent Secret')
        self.assertNotContains(listing, 'PRIVATE CRM NOTE')
        lead_listing = self.client.get('/crm/contacts/?classification=lead')
        self.assertContains(lead_listing, 'Alice Buyer')
        self.assertContains(lead_listing, 'Cara Pending')
        self.assertNotContains(lead_listing, 'Bob Database')
        self.assertNotContains(lead_listing, 'Dan Closed')

        # The active count uses CRM contacts only; the legacy lead is preserved.
        self.assertEqual(active_contact_count(self.agent), 2)
        self.assertEqual(CrmContact.objects.filter(agent=self.agent).count(), 4)
        self.assertEqual(Lead.objects.filter(agent=self.agent).count(), 1)
        self.assertEqual(
            sum(contact_pipeline_counts(self.agent).values()),
            CrmContact.objects.filter(agent=self.agent).count(),
        )

    def test_other_agents_contact_cannot_be_viewed_or_changed(self):
        other_contact = CrmContact.objects.create(
            agent=self.other, name='Other Private', notes='OTHER PRIVATE NOTE',
            pipeline_status='active',
        )
        self.assertEqual(self.client.get(f'/crm/contacts/{other_contact.pk}/').status_code, 404)
        self.assertEqual(self.client.post(
            f'/crm/contacts/{other_contact.pk}/status/', {'pipeline_status': 'closed'},
        ).status_code, 404)
        self.assertEqual(self.client.post(
            f'/crm/contacts/{other_contact.pk}/activity/',
            {'kind': 'call', 'subject': 'Should not save',
             'completed_on': timezone.localdate().isoformat()},
        ).status_code, 404)
        other_contact.refresh_from_db()
        self.assertEqual(other_contact.pipeline_status, 'active')
        self.assertFalse(CrmActivity.objects.filter(crm_contact=other_contact).exists())


class QuickContactActivityTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('crm.quicklog@cbelite.ca', 'Quick', 'Agent')
        self.other = create_agent('crm.quickother@cbelite.ca', 'Other', 'Agent')
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Open House Visitor',
            email='visitor@example.ca', phone='204-555-0122',
            classification='customer', notes='PRIVATE VISITOR NOTE',
        )
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()

    def test_compact_log_form_prefills_today_and_saves_to_selected_contact(self):
        get_page = self.client.get(
            f'/crm/contacts/{self.contact.pk}/activity/?next=/crm/contacts/',
        )
        self.assertEqual(get_page.status_code, 200)
        self.assertEqual(get_page.context['form'].fields['completed_on'].initial, self.today)
        self.assertContains(get_page, 'Log activity — Open House Visitor')
        self.assertContains(
            get_page,
            f"today ({self.today.strftime('%b')} {self.today.day}, {self.today.year})",
        )
        self.assertNotContains(get_page, 'today ()')
        self.assertNotContains(get_page, 'PRIVATE VISITOR NOTE')
        # Compact form has no lead/file/contact selectors and no due date.
        self.assertNotContains(get_page, 'name="lead"')
        self.assertNotContains(get_page, 'name="file"')
        self.assertNotContains(get_page, 'name="due_date"')

        future_task = CrmActivity.objects.create(
            agent=self.agent, crm_contact=self.contact, kind='task',
            subject='Future scheduled task', due_date=self.today + timedelta(days=10),
        )
        response = self.client.post(
            f'/crm/contacts/{self.contact.pk}/activity/', {
                'kind': 'call', 'subject': 'Open house follow-up',
                'notes': 'Discussed pricing and timing',
                'completed_on': (self.today - timedelta(days=1)).isoformat(),
                'return_to': 'list', 'next': '/crm/contacts/',
            },
        )
        self.assertRedirects(response, '/crm/contacts/')
        activity = CrmActivity.objects.get(subject='Open house follow-up')
        self.assertEqual(activity.agent, self.agent)
        self.assertEqual(activity.crm_contact, self.contact)
        self.assertEqual(activity.kind, 'call')
        self.assertEqual(activity.completed_on, self.today - timedelta(days=1))
        self.assertEqual(activity.completed_by, self.agent.user)
        self.assertIsNotNone(activity.completed_at)
        self.assertIsNone(activity.due_date)
        self.assertEqual(activity.lead_id, None)
        self.assertEqual(activity.file_id, None)

        self.contact.refresh_from_db()
        self.assertEqual(self.contact.last_contacted_at, self.today - timedelta(days=1))
        self.assertEqual(self.contact.notes, 'PRIVATE VISITOR NOTE')
        # Future scheduled reminders are preserved untouched.
        future_task.refresh_from_db()
        self.assertEqual(future_task.subject, 'Future scheduled task')
        self.assertIsNotNone(future_task.due_date)
        self.assertTrue(AuditLog.objects.filter(
            action='CRM contact activity logged', object_id=str(activity.pk),
        ).exists())
        audit = AuditLog.objects.get(
            action='CRM contact activity logged', object_id=str(activity.pk),
        )
        self.assertNotIn('Open house follow-up', audit.summary)
        self.assertNotIn('Discussed pricing', audit.summary)

        detail = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertContains(detail, 'Open house follow-up')

    def test_other_agent_cannot_log_activity_on_private_contact(self):
        self.client.force_login(self.other.user)
        response = self.client.post(
            f'/crm/contacts/{self.contact.pk}/activity/', {
                'kind': 'call', 'subject': 'Blocked',
                'completed_on': self.today.isoformat(),
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(CrmActivity.objects.filter(subject='Blocked').exists())


class CreateFileFromCrmContactTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('crm.createfile@cbelite.ca', 'Create', 'Agent')
        self.other = create_agent('crm.createother@cbelite.ca', 'Other', 'Agent')
        self.contact = CrmContact.objects.create(
            agent=self.agent, name='Customer Buyer',
            email='customer@example.ca', phone='204-555-0133',
            classification='customer', database_level='A',
            notes='SUPER PRIVATE CRM NOTES',
        )
        self.other_contact = CrmContact.objects.create(
            agent=self.other, name='Other Secret Customer',
            email='other.secret@example.ca', classification='customer',
        )
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

    def _payload(self, **extra):
        payload = {
            'agent': self.agent.pk, 'type': 'residential', 'deal_type': 'resale',
            'mls_no': 'ML-CRM', 'address': '71 CRM Create Road',
            'city': 'Winnipeg', 'postal_code': 'R3C 1A1',
            'representation': 'buyer',
            'primary_crm_contact': self.contact.pk,
            'primary_crm_contact_role': 'buyer',
            'offer_date': '2026-11-01', 'condition_removal_date': '',
            'mortgage_condition_date': '', 'inspection_condition_date': '',
            'lawyer_condition_date': '', 'other_condition_date': '',
            'other_condition_text': '', 'possession_date': '2026-12-15',
            'list_date': '', 'sale_price': '450000',
        }
        payload.update(extra)
        return payload

    def test_customer_contact_prefills_new_draft_without_leaking_private_notes(self):
        self.client.force_login(self.agent.user)
        profile_page = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertContains(profile_page, 'Create File')
        self.assertContains(
            profile_page,
            f'/my-files/add/?crm_contact={self.contact.pk}',
        )

        page = self.client.get(f'/my-files/add/?crm_contact={self.contact.pk}')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['prefilled_contact'], self.contact)
        self.assertEqual(page.context['form'].initial['primary_crm_contact'], self.contact.pk)
        self.assertEqual(page.context['form'].initial['primary_crm_contact_role'], 'buyer')
        self.assertContains(page, 'Prefilled from CRM contact: Customer Buyer')
        self.assertContains(page, 'Search your CRM contacts')
        self.assertNotContains(page, 'SUPER PRIVATE CRM NOTES')
        self.assertNotContains(page, 'Other Secret Customer')

        response = self.client.post('/my-files/add/', self._payload())
        self.assertEqual(response.status_code, 302)
        from transactions.models import TransactionFile
        draft = TransactionFile.objects.get(address='71 CRM Create Road')
        self.assertEqual(draft.created_by, self.agent.user)
        self.assertEqual(draft.review_status, 'draft')
        self.assertEqual(draft.status, 'pending')
        self.assertEqual(draft.primary_crm_contact, self.contact)
        self.assertEqual(draft.primary_crm_contact_role, 'buyer')
        self.assertEqual(draft.sale_price_cents, 45000000)
        self.assertTrue(draft.file_number)
        self.assertFalse(draft.deal_type_review_flagged)

        # The draft does not copy private CRM notes into any shared contact or
        # into the office-facing file detail page.
        self.assertFalse(Contact.objects.filter(last_name='Customer Buyer').exists())
        admin_detail = self.admin_client.get(f'/files/{draft.pk}/')
        self.assertEqual(admin_detail.status_code, 200)
        self.assertNotContains(admin_detail, 'SUPER PRIVATE CRM NOTES')
        self.assertContains(admin_detail, 'Customer Buyer')

        # The prefilled contact is editable/reviewable and survives draft editing.
        edit_page = self.client.get(f'/my-files/{draft.pk}/edit/')
        self.assertEqual(edit_page.status_code, 200)
        self.assertEqual(edit_page.context['form'].instance.primary_crm_contact, self.contact)

    def test_new_draft_role_dropdown_has_buyer_seller_and_saves_selected_role(self):
        self.client.force_login(self.agent.user)
        page = self.client.get(f'/my-files/add/?crm_contact={self.contact.pk}')
        self.assertEqual(page.status_code, 200)
        role_field = page.context['form'].fields['primary_crm_contact_role']
        self.assertEqual(
            list(role_field.choices),
            [('', '---------'), ('buyer', 'Buyer'), ('seller', 'Seller')],
        )
        self.assertContains(page, 'id="id_primary_crm_contact_role"')
        content = page.content.decode()
        select_start = content.index('id="id_primary_crm_contact_role"')
        role_html = content[select_start:content.index('</select>', select_start)]
        self.assertIn('value="buyer"', role_html)
        self.assertIn('>Buyer</option>', role_html)
        self.assertIn('value="seller"', role_html)
        self.assertIn('>Seller</option>', role_html)

        response = self.client.post('/my-files/add/', self._payload(
            address='74 Seller Role Road', primary_crm_contact_role='seller',
        ))
        self.assertEqual(response.status_code, 302)
        from transactions.models import TransactionFile
        draft = TransactionFile.objects.get(address='74 Seller Role Road')
        self.assertEqual(draft.primary_crm_contact, self.contact)
        self.assertEqual(draft.primary_crm_contact_role, 'seller')
        self.assertEqual(draft.created_by, self.agent.user)
        self.assertEqual(draft.review_status, 'draft')
        listing = self.client.get('/my-files/')
        self.assertContains(listing, '74 Seller Role Road')

    def test_create_file_shortcut_is_only_for_customer_stage_contacts(self):
        lead_contact = CrmContact.objects.create(
            agent=self.agent, name='Active Lead Person', classification='lead',
            pipeline_status='active',
        )
        database_contact = CrmContact.objects.create(
            agent=self.agent, name='Active Database Person',
            classification='database', database_level='A',
            pipeline_status='active',
        )
        self.client.force_login(self.agent.user)
        for contact in (lead_contact, database_contact):
            profile = self.client.get(f'/crm/contacts/{contact.pk}/')
            self.assertNotContains(
                profile, f'/my-files/add/?crm_contact={contact.pk}',
            )
            self.assertNotContains(profile, 'Create File')
        listing = self.client.get('/crm/contacts/')
        self.assertNotContains(
            listing, f'/my-files/add/?crm_contact={lead_contact.pk}',
        )
        self.assertNotContains(
            listing, f'/my-files/add/?crm_contact={database_contact.pk}',
        )
        customer_profile = self.client.get(f'/crm/contacts/{self.contact.pk}/')
        self.assertContains(
            customer_profile, f'/my-files/add/?crm_contact={self.contact.pk}',
        )
        # Manual New File remains available from My Files.
        self.assertEqual(self.client.get('/my-files/add/').status_code, 200)

    def test_contact_search_is_scoped_and_other_agent_contact_is_rejected_server_side(self):
        # Same display name, distinguishable by email in the option label.
        duplicate = CrmContact.objects.create(
            agent=self.agent, name='Customer Buyer',
            email='second.customer@example.ca', classification='lead',
        )
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-files/add/')
        options = page.context['form'].fields['primary_crm_contact'].queryset
        self.assertIn(self.contact, options)
        self.assertIn(duplicate, options)
        self.assertNotIn(self.other_contact, options)
        self.assertContains(page, 'customer@example.ca')
        self.assertContains(page, 'second.customer@example.ca')
        self.assertNotContains(page, 'Other Secret Customer')

        # GET cannot prefill another agent's private CRM contact.
        other_prefill = self.client.get(
            f'/my-files/add/?crm_contact={self.other_contact.pk}',
        )
        self.assertEqual(other_prefill.status_code, 200)
        self.assertIsNone(other_prefill.context['prefilled_contact'])
        self.assertNotContains(other_prefill, 'Other Secret Customer')

        # A crafted POST selecting another agent's contact is rejected.
        response = self.client.post('/my-files/add/', self._payload(
            address='72 Forged Contact Road',
            primary_crm_contact=self.other_contact.pk,
            primary_crm_contact_role='buyer',
        ))
        self.assertEqual(response.status_code, 200)
        from transactions.models import TransactionFile
        self.assertFalse(TransactionFile.objects.filter(address='72 Forged Contact Road').exists())

        # Choosing the duplicate-name contact stores the exact selected id.
        response = self.client.post('/my-files/add/', self._payload(
            address='73 Duplicate Name Road',
            primary_crm_contact=duplicate.pk, primary_crm_contact_role='buyer',
        ))
        self.assertEqual(response.status_code, 302)
        draft = TransactionFile.objects.get(address='73 Duplicate Name Road')
        self.assertEqual(draft.primary_crm_contact, duplicate)
        self.assertEqual(draft.file_number, draft.file_number.upper())


class ContactStatusServiceTests(TestCase):
    def test_resolve_rules_and_service_no_op_are_deterministic(self):
        agent = create_agent('crm.resolve@cbelite.ca', 'Resolve', 'Agent')
        contact = CrmContact.objects.create(
            agent=agent, name='Resolve Contact', classification='lead',
        )
        changed, prev_stage, prev_pipeline = set_contact_status(
            contact, None, None, pipeline_status='closed',
        )
        self.assertTrue(changed)
        self.assertEqual((prev_stage, prev_pipeline), ('lead', 'active'))
        contact.refresh_from_db()
        self.assertEqual((contact.classification, contact.pipeline_status),
                         ('closed', 'closed'))
        changed, _, _ = set_contact_status(
            contact, 'closed', None, pipeline_status='closed',
        )
        self.assertFalse(changed)
