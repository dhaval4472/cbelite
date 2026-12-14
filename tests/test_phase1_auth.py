"""Username onboarding, optional email verification and password reset tests."""
import re
from datetime import timedelta

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from accounts.services import assign_missing_agent_usernames
from accounts.username_utils import derive_username
from core.models import AuditLog
from tests.helpers import agent_form_payload, create_admin, create_agent


def link_from_email(message):
    match = re.search(r'https?://[^\s]+', message.body)
    return match.group(0) if match else ''


class AgentUsernameAccountTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.client.force_login(self.admin)

    def create_agent(self, email='new.agent@cbelite.ca', username='new.agent', **extra):
        payload = agent_form_payload(
            email, username=username, password1='ab12', password2='ab12', **extra,
        )
        response = self.client.post('/agents/add/', payload)
        self.assertEqual(response.status_code, 302)
        return User.objects.get(username=username)

    def test_admin_creates_agent_with_username_password_and_no_email(self):
        user = self.create_agent(email='', username='noemail.agent')
        self.assertEqual(user.username, 'noemail.agent')
        self.assertIsNone(user.email)
        self.assertTrue(user.check_password('ab12'))
        self.assertFalse(user.agent_invites.exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(AuditLog.objects.filter(action='Agent created').exists())

        self.client.logout()
        response = self.client.post('/agent-login/', {
            'username': 'noemail.agent', 'password': 'ab12',
        })
        self.assertRedirects(response, '/my-home/')

    def test_duplicate_username_and_email_are_rejected_clearly(self):
        self.create_agent('dupe@cbelite.ca', 'dupe.agent')
        response = self.client.post('/agents/add/', agent_form_payload(
            'other@cbelite.ca', username='DUPE.AGENT', password1='1234',
            password2='1234',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'username is already in use')

        response = self.client.post('/agents/add/', agent_form_payload(
            'dupe@cbelite.ca', username='another.agent', password1='1234',
            password2='1234',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already uses that email')

    def test_agent_username_login_and_legacy_email_interim_login(self):
        agent = create_agent('legacy.login@cbelite.ca', username='legacy.login')
        self.client.logout()
        by_username = self.client.post('/agent-login/', {
            'username': 'legacy.login', 'password': '1234',
        })
        self.assertRedirects(by_username, '/my-home/')
        self.client.logout()
        # Existing account compatibility: the email POST key and ID still work.
        by_email = self.client.post('/agent-login/', {
            'email': 'legacy.login@cbelite.ca', 'password': '1234',
        })
        self.assertRedirects(by_email, '/my-home/')

    def test_legacy_missing_usernames_are_backfilled_deterministically(self):
        first = create_agent('same.name@one.ca', username='same.one')
        second = create_agent('same.name@two.ca', username='same.two')
        User.objects.filter(pk__in=[first.user_id, second.user_id]).update(username=None)
        updated = assign_missing_agent_usernames()
        self.assertEqual(updated, 2)
        first.user.refresh_from_db()
        second.user.refresh_from_db()
        usernames = {first.user.username, second.user.username}
        self.assertEqual(len(usernames), 2)
        self.assertTrue(first.user.username.startswith('same.name'))
        self.assertTrue(second.user.username.startswith('same.name'))
        self.assertIsNotNone(first.user.email_verified_at)
        self.assertIsNotNone(second.user.email_verified_at)
        self.client.logout()
        response = self.client.post('/agent-login/', {
            'username': first.user.username, 'password': '1234',
        })
        self.assertRedirects(response, '/my-home/')

    def test_derived_username_helper_is_stable_for_short_or_invalid_local_parts(self):
        used = set()
        self.assertEqual(derive_username('a@example.ca', 7, used), 'user7')
        self.assertEqual(derive_username('a-b@example.ca', 8, used), 'a-b')
        self.assertEqual(derive_username('a-b@example.ca', 9, used), 'a-b-2')

    def test_admin_can_assign_or_confirm_username(self):
        agent = create_agent('change.username@cbelite.ca', username='old.username')
        response = self.client.post(
            f'/agents/{agent.pk}/username/', {'username': 'confirmed.username'},
        )
        self.assertRedirects(response, f'/agents/{agent.pk}/edit/')
        agent.user.refresh_from_db()
        self.assertEqual(agent.user.username, 'confirmed.username')
        self.assertTrue(AuditLog.objects.filter(action='Agent username changed').exists())


class AgentEmailOnboardingTests(TestCase):
    def setUp(self):
        self.agent = create_agent(None, username='setup.agent')

    def test_setup_prompt_is_shown_and_can_be_skipped(self):
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-home/')
        self.assertContains(page, 'Finish your account setup')
        response = self.client.post('/my-profile/account/skip/')
        self.assertRedirects(response, '/my-home/')
        self.agent.refresh_from_db()
        self.assertIsNotNone(self.agent.onboarding_dismissed_at)
        self.assertNotContains(self.client.get('/my-home/'), 'Finish your account setup')
        # The account setup area remains available later.
        self.assertContains(self.client.get('/my-profile/account/'), 'Email address')

    def test_agent_adds_email_once_and_verifies_it(self):
        self.client.force_login(self.agent.user)
        response = self.client.post('/my-profile/account/email/', {
            'email': 'setup.agent@example.ca',
        })
        self.assertRedirects(response, '/my-profile/account/')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'setup.agent@example.ca')
        self.assertIsNone(self.agent.user.email_verified_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('/agent-email-verify/', mail.outbox[0].body)
        self.assertTrue(AuditLog.objects.filter(action='Agent email added').exists())

        # The one-time rule is enforced server-side.
        blocked = self.client.post('/my-profile/account/email/', {
            'email': 'different@example.ca',
        }, follow=True)
        self.assertContains(blocked, 'already saved')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'setup.agent@example.ca')

        url = link_from_email(mail.outbox[0])
        self.assertContains(self.client.get(url), 'Verify your email address')
        verified = self.client.post(url)
        self.assertRedirects(verified, '/my-profile/account/')
        self.agent.user.refresh_from_db()
        self.assertIsNotNone(self.agent.user.email_verified_at)
        self.assertTrue(AuditLog.objects.filter(action='Agent email verified').exists())

    def test_duplicate_email_is_rejected(self):
        create_agent('taken.email@cbelite.ca')
        self.client.force_login(self.agent.user)
        response = self.client.post('/my-profile/account/email/', {
            'email': 'taken.email@cbelite.ca',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Another account already uses that email')
        self.agent.user.refresh_from_db()
        self.assertIsNone(self.agent.user.email)


class PasswordResetFlowTests(TestCase):
    def setUp(self):
        self.agent = create_agent(
            'reset.me@cbelite.ca', username='reset.me', password='1234',
        )

    def request_reset(self, identifier='reset.me'):
        return self.client.post(
            '/agent-login/forgot-password/', {'identifier': identifier},
        )

    def test_verified_email_receives_reset_link_by_username_or_email(self):
        self.assertContains(self.request_reset('reset.me'), 'If an active agent account')
        self.assertEqual(len(mail.outbox), 1)
        # A distinct email identifier can also request a link in the same window.
        self.request_reset('reset.me@cbelite.ca')
        self.assertEqual(len(mail.outbox), 2)

    def test_unknown_and_unverified_accounts_do_not_receive_mail(self):
        response = self.request_reset('does.not.exist')
        self.assertContains(response, 'If an active agent account')
        self.assertEqual(len(mail.outbox), 0)

        self.agent.user.email_verified_at = None
        self.agent.user.save(update_fields=['email_verified_at'])
        response = self.request_reset('reset.me')
        self.assertContains(response, 'If an active agent account')
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(AuditLog.objects.filter(
            action='Agent password reset requires admin',
        ).exists())

    def test_reset_link_is_one_time_and_changes_password(self):
        self.request_reset()
        url = link_from_email(mail.outbox[0])
        self.assertContains(self.client.get(url), 'Choose a new password')
        response = self.client.post(url, {'password1': 'wxyz', 'password2': 'wxyz'})
        self.assertRedirects(response, '/agent-login/')
        self.agent.user.refresh_from_db()
        self.assertTrue(self.agent.user.check_password('wxyz'))
        self.assertContains(self.client.get(url), 'invalid or has expired')
        self.assertTrue(AuditLog.objects.filter(action='Agent password reset completed').exists())

    @override_settings(PASSWORD_RESET_TIMEOUT=-1)
    def test_expired_reset_link_is_rejected(self):
        self.request_reset()
        url = link_from_email(mail.outbox[0])
        self.assertContains(self.client.get(url), 'invalid or has expired')
        self.agent.user.refresh_from_db()
        self.assertTrue(self.agent.user.check_password('1234'))

    def test_reset_requests_are_rate_limited(self):
        for _ in range(5):
            self.request_reset()
        response = self.request_reset()
        self.assertContains(response, 'Too many password reset requests')
        self.assertEqual(len(mail.outbox), 5)


class AdminEmailChangeTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('old.email@cbelite.ca', username='email.agent')
        self.client.force_login(self.admin)

    def test_admin_change_requires_verification_before_use(self):
        response = self.client.post(
            f'/agents/{self.agent.pk}/email/', {'new_email': 'new.email@cbelite.ca'},
        )
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'old.email@cbelite.ca')
        self.assertEqual(len(mail.outbox), 1)
        url = link_from_email(mail.outbox[0])
        self.client.logout()
        self.assertContains(self.client.get(url), 'Verify your new email address')
        response = self.client.post(url)
        self.assertRedirects(response, '/agent-login/')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'new.email@cbelite.ca')
        self.assertIsNotNone(self.agent.user.email_verified_at)
        self.assertTrue(AuditLog.objects.filter(action='Agent email changed').exists())
        self.assertEqual(self.agent.user.username, 'email.agent')

    def test_duplicate_new_email_is_rejected(self):
        create_agent('taken.new@cbelite.ca')
        response = self.client.post(
            f'/agents/{self.agent.pk}/email/', {'new_email': 'taken.new@cbelite.ca'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already uses that email')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'old.email@cbelite.ca')

    def test_only_admin_can_request_change(self):
        self.client.force_login(self.agent.user)
        response = self.client.post(
            f'/agents/{self.agent.pk}/email/', {'new_email': 'nope@cbelite.ca'},
        )
        self.assertRedirects(response, '/admin-login/')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'old.email@cbelite.ca')
