"""Invitation, password reset and verified login-email change flows."""
import re
from datetime import timedelta

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import AgentInvite, EmailChangeRequest, User
from core.models import AuditLog
from tests.helpers import agent_form_payload, create_admin, create_agent


def link_from_email(message):
    match = re.search(r'https?://[^\s]+', message.body)
    return match.group(0) if match else ''


class AgentInviteTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.client.force_login(self.admin)

    def create_invited_agent(self, email='invitee@cbelite.ca', **extra):
        payload = agent_form_payload(email, first='Ina', last='Invitee', **extra)
        response = self.client.post('/agents/add/', payload)
        self.assertEqual(response.status_code, 302)
        return User.objects.get(email=email)

    def test_creating_an_agent_emails_a_one_time_set_password_link(self):
        user = self.create_invited_agent()
        self.assertFalse(user.has_usable_password())
        invite = AgentInvite.objects.get(user=user)
        self.assertEqual(invite.status, 'pending')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['invitee@cbelite.ca'])
        self.assertIn('Set your CB Elite portal password', mail.outbox[0].subject)
        self.assertIn('/agent-invite/', mail.outbox[0].body)
        self.assertTrue(AuditLog.objects.filter(action='Agent invite sent').exists())
        self.assertNotIn(invite.token_hash, mail.outbox[0].body)

    def test_invite_link_sets_the_password_once_and_allows_login(self):
        user = self.create_invited_agent()
        url = link_from_email(mail.outbox[0])

        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Set your password')
        self.assertContains(page, 'name="password1"')

        response = self.client.post(url, {
            'password1': 'ab12', 'password2': 'ab12',
        })
        self.assertRedirects(response, '/agent-login/')
        user.refresh_from_db()
        self.assertTrue(user.check_password('ab12'))
        invite = AgentInvite.objects.get(user=user)
        self.assertIsNotNone(invite.used_at)
        self.assertTrue(AuditLog.objects.filter(action='Agent invite used').exists())

        reused = self.client.get(url)
        self.assertContains(reused, 'already been used')
        self.client.logout()
        signed_in = self.client.post('/agent-login/', {
            'email': user.email, 'password': 'ab12',
        })
        self.assertRedirects(signed_in, '/my-home/')

    def test_invite_rejects_a_weak_or_mismatched_password(self):
        self.create_invited_agent()
        url = link_from_email(mail.outbox[0])
        for payload, message in (
            ({'password1': 'abc', 'password2': 'abc'}, 'letters or numbers'),
            ({'password1': 'ab12', 'password2': 'cd34'}, 'do not match'),
        ):
            with self.subTest(payload=payload):
                response = self.client.post(url, payload)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, message)

    def test_expired_invite_is_refused_and_audited_once(self):
        user = self.create_invited_agent()
        AgentInvite.objects.filter(user=user).update(
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        url = link_from_email(mail.outbox[0])
        response = self.client.get(url)
        self.assertContains(response, 'expired')
        self.assertContains(response, 'resend')
        self.assertTrue(AuditLog.objects.filter(action='Agent invite expired').exists())
        self.client.get(url)
        self.assertEqual(AuditLog.objects.filter(action='Agent invite expired').count(), 1)

    def test_on_hold_agent_cannot_accept_an_invite(self):
        user = self.create_invited_agent()
        url = link_from_email(mail.outbox[0])
        profile = user.agent_profile
        profile.status = 'on_hold'
        profile.save(update_fields=['status'])
        response = self.client.get(url)
        self.assertContains(response, 'not active')
        self.assertFalse(AgentInvite.objects.get(user=user).used_at)

    def test_resend_revokes_the_old_link_and_sends_a_new_one(self):
        user = self.create_invited_agent()
        old_url = link_from_email(mail.outbox[0])
        response = self.client.post(f'/agents/{user.agent_profile.pk}/invite/resend/')
        self.assertRedirects(response, f'/agents/{user.agent_profile.pk}/edit/')
        self.assertEqual(len(mail.outbox), 2)
        new_url = link_from_email(mail.outbox[1])
        self.assertNotEqual(old_url, new_url)
        self.assertContains(self.client.get(old_url), 'replaced or cancelled')
        self.assertEqual(self.client.get(new_url).status_code, 200)

    def test_admin_password_reset_revokes_live_invites(self):
        user = self.create_invited_agent()
        url = link_from_email(mail.outbox[0])
        response = self.client.post(
            f'/agents/{user.agent_profile.pk}/password/',
            {'password1': '9999', 'password2': '9999'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(url), 'replaced or cancelled')
        user.refresh_from_db()
        self.assertTrue(user.check_password('9999'))


class ExpireAccountLinksCommandTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.client.force_login(self.admin)
        self.client.post('/agents/add/', agent_form_payload(
            email='expire.link@cbelite.ca', first='Expire', last='Link',
        ))
        self.user = User.objects.get(email='expire.link@cbelite.ca')

    def test_command_expires_unused_invites_and_email_changes(self):
        from django.core.management import call_command
        from io import StringIO

        AgentInvite.objects.filter(user=self.user).update(
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        EmailChangeRequest.objects.create(
            user=self.user,
            old_email=self.user.email,
            new_email='new.expire@cbelite.ca',
            token_hash='a' * 64,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        output = StringIO()
        call_command('expire_account_links', stdout=output)
        self.assertIn('Expired 1 invitation', output.getvalue())
        self.assertEqual(
            AgentInvite.objects.get(user=self.user).status, 'expired',
        )
        self.assertEqual(
            EmailChangeRequest.objects.get(user=self.user).status, 'expired',
        )
        self.assertTrue(AuditLog.objects.filter(action='Agent invite expired').exists())
        self.assertTrue(AuditLog.objects.filter(action='Agent email change expired').exists())


class PasswordResetFlowTests(TestCase):
    def setUp(self):
        self.agent = create_agent('reset.me@cbelite.ca', password='1234')

    def request_reset(self, email='reset.me@cbelite.ca'):
        return self.client.post('/agent-login/forgot-password/', {'email': email})

    def test_known_agent_receives_a_reset_link(self):
        response = self.request_reset()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'If an active agent account matches')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('/agent-login/reset/', mail.outbox[0].body)
        self.assertTrue(AuditLog.objects.filter(action='Agent password reset requested').exists())

    def test_unknown_email_gets_the_same_response_without_sending_mail(self):
        response = self.request_reset('nobody@cbelite.ca')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'If an active agent account matches')
        self.assertEqual(len(mail.outbox), 0)

    def test_reset_link_sets_a_new_password_once(self):
        self.request_reset()
        url = link_from_email(mail.outbox[0])
        page = self.client.get(url)
        self.assertContains(page, 'Choose a new password')
        response = self.client.post(url, {'password1': 'wxyz', 'password2': 'wxyz'})
        self.assertRedirects(response, '/agent-login/')
        self.agent.user.refresh_from_db()
        self.assertTrue(self.agent.user.check_password('wxyz'))
        self.assertTrue(AuditLog.objects.filter(action='Agent password reset completed').exists())
        self.assertContains(self.client.get(url), 'invalid or has expired')

    def test_on_hold_agent_does_not_receive_a_reset_link(self):
        self.agent.status = 'on_hold'
        self.agent.save(update_fields=['status'])
        response = self.request_reset()
        self.assertContains(response, 'If an active agent account matches')
        self.assertEqual(len(mail.outbox), 0)

    def test_reset_requests_are_rate_limited(self):
        for _ in range(5):
            self.request_reset()
        response = self.request_reset()
        self.assertContains(response, 'Too many password reset requests')
        self.assertEqual(len(mail.outbox), 5)


class VerifiedEmailChangeTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('old.email@cbelite.ca', password='1234')
        self.client.force_login(self.admin)

    def request_change(self, new_email='new.email@cbelite.ca'):
        return self.client.post(
            f'/agents/{self.agent.pk}/email/', {'new_email': new_email},
        )

    def test_request_does_not_change_the_login_email_until_verified(self):
        response = self.request_change()
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'old.email@cbelite.ca')
        change = EmailChangeRequest.objects.get(user=self.agent.user)
        self.assertEqual(change.status, 'pending')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['new.email@cbelite.ca'])
        self.assertTrue(AuditLog.objects.filter(action='Agent email change requested').exists())

    def test_verification_activates_the_new_email_and_audits_it(self):
        self.request_change()
        url = link_from_email(mail.outbox[0])
        page = self.client.get(url)
        self.assertContains(page, 'Verify your new login email')
        response = self.client.post(url)
        self.assertRedirects(response, '/agent-login/')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'new.email@cbelite.ca')
        self.assertTrue(self.agent.user.check_password('1234'))
        self.assertTrue(AuditLog.objects.filter(action='Agent email changed').exists())
        # The notice also goes to the old address.
        self.assertEqual(mail.outbox[-1].to, ['old.email@cbelite.ca'])
        self.assertContains(self.client.get(url), 'already been verified')

        failed = self.client.post('/agent-login/', {
            'email': 'old.email@cbelite.ca', 'password': '1234',
        })
        self.assertEqual(failed.status_code, 200)
        signed_in = self.client.post('/agent-login/', {
            'email': 'new.email@cbelite.ca', 'password': '1234',
        })
        self.assertRedirects(signed_in, '/my-home/')

    def test_duplicate_or_same_email_is_rejected(self):
        other = create_agent('other@cbelite.ca')
        for email, message in (
            (other.user.email, 'already uses that email'),
            (self.agent.user.email, 'already the login email'),
        ):
            with self.subTest(email=email):
                response = self.request_change(email)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, message)
        self.assertFalse(EmailChangeRequest.objects.filter(
            verified_at__isnull=True,
        ).exists())

    def test_only_an_admin_can_request_an_email_change(self):
        self.client.force_login(self.agent.user)
        response = self.client.post(
            f'/agents/{self.agent.pk}/email/', {'new_email': 'nope@cbelite.ca'},
        )
        self.assertRedirects(response, '/admin-login/')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'old.email@cbelite.ca')

    def test_expired_verification_link_keeps_the_old_email(self):
        self.request_change()
        EmailChangeRequest.objects.filter(user=self.agent.user).update(
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        url = link_from_email(mail.outbox[0])
        response = self.client.get(url)
        self.assertContains(response, 'expired')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'old.email@cbelite.ca')
        self.assertTrue(AuditLog.objects.filter(action='Agent email change expired').exists())

    def test_closed_account_cannot_activate_a_pending_email_change(self):
        self.request_change()
        url = link_from_email(mail.outbox[0])
        self.agent.status = 'moved'
        self.agent.save(update_fields=['status'])
        response = self.client.get(url)
        self.assertContains(response, 'account is closed')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'old.email@cbelite.ca')
        self.assertEqual(EmailChangeRequest.objects.get(user=self.agent.user).status, 'cancelled')

    def test_admin_can_cancel_a_pending_change(self):
        self.request_change()
        response = self.client.post(f'/agents/{self.agent.pk}/email/cancel/')
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        change = EmailChangeRequest.objects.get(user=self.agent.user)
        self.assertEqual(change.status, 'cancelled')
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.user.email, 'old.email@cbelite.ca')
