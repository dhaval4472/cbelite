from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import User
from tests.helpers import create_admin, create_agent, create_file


class RoleLoginTests(TestCase):
    def test_unauthenticated_home_redirects_to_admin_login(self):
        response = self.client.get('/')
        self.assertRedirects(response, '/admin-login/')

    def test_login_pages_use_portal_typography_and_large_buttons(self):
        for url in ('/admin-login/', '/agent-login/'):
            with self.subTest(url=url):
                page = self.client.get(url)
                self.assertContains(page, 'JetBrains+Mono')
                self.assertContains(page, 'btn-lg')
                self.assertNotContains(page, 'IBM+Plex+Mono')

    def test_admin_login_redirects_to_overview(self):
        create_admin()
        response = self.client.post('/admin-login/', {
            'email': 'ADMIN@cbelite.ca', 'password': '1234',
        })
        self.assertRedirects(response, '/overview/')
        self.assertEqual(self.client.get('/overview/').status_code, 200)

    def test_agent_login_redirects_to_agent_home(self):
        create_agent('agent@cbelite.ca')
        response = self.client.post('/agent-login/', {
            'email': 'agent@cbelite.ca', 'password': '1234',
        })
        self.assertRedirects(response, '/my-home/')

    def test_admin_cannot_use_agent_login_and_vice_versa(self):
        create_admin()
        create_agent('agent@cbelite.ca')
        response = self.client.post('/agent-login/', {
            'email': 'admin@cbelite.ca', 'password': '1234',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Invalid username or password for this sign-in page.')
        self.assertNotIn('_auth_user_id', self.client.session)

        response = self.client.post('/admin-login/', {
            'email': 'agent@cbelite.ca', 'password': '1234',
        })
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_wrong_password_does_not_log_in(self):
        create_admin()
        response = self.client.post('/admin-login/', {
            'email': 'admin@cbelite.ca', 'password': 'wrong',
        })
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_case_insensitive_email_authentication(self):
        create_agent('Mixed.Case@CBelite.ca')
        response = self.client.post('/agent-login/', {
            'email': 'MIXED.case@cbelite.ca', 'password': '1234',
        })
        self.assertRedirects(response, '/my-home/')

    def test_case_insensitive_email_uniqueness(self):
        User.objects.create_user(
            email='Unique@Example.com', password='1234', role='agent'
        )
        self.assertTrue(User.objects.filter(email='unique@example.com').exists())
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user(
                    email='UNIQUE@example.com', password='1234', role='agent'
                )

    def test_role_mismatch_redirects_to_home(self):
        agent_user = create_agent('agent@cbelite.ca').user
        self.client.force_login(agent_user)
        response = self.client.get('/overview/')
        self.assertRedirects(response, '/', fetch_redirect_response=False)
        response = self.client.get('/agents/')
        self.assertRedirects(response, '/', fetch_redirect_response=False)

    def test_logout_is_post_only_and_clears_session(self):
        admin = create_admin()
        self.client.force_login(admin)
        self.assertEqual(self.client.get('/logout/').status_code, 405)
        response = self.client.post('/logout/')
        self.assertRedirects(response, '/admin-login/')
        self.assertEqual(self.client.get('/').status_code, 302)

    def test_csrf_enforced_on_state_changing_requests(self):
        create_admin()
        strict = Client(enforce_csrf_checks=True)
        response = strict.post('/admin-login/', {
            'email': 'admin@cbelite.ca', 'password': '1234',
        })
        self.assertEqual(response.status_code, 403)

    def test_login_throttling_after_repeated_failures(self):
        create_admin()
        for _ in range(5):
            self.client.post('/admin-login/', {
                'email': 'admin@cbelite.ca', 'password': 'bad',
            })
        response = self.client.post('/admin-login/', {
            'email': 'admin@cbelite.ca', 'password': '1234',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Too many failed attempts.')

    def test_agent_scoped_home_and_navigation(self):
        agent = create_agent('agent@cbelite.ca')
        self.client.force_login(agent.user)
        self.assertRedirects(self.client.get('/'), '/my-home/')
        self.assertContains(self.client.get('/my-home/'), 'Welcome back, Test')
        self.assertContains(self.client.get('/my-files/'), 'My Files')
        self.assertContains(self.client.get('/my-profile/'), 'My Profile')

    def test_health_endpoint(self):
        response = self.client.get('/health/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'ok'})

    def test_no_public_registration_route(self):
        self.assertEqual(self.client.get('/register/').status_code, 404)
