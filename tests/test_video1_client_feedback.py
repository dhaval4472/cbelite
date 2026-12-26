"""Regression tests for the Video 1 client feedback implementation."""
from datetime import date, timedelta
from decimal import Decimal

from django.test import Client, TestCase
from django.template import Context, Template
from django.utils import timezone

from accounts.models import User
from agents.models import AgentCommissionRecord, AgentProfile
from agents.reminders import agent_action_items
from billing.models import BillingSide
from billing.services import ensure_billing_sides
from contacts.models import Contact, FileContact
from core.models import AuditLog
from core.money import to_cents
from tests.helpers import (
    create_admin, create_agent, create_file, file_form_payload,
)
from transactions.models import (
    AgentFileAction, FileAgentAssignment, FileCondition, FileInternalComment,
    TransactionFile,
)
from transactions.services import price_comparison


class NumberingAndSubmissionWorkflowTests(TestCase):
    def setUp(self):
        self.admin = create_admin('broker@cbelite.ca', first='Jay', last='Broker')
        self.agent = create_agent('aanal@cbelite.ca', first='Aanal', last='Gajjar')
        self.client.force_login(self.agent.user)

    def _draft_payload(self, address='250 Tanager Trail', **extra):
        payload = file_form_payload(self.agent, address=address, representation='buyer', acceptance_date='2026-11-02')
        payload.pop('status', None)
        payload.update(extra)
        return payload

    def _admin(self):
        client = Client()
        client.force_login(self.admin)
        return client

    def test_agent_draft_has_no_number_and_submission_is_counted_only_after_submit(self):
        response = self.client.post('/my-files/add/', self._draft_payload())
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='250 Tanager Trail')
        self.assertIsNone(file.file_number)
        self.assertEqual(file.display_file_number, '—')
        self.assertEqual(file.status, 'pending')
        self.assertEqual(file.review_status, 'draft')

        admin = self._admin()
        overview = admin.get('/overview/')
        self.assertEqual(overview.context['pending_agent_count'], 0)
        self.assertNotContains(overview, '250 Tanager Trail')
        self.assertEqual(overview.context['pending_agent_review_count'], 0)
        self.assertNotContains(overview, 'data-review-badge')

        self.client.post(f'/my-files/{file.pk}/submit/')
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')
        self.assertEqual(file.status, 'pending')
        self.assertIsNone(file.file_number)

        overview = admin.get('/overview/')
        self.assertEqual(overview.context['pending_agent_count'], 1)
        self.assertEqual(overview.context['pending_agent_review_count'], 1)
        self.assertContains(overview, 'Pending')
        self.assertContains(overview, 'Aanal Gajjar')
        self.assertContains(overview, '250 Tanager Trail')
        self.assertContains(overview, 'data-review-badge')
        self.assertContains(overview, 'data-for-you-slide')
        self.assertContains(overview, f'/files/{file.pk}/')
        self.assertContains(overview, '/files/agent-created/?review=under_review')

    def test_admin_assigns_file_number_and_duplicate_is_rejected(self):
        self.client.post('/my-files/add/', self._draft_payload())
        file = TransactionFile.objects.get(address='250 Tanager Trail')
        self.client.post(f'/my-files/{file.pk}/submit/')
        self.client.post('/my-files/add/', self._draft_payload('251 Second Trail'))
        second = TransactionFile.objects.get(address='251 Second Trail')
        self.client.post(f'/my-files/{second.pk}/submit/')

        admin = self._admin()
        response = admin.post(f'/files/{file.pk}/assign-file-number/', {'file_number': '001'})
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.file_number, '001')
        self.assertEqual(file.display_file_number, '001')
        self.assertContains(admin.get(f'/files/{file.pk}/'), '001')

        # Duplicate assigned numbers are rejected safely and remain unassigned.
        duplicate = admin.post(f'/files/{second.pk}/assign-file-number/', {'file_number': '001'})
        self.assertRedirects(duplicate, f'/files/{second.pk}/?tab=details')
        second.refresh_from_db()
        self.assertIsNone(second.file_number)

        # Approval removes the submission from the dashboard count.
        response = admin.post(f'/files/{file.pk}/approve/')
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'approved')
        self.assertEqual(file.file_number, '001')
        overview = admin.get('/overview/')
        self.assertEqual(overview.context['pending_agent_count'], 1)
        self.assertNotContains(overview, 'data-review-badge" aria-label="0')

    def test_approve_can_assign_number_and_review_finalize_accepts_number(self):
        self.client.post('/my-files/add/', self._draft_payload())
        file = TransactionFile.objects.get(address='250 Tanager Trail')
        self.client.post(f'/my-files/{file.pk}/submit/')
        admin = self._admin()
        admin.post(f'/files/{file.pk}/approve/', {'file_number': '002'})
        file.refresh_from_db()
        self.assertEqual(file.file_number, '002')
        self.assertEqual(file.review_status, 'approved')

    def test_multiple_unnumbered_drafts_and_submissions_do_not_conflict(self):
        for idx in range(3):
            self.client.post('/my-files/add/', self._draft_payload(f'{idx} Unnumbered Lane'))
        drafts = list(TransactionFile.objects.filter(file_number__isnull=True))
        self.assertEqual(len(drafts), 3)
        self.assertEqual(len({item.pk for item in drafts}), 3)
        for item in drafts:
            self.client.post(f'/my-files/{item.pk}/submit/')
        self.assertEqual(TransactionFile.objects.filter(file_number__isnull=True).count(), 3)

    def test_agent_cannot_forge_number_status_or_office_deal_type(self):
        response = self.client.post('/my-files/add/', self._draft_payload(
            file_number='999', status='sold', deal_type='shay_homes',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TransactionFile.objects.filter(address='250 Tanager Trail').exists())
        self.assertContains(response, 'not available to agents')

        response = self.client.post('/my-files/add/', self._draft_payload(
            '252 Forged Lane', file_number='999', status='sold', deal_type='new_home',
        ))
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='252 Forged Lane')
        self.assertIsNone(file.file_number)
        self.assertEqual(file.status, 'pending')
        self.assertEqual(file.deal_type, 'new_home')

    def test_existing_shay_homes_file_remains_viewable_to_assigned_agent(self):
        file = create_file(
            self.agent, '253 Shay Road', status='pending', review_status='approved',
            deal_type='shay_homes', representation='seller',
        )
        page = self.client.get(f'/my-files/{file.pk}/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, '253 Shay Road')
        self.assertContains(page, 'Shay Homes')

        draft = create_file(
            self.agent, '254 Shay Draft Road', status='pending', review_status='draft',
            created_by=self.agent.user, deal_type='shay_homes', representation='seller',
        )
        edit = self.client.get(f'/my-files/{draft.pk}/edit/')
        self.assertEqual(edit.status_code, 200)
        self.assertContains(edit, 'Shay Homes')

    def test_admin_can_create_new_construction_and_custom_leading_zero_number(self):
        admin = self._admin()
        response = admin.post('/files/add/', file_form_payload(
            self.agent, address='255 Admin Lane', deal_type='new_home', file_number='007',
        ))
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='255 Admin Lane')
        self.assertEqual(file.file_number, '007')
        self.assertEqual(file.deal_type, 'new_home')
        self.assertEqual(file.get_deal_type_display(), 'New Construction')
        page = admin.get(f'/files/{file.pk}/')
        self.assertContains(page, 'New Construction')
        self.assertNotContains(page, 'New home')
        duplicate = admin.post('/files/add/', file_form_payload(
            self.agent, address='256 Duplicate Lane', file_number='007',
        ))
        self.assertEqual(duplicate.status_code, 200)
        self.assertContains(duplicate, 'already in use')


