from datetime import date

from django.test import Client, TestCase

from agents.models import CapContribution
from agents.services import add_monthly_due, cap_period_bounds
from core.money import to_cents
from tests.helpers import agent_form_payload, create_admin, create_agent, create_file


class AgentAccountAccessTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent(
            'agent@cbelite.ca', 'Jordan', 'Lee',
            cap_accumulated_cents=to_cents('5000'),
            cap_period_start=date(date.today().year, 1, 1),
        )
        self.file = create_file(self.agent, '100 Agent Home Road')
        add_monthly_due(
            self.agent, period=date.today().replace(day=1),
            amount_cents=to_cents('250'), actor=self.admin,
        )

    def login_agent(self, client=None):
        client = client or self.client
        return client.post('/agent-login/', {
            'email': 'agent@cbelite.ca', 'password': '1234',
        })

    def edit_agent(self, **overrides):
        payload = agent_form_payload(
            self.agent.user.email, first=self.agent.first_name, last=self.agent.last_name,
        )
        payload.update(overrides)
        return self.client.post(f'/agents/{self.agent.pk}/edit/', payload)

    def test_active_agent_login_opens_friendly_home_with_dues_and_files(self):
        response = self.login_agent()
        self.assertRedirects(response, '/my-home/')
        home = self.client.get('/my-home/')
        self.assertContains(home, 'Welcome back, Jordan')
        self.assertContains(home, 'Monthly Dues')
        self.assertContains(home, '$250.00')
        self.assertContains(home, '100 Agent Home Road')
        self.assertContains(home, 'Open my files')

    def test_on_hold_blocks_login_and_existing_session_but_admin_retains_details(self):
        self.agent.status = 'on_hold'
        self.agent.save(update_fields=['status'])

        response = self.login_agent()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Your agent account is not available')
        self.assertNotIn('_auth_user_id', self.client.session)

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        response = agent_client.get('/my-files/')
        self.assertRedirects(response, '/agent-login/', fetch_redirect_response=False)

        self.client.force_login(self.admin)
        page = self.client.get('/agents/', {'q': 'agent@cbelite.ca'})
        self.assertContains(page, 'Jordan Lee')
        self.assertContains(page, 'Blocked')
        self.assertEqual(self.client.get(f'/agents/{self.agent.pk}/edit/').status_code, 200)
        picker = self.client.get('/files/add/')
        self.assertNotIn(self.agent, picker.context['form'].fields['agent'].queryset)

    def test_reactivation_resets_cap_and_restores_previous_files_without_erasing_history(self):
        contribution = CapContribution.objects.create(
            agent=self.agent, amount_cents=to_cents('5000'),
            idempotency_key='before-on-hold',
        )
        self.agent.status = 'on_hold'
        self.agent.save(update_fields=['status'])
        self.client.force_login(self.admin)

        response = self.edit_agent(status='active')
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        self.agent.refresh_from_db()
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.status, 'active')
        self.assertEqual(self.agent.cap_accumulated_cents, 0)
        self.assertEqual(self.agent.cap_period_start, cap_period_bounds(self.agent)[0])
        self.assertTrue(self.agent.user.is_active)
        self.assertTrue(CapContribution.objects.filter(pk=contribution.pk).exists())

        self.client.logout()
        self.login_agent()
        files = self.client.get('/my-files/')
        self.assertContains(files, '100 Agent Home Road')
        self.assertContains(self.client.get(f'/my-files/{self.file.pk}/'), '100 Agent Home Road')

    def test_moved_permanently_closes_account_and_preserves_historical_records(self):
        self.client.force_login(self.admin)
        response = self.edit_agent(status='moved')
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        self.agent.refresh_from_db()
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.status, 'moved')
        self.assertFalse(self.agent.user.is_active)
        self.assertContains(self.client.get(f'/agents/{self.agent.pk}/edit/'), 'permanently closed')
        self.assertContains(self.client.get(f'/files/{self.file.pk}/'), 'Jordan Lee')

        # A forged attempt to reactivate a Moved account is ignored by the
        # disabled status field and cannot restore the old login.
        self.edit_agent(status='active')
        self.agent.refresh_from_db()
        self.agent.user.refresh_from_db()
        self.assertEqual(self.agent.status, 'moved')
        self.assertFalse(self.agent.user.is_active)
        self.client.logout()
        self.assertContains(self.login_agent(), 'Your agent account is not available')

    def test_admin_can_hide_profile_without_blocking_account_or_files(self):
        self.client.force_login(self.admin)
        payload = agent_form_payload(
            self.agent.user.email, first=self.agent.first_name, last=self.agent.last_name,
        )
        payload.pop('profile_visible_to_agent')
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', payload)
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        self.agent.refresh_from_db()
        self.assertFalse(self.agent.profile_visible_to_agent)

        self.client.logout()
        self.login_agent()
        home = self.client.get('/my-home/')
        self.assertEqual(home.status_code, 200)
        self.assertNotContains(home, 'View my profile')
        self.assertRedirects(
            self.client.get('/my-profile/'), '/my-home/', fetch_redirect_response=False,
        )
        self.assertEqual(self.client.get('/my-profile/password/').status_code, 200)
        self.assertContains(self.client.get('/my-files/'), '100 Agent Home Road')

    def test_admin_can_disable_and_enable_account_access_independently(self):
        self.client.force_login(self.admin)
        response = self.client.post(f'/agents/{self.agent.pk}/access/', {'action': 'disable'})
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        self.agent.user.refresh_from_db()
        self.assertFalse(self.agent.user.is_active)
        self.assertTrue(self.agent.profile_visible_to_agent)

        self.client.logout()
        self.assertContains(self.login_agent(), 'Your agent account is not available')
        self.client.force_login(self.admin)
        self.client.post(f'/agents/{self.agent.pk}/access/', {'action': 'enable'})
        self.agent.user.refresh_from_db()
        self.assertTrue(self.agent.user.is_active)
        self.client.logout()
        self.assertRedirects(self.login_agent(), '/my-home/')

    def test_account_access_cannot_be_enabled_while_on_hold_or_moved(self):
        for status in ('on_hold', 'moved'):
            with self.subTest(status=status):
                self.agent.status = status
                self.agent.save(update_fields=['status'])
                self.agent.user.is_active = False
                self.agent.user.save(update_fields=['is_active'])
                self.client.force_login(self.admin)
                self.client.post(f'/agents/{self.agent.pk}/access/', {'action': 'enable'})
                self.agent.user.refresh_from_db()
                self.assertFalse(self.agent.user.is_active)

    def test_wrong_password_keeps_standard_login_error(self):
        response = self.client.post('/agent-login/', {
            'email': 'agent@cbelite.ca', 'password': 'wrong',
        })
        self.assertContains(response, 'Invalid username or password for this sign-in page.')
        self.assertNotIn('_auth_user_id', self.client.session)
