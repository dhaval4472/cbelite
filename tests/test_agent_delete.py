"""Admin delete: remove clean agents, deactivate agents with history."""
from datetime import date

from django.test import Client, TestCase

from accounts.models import User
from agents.models import AgentProfile
from agents.services import add_monthly_due
from core.models import AuditLog
from tests.helpers import create_admin, create_agent, create_file


class AgentDeleteTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.client.force_login(self.admin)

    def _delete(self, agent):
        return self.client.post(f'/agents/{agent.pk}/delete/')

    def test_clean_agent_is_deleted_without_touching_history_rows(self):
        agent = create_agent('clean.delete@cbelite.ca', first='Clean', last='Delete')
        response = self._delete(agent)

        self.assertRedirects(response, '/agents/')
        self.assertFalse(User.objects.filter(email='clean.delete@cbelite.ca').exists())
        self.assertFalse(AgentProfile.objects.filter(pk=agent.pk).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                action='Agent deleted', object_id=str(agent.pk),
            ).exists()
        )

    def test_agent_with_a_file_is_deactivated_not_deleted(self):
        agent = create_agent('file.agent@cbelite.ca', first='File', last='History')
        file = create_file(agent, '1 History Street')
        response = self._delete(agent)

        self.assertRedirects(response, '/agents/')
        agent.refresh_from_db()
        agent.user.refresh_from_db()
        self.assertFalse(agent.user.is_active)
        self.assertTrue(AgentProfile.objects.filter(pk=agent.pk).exists())
        self.assertTrue(
            AuditLog.objects.filter(
                action='Agent deactivated', object_id=str(agent.pk),
            ).exists()
        )
        # The file still shows its assigned agent.
        self.assertContains(self.client.get(f'/files/{file.pk}/'), 'File History')

    def test_agent_with_dues_is_deactivated_not_deleted(self):
        agent = create_agent('dues.agent@cbelite.ca', first='Dues', last='History')
        add_monthly_due(
            agent, period=date(2026, 12, 1), amount_cents=50000, actor=self.admin,
        )
        response = self._delete(agent)

        self.assertRedirects(response, '/agents/')
        agent.refresh_from_db()
        agent.user.refresh_from_db()
        self.assertFalse(agent.user.is_active)
        self.assertTrue(AgentProfile.objects.filter(pk=agent.pk).exists())

    def test_moved_agent_remains_visible_to_admin_but_not_file_picker(self):
        agent = create_agent('hidden.agent@cbelite.ca', first='Hidden', last='Agent')
        create_file(agent, '2 Hidden Street')
        self._delete(agent)
        agent.refresh_from_db()
        self.assertEqual(agent.status, 'moved')

        page = self.client.get('/agents/', {'q': 'hidden.agent@cbelite.ca'})
        self.assertContains(page, f'/agents/{agent.pk}/edit/')
        self.assertContains(page, 'Blocked')

        page = self.client.get('/files/add/')
        self.assertNotContains(page, 'hidden.agent@cbelite.ca')

    def test_deactivated_agent_session_stops_working_immediately(self):
        agent = create_agent('session.agent@cbelite.ca')
        create_file(agent, '3 Session Street')
        agent_client = Client()
        agent_client.force_login(agent.user)

        self._delete(agent)

        response = agent_client.get('/my-files/')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('/agent-login/'))

    def test_agent_cannot_delete_another_agent(self):
        target = create_agent('target.agent@cbelite.ca')
        attacker = create_agent('attacker.agent@cbelite.ca')
        self.client.force_login(attacker.user)

        response = self._delete(target)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(AgentProfile.objects.filter(pk=target.pk).exists())
        self.assertTrue(User.objects.filter(email='target.agent@cbelite.ca').exists())

    def test_anonymous_visitor_cannot_delete_an_agent(self):
        agent = create_agent('anon.target@cbelite.ca')
        self.client.logout()

        response = self._delete(agent)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(AgentProfile.objects.filter(pk=agent.pk).exists())

    def test_delete_route_is_post_only(self):
        agent = create_agent('get.target@cbelite.ca')
        response = self.client.get(f'/agents/{agent.pk}/delete/')
        self.assertEqual(response.status_code, 405)

    def test_edit_page_shows_the_delete_control(self):
        agent = create_agent('control.agent@cbelite.ca')
        page = self.client.get(f'/agents/{agent.pk}/edit/')
        self.assertContains(page, 'Delete agent')
        self.assertContains(page, f'/agents/{agent.pk}/delete/')
        self.assertNotContains(self.client.get('/agents/add/'), 'Delete agent')