class InternalConversationTests(TestCase):
    def setUp(self):
        self.admin = create_admin('jay@cbelite.ca', first='Jay', last='Owner')
        self.second_admin = create_admin('office@cbelite.ca', first='Office', last='Admin')
        self.agent = create_agent('agent@cbelite.ca', first='File', last='Agent')
        self.file = create_file(
            self.agent, '300 Conversation Court', status='active',
            comments='Historical imported note',
        )
        self.client.force_login(self.admin)

    def test_priority_is_visible_in_office_history_and_print_only(self):
        url = f'/files/{self.file.pk}/internal-comments/'
        response = self.client.post(url, {'body': 'Check figures', 'priority': 'urgent'},
                                    HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertIn('Urgent', response.json()['html'])
        self.assertContains(self.client.get(url + 'print/'), 'Urgent')
        self.assertEqual(self.client.post(url, {'body': 'Invalid', 'priority': 'bad'}).status_code, 400)
        self.client.force_login(self.agent.user)
        self.assertNotContains(self.client.get(f'/my-files/{self.file.pk}/'), 'Check figures')
        self.assertEqual(self.file.internal_comments.count(), 1)

    def test_admins_have_chronological_conversation_print_and_legacy_note_preserved(self):
        response = self.client.post(
            f'/files/{self.file.pk}/internal-comments/',
            {'body': 'Please check billing before creating the invoice.'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['ok'])
        first = FileInternalComment.objects.get(file=self.file)
        self.assertEqual(first.author, self.admin)
        self.assertEqual(first.author_name, 'Jay Owner')

        other = Client()
        other.force_login(self.second_admin)
        response = other.post(
            f'/files/{self.file.pk}/internal-comments/',
            {'body': 'I checked the commission. Everything looks correct.'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.file.internal_comments.count(), 2)

        self.file.refresh_from_db()
        self.assertEqual(self.file.comments, 'Historical imported note')
        page = self.client.get(f'/files/{self.file.pk}/?tab=details')
        self.assertContains(page, 'Internal Notes')
        self.assertContains(page, 'Please check billing before creating the invoice.')
        self.assertContains(page, 'I checked the commission. Everything looks correct.')
        self.assertContains(page, 'Historical imported note')
        self.assertContains(page, 'Jay Owner')
        self.assertContains(page, 'Office Admin')
        self.assertContains(page, 'title="')
        self.assertContains(page, f'/files/{self.file.pk}/internal-comments/print/')

        printed = self.client.get(f'/files/{self.file.pk}/internal-comments/print/')
        self.assertEqual(printed.status_code, 200)
        self.assertContains(printed, '300 Conversation Court')
        self.assertContains(printed, self.file.file_number)
        self.assertContains(printed, 'Jay Owner')
        self.assertContains(printed, 'Office Admin')
        self.assertContains(printed, 'Please check billing')
        self.assertLess(
            printed.content.index(b'Please check billing'),
            printed.content.index(b'I checked the commission'),
        )

    def test_empty_comments_are_rejected_and_comment_does_not_change_file_fields(self):
        before = self.file.updated_at
        response = self.client.post(
            f'/files/{self.file.pk}/internal-comments/',
            {'body': '   '},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(FileInternalComment.objects.exists())
        self.file.refresh_from_db()
        self.assertEqual(self.file.updated_at, before)

    def test_agents_cannot_access_internal_comments_or_print(self):
        FileInternalComment.objects.create(
            file=self.file, author=self.admin, author_name='Jay Owner',
            body='OFFICE SECRET MESSAGE',
        )
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get(f'/my-files/{self.file.pk}/')
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Internal Notes')
        self.assertNotContains(page, 'OFFICE SECRET MESSAGE')
        self.assertNotContains(page, 'Historical imported note')
        self.assertNotIn('internal_comments', page.context)
        post = agent_client.post(
            f'/files/{self.file.pk}/internal-comments/', {'body': 'Agent trying'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertRedirects(post, '/admin-login/', fetch_redirect_response=False)
        self.assertEqual(self.file.internal_comments.count(), 1)
        printed = agent_client.get(f'/files/{self.file.pk}/internal-comments/print/')
        self.assertRedirects(printed, '/admin-login/', fetch_redirect_response=False)

    def test_internal_comment_endpoint_requires_post_csrf_and_existing_file(self):
        self.assertEqual(self.client.get(
            f'/files/{self.file.pk}/internal-comments/',
        ).status_code, 405)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        without_token = csrf_client.post(
            f'/files/{self.file.pk}/internal-comments/', {'body': 'No token'},
        )
        self.assertEqual(without_token.status_code, 403)
        self.assertFalse(FileInternalComment.objects.exists())
        add_page = self.client.get('/files/add/')
        self.assertContains(add_page, 'Save the file first to post internal comments')
        self.assertNotContains(add_page, 'data-internal-comment-form')


class VoidReactivationTests(TestCase):
    def setUp(self):
        self.admin = create_admin('broker@cbelite.ca', first='Jay', last='Broker')
        self.agent = create_agent('void@cbelite.ca', first='Void', last='Agent')
        self.file = create_file(
            self.agent, '400 Reactivate Road', status='active',
            representation='dual',
        )
        ensure_billing_sides(self.file)
        FileContact.objects.create(
            file=self.file, contact=Contact.objects.create(first_name='Buyer', last_name='One'),
            role='buyer',
        )
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

    def test_agent_cannot_reactivate_and_admin_reactivates_same_record(self):
        self.admin_client.post(f'/files/{self.file.pk}/void/', {'reason': 'Duplicate entry'})
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'void')
        assignment_ids = set(self.file.agent_assignments.values_list('pk', flat=True))
        contact_ids = set(self.file.file_contacts.values_list('pk', flat=True))
        file_number = self.file.file_number

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        blocked = agent_client.post(f'/files/{self.file.pk}/reactivate/')
        self.assertRedirects(blocked, '/admin-login/', fetch_redirect_response=False)
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'void')

        response = self.admin_client.post(f'/files/{self.file.pk}/reactivate/')
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=details')
        self.file.refresh_from_db()
        self.assertIsNotNone(TransactionFile.objects.get(pk=self.file.pk))
        self.assertEqual(self.file.status, 'pending')
        self.assertEqual(self.file.status_reason, '')
        self.assertEqual(self.file.file_number, file_number)
        self.assertEqual(set(self.file.agent_assignments.values_list('pk', flat=True)), assignment_ids)
        self.assertEqual(set(self.file.file_contacts.values_list('pk', flat=True)), contact_ids)
        self.assertEqual(self.file.billing_sides.count(), 2)
        audits = AuditLog.objects.filter(action='File reactivated', object_id=str(self.file.pk))
        self.assertEqual(audits.count(), 1)
        self.assertIn('Duplicate entry', audits.get().summary)

        repeat = self.admin_client.post(f'/files/{self.file.pk}/reactivate/')
        self.assertRedirects(repeat, f'/files/{self.file.pk}/?tab=details')
        self.assertEqual(AuditLog.objects.filter(action='File reactivated', object_id=str(self.file.pk)).count(), 1)

    def test_void_detail_and_list_offer_reactivate_only_to_admin(self):
        self.admin_client.post(f'/files/{self.file.pk}/void/', {'reason': 'Mistake'})
        admin_detail = self.admin_client.get(f'/files/{self.file.pk}/')
        self.assertContains(admin_detail, 'Reactivate')
        self.assertContains(admin_detail, f'/files/{self.file.pk}/reactivate/')
        admin_list = self.admin_client.get('/files/?show_voided=1')
        self.assertContains(admin_list, 'Reactivate')
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        agent_detail = agent_client.get(f'/my-files/{self.file.pk}/')
        self.assertIn(agent_detail.status_code, (200, 404))
        if agent_detail.status_code == 200:
            self.assertNotContains(agent_detail, f'/files/{self.file.pk}/reactivate/')


class ConditionsAndRemindersTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('conditions@cbelite.ca', first='Cond', last='Agent')
        self.file = create_file(
            self.agent, '500 Condition Crescent', status='active',
            review_status='approved',
        )
        self.client.force_login(self.admin)

    def _edit_payload(self, **extra):
        payload = file_form_payload(
            self.agent, address='500 Condition Crescent', status='active',
        )
        payload.update(extra)
        return payload

    def test_add_edit_remove_conditions_updates_same_reminder_without_duplicates(self):
        deadline = timezone.localdate() + timedelta(days=5)
        payload = self._edit_payload(**{
            'conditions_status': 'yes',
            'conditions-TOTAL_FORMS': '4',
            'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0',
            'conditions-MAX_NUM_FORMS': '1000',
            'conditions-0-condition_type': 'mortgage',
            'conditions-0-custom_label': '',
            'conditions-0-deadline': deadline.isoformat(),
            'conditions-0-notes': '',
            'conditions-1-condition_type': 'inspection',
            'conditions-1-custom_label': '',
            'conditions-1-deadline': (deadline + timedelta(days=1)).isoformat(),
            'conditions-1-notes': '',
            'conditions-2-condition_type': 'other',
            'conditions-2-custom_label': 'Financing Approval',
            'conditions-2-deadline': (deadline + timedelta(days=2)).isoformat(),
            'conditions-2-notes': '',
            'conditions-3-condition_type': 'lawyer',
            'conditions-3-custom_label': '',
            'conditions-3-deadline': (deadline + timedelta(days=3)).isoformat(),
            'conditions-3-notes': '',
        })
        response = self.client.post(f'/files/{self.file.pk}/edit/', payload)
        self.assertRedirects(response, f'/files/{self.file.pk}/')
        conditions = list(self.file.conditions.order_by('pk'))
        self.assertEqual(len(conditions), 4)
        self.assertEqual(
            {(c.condition_type, c.display_name) for c in conditions},
            {
                ('mortgage', 'Mortgage approval'),
                ('inspection', 'Home inspection'),
                ('other', 'Financing Approval'),
                ('lawyer', "Lawyer's approval"),
            },
        )
        self.assertEqual(self.file.conditions.get(condition_type='other').custom_label, 'Financing Approval')

        # The reminder is the same underlying condition record and updates with its deadline.
        items = [
            item for item in agent_action_items(self.agent, today=timezone.localdate(), horizon_days=30)
            if item.get('kind') == 'condition_removal'
        ]
        mortgage_item = next(item for item in items if item['title'].startswith('Mortgage approval'))
        self.assertEqual(mortgage_item['due_date'], deadline)

        mortgage = self.file.conditions.get(condition_type='mortgage')
        new_deadline = deadline + timedelta(days=2)
        response = self.client.post(
            f'/files/{self.file.pk}/conditions/{mortgage.pk}/update/',
            {'deadline': new_deadline.isoformat()},
        )
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=details')
        mortgage.refresh_from_db()
        self.assertEqual(mortgage.deadline, new_deadline)
        items = [
            item for item in agent_action_items(self.agent, today=timezone.localdate(), horizon_days=30)
            if item.get('kind') == 'condition_removal'
        ]
        mortgage_items = [item for item in items if item['title'].startswith('Mortgage approval')]
        self.assertEqual(len(mortgage_items), 1)
        self.assertEqual(mortgage_items[0]['due_date'], new_deadline)

        # Saving the same rows again does not duplicate them.
        existing = list(self.file.conditions.order_by('pk'))
        repeat = {
            'conditions_status': 'yes',
            'conditions-TOTAL_FORMS': str(len(existing)),
            'conditions-INITIAL_FORMS': str(len(existing)),
            'conditions-MIN_NUM_FORMS': '0',
            'conditions-MAX_NUM_FORMS': '1000',
        }
        for idx, condition in enumerate(existing):
            repeat[f'conditions-{idx}-id'] = str(condition.pk)
            repeat[f'conditions-{idx}-condition_type'] = condition.condition_type
            repeat[f'conditions-{idx}-custom_label'] = condition.custom_label
            repeat[f'conditions-{idx}-deadline'] = condition.deadline.isoformat()
            repeat[f'conditions-{idx}-notes'] = condition.notes
        response = self.client.post(
            f'/files/{self.file.pk}/edit/', self._edit_payload(**repeat),
        )
        self.assertRedirects(response, f'/files/{self.file.pk}/')
        self.assertEqual(self.file.conditions.count(), 4)

        # Removing one condition removes its pending reminder.
        other = self.file.conditions.get(condition_type='other')
        self.client.post(f'/files/{self.file.pk}/conditions/{other.pk}/delete/')
        self.assertFalse(FileCondition.objects.filter(pk=other.pk).exists())
        titles = [
            item['title'] for item in agent_action_items(
                self.agent, today=timezone.localdate(), horizon_days=30,
            )
            if item.get('kind') == 'condition_removal'
        ]
        self.assertFalse(any('Financing Approval' in title for title in titles))

    def test_multiple_same_type_conditions_are_allowed(self):
        payload = self._edit_payload(**{
            'conditions_status': 'yes',
            'conditions-TOTAL_FORMS': '2',
            'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0',
            'conditions-MAX_NUM_FORMS': '1000',
            'conditions-0-condition_type': 'mortgage',
            'conditions-0-deadline': (timezone.localdate() + timedelta(days=2)).isoformat(),
            'conditions-1-condition_type': 'mortgage',
            'conditions-1-deadline': (timezone.localdate() + timedelta(days=3)).isoformat(),
        })
        response = self.client.post(f'/files/{self.file.pk}/edit/', payload)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.file.conditions.filter(condition_type='mortgage').count(), 2)

    def test_other_requires_custom_name_and_condition_form_is_dynamic(self):
        page = self.client.get(f'/files/{self.file.pk}/edit/')
        self.assertContains(page, 'data-condition-add-toggle')
        self.assertContains(page, 'data-condition-add="mortgage"')
        self.assertContains(page, 'data-condition-add="other"')
        self.assertNotContains(page, '<label class="field-label" for="id_mortgage_condition_date">')
        payload = self._edit_payload(**{
            'conditions-TOTAL_FORMS': '1',
            'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0',
            'conditions-MAX_NUM_FORMS': '1000',
            'conditions-0-condition_type': 'other',
            'conditions-0-custom_label': '',
            'conditions-0-deadline': (timezone.localdate() + timedelta(days=2)).isoformat(),
        })
        response = self.client.post(f'/files/{self.file.pk}/edit/', payload)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter the custom condition name')
        self.assertEqual(self.file.conditions.count(), 0)


class MultipleOffersAndPricingTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('pricing@cbelite.ca', first='Price', last='Agent')
        self.client.force_login(self.admin)

    def test_multiple_offers_required_on_admin_creation_and_never_defaults_to_no(self):
        page = self.client.get('/files/add/')
        self.assertContains(page, 'Multiple Offers?')
        self.assertContains(page, 'value="yes"')
        self.assertContains(page, 'value="no"')
        self.assertNotContains(page, 'value="no" class="accent-accent" checked')
        # Video 2 F18 requires an explicit answer on full admin creation.
        blocked = self.client.post('/files/add/', file_form_payload(
            self.agent, address='600 Offer Road', multiple_offers='',
        ))
        self.assertEqual(blocked.status_code, 200)
        self.assertFalse(TransactionFile.objects.filter(address='600 Offer Road').exists())
        # Agent drafts remain optional.
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        draft = agent_client.post('/my-files/add/', {
            'agent': self.agent.pk, 'type': 'residential', 'mls_no': '',
            'address': '600 Offer Road', 'city': 'Winnipeg',
            'postal_code': '', 'representation': 'buyer',
            'multiple_offers': '', 'offer_date': '', 'possession_date': '',
            'list_date': '', 'sale_price': '', 'deal_type': 'resale',
            'primary_crm_contact': '', 'primary_crm_contact_role': '',
        })
        self.assertEqual(draft.status_code, 302)
        file = TransactionFile.objects.get(address='600 Offer Road')
        self.assertEqual(file.multiple_offers, '')
        self.assertEqual(file.get_multiple_offers_display(), 'Not entered')

        payload = file_form_payload(
            self.agent, address='600 Offer Road', multiple_offers='yes',
        )
        response = self.client.post(f'/files/{file.pk}/edit/', payload)
        self.assertEqual(response.status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.multiple_offers, 'yes')

        # Historical/edit posts that omit the field do not erase it.
        payload = file_form_payload(self.agent, address='600 Offer Road')
        payload.pop('multiple_offers')
        self.client.post(f'/files/{file.pk}/edit/', payload)
        file.refresh_from_db()
        self.assertEqual(file.multiple_offers, 'yes')
        detail = self.client.get(f'/files/{file.pk}/')
        self.assertContains(detail, 'Multiple Offers?')
        self.assertContains(detail, 'Yes')

    def test_switching_side_does_not_erase_saved_dates_or_trust_data(self):
        file = create_file(
            self.agent, '602 Side Switch Road', status='active',
            representation='seller', list_date=date(2026, 11, 1),
            condition_removal_date=date(2026, 11, 20),
            possession_date=date(2026, 12, 15),
            date_cheque_received=date(2026, 11, 2),
            trust_balance_cents=to_cents('4200'),
            date_cheque_deposited=date(2026, 11, 3),
        )
        # The hidden buyer-side form omits seller/trust dates; saved values stay.
        payload = file_form_payload(self.agent, address='602 Side Switch Road',
                                    representation='buyer')
        for hidden_field in (
            'list_date', 'date_cheque_received', 'cheque_amount',
            'date_cheque_deposited', 'condition_removal_date', 'possession_date',
        ):
            payload.pop(hidden_field, None)
        response = self.client.post(f'/files/{file.pk}/edit/', payload)
        self.assertRedirects(response, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.representation, 'buyer')
        self.assertEqual(file.list_date, date(2026, 11, 1))
        self.assertEqual(file.condition_removal_date, date(2026, 11, 20))
        self.assertEqual(file.possession_date, date(2026, 12, 15))
        self.assertEqual(file.date_cheque_received, date(2026, 11, 2))
        self.assertEqual(file.trust_balance_cents, to_cents('4200'))
        self.assertEqual(file.date_cheque_deposited, date(2026, 11, 3))

    def test_price_comparison_examples_and_edge_cases(self):
        below = price_comparison(to_cents('500000'), to_cents('475000'))
        self.assertTrue(below['available'])
        self.assertEqual(below['difference_cents'], -to_cents('25000'))
        self.assertEqual(below['difference_display'], '-$25,000.00 CAD')
        self.assertEqual(below['percentage_display'], '-5%')
        self.assertEqual(below['direction'], 'below')

        above = price_comparison(to_cents('500000'), to_cents('525000'))
        self.assertEqual(above['difference_display'], '+$25,000.00 CAD')
        self.assertEqual(above['percentage_display'], '+5%')
        self.assertEqual(above['direction'], 'above')

        equal = price_comparison(to_cents('500000'), to_cents('500000'))
        self.assertEqual(equal['difference_display'], '$0.00 CAD')
        self.assertEqual(equal['percentage_display'], '0%')

        missing = price_comparison(None, to_cents('500000'))
        self.assertFalse(missing['available'])
        zero = price_comparison(0, to_cents('500000'))
        self.assertFalse(zero['available'])
        self.assertNotIn('percentage_display', zero)
        self.assertNotIn('0%', zero['reason'])

    def test_price_comparison_shows_on_file_detail_and_prices_are_side_by_side(self):
        file = create_file(
            self.agent, '601 Price Road',
            list_price_cents=to_cents('500000'), sale_price_cents=to_cents('475000'),
        )
        page = self.client.get(f'/files/{file.pk}/')
        self.assertContains(page, '-$25,000.00 CAD')
        self.assertContains(page, '-5%')
        self.assertContains(page, 'below list price')
        form_page = self.client.get(f'/files/{file.pk}/edit/')
        self.assertContains(form_page, 'name="list_price"')
        self.assertContains(form_page, 'name="sale_price"')
        self.assertLess(form_page.content.index(b'name="list_price"'), form_page.content.index(b'name="sale_price"'))


class DashboardsAndDesignationTests(TestCase):
    def setUp(self):
        self.admin = create_admin('jay@cbelite.ca', first='Jay', last='Broker')
        self.agent = create_agent('dash@cbelite.ca', first='Dash', last='Agent')
        self.other = create_agent('otherdash@cbelite.ca', first='Other', last='Agent')

    def test_admin_dashboard_priority_and_badge_use_same_submission_query(self):
        client = Client()
        client.force_login(self.admin)
        draft = create_file(
            self.agent, '700 Draft Only Road', status='pending', review_status='draft',
            created_by=self.agent.user,
        )
        pending = create_file(
            self.agent, '701 Pending Review Road', status='pending',
            review_status='under_review', created_by=self.agent.user,
            submitted_at=timezone.now(),
        )
        possession = create_file(
            self.agent, '702 Possession Road', status='active',
            possession_date=timezone.localdate() + timedelta(days=10),
            payout_date=timezone.localdate() + timedelta(days=12),
            expected_agent_payout_cents=to_cents('1500'),
        )
        response = client.get('/overview/')
        self.assertEqual(response.context['pending_agent_count'], 1)
        self.assertEqual(response.context['pending_agent_review_count'], 1)
        self.assertEqual(list(response.context['pending_agent_submissions']), [pending])
        self.assertNotIn(draft, response.context['pending_agent_submissions'])
        self.assertContains(response, 'data-review-badge')
        self.assertIn(possession, response.context['upcoming_possessions'])
        self.assertIn(possession, response.context['upcoming_payouts'])
        html = response.content.decode()
        self.assertLess(html.index('id="pending-summary"'), html.index('id="upcoming"'))
        self.assertContains(response, 'id="for-you"')
        self.assertContains(response, 'id="recent-files"')
        self.assertNotContains(response, '700 Draft Only Road')

    def test_agent_dashboard_priorities_ranges_isolation_and_cap_accuracy(self):
        self.agent.annual_cap_cents = to_cents('5000')
        self.agent.cap_accumulated_cents = to_cents('1250')
        self.agent.save(update_fields=['annual_cap_cents', 'cap_accumulated_cents'])
        sold = create_file(
            self.agent, '710 Sold Today Road', status='sold',
            review_status='approved', close_date=timezone.localdate(),
            sale_price_cents=to_cents('400000'),
        )
        AgentCommissionRecord.objects.create(
            agent=self.agent, transaction=sold, commission_cents=to_cents('10000'),
            office_split_cents=0, final_pay_cents=to_cents('10000'), plan='split',
            represented_sides='buyer',
        )
        upcoming = create_file(
            self.agent, '711 Upcoming Road', status='active', review_status='approved',
            representation='buyer', sale_price_cents=to_cents('300000'),
        )
        ensure_billing_sides(upcoming)
        BillingSide.objects.filter(file=upcoming, side='buyer').update(
            commission_amount_cents=to_cents('7500'), gst_cents=to_cents('375'),
            total_cents=to_cents('7875'), calculation_state='draft',
        )
        other_file = create_file(
            self.other, '712 Other Agent Secret Road', status='sold',
            review_status='approved', close_date=timezone.localdate(),
            sale_price_cents=to_cents('900000'),
        )
        AgentCommissionRecord.objects.create(
            agent=self.other, transaction=other_file, commission_cents=to_cents('20000'),
            office_split_cents=0, final_pay_cents=to_cents('20000'), plan='split',
            represented_sides='buyer',
        )
        client = Client()
        client.force_login(self.agent.user)
        page = client.get('/my-home/')
        dashboard = page.context['dashboard']
        self.assertEqual(dashboard['total_sales_volume_cents'], to_cents('400000'))
        self.assertEqual(dashboard['earned_commission_cents'], to_cents('10000'))
        self.assertEqual(dashboard['upcoming_commission']['total_cents'], to_cents('7875'))
        self.assertEqual(dashboard['cap_progress']['annual_cap_cents'], to_cents('5000'))
        self.assertEqual(dashboard['cap_progress']['accumulated_cents'], to_cents('1250'))
        self.assertEqual(dashboard['cap_progress']['remaining_cents'], to_cents('3750'))
        self.assertEqual(dashboard['cap_progress']['progress_percent'], 25.0)
        self.assertNotContains(page, '712 Other Agent Secret Road')
        self.assertNotContains(page, '$20,000.00')
        html = page.content.decode()
        order = ['Sales volume', 'Upcoming commission', 'Commission earned', 'Commission cap progress', 'Monthly Dues']
        positions = [html.index(label) for label in order]
        self.assertEqual(positions, sorted(positions))
        self.assertContains(page, 'provisional')
        self.assertContains(page, 'Yearly income goal')

        # Period filter narrows sales volume but keeps earned commission distinct.
        week_page = client.get('/my-home/?range=week')
        self.assertEqual(week_page.context['dashboard']['range'], 'week')
        self.assertEqual(week_page.context['dashboard']['homes_sold_count'], 1)
        past = create_file(
            self.agent, '713 Old Sale Road', status='sold', review_status='approved',
            close_date=timezone.localdate() - timedelta(days=120),
            sale_price_cents=to_cents('100000'),
        )
        AgentCommissionRecord.objects.create(
            agent=self.agent, transaction=past, commission_cents=to_cents('1000'),
            office_split_cents=0, final_pay_cents=to_cents('1000'), plan='split',
            represented_sides='buyer',
        )
        year_page = client.get('/my-home/?range=year')
        self.assertEqual(year_page.context['dashboard']['homes_sold_count'], 2)

    def test_fixed_plan_agent_dashboard_does_not_show_misleading_cap_progress(self):
        fixed = create_agent('fixeddash@cbelite.ca', first='Fixed', last='Agent', plan='fixed')
        client = Client()
        client.force_login(fixed.user)
        page = client.get('/my-home/')
        self.assertIsNone(page.context['dashboard']['cap_progress'])
        self.assertContains(page, 'Fixed commission plan')
        self.assertNotContains(page, 'Progress 0.0%')

    def test_designation_is_displayed_and_managed_by_broker_only(self):
        broker = create_admin(
            'head.broker@cbelite.ca', first='Head', last='Broker',
            designation='broker',
        )
        broker_client = Client()
        broker_client.force_login(broker)
        response = broker_client.post(f'/manage-admins/{self.admin.pk}/edit/', {
            'first_name': 'Jay', 'last_name': 'Broker',
            'email': 'jay@cbelite.ca', 'designation': 'broker',
        })
        self.assertRedirects(response, f'/manage-admins/{self.admin.pk}/edit/')
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, 'admin')
        self.assertEqual(self.admin.designation_label, 'Broker')
        sidebar_page = broker_client.get('/overview/')
        self.assertContains(sidebar_page, 'Broker')
        self.assertContains(broker_client.get('/manage-admins/'), 'Broker')

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        profile = agent_client.get('/my-profile/')
        self.assertContains(profile, 'Designation')
        self.assertContains(profile, 'Agent')
        blocked = agent_client.post(f'/manage-admins/{self.admin.pk}/edit/', {
            'first_name': 'Hacker', 'last_name': 'Agent',
            'email': 'jay@cbelite.ca', 'designation': 'broker',
        })
        self.assertRedirects(blocked, '/admin-login/', fetch_redirect_response=False)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.first_name, 'Jay')


class AgentPickerBillingConnectionTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent_a = create_agent('picker.a@cbelite.ca', first='Alice', last='Alpha')
        self.agent_b = create_agent('picker.b@cbelite.ca', first='Bob', last='Beta')
        self.client.force_login(self.admin)

    def test_agent_labels_hide_email_and_tags_connect_to_billing_and_dual_sides(self):
        self.assertIn(self.agent_a.mls_id, self.agent_a.display_label)
        self.assertNotIn('@', self.agent_a.display_label)
        page = self.client.get('/files/add/')
        self.assertContains(page, 'Search agent by name or MLS ID')
        self.assertContains(page, 'data-agent-multi-picker')
        self.assertContains(page, '+ Add Agent')
        self.assertNotContains(page, 'picker.a@cbelite.ca')

        payload = file_form_payload(
            self.agent_a, address='800 Dual Agents Road', representation='dual',
            dual_agent_mode='different', buyer_agent=self.agent_b.pk,
            seller_agent=self.agent_a.pk,
        )
        payload['buyer_co_agents'] = [self.agent_a.pk]
        payload['seller_co_agents'] = [self.agent_b.pk]
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='800 Dual Agents Road')
        buyer_assignments = set(
            file.agent_assignments.filter(side='buyer').values_list('agent_id', flat=True)
        )
        seller_assignments = set(
            file.agent_assignments.filter(side='seller').values_list('agent_id', flat=True)
        )
        self.assertEqual(buyer_assignments, {self.agent_b.pk, self.agent_a.pk})
        self.assertEqual(seller_assignments, {self.agent_a.pk, self.agent_b.pk})
        # No duplicate assignment row was created for repeated same-side agent.
        self.assertEqual(file.agent_assignments.count(), 4)
        file.refresh_from_db()
        self.assertEqual(BillingSide.objects.get(file=file, side='buyer').agent, self.agent_b)
        self.assertEqual(BillingSide.objects.get(file=file, side='seller').agent, self.agent_a)
        edit_page = self.client.get(f'/files/{file.pk}/edit/')
        self.assertContains(edit_page, 'Alice Alpha')
        self.assertContains(edit_page, 'Bob Beta')


class AddressAutocompleteTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('addr@cbelite.ca', first='Addr', last='Agent')
        self.other = create_agent('addr.other@cbelite.ca', first='Other', last='Addr')

    def test_local_suggestions_are_scoped_for_agents_and_include_city_postal(self):
        own_file = create_file(
            self.agent, '900 Newer Street', city='Winnipeg', postal_code='R3C 2B2',
        )
        create_file(
            self.other, '901 Other Secret Street', city='Winnipeg', postal_code='R3C 9Z9',
        )
        contact = Contact.objects.create(
            first_name='Manual', last_name='Person', address='902 Contact Lane',
            city='Brandon', province='MB', postal_code='R7A 1A1', country='Canada',
        )
        FileContact.objects.create(file=own_file, contact=contact, role='buyer')

        client = Client()
        client.force_login(self.agent.user)
        response = client.get('/address-suggestions/?q=Newer')
        self.assertEqual(response.status_code, 200)
        results = response.json()['results']
        self.assertEqual(results[0]['address'], '900 Newer Street')
        self.assertEqual(results[0]['city'], 'Winnipeg')
        self.assertEqual(results[0]['postal_code'], 'R3C 2B2')

        hidden = client.get('/address-suggestions/?q=Other Secret')
        self.assertEqual(hidden.json()['results'], [])

        contact_result = client.get('/address-suggestions/?q=Contact Lane').json()['results']
        self.assertEqual(contact_result[0]['city'], 'Brandon')
        self.assertEqual(contact_result[0]['province'], 'MB')
        self.assertEqual(contact_result[0]['postal_code'], 'R7A 1A1')
        self.assertEqual(Contact.objects.count(), 1)

    def test_manual_entry_is_always_allowed_without_autocomplete_match(self):
        client = Client()
        client.force_login(self.agent.user)
        payload = file_form_payload(
            self.agent, address='999 Brand New Construction Way',
            city='Steinbach', postal_code='R5G 1A1',
        )
        payload.update({
            'type': 'residential', 'deal_type': 'new_home', 'mls_no': 'MLS999',
            'representation': 'buyer', 'primary_crm_contact': '',
            'primary_crm_contact_role': '', 'offer_date': '2026-12-01',
            'condition_removal_date': '', 'mortgage_condition_date': '',
            'inspection_condition_date': '', 'lawyer_condition_date': '',
            'other_condition_date': '', 'other_condition_text': '',
            'possession_date': '2027-01-15', 'list_date': '',
        })
        response = client.post('/my-files/add/', payload)
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='999 Brand New Construction Way')
        self.assertEqual(file.city, 'Steinbach')
        self.assertEqual(file.postal_code, 'R5G 1A1')
        self.assertIsNone(file.file_number)


class SecurityAndNotificationTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('secure@cbelite.ca', first='Secure', last='Agent')
        self.file = create_file(
            self.agent, '950 Secure Street', status='pending', review_status='draft',
            created_by=self.agent.user, file_number=None,
        )

    def test_agent_cannot_use_admin_endpoints_or_status_fields(self):
        client = Client()
        client.force_login(self.agent.user)
        for url, data in (
            (f'/files/{self.file.pk}/assign-file-number/', {'file_number': '001'}),
            (f'/files/{self.file.pk}/reactivate/', {}),
            (f'/files/{self.file.pk}/approve/', {'file_number': '001'}),
            (f'/files/{self.file.pk}/void/', {'reason': 'No'}),
            (f'/files/{self.file.pk}/internal-comments/', {'body': 'No'}),
        ):
            response = client.post(url, data)
            self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        self.file.refresh_from_db()
        self.assertIsNone(self.file.file_number)
        self.assertEqual(self.file.status, 'pending')
        self.assertEqual(self.file.review_status, 'draft')
        self.assertFalse(FileInternalComment.objects.exists())

    def test_unsaved_warning_dialog_and_save_next_redirect_work_safely(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get('/my-files/add/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'You have unsaved changes. Would you like to save before leaving?')
        self.assertContains(page, 'data-unsaved-save')
        self.assertContains(page, 'data-unsaved-discard')
        self.assertContains(page, 'data-unsaved-cancel')
        admin_client = Client()
        admin_client.force_login(self.admin)
        admin_page = admin_client.get('/files/add/')
        self.assertContains(admin_page, 'data-dirty-form')
        self.assertContains(admin_page, 'data-next-redirect')
        response = admin_client.post('/files/add/', file_form_payload(
            self.agent, address='951 Save Next Road', next='/files/',
        ))
        self.assertRedirects(response, '/files/')
        # External next targets are ignored.
        response = admin_client.post('/files/add/', file_form_payload(
            self.agent, address='952 External Next Road', next='https://evil.example/',
        ))
        created = TransactionFile.objects.get(address='952 External Next Road')
        self.assertRedirects(response, f'/files/{created.pk}/')

    def test_duplicate_flash_messages_are_deduplicated_and_js_has_no_input_toasts(self):
        rendered = Template(
            '{% load portal_tags %}{% for m in messages|unique_messages %}{{ m }}|{% endfor %}'
        ).render(Context({'messages': ['Saved', 'Saved', 'Other']}))
        self.assertEqual(rendered, 'Saved|Other|')
        from pathlib import Path
        js = Path('static/js/app.js').read_text()
        self.assertNotIn("addEventListener('blur'", js)
        self.assertIn("data-unsaved-save", Path('templates/base.html').read_text())
        self.assertIn("You have unsaved changes. Would you like to save before leaving?", Path('templates/base.html').read_text())

    def test_internal_comment_csrf_and_reactivate_require_post_and_admin(self):
        admin_client = Client()
        admin_client.force_login(self.admin)
        self.assertEqual(admin_client.get(f'/files/{self.file.pk}/reactivate/').status_code, 405)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        response = csrf_client.post(
            f'/files/{self.file.pk}/internal-comments/', {'body': 'Missing token'},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(FileInternalComment.objects.exists())
