"""Agent self-service password change and the shared 4–12 letters/numbers/symbols rule."""
from django.test import TestCase

from accounts.models import User
from core.models import AuditLog
from tests.helpers import agent_form_payload, create_admin, create_agent


class PasswordRuleTests(TestCase):
    """Password rules apply when an agent sets or an admin replaces a password."""

    def setUp(self):
        self.admin = create_admin()
        self.client.force_login(self.admin)

    def test_admin_creates_an_agent_with_username_and_password(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='invited@cbelite.ca', username='invited.agent', password1='ab12',
            password2='ab12',
        ))
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email='invited@cbelite.ca')
        self.assertEqual(user.username, 'invited.agent')
        self.assertTrue(user.has_usable_password())
        self.assertTrue(user.check_password('ab12'))
        self.assertFalse(user.agent_invites.exists())
        self.client.logout()
        login = self.client.post('/agent-login/', {
            'username': 'invited.agent', 'password': 'ab12',
        })
        self.assertRedirects(login, '/my-home/')

    def test_admin_password_replace_accepts_a_mixed_value(self):
        agent = create_agent('replace.mixed@cbelite.ca', password='1234')
        response = self.client.post(
            f'/agents/{agent.pk}/password/',
            {'password1': 'Ab12Cd', 'password2': 'Ab12Cd'},
        )
        self.assertEqual(response.status_code, 302)
        agent.user.refresh_from_db()
        self.assertTrue(agent.user.check_password('Ab12Cd'))

    def test_admin_password_replace_accepts_symbols_and_rejects_spaces(self):
        agent = create_agent('replace.bad@cbelite.ca', password='1234')
        accepted = self.client.post(
            f'/agents/{agent.pk}/password/',
            {'password1': 'ab#12', 'password2': 'ab#12'},
        )
        self.assertEqual(accepted.status_code, 302)
        agent.user.refresh_from_db()
        self.assertTrue(agent.user.check_password('ab#12'))
        rejected = self.client.post(
            f'/agents/{agent.pk}/password/',
            {'password1': 'ab 12', 'password2': 'ab 12'},
            follow=True,
        )
        self.assertContains(rejected, 'brokerage password rule')
        agent.user.refresh_from_db()
        self.assertTrue(agent.user.check_password('ab#12'))


class AgentPasswordChangeTests(TestCase):
    def setUp(self):
        self.agent = create_agent('self.change@cbelite.ca', password='1234')
        self.client.force_login(self.agent.user)

    def _post(self, current='1234', new='ab12', confirm=None, **extra):
        payload = {
            'current_password': current,
            'new_password1': new,
            'new_password2': new if confirm is None else confirm,
        }
        payload.update(extra)
        return self.client.post('/my-profile/password/', payload)

    def test_profile_page_links_to_the_password_form(self):
        page = self.client.get('/my-profile/')
        self.assertContains(page, 'Change password')
        self.assertContains(page, '/my-profile/password/')

    def test_form_renders_the_three_fields_and_the_rule(self):
        page = self.client.get('/my-profile/password/')
        self.assertEqual(page.status_code, 200)
        for name in ('current_password', 'new_password1', 'new_password2'):
            self.assertContains(page, f'name="{name}"')
        self.assertContains(page, '4–12 letters, numbers or symbols')

    def test_agent_changes_the_password_and_stays_signed_in(self):
        response = self._post(new='ab12')
        self.assertRedirects(response, '/my-profile/')

        self.agent.user.refresh_from_db()
        self.assertTrue(self.agent.user.check_password('ab12'))
        self.assertFalse(self.agent.user.check_password('1234'))
        # The current browser session survives the change.
        self.assertEqual(self.client.get('/my-profile/').status_code, 200)
        # Other sessions are invalidated by Django's session auth hash.
        self.assertTrue(AuditLog.objects.filter(action='Agent password changed').exists())
        audit = AuditLog.objects.get(action='Agent password changed')
        self.assertNotIn('ab12', audit.summary)

    def test_new_password_works_at_login_and_the_old_one_does_not(self):
        self._post(new='ab12')
        self.client.logout()

        failed = self.client.post('/agent-login/', {
            'email': 'self.change@cbelite.ca', 'password': '1234',
        })
        self.assertEqual(failed.status_code, 200)

        signed_in = self.client.post('/agent-login/', {
            'email': 'self.change@cbelite.ca', 'password': 'ab12',
        })
        self.assertRedirects(signed_in, '/my-home/')

    def test_digits_only_letters_only_and_symbol_passwords_are_accepted(self):
        current = '1234'
        for password in ('5678', 'wxyz', 'ab#12', '!@#$'):
            with self.subTest(password=password):
                response = self._post(current=current, new=password)
                self.assertRedirects(response, '/my-profile/')
                self.agent.user.refresh_from_db()
                self.assertTrue(self.agent.user.check_password(password))
                current = password

    def test_wrong_current_password_is_rejected(self):
        response = self._post(current='9999', new='ab12')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'current password is not correct')
        self.agent.user.refresh_from_db()
        self.assertTrue(self.agent.user.check_password('1234'))

    def test_weak_or_mismatched_values_are_rejected(self):
        cases = [
            ({'new': 'abc'}, 'letters, numbers or symbols'),
            ({'new': 'abcdefghijklm'}, 'letters, numbers or symbols'),
            ({'new': 'ab 12'}, 'letters, numbers or symbols'),
            ({'new': 'ab12é'}, 'letters, numbers or symbols'),
            ({'new': 'ab12', 'confirm': 'cd34'}, 'do not match'),
            ({'new': '1234'}, 'different from your current one'),
        ]
        for case, message in cases:
            with self.subTest(case=case):
                response = self._post(**case)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, message)
        self.agent.user.refresh_from_db()
        self.assertTrue(self.agent.user.check_password('1234'))

    def test_repeated_wrong_current_passwords_lock_the_form(self):
        for _ in range(5):
            self._post(current='9999', new='ab12')
        response = self._post(current='1234', new='ab12')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Too many failed attempts')
        self.agent.user.refresh_from_db()
        self.assertTrue(self.agent.user.check_password('1234'))

    def test_a_mismatch_does_not_count_as_a_failed_current_password(self):
        for _ in range(6):
            self._post(current='1234', new='ab12', confirm='cd34')
        response = self._post(current='1234', new='ab12')
        self.assertRedirects(response, '/my-profile/')

    def test_admin_cannot_use_the_agent_password_page(self):
        admin = create_admin()
        self.client.force_login(admin)
        response = self.client.get('/my-profile/password/')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/')

        response = self._post(current='1234', new='ab12')
        self.assertEqual(response.status_code, 302)
        admin.refresh_from_db()
        self.assertTrue(admin.check_password('1234'))

    def test_anonymous_visitor_is_sent_to_the_agent_login(self):
        self.client.logout()
        response = self.client.get('/my-profile/password/')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('/agent-login/'))
