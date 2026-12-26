"""Agent draft creation, submission, admin review and action history."""
from django.test import Client, TestCase

from core.models import AuditLog
from tests.helpers import create_admin, create_agent, create_file, file_form_payload
from transactions.models import AgentFileAction, TransactionFile


class AgentFileCreationTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('draft.agent@cbelite.ca', first='Draft', last='Agent')
        self.other_agent = create_agent('other.agent@cbelite.ca', first='Other', last='Agent')
        self.client.force_login(self.agent.user)

    def _payload(self, **extra):
        payload = file_form_payload(
            self.agent, address='40 Draft Street', representation='buyer',
            sale_price='400000', acceptance_date='2026-11-02',
        )
        payload.update(extra)
        return payload

    def _create_draft(self, **extra):
        response = self.client.post('/my-files/add/', self._payload(**extra))
        self.assertEqual(response.status_code, 302)
        file_id = response.url.rstrip('/').split('/')[-1]
        return TransactionFile.objects.get(pk=file_id)

    def _admin_client(self):
        client = Client()
        client.force_login(self.admin)
        return client

    def test_agent_draft_form_has_no_office_selector(self):
        page = self.client.get('/my-files/add/')
        self.assertNotContains(page, 'name="office"')

    def test_agent_can_create_a_draft_assigned_to_themselves(self):
        file = self._create_draft()
        self.assertEqual(file.created_by, self.agent.user)
        self.assertEqual(file.review_status, 'draft')
        self.assertEqual(file.status, 'pending')
        self.assertEqual(file.agent, self.agent)
        self.assertEqual(file.buyer_agent, self.agent)
        # Video 1: agent-created files do not receive an official office number until review.
        self.assertIsNone(file.file_number)
        self.assertEqual(file.display_file_number, '—')
        self.assertTrue(
            AgentFileAction.objects.filter(
                file=file, action='created', agent=self.agent, actor=self.agent.user,
            ).exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.agent.user, action='Agent draft created', object_id=str(file.pk),
            ).exists()
        )

    def test_agent_can_edit_own_draft(self):
        file = self._create_draft()
        response = self.client.post(
            f'/my-files/{file.pk}/edit/',
            self._payload(address='41 Edited Draft Street'),
        )
        self.assertRedirects(response, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.address, '41 Edited Draft Street')
        self.assertEqual(file.review_status, 'draft')
        self.assertEqual(
            AgentFileAction.objects.filter(file=file, action='edited').count(), 1,
        )

    def test_agent_cannot_forge_another_agents_assignment(self):
        response = self.client.post(
            '/my-files/add/', self._payload(agent=self.other_agent.pk),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Select a valid choice')
        self.assertFalse(
            TransactionFile.objects.filter(address='40 Draft Street').exists()
        )

    def test_agent_cannot_view_or_change_another_agents_draft(self):
        other_file = create_file(
            self.other_agent, '42 Other Draft Street', status='pending',
            review_status='draft', created_by=self.other_agent.user,
        )
        self.assertEqual(
            self.client.get(f'/my-files/{other_file.pk}/').status_code, 404,
        )
        for url in (
            f'/my-files/{other_file.pk}/edit/',
            f'/my-files/{other_file.pk}/submit/',
            f'/my-files/{other_file.pk}/delete/',
        ):
            self.assertEqual(self.client.post(url, self._payload()).status_code, 404)

    def test_agent_can_delete_draft_and_action_survives(self):
        file = self._create_draft()
        response = self.client.post(f'/my-files/{file.pk}/delete/')
        self.assertRedirects(response, '/my-files/')
        self.assertFalse(TransactionFile.objects.filter(pk=file.pk).exists())

        action = AgentFileAction.objects.get(
            action='deleted', agent=self.agent, file__isnull=True,
        )
        self.assertIsNone(action.file)
        self.assertEqual(action.file_number, '')
        self.assertEqual(action.agent, self.agent)
        self.assertEqual(action.agent_name, self.agent.full_name)
        self.assertEqual(
            self.client.get(f'/my-files/{file.pk}/').status_code, 404,
        )
        admin_page = self._admin_client().get('/files/agent-created/')
        self.assertContains(admin_page, '40 Draft Street')
        self.assertContains(admin_page, 'Draft deleted')

    def test_submission_moves_to_under_review_and_blocks_edit_and_delete(self):
        file = self._create_draft()
        response = self.client.post(f'/my-files/{file.pk}/submit/')
        self.assertRedirects(response, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')
        self.assertIsNotNone(file.submitted_at)
        self.assertTrue(
            AgentFileAction.objects.filter(file=file, action='submitted').exists()
        )

        edit = self.client.post(
            f'/my-files/{file.pk}/edit/',
            self._payload(address='43 Should Not Change'),
        )
        self.assertRedirects(edit, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.address, '40 Draft Street')

        delete = self.client.post(f'/my-files/{file.pk}/delete/')
        self.assertRedirects(delete, f'/my-files/{file.pk}/')
        self.assertTrue(TransactionFile.objects.filter(pk=file.pk).exists())
        self.assertTrue(
            AgentFileAction.objects.filter(
                file=file, action='delete_blocked',
            ).exists()
        )

    def test_draft_is_not_in_main_files_list_or_overview(self):
        file = self._create_draft()
        admin = self._admin_client()
        main = admin.get('/files/')
        self.assertNotContains(main, '40 Draft Street')
        overview = admin.get('/overview/')
        self.assertNotContains(overview, '40 Draft Street')

    def test_submitted_file_is_listed_for_admin_review(self):
        file = self._create_draft()
        self.client.post(f'/my-files/{file.pk}/submit/')
        admin = self._admin_client()
        review_page = admin.get('/files/agent-created/')
        self.assertContains(review_page, '40 Draft Street')
        self.assertContains(review_page, 'Need Review')
        self.assertNotContains(admin.get('/files/'), '40 Draft Street')

    def test_admin_approval_adds_file_to_main_list_without_changing_status(self):
        file = self._create_draft()
        self.client.post(f'/my-files/{file.pk}/submit/')
        file.status = 'sold'
        file.save(update_fields=['status', 'updated_at'])

        admin = self._admin_client()
        response = admin.post(f'/files/{file.pk}/approve/')
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'approved')
        self.assertEqual(file.status, 'sold')
        self.assertEqual(file.agent, self.agent)
        self.assertEqual(file.reviewed_by, self.admin)
        self.assertIsNotNone(file.reviewed_at)
        self.assertTrue(
            AgentFileAction.objects.filter(
                file=file, action='approved', actor=self.admin,
            ).exists()
        )
        self.assertContains(admin.get('/files/'), '40 Draft Street')
        self.assertContains(admin.get('/files/agent-created/'), '40 Draft Street')

    def test_agent_cannot_open_the_admin_review_list(self):
        response = self.client.get('/files/agent-created/')
        self.assertRedirects(response, '/', fetch_redirect_response=False)

    def test_agent_cannot_approve_a_file(self):
        file = self._create_draft()
        self.client.post(f'/my-files/{file.pk}/submit/')
        response = self.client.post(f'/files/{file.pk}/approve/')
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')

    def test_admin_created_file_stays_approved_and_visible(self):
        admin = self._admin_client()
        response = admin.post('/files/add/', file_form_payload(
            self.agent, address='44 Admin Created Street',
        ))
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='44 Admin Created Street')
        self.assertEqual(file.review_status, 'approved')
        self.assertEqual(file.created_by, self.admin)
        self.assertContains(admin.get('/files/'), file.address)

    def test_unapproved_file_cannot_be_finalized(self):
        file = self._create_draft()
        self.client.post(f'/my-files/{file.pk}/submit/')
        admin = self._admin_client()
        response = admin.post(f'/files/{file.pk}/finalize/')
        self.assertRedirects(response, f'/files/{file.pk}/?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.status, 'pending')
        self.assertFalse(file.reviewed_at)
