"""Client video-note requirements: multi-agent files, review, conditions, privacy."""
from datetime import date, timedelta

from django.test import Client, TestCase
from django.utils import timezone

from agents.models import AgentCommissionRecord, FileCapPosting
from agents.reminders import agent_action_items, home_followup_groups
from billing.models import BillingSide
from billing.services import ensure_billing_sides
from contacts.models import Contact, FileContact
from core.models import AuditLog
from crm.models import CrmActivity, CrmContact
from tests.helpers import (
    create_admin, create_agent, create_file, file_form_payload,
)
from transactions.models import (
    AgentFileAction, AgentPayout, FileAgentAssignment, FileCondition,
    FileReviewComment, TransactionFile, TrustBalancePayment, TrustDeposit,
    TrustPayout,
)
from transactions.operations import sync_file_assignments
from transactions.services import (
    assigned_agents, file_calendar_date_events, side_agent_lists,
)


class MultiAgentAssignmentTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent_a = create_agent('co.a@cbelite.ca', 'Alice', 'Alpha')
        self.agent_b = create_agent('co.b@cbelite.ca', 'Bob', 'Beta')
        self.other = create_agent('co.other@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.admin)

    def test_admin_adds_two_buyer_agents_and_both_see_file_only_they_can_access(self):
        payload = file_form_payload(
            self.agent_a, address='80 Co-Agent Road', representation='buyer',
        )
        payload['buyer_co_agents'] = [self.agent_b.pk]
        response = self.client.post('/files/add/', payload)
        self.assertRedirects(
            response, f"/files/{TransactionFile.objects.get(address='80 Co-Agent Road').pk}/",
        )
        file = TransactionFile.objects.get(address='80 Co-Agent Road')
        assignments = set(
            FileAgentAssignment.objects.filter(file=file).values_list('agent_id', 'side')
        )
        self.assertEqual(assignments, {
            (self.agent_a.pk, 'buyer'), (self.agent_b.pk, 'buyer'),
        })
        self.assertEqual(
            {agent.pk for agent in side_agent_lists(file)['buyer']},
            {self.agent_a.pk, self.agent_b.pk},
        )
        self.assertEqual(
            {agent.pk for agent in assigned_agents(file)},
            {self.agent_a.pk, self.agent_b.pk},
        )
        # Billing keeps the original primary agent; no duplicated side rows.
        self.assertEqual(
            BillingSide.objects.get(file=file, side='buyer').agent, self.agent_a,
        )

        for agent in (self.agent_a, self.agent_b):
            client = Client()
            client.force_login(agent.user)
            listing = client.get('/my-files/')
            self.assertEqual(listing.status_code, 200)
            self.assertContains(listing, '80 Co-Agent Road')
            self.assertEqual(listing.context['page_obj'].paginator.count, 1)
            detail = client.get(f'/my-files/{file.pk}/')
            self.assertEqual(detail.status_code, 200)
            self.assertContains(detail, '80 Co-Agent Road')
            self.assertContains(detail, 'Alice Alpha')
            self.assertContains(detail, 'Bob Beta')

        other_client = Client()
        other_client.force_login(self.other.user)
        self.assertEqual(other_client.get(f'/my-files/{file.pk}/').status_code, 404)
        other_list = other_client.get('/my-files/')
        self.assertNotContains(other_list, '80 Co-Agent Road')
        self.assertEqual(other_client.get(f'/my-files/{file.pk}/edit/').status_code, 404)
        self.assertEqual(other_client.post(f'/my-files/{file.pk}/reply/', {
            'comment': 'Intruder',
        }).status_code, 404)

    def test_same_agent_on_both_sides_does_not_duplicate_file_rows_or_labels(self):
        payload = file_form_payload(
            self.agent_a, address='81 Dual Same Road', representation='dual',
            dual_agent_mode='same',
        )
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='81 Dual Same Road')
        self.assertEqual(
            FileAgentAssignment.objects.filter(file=file, agent=self.agent_a).count(), 2,
        )
        self.assertEqual(side_agent_lists(file)['buyer'], [self.agent_a])
        self.assertEqual(side_agent_lists(file)['seller'], [self.agent_a])
        self.assertEqual(assigned_agents(file), [self.agent_a])
        agent_client = Client()
        agent_client.force_login(self.agent_a.user)
        listing = agent_client.get('/my-files/')
        self.assertEqual(listing.context['page_obj'].paginator.count, 1)
        self.assertContains(listing, '81 Dual Same Road')
        detail = agent_client.get(f'/my-files/{file.pk}/')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.context['file'].assigned_agents_label.count('Alice Alpha'), 1)

    def test_co_assigned_agent_does_not_get_creator_private_crm_access(self):
        crm = CrmContact.objects.create(
            agent=self.agent_a, name='Creator Private Buyer',
            email='creator.buyer@example.ca', phone='204-555-0101',
            notes='CREATOR PRIVATE CRM NOTE', classification='customer',
        )
        file = create_file(
            self.agent_a, '82 CRM Privacy Road', representation='buyer',
            created_by=self.agent_a.user, review_status='approved',
            primary_crm_contact=crm, primary_crm_contact_role='buyer',
        )
        sync_file_assignments(file, buyer_agents=[self.agent_a, self.agent_b],
                              seller_agents=[], actor=None)
        agent_b_client = Client()
        agent_b_client.force_login(self.agent_b.user)

        detail = agent_b_client.get(f'/my-files/{file.pk}/')
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, '82 CRM Privacy Road')
        self.assertNotContains(detail, 'CREATOR PRIVATE CRM NOTE')
        # CRM routes stay private to the owning agent.
        self.assertEqual(
            agent_b_client.get(f'/crm/contacts/{crm.pk}/').status_code, 404,
        )
        self.assertEqual(agent_b_client.post(f'/crm/contacts/{crm.pk}/activity/', {
            'kind': 'call', 'subject': 'Intruder',
            'completed_on': timezone.localdate().isoformat(),
        }).status_code, 404)
        self.assertFalse(CrmActivity.objects.filter(crm_contact=crm).exists())
        crm_list = agent_b_client.get('/crm/contacts/')
        self.assertNotContains(crm_list, 'Creator Private Buyer')
        self.assertNotContains(crm_list, 'CREATOR PRIVATE CRM NOTE')

        # Admin office also never sees the private CRM notes through the file.
        admin_detail = self.client.get(f'/files/{file.pk}/')
        self.assertNotContains(admin_detail, 'CREATOR PRIVATE CRM NOTE')

    def test_agent_and_office_contacts_can_be_viewed_by_co_assigned_agent(self):
        file = create_file(
            self.agent_a, '83 Shared Contact Road', representation='buyer',
            created_by=self.agent_a.user, review_status='approved',
        )
        sync_file_assignments(file, buyer_agents=[self.agent_a, self.agent_b],
                              seller_agents=[], actor=None)
        agent_a_client = Client()
        agent_a_client.force_login(self.agent_a.user)
        shared = Contact.objects.create(
            first_name='Shared', last_name='Buyer', email='shared.buyer@example.ca',
        )
        # Agents can match shared contacts already attached to one of their
        # assigned files; attach it to another file of the same agent first.
        other_file = create_file(
            self.agent_a, '83 Other Assigned Road', representation='buyer',
            created_by=self.agent_a.user, review_status='approved',
        )
        sync_file_assignments(other_file, buyer_agents=[self.agent_a],
                              seller_agents=[], actor=None)
        seed_link = FileContact(file=other_file, contact=shared, role='buyer')
        seed_link.apply_snapshot()
        seed_link.save()
        response = agent_a_client.post(f'/files/{file.pk}/contacts/add/', {
            'role': 'buyer', 'link_mode': 'link', 'source_contact': shared.pk,
            'crm_source_contact': '',
            'first_name': '', 'last_name': '', 'company': '', 'address': '',
            'city': '', 'country': '', 'province': '', 'postal_code': '',
            'phone': '', 'mobile': '', 'email': '', 'dob': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(FileContact.objects.filter(
            file=file, contact=shared, role='buyer',
        ).exists())

        # Office adds another permitted contact.
        office_contact = Contact.objects.create(
            first_name='Office', last_name='Lawyer', company='Law Firm',
        )
        response = self.client.post(f'/files/{file.pk}/contacts/add/', {
            'role': 'lawyer_buyer', 'link_mode': 'link', 'source_contact': office_contact.pk,
            'first_name': '', 'last_name': '', 'company': '', 'address': '',
            'city': '', 'country': '', 'province': '', 'postal_code': '',
            'phone': '', 'mobile': '', 'email': '', 'dob': '',
        })
        self.assertEqual(response.status_code, 302)

        # Co-assigned agent sees both file contacts without seeing private CRM.
        agent_b_client = Client()
        agent_b_client.force_login(self.agent_b.user)
        contacts_page = agent_b_client.get(f'/my-files/{file.pk}/?tab=contacts')
        self.assertEqual(contacts_page.status_code, 200)
        self.assertContains(contacts_page, 'Shared Buyer')
        self.assertContains(contacts_page, 'Law Firm')
        self.assertContains(contacts_page, 'Office Lawyer')


class FileReviewConversationAndFinalizeTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('review.flow@cbelite.ca', 'Review', 'Agent')
        self.co_agent = create_agent('review.co@cbelite.ca', 'Co', 'Agent')
        self.other = create_agent('review.other@cbelite.ca', 'Other', 'Agent')
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        self.today = timezone.localdate()

    def _draft(self, **extra):
        defaults = {
            'status': 'pending', 'review_status': 'under_review',
            'created_by': self.agent.user, 'representation': 'buyer',
            'comments': 'OFFICE INTERNAL SECRET',
            'commission_note': 'OFFICE COMMISSION NOTE SECRET',
            'sale_price_cents': None,
        }
        defaults.update(extra)
        file = create_file(self.agent, defaults.pop('address', '90 Review Flow Road'), **defaults)
        sync_file_assignments(file, buyer_agents=[self.agent, self.co_agent],
                              seller_agents=[], actor=None)
        ensure_billing_sides(file)
        return file

    def test_admin_review_message_reaches_assigned_agents_and_reply_resolve_flow(self):
        file = self._draft()
        response = self.admin_client.post(f'/files/{file.pk}/review-comment/', {
            'comment': 'Please confirm the buyer spelling and upload the corrected draft.',
        })
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        self.assertEqual(file.review_comments.count(), 1)
        message = file.review_comments.get()
        self.assertEqual(message.author, self.admin)
        self.assertFalse(message.is_correction_request)
        self.assertFalse(message.is_resolved)
        self.assertTrue(AgentFileAction.objects.filter(
            file=file, action='comment_added',
        ).exists())

        # Both assigned agents see the conversation message with author/role/time.
        for agent in (self.agent, self.co_agent):
            client = Client()
            client.force_login(agent.user)
            detail = client.get(f'/my-files/{file.pk}/')
            self.assertContains(detail, 'File review conversation')
            self.assertContains(detail, 'Please confirm the buyer spelling')
            self.assertContains(detail, 'Administrator')
            self.assertContains(detail, 'Needs attention')
            self.assertNotContains(detail, 'OFFICE INTERNAL SECRET')
            self.assertNotContains(detail, 'OFFICE COMMISSION NOTE SECRET')
            self.assertNotContains(detail, '?tab=trust')

        # Assigned agent reply is recorded and audited.
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        reply = agent_client.post(f'/my-files/{file.pk}/reply/', {
            'comment': 'Buyer spelling confirmed — corrected draft attached.',
        })
        self.assertRedirects(reply, f'/my-files/{file.pk}/')
        reply_comment = file.review_comments.order_by('pk').last()
        self.assertEqual(reply_comment.author, self.agent.user)
        self.assertEqual(reply_comment.author_role_label, 'Agent')
        self.assertFalse(reply_comment.is_correction_request)
        self.assertContains(agent_client.get(f'/my-files/{file.pk}/'), 'Buyer spelling confirmed')
        self.assertTrue(AuditLog.objects.filter(
            action='Agent file review reply added', object_id=str(file.pk),
        ).exists())

        # Unassigned agent has no access to conversation or reply endpoint.
        other_client = Client()
        other_client.force_login(self.other.user)
        self.assertEqual(other_client.get(f'/my-files/{file.pk}/').status_code, 404)
        self.assertEqual(other_client.post(f'/my-files/{file.pk}/reply/', {
            'comment': 'Unauthorized reply',
        }).status_code, 404)
        self.assertFalse(FileReviewComment.objects.filter(body='Unauthorized reply').exists())

        # Admin marks the message addressed.
        response = self.admin_client.post(
            f'/files/{file.pk}/review-comments/{message.pk}/resolve/',
        )
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        message.refresh_from_db()
        self.assertTrue(message.is_resolved)
        self.assertEqual(message.resolved_by, self.admin)
        self.assertIsNotNone(message.resolved_at)
        admin_detail = self.admin_client.get(f'/files/{file.pk}/?tab=details')
        self.assertContains(admin_detail, 'Addressed')
        self.assertContains(admin_detail, 'OFFICE INTERNAL SECRET')
        self.assertContains(admin_detail, 'OFFICE COMMISSION NOTE SECRET')

    def test_correction_request_agent_edit_resubmit_resolves_and_combined_finalize(self):
        file = self._draft()
        response = self.admin_client.post(f'/files/{file.pk}/review-comment/', {
            'comment': 'Correct the postal code before approval.',
            'request_corrections': '1',
        })
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'corrections_requested')
        self.assertIsNotNone(file.corrections_requested_at)
        correction = file.review_comments.get()
        self.assertTrue(correction.is_correction_request)
        self.assertFalse(correction.is_resolved)
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        detail = agent_client.get(f'/my-files/{file.pk}/')
        self.assertContains(detail, 'Corrections requested')
        self.assertContains(detail, 'Correct the postal code')

        # Agent can edit while corrections requested; still not finalized.
        payload = file_form_payload(
            self.agent, address=file.address, postal_code='R3C 9Z9',
            representation='buyer', primary_crm_contact='',
            primary_crm_contact_role='', offer_date='2026-11-01',
            acceptance_date='2026-11-02', possession_date='2026-12-15',
        )
        edit = agent_client.post(f'/my-files/{file.pk}/edit/', payload)
        self.assertRedirects(edit, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.postal_code, 'R3C 9Z9')
        self.assertEqual(file.review_status, 'corrections_requested')
        # Agent cannot edit Internal Comments or trust values via crafted POST.
        self.assertEqual(file.comments, 'OFFICE INTERNAL SECRET')
        self.assertEqual(file.trust_balance_cents, None)

        submit = agent_client.post(f'/my-files/{file.pk}/submit/')
        self.assertRedirects(submit, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')
        correction.refresh_from_db()
        self.assertTrue(correction.is_resolved)
        self.assertEqual(correction.resolved_by, self.agent.user)
        self.assertTrue(AgentFileAction.objects.filter(
            file=file, action='resubmitted',
        ).exists())

        # Combined Review & Finalize with missing required sale price blocks.
        self.assertContains(
            self.admin_client.get(f'/files/{file.pk}/review-finalize/'),
            'Review &amp; Finalize for Billing',
        )
        blocked = self.admin_client.post(f'/files/{file.pk}/review-finalize/', {
            'sale_price': '', 'expected_agent_payout': '9000',
            'pending_date': '2026-11-10', 'close_date': '2026-12-10',
            'payout_date': '2026-12-15', 'comments': 'Reviewed internally',
            'commission_note': 'Human note', 'deal_type': 'new_home',
        })
        self.assertEqual(blocked.status_code, 200)
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')
        self.assertEqual(file.status, 'pending')
        self.assertFalse(FileCapPosting.objects.filter(file=file).exists())

        # A valid combined action transitions both states atomically.
        response = self.admin_client.post(f'/files/{file.pk}/review-finalize/', {
            'sale_price': '500000', 'expected_agent_payout': '9000',
            'pending_date': '2026-11-10', 'close_date': '2026-12-10',
            'payout_date': '2026-12-15', 'comments': 'Reviewed internally',
            'commission_note': 'Human note', 'deal_type': 'new_home',
        })
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'approved')
        self.assertEqual(file.status, 'active')
        self.assertEqual(file.reviewed_by, self.admin)
        self.assertIsNotNone(file.reviewed_at)
        self.assertIsNotNone(file.billing_pushed_on)
        self.assertEqual(file.sale_price_cents, 50_000_000)
        self.assertEqual(file.expected_agent_payout_cents, 900_000)
        self.assertEqual(file.deal_type, 'new_home')
        self.assertEqual(file.comments, 'OFFICE INTERNAL SECRET')
        self.assertEqual(file.commission_note, 'OFFICE COMMISSION NOTE SECRET')
        self.assertTrue(file.review_comments.filter(is_resolved=False).count() == 0)
        self.assertEqual(AgentFileAction.objects.filter(
            file=file, action='approved',
        ).count(), 1)
        self.assertTrue(AuditLog.objects.filter(
            action='Agent file approved and finalized for billing', object_id=str(file.pk),
        ).exists())
        # Approval/finalization creates no trust, cap posting, payment or payout.
        self.assertFalse(FileCapPosting.objects.filter(file=file).exists())
        self.assertFalse(TrustDeposit.objects.filter(file=file).exists())
        self.assertFalse(TrustBalancePayment.objects.filter(file=file).exists())
        self.assertFalse(TrustPayout.objects.filter(file=file).exists())
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())

        # Repeating the same action is idempotent (no duplicate approval audit).
        again = self.admin_client.post(f'/files/{file.pk}/review-finalize/', {
            'sale_price': '500000', 'expected_agent_payout': '9000',
            'pending_date': '2026-11-10', 'close_date': '2026-12-10',
            'payout_date': '2026-12-15', 'comments': 'Reviewed internally',
            'commission_note': 'Human note', 'deal_type': 'new_home',
        })
        self.assertEqual(again.status_code, 302)
        self.assertEqual(AgentFileAction.objects.filter(
            file=file, action='approved',
        ).count(), 1)

        # Agents cannot edit protected fields after finalization, even by crafted POST.
        edit_after = agent_client.get(f'/my-files/{file.pk}/edit/')
        self.assertEqual(edit_after.status_code, 302)
        self.assertEqual(edit_after['Location'], f'/my-files/{file.pk}/')
        forged = agent_client.post(f'/my-files/{file.pk}/edit/', dict(
            payload, address='Forged Way', sale_price='1',
        ))
        self.assertEqual(forged.status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.address, '90 Review Flow Road')
        self.assertEqual(file.sale_price_cents, 50_000_000)
        self.assertEqual(file.comments, 'OFFICE INTERNAL SECRET')
        self.assertEqual(file.deal_type, 'new_home')
        self.assertTrue(TransactionFile.objects.filter(pk=file.pk).exists())
        # Agent cannot delete after submission/finalization.
        delete = agent_client.post(f'/my-files/{file.pk}/delete/')
        self.assertEqual(delete.status_code, 302)
        self.assertTrue(TransactionFile.objects.filter(pk=file.pk).exists())
        # Agent cannot add conditions after approval even through direct POST.
        self.assertEqual(agent_client.post(f'/files/{file.pk}/conditions/add/', {
            'condition_type': 'other', 'custom_label': 'Forged',
            'deadline': '2026-12-01', 'notes': '',
        }).status_code, 302)
        self.assertFalse(FileCondition.objects.filter(file=file, custom_label='Forged').exists())

        # Admin retains authorized changes through the office workflow.
        admin_edit = self.admin_client.post(f'/files/{file.pk}/details/', {
            'sale_price': '505000', 'list_price': '510000',
            'expected_agent_payout': '9000', 'pending_date': '2026-11-10',
            'close_date': '2026-12-10', 'payout_date': '',
            'billing_pushed_on': file.billing_pushed_on.isoformat(),
            'comments': 'Updated office comments',
            'commission_note': 'Updated office note',
        })
        self.assertEqual(admin_edit.status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.sale_price_cents, 50_500_000)
        self.assertEqual(file.comments, 'Updated office comments')
        self.assertTrue(AuditLog.objects.filter(
            action='Commission note updated', object_id=str(file.pk),
        ).exists())
        note_audit = AuditLog.objects.filter(
            action='Commission note updated', object_id=str(file.pk),
        ).latest('pk')
        self.assertNotIn('Updated office note', note_audit.summary)

    def test_commission_note_is_office_only_and_does_not_change_calculations(self):
        file = self._draft(
            review_status='approved', status='active', sale_price_cents=50_000_000,
        )
        from decimal import Decimal
        BillingSide.objects.filter(file=file, side='buyer').update(
            commission_mode='$', entered_value=Decimal('10000'),
            commission_amount_cents=1_000_000, gst_cents=50_000,
            total_cents=1_050_000, calculation_state='draft',
        )
        from billing.services import billing_sides_summary
        before = billing_sides_summary(file)['buyer']['values']['total_cents']
        self.assertEqual(before, 1_050_000)
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        admin_detail = self.admin_client.get(f'/files/{file.pk}/?tab=details')
        self.assertContains(admin_detail, 'Commission note (office only')
        self.assertContains(admin_detail, 'OFFICE COMMISSION NOTE SECRET')
        self.assertNotContains(agent_client.get(f'/my-files/{file.pk}/'), 'OFFICE COMMISSION NOTE SECRET')
        self.assertNotContains(agent_client.get(f'/my-files/{file.pk}/'), 'OFFICE INTERNAL SECRET')
        response = self.admin_client.post(f'/files/{file.pk}/details/', {
            'sale_price': '500000', 'list_price': '', 'expected_agent_payout': '',
            'pending_date': '', 'close_date': '', 'payout_date': '',
            'billing_pushed_on': '', 'comments': 'OFFICE INTERNAL SECRET',
            'commission_note': 'New human reference note only',
        })
        self.assertEqual(response.status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.commission_note, 'New human reference note only')
        self.assertEqual(
            billing_sides_summary(file)['buyer']['values']['total_cents'], before,
        )
        self.assertFalse(FileCapPosting.objects.filter(file=file).exists())
        self.assertNotContains(
            agent_client.get(f'/my-files/{file.pk}/'), 'New human reference note only',
        )


class FileConditionTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('conditions.agent@cbelite.ca', 'Cond', 'Agent')
        self.co_agent = create_agent('conditions.co@cbelite.ca', 'Co', 'Agent')
        self.today = timezone.localdate()
        self.file = create_file(
            self.agent, '95 Condition Road', representation='buyer',
            status='active', review_status='approved', created_by=self.agent.user,
            condition_removal_date=self.today + timedelta(days=20),
        )
        sync_file_assignments(
            self.file, buyer_agents=[self.agent, self.co_agent],
            seller_agents=[], actor=None,
        )
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)

    def _add(self, **payload):
        base = {
            'condition_type': 'mortgage', 'custom_label': '',
            'deadline': (self.today + timedelta(days=3)).isoformat(), 'notes': '',
        }
        base.update(payload)
        return self.admin_client.post(f'/files/{self.file.pk}/conditions/add/', base)

    def test_condition_types_custom_text_multiple_rows_and_delete_audit(self):
        self.assertEqual(self._add(condition_type='mortgage').status_code, 302)
        self.assertEqual(self._add(condition_type='inspection', notes='First').status_code, 302)
        self.assertEqual(self._add(condition_type='inspection', notes='Second').status_code, 302)
        self.assertEqual(self._add(condition_type='lawyer').status_code, 302)
        # Other requires custom text and rejects blank.
        self.assertEqual(self._add(condition_type='other', custom_label='').status_code, 302)
        self.assertFalse(FileCondition.objects.filter(file=self.file, condition_type='other').exists())
        self.assertEqual(self._add(
            condition_type='other', custom_label='Sale of buyer’s condo condition',
            deadline=(self.today + timedelta(days=6)).isoformat(),
        ).status_code, 302)
        self.assertEqual(FileCondition.objects.filter(file=self.file).count(), 5)
        self.assertEqual(FileCondition.objects.filter(
            file=self.file, condition_type='inspection',
        ).count(), 2)
        other = FileCondition.objects.get(file=self.file, condition_type='other')
        self.assertEqual(
            other.display_name, 'Sale of buyer’s condo condition',
        )
        self.file.refresh_from_db()
        self.assertEqual(self.file.condition_removal_date, self.today + timedelta(days=20))
        audits = AuditLog.objects.filter(action='File condition added', object_id__isnull=False)
        self.assertGreaterEqual(audits.count(), 5)

        # Calendar date events expose exact custom and category condition names/dates.
        events = file_calendar_date_events(self.file)
        titles = ' | '.join(event['title'] for event in events)
        self.assertIn('Mortgage approval –', titles)
        self.assertIn('Home inspection –', titles)
        self.assertIn('Sale of buyer’s condo condition', titles)
        self.assertEqual(
            next(event for event in events if event['kind'] == f'condition_{other.pk}')['event_date'],
            self.today + timedelta(days=6),
        )

        # Delete is audited; other rows and legacy dates remain.
        delete = self.admin_client.post(
            f'/files/{self.file.pk}/conditions/{other.pk}/delete/',
        )
        self.assertEqual(delete.status_code, 302)
        self.assertFalse(FileCondition.objects.filter(pk=other.pk).exists())
        self.assertEqual(FileCondition.objects.filter(file=self.file).count(), 4)
        audit = AuditLog.objects.filter(action='File condition removed').latest('pk')
        self.assertIn('Sale of buyer’s condo condition', audit.summary)
        self.file.refresh_from_db()
        self.assertEqual(self.file.condition_removal_date, self.today + timedelta(days=20))

    def test_file_followups_show_exact_condition_name_and_date_to_all_assigned_agents(self):
        deadline = self.today + timedelta(days=4)
        self._add(
            condition_type='other', custom_label='Well water test condition',
            deadline=deadline.isoformat(),
        )
        self._add(condition_type='mortgage', deadline=(self.today + timedelta(days=2)).isoformat())
        for agent in (self.agent, self.co_agent):
            items = agent_action_items(agent, today=self.today, horizon_days=60)
            condition_items = [
                item for item in items
                if item.get('kind') == 'condition_removal'
                or item.get('source_type') == 'file_condition'
            ]
            titles = [item['title'] for item in condition_items]
            self.assertTrue(any('Well water test condition' in title for title in titles))
            self.assertTrue(any('Mortgage approval' in title for title in titles))
            custom_item = next(
                item for item in condition_items
                if 'Well water test condition' in item['title']
            )
            self.assertEqual(custom_item['due_date'], deadline)
            self.assertEqual(custom_item['url'], f'/my-files/{self.file.pk}/')
            groups = home_followup_groups(agent, items, today=self.today)
            file_keys = [item['key'] for item in groups['file']]
            self.assertEqual(len(file_keys), len(set(file_keys)))
            self.assertTrue(any(
                'Well water test condition' in item['title']
                for item in groups['file']
            ))

        # Assigned co-agent sees the conditions in the file detail page.
        client = Client()
        client.force_login(self.co_agent.user)
        detail = client.get(f'/my-files/{self.file.pk}/')
        self.assertContains(detail, 'Well water test condition')
        self.assertContains(detail, f'{deadline:%b} {deadline.day}, {deadline.year}')
        self.assertNotContains(detail, 'Add condition')

    def test_agent_draft_can_add_condition_and_is_redirected_back_to_my_files(self):
        draft = create_file(
            self.agent, '96 Agent Condition Road', representation='buyer',
            status='pending', review_status='draft', created_by=self.agent.user,
        )
        sync_file_assignments(draft, buyer_agents=[self.agent], seller_agents=[], actor=None)
        client = Client()
        client.force_login(self.agent.user)
        page = client.get(f'/my-files/{draft.pk}/edit/')
        self.assertContains(page, 'Add condition')
        response = client.post(f'/files/{draft.pk}/conditions/add/', {
            'condition_type': 'other', 'custom_label': 'Condo document review',
            'deadline': (self.today + timedelta(days=5)).isoformat(), 'notes': '',
        })
        self.assertRedirects(response, f'/my-files/{draft.pk}/')
        self.assertTrue(FileCondition.objects.filter(
            file=draft, custom_label='Condo document review',
        ).exists())

        # Co-assigned read-only agent cannot add conditions to a submitted/finalized file.
        self.assertEqual(client.post(f'/files/{self.file.pk}/conditions/add/', {
            'condition_type': 'lawyer',
            'deadline': (self.today + timedelta(days=5)).isoformat(), 'notes': '',
        }).status_code, 302)
        self.assertFalse(FileCondition.objects.filter(
            file=self.file, condition_type='lawyer',
        ).exists())

    def test_file_list_rows_are_clickable_and_keyboard_accessible(self):
        client = Client()
        client.force_login(self.agent.user)
        page = client.get('/my-files/')
        self.assertContains(page, f'data-row-href="/my-files/{self.file.pk}/"')
        self.assertContains(page, 'tabindex="0" role="link"')
        self.assertContains(
            page, f'aria-label="Open file {self.file.file_number}, {self.file.address}"',
        )
        # Filters render file conditions via same context source; no JS-only hidden link.
        self.assertContains(page, 'aria-live="polite"')
