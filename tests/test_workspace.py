"""Company structure, access scoping and the transaction workspace."""
from datetime import date

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings

from agents.models import AgentProfile
from company.models import (
    EsignProfile, MemberProfile, Office, Permission, Region, Role,
)
from core.money import to_cents
from transactions.models import (
    TaskTemplate, TaskTemplateItem, TransactionFile, WorkspaceDocument,
    WorkspaceEvent, WorkspaceParticipant, WorkspaceTask,
)
from tests.helpers import (
    agent_form_payload, create_admin, create_agent, create_file,
)


@override_settings(PORTAL_SHOW_COMPANY_SETTINGS=True)
class CompanySettingsTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('member@cbelite.ca', first='Member', last='One')
        self.client.force_login(self.admin)

    def test_admin_can_open_every_company_page_and_agent_cannot(self):
        for url in (
            '/company/', '/company/regions/', '/company/offices/',
            '/company/roles/', '/company/esign-profiles/',
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        for url in ('/company/', '/company/roles/'):
            self.assertRedirects(
                agent_client.get(url), '/', fetch_redirect_response=False,
            )

    def test_disabling_a_region_or_office_preserves_it(self):
        region = Region.objects.create(name='Test Region')
        office = Office.objects.create(name='Test Office', region=region)

        self.client.post(f'/company/regions/{region.pk}/toggle/')
        self.client.post(f'/company/offices/{office.pk}/toggle/')
        region.refresh_from_db()
        office.refresh_from_db()
        self.assertFalse(region.is_active)
        self.assertFalse(office.is_active)
        self.assertTrue(Region.objects.filter(pk=region.pk).exists())
        self.assertTrue(Office.objects.filter(pk=office.pk).exists())

    def test_role_permission_checkboxes_are_saved(self):
        role = Role.objects.create(name='Custom Reviewer')
        permission = Permission.objects.get(codename='task.manage')
        response = self.client.post(f'/company/roles/?edit={role.pk}', {
            'name': role.name, 'is_active': 'on', 'permissions': [permission.pk],
        })
        self.assertRedirects(response, '/company/roles/')
        role.refresh_from_db()
        self.assertEqual(list(role.permissions.values_list('codename', flat=True)), ['task.manage'])

    def test_esign_profile_is_separate_from_the_brokerage_role(self):
        profile = EsignProfile.objects.create(name='Custom Signer')
        signing = Permission.objects.get(codename='signing.create')
        self.client.post(f'/company/esign-profiles/?edit={profile.pk}', {
            'name': profile.name, 'is_active': 'on', 'permissions': [signing.pk],
        })
        profile.refresh_from_db()
        self.assertEqual(list(profile.permissions.values_list('codename', flat=True)), ['signing.create'])

    def test_new_agent_gets_a_restrictive_member_profile(self):
        payload = agent_form_payload('new.member@cbelite.ca', first='New', last='Member')
        response = self.client.post('/agents/add/', payload)
        self.assertEqual(response.status_code, 302)
        user = AgentProfile.objects.get(user__email='new.member@cbelite.ca').user
        profile = MemberProfile.objects.get(user=user)
        self.assertEqual(profile.access_level, 'contributor')
        self.assertIsNone(profile.brokerage_role)
        self.assertIsNone(profile.esign_profile)


class WorkspaceAccessTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.region_a = Region.objects.create(name='Region A')
        self.region_b = Region.objects.create(name='Region B')
        self.office_a = Office.objects.create(name='Office A', region=self.region_a)
        self.office_b = Office.objects.create(name='Office B', region=self.region_b)
        self.agent = create_agent('workspace@cbelite.ca', first='Work', last='Agent')
        self.file = create_file(
            self.agent, '10 Workspace Road', office=self.office_b,
        )
        self.profile = MemberProfile.objects.create(
            user=self.agent.user, access_level='region',
        )
        self.profile.regions.add(self.region_a)
        self.agent_client = Client()
        self.agent_client.force_login(self.agent.user)

    def _add_task(self, client=None):
        return (client or self.agent_client).post(
            f'/files/{self.file.pk}/workspace/tasks/add/',
            {'name': 'Scoped task'},
        )

    def _grant(self, codename):
        role = Role.objects.create(name=f'Role for {codename}')
        role.permissions.add(Permission.objects.get(codename=codename))
        self.profile.brokerage_role = role
        self.profile.save(update_fields=['brokerage_role'])

    def test_region_scope_blocks_a_file_in_another_region(self):
        self._grant('task.manage')
        self.assertEqual(self._add_task().status_code, 403)
        self.profile.regions.add(self.region_b)
        self.assertEqual(self._add_task().status_code, 302)

    def test_office_scope_only_allows_assigned_offices(self):
        self._grant('task.manage')
        self.profile.access_level = 'office'
        self.profile.save(update_fields=['access_level'])
        self.profile.offices.add(self.office_a)
        self.assertEqual(self._add_task().status_code, 403)
        self.profile.offices.add(self.office_b)
        self.assertEqual(self._add_task().status_code, 302)

    def test_contributor_access_is_limited_to_assigned_files(self):
        self.profile.access_level = 'contributor'
        self.profile.save(update_fields=['access_level'])
        other_agent = create_agent('other.workspace@cbelite.ca', first='Other', last='Agent')
        other_file = create_file(other_agent, '99 Other Road')
        response = self.agent_client.post(
            f'/files/{other_file.pk}/workspace/tasks/add/', {'name': 'Nope'},
        )
        self.assertEqual(response.status_code, 403)

    def test_permissions_are_enforced_server_side(self):
        # Region scope now allows the file, but no task permission is assigned.
        self.profile.regions.add(self.region_b)
        self.assertEqual(self._add_task().status_code, 403)

        role = Role.objects.create(name='Coordinator test')
        role.permissions.add(Permission.objects.get(codename='task.manage'))
        self.profile.brokerage_role = role
        self.profile.save(update_fields=['brokerage_role'])
        self.assertEqual(self._add_task().status_code, 302)

    def test_company_access_does_not_widen_an_agent_to_other_agents_files(self):
        self.profile.access_level = 'company'
        self.profile.save(update_fields=['access_level'])
        other_agent = create_agent('other.company@cbelite.ca', first='Other', last='Agent')
        other_file = create_file(other_agent, '100 Other Company Road')
        response = self.agent_client.post(
            f'/files/{other_file.pk}/workspace/tasks/add/', {'name': 'Nope'},
        )
        self.assertEqual(response.status_code, 403)

    def test_esign_profile_does_not_grant_trust_or_member_management(self):
        profile = EsignProfile.objects.create(name='Signer only')
        profile.permissions.add(Permission.objects.get(codename='signing.create'))
        self.profile.esign_profile = profile
        self.profile.save(update_fields=['esign_profile'])

        trust = self.agent_client.post(
            f'/files/{self.file.pk}/trust/deposit/', {'amount': '1'},
        )
        self.assertRedirects(trust, '/admin-login/', fetch_redirect_response=False)
        self.assertEqual(self._add_task().status_code, 403)

    def test_unauthenticated_workspace_post_is_rejected(self):
        response = Client().post(
            f'/files/{self.file.pk}/workspace/tasks/add/', {'name': 'Anon'},
        )
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)


class WorkspaceWorkflowTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('flow@cbelite.ca', first='Flow', last='Agent')
        self.file = create_file(self.agent, '20 Flow Street')
        self.client.force_login(self.admin)
        self.template = TaskTemplate.objects.create(name='Buyer Side test')
        self.item = TaskTemplateItem.objects.create(
            template=self.template, name='Deal Sheet', is_required=True, position=0,
        )
        self.review_item = TaskTemplateItem.objects.create(
            template=self.template, name='FINTRAC', requires_review=True,
            due_offset_days=5, position=1,
        )

    def test_applying_a_template_copies_tasks_and_later_edits_do_not_change_them(self):
        self.client.post(
            f'/files/{self.file.pk}/workspace/template/', {'template': self.template.pk},
        )
        tasks = WorkspaceTask.objects.filter(file=self.file)
        self.assertEqual(tasks.count(), 2)
        deal = tasks.get(name='Deal Sheet')
        self.assertEqual(deal.source_template_name, 'Buyer Side test')
        self.assertIsNotNone(tasks.get(name='FINTRAC').due_date)

        self.item.name = 'Renamed in template'
        self.item.save()
        deal.refresh_from_db()
        self.assertEqual(deal.name, 'Deal Sheet')

    def test_review_required_task_goes_to_review_before_completion(self):
        WorkspaceTask.objects.create(
            file=self.file, name='FINTRAC', requires_review=True,
        )
        task = WorkspaceTask.objects.get(file=self.file)
        self.client.post(
            f'/files/{self.file.pk}/workspace/tasks/{task.pk}/',
            {f'task-{task.pk}-action': 'complete'},
        )
        task.refresh_from_db()
        self.assertEqual(task.status, 'in_review')
        self.assertIsNone(task.completed_at)

        self.client.post(
            f'/files/{self.file.pk}/workspace/tasks/{task.pk}/',
            {f'task-{task.pk}-action': 'approve'},
        )
        task.refresh_from_db()
        self.assertEqual(task.status, 'completed')
        self.assertIsNotNone(task.reviewed_at)

    def test_document_upload_is_private_and_permission_checked(self):
        upload = SimpleUploadedFile('offer.pdf', b'%PDF-1.4 demo', content_type='application/pdf')
        self.client.post(
            f'/files/{self.file.pk}/workspace/documents/upload/',
            {'name': 'Offer', 'document_type': 'Offer', 'uploaded_file': upload},
        )
        document = WorkspaceDocument.objects.get(file=self.file)
        download = self.client.get(
            f'/files/{self.file.pk}/workspace/documents/{document.pk}/download/',
        )
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download['Cache-Control'], 'private, no-store')

        other_agent = create_agent('other.flow@cbelite.ca', first='Other', last='Agent')
        other_client = Client()
        other_client.force_login(other_agent.user)
        denied = other_client.get(
            f'/files/{self.file.pk}/workspace/documents/{document.pk}/download/',
        )
        self.assertEqual(denied.status_code, 403)

    def test_participant_and_history_are_recorded(self):
        self.client.post(
            f'/files/{self.file.pk}/workspace/people/add/',
            {'role': 'Lawyer', 'name': 'External Lawyer', 'email': 'lawyer@example.com'},
        )
        participant = WorkspaceParticipant.objects.get(file=self.file)
        self.assertTrue(participant.is_external)
        self.assertTrue(
            WorkspaceEvent.objects.filter(file=self.file, kind='Participant added').exists()
        )

    @override_settings(
        PORTAL_SHOW_WORKSPACE_TABS=True, PORTAL_SHOW_ESIGNATURES=True,
    )
    def test_signing_tab_lists_requests_linked_to_the_file(self):
        from esignatures.models import SigningRequest
        request = SigningRequest.objects.create(
            title='Linked request', transaction_file=self.file,
            original_pdf='esignatures/originals/test.pdf',
        )
        page = self.client.get(f'/files/{self.file.pk}/?tab=signing')
        self.assertContains(page, 'Linked request')
        self.assertContains(page, 'Test Mode')
        self.assertEqual(page.context['signing_requests'][0].pk, request.pk)
