"""Office correction/comment workflow and primary CRM contact linking."""
from django.test import Client, TestCase

from contacts.models import Contact, FileContact
from crm.models import CrmContact
from tests.helpers import create_admin, create_agent, create_file, file_form_payload
from transactions.models import AgentFileAction, FileReviewComment, TransactionFile


class DealReviewCorrectionTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('review.agent@cbelite.ca', 'Review', 'Agent')
        self.other = create_agent('review.other@cbelite.ca', 'Other', 'Agent')
        self.crm_contact = CrmContact.objects.create(
            agent=self.agent, name='Buyer Contact', email='buyer@example.ca',
            notes='Private buyer notes', classification='customer',
        )
        self.client.force_login(self.agent.user)

    def _payload(self, **extra):
        payload = file_form_payload(
            self.agent, address='50 Corrections Road', representation='buyer', acceptance_date='2026-11-02',
        )
        payload.update({
            'primary_crm_contact': self.crm_contact.pk,
            'primary_crm_contact_role': 'buyer',
        })
        payload.update(extra)
        return payload

    def _draft(self, **extra):
        response = self.client.post('/my-files/add/', self._payload(**extra))
        self.assertEqual(response.status_code, 302)
        return TransactionFile.objects.get(pk=response.url.rstrip('/').split('/')[-1])

    def _admin(self):
        client = Client()
        client.force_login(self.admin)
        return client

    def test_agent_links_one_primary_crm_contact_with_role(self):
        file = self._draft()
        self.assertEqual(file.primary_crm_contact, self.crm_contact)
        self.assertEqual(file.primary_crm_contact_role, 'buyer')
        detail = self.client.get(f'/my-files/{file.pk}/')
        self.assertContains(detail, 'Primary CRM contact')
        self.assertContains(detail, 'Buyer Contact')
        self.assertNotContains(detail, 'Private buyer notes')
        # Existing multiple file contacts remain independent.
        link = FileContact.objects.create(file=file, contact=Contact.objects.create(
            first_name='Existing', last_name='Seller',
        ), role='seller')
        self.assertTrue(file.file_contacts.filter(pk=link.pk).exists())
        self.assertGreaterEqual(file.file_contacts.count(), 2)

    def test_primary_crm_contact_role_is_required_and_cannot_be_another_agents(self):
        payload = self._payload(representation='dual', primary_crm_contact_role='')
        response = self.client.post('/my-files/add/', payload)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Buyer or Seller')
        other_contact = CrmContact.objects.create(agent=self.other, name='Other Private')
        response = self.client.post('/my-files/add/', self._payload(
            primary_crm_contact=other_contact.pk,
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Select a valid choice')
        self.assertFalse(TransactionFile.objects.filter(address='50 Corrections Road').exists())

    def test_office_requests_corrections_agent_edits_resubmits_and_history_is_kept(self):
        file = self._draft()
        self.client.post(f'/my-files/{file.pk}/submit/')
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')
        original_status = file.status

        admin = self._admin()
        response = admin.post(f'/files/{file.pk}/request-corrections/', {
            'comment': 'Add the missing condition details.',
        })
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details', fetch_redirect_response=False)
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'corrections_requested')
        self.assertIsNotNone(file.corrections_requested_at)
        comment = FileReviewComment.objects.get(file=file)
        self.assertTrue(comment.is_correction_request)
        self.assertEqual(comment.body, 'Add the missing condition details.')
        self.assertTrue(AgentFileAction.objects.filter(
            file=file, action='corrections_requested',
        ).exists())

        agent_detail = self.client.get(f'/my-files/{file.pk}/')
        self.assertContains(agent_detail, 'Corrections requested')
        self.assertContains(agent_detail, 'Add the missing condition details.')
        self.assertContains(agent_detail, 'Edit after corrections')
        self.assertContains(agent_detail, 'Resubmit for Review')

        edit = self.client.post(
            f'/my-files/{file.pk}/edit/', self._payload(address='51 Corrected Road'),
        )
        self.assertRedirects(edit, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.address, '51 Corrected Road')
        self.assertEqual(file.review_status, 'corrections_requested')

        delete = self.client.post(f'/my-files/{file.pk}/delete/')
        self.assertRedirects(delete, f'/my-files/{file.pk}/')
        self.assertTrue(TransactionFile.objects.filter(pk=file.pk).exists())
        self.assertTrue(AgentFileAction.objects.filter(
            file=file, action='delete_blocked',
        ).exists())

        resubmit = self.client.post(f'/my-files/{file.pk}/submit/')
        self.assertRedirects(resubmit, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')
        self.assertIsNone(file.corrections_requested_at)
        self.assertTrue(AgentFileAction.objects.filter(
            file=file, action='resubmitted',
        ).exists())
        submissions = AgentFileAction.objects.filter(
            file=file, action__in=['submitted', 'resubmitted'],
        ).order_by('created_at')
        self.assertEqual(submissions.count(), 2)
        self.assertEqual(submissions.last().snapshot['address'], '51 Corrected Road')
        self.assertContains(
            self.client.get(f'/my-files/{file.pk}/'), 'Submission history',
        )

        admin.post(f'/files/{file.pk}/review-comment/', {
            'comment': 'Thanks, checking now.',
        })
        self.assertEqual(FileReviewComment.objects.filter(file=file).count(), 2)
        self.assertTrue(AgentFileAction.objects.filter(file=file, action='comment_added').exists())
        approve = admin.post(f'/files/{file.pk}/approve/')
        self.assertRedirects(approve, f'/files/{file.pk}/?tab=details', fetch_redirect_response=False)
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'approved')
        self.assertEqual(file.status, original_status)
        self.assertEqual(FileReviewComment.objects.filter(file=file).count(), 2)
        self.assertTrue(AgentFileAction.objects.filter(file=file, action='approved').exists())

    def test_correction_request_requires_comment_and_admin_role(self):
        file = self._draft()
        self.client.post(f'/my-files/{file.pk}/submit/')
        admin = self._admin()
        response = admin.post(f'/files/{file.pk}/request-corrections/', {'comment': '  '})
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details', fetch_redirect_response=False)
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')
        self.assertFalse(FileReviewComment.objects.filter(file=file).exists())

        response = self.client.post(f'/files/{file.pk}/request-corrections/', {
            'comment': 'Agent cannot request corrections.',
        })
        self.assertRedirects(response, '/admin-login/')
        response = self.client.post(f'/files/{file.pk}/review-comment/', {
            'comment': 'Agent cannot comment as office.',
        })
        self.assertRedirects(response, '/admin-login/')

    def test_other_agent_cannot_open_corrected_file(self):
        file = self._draft()
        self.client.post(f'/my-files/{file.pk}/submit/')
        self._admin().post(f'/files/{file.pk}/request-corrections/', {'comment': 'Fix it.'})
        self.client.force_login(self.other.user)
        self.assertEqual(self.client.get(f'/my-files/{file.pk}/').status_code, 404)
