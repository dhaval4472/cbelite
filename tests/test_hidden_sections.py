"""Held-back sections stay out of navigation and direct URLs."""
from django.test import TestCase, override_settings

from tests.helpers import create_admin, create_agent, create_file


class HiddenSectionsTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('hidden@cbelite.ca', first='Hidden', last='Agent')
        self.file = create_file(self.agent, '30 Hidden Street')

    def test_admin_sidebar_hides_held_back_sections(self):
        self.client.force_login(self.admin)
        page = self.client.get('/overview/')
        self.assertNotContains(page, 'E-Signatures')
        self.assertNotContains(page, 'Company Settings')
        self.assertNotContains(page, 'Task Templates')

    def test_hidden_admin_sections_redirect_to_overview(self):
        self.client.force_login(self.admin)
        for url in (
            '/e-signatures/',
            '/e-signatures/new/',
            '/company/',
            '/company/regions/',
            '/task-templates/',
            '/sign/test-token/',
        ):
            response = self.client.get(url)
            self.assertRedirects(response, '/overview/', fetch_redirect_response=False)

    def test_hidden_sections_redirect_an_agent_home(self):
        client = self.client_class()
        client.force_login(self.agent.user)
        response = client.get('/company/')
        self.assertRedirects(response, '/my-home/', fetch_redirect_response=False)

    def test_hidden_workspace_tab_urls_redirect_to_details(self):
        self.client.force_login(self.admin)
        for tab in ('tasks', 'documents', 'people', 'signing', 'history'):
            response = self.client.get(f'/files/{self.file.pk}/?tab={tab}')
            self.assertRedirects(
                response, f'/files/{self.file.pk}/?tab=details',
                fetch_redirect_response=False,
            )

        client = self.client_class()
        client.force_login(self.agent.user)
        response = client.get(f'/my-files/{self.file.pk}/?tab=tasks')
        self.assertRedirects(
            response, f'/my-files/{self.file.pk}/?tab=details',
            fetch_redirect_response=False,
        )

    @override_settings(PORTAL_SHOW_WORKSPACE_TABS=True)
    def test_signing_tab_stays_hidden_when_esignatures_is_off(self):
        self.client.force_login(self.admin)
        response = self.client.get(f'/files/{self.file.pk}/?tab=signing')
        self.assertRedirects(
            response, f'/files/{self.file.pk}/?tab=details',
            fetch_redirect_response=False,
        )

    @override_settings(
        PORTAL_SHOW_COMPANY_SETTINGS=True,
        PORTAL_SHOW_TASK_TEMPLATES=True,
        PORTAL_SHOW_ESIGNATURES=True,
    )
    def test_flags_restore_the_sidebar_links(self):
        self.client.force_login(self.admin)
        page = self.client.get('/overview/')
        self.assertContains(page, 'E-Signatures')
        self.assertContains(page, 'Company Settings')
        self.assertContains(page, 'Task Templates')
