"""Redesigned shell: greeting, slim sidebar hooks, profile menu and notifications."""
from datetime import timedelta

from django.test import Client, TestCase
from django.utils import timezone

from crm.models import CrmContact
from tests.helpers import create_admin, create_agent, create_file


class RedesignedShellTests(TestCase):
    def setUp(self):
        self.admin = create_admin(
            'design.admin@cbelite.ca', first='Dana', last='Director',
            designation='broker',
        )
        self.agent = create_agent('design.agent@cbelite.ca', first='Jordan', last='Lee')
        self.today = timezone.localdate()

    def test_admin_overview_has_time_based_greeting_and_sidebar_hooks(self):
        self.client.force_login(self.admin)
        page = self.client.get('/overview/')
        hour = timezone.localtime().hour
        expected = (
            'Good morning' if hour < 12
            else 'Good afternoon' if hour < 17
            else 'Good evening'
        )
        self.assertContains(page, f'{expected}, Dana.')
        self.assertContains(page, 'id="portal-sidebar"')
        self.assertContains(page, 'class="side-rail-label"')
        self.assertContains(page, 'aria-label="Reports"')
        self.assertContains(page, 'data-panel-toggle="notifications-panel"')
        self.assertContains(page, 'id="profile-menu-toggle"')
        self.assertContains(page, 'id="profile-menu"')
        self.assertContains(page, 'aria-haspopup="menu"')
        self.assertContains(page, 'Sign out')
        self.assertContains(page, 'Manage Administrators')

    def test_agent_home_greeting_primary_action_and_profile_menu(self):
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-home/')
        hour = timezone.localtime().hour
        expected = (
            'Good morning' if hour < 12
            else 'Good afternoon' if hour < 17
            else 'Good evening'
        )
        self.assertContains(page, f'{expected}, Jordan.')
        self.assertContains(page, 'Welcome back, Jordan')
        self.assertContains(page, 'Create a file')
        self.assertContains(page, 'My Profile')
        self.assertContains(page, 'Account setup')
        self.assertContains(page, 'Reminder preferences')
        self.assertContains(page, 'side-rail-link')
        self.assertContains(page, 'side-rail-label')
        self.assertContains(page, 'aria-label="My Files"')

    def test_agent_profile_menu_respects_profile_visibility(self):
        self.agent.profile_visible_to_agent = False
        self.agent.save(update_fields=['profile_visible_to_agent'])
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-home/')
        self.assertNotContains(page, 'aria-label="My Profile"')
        self.assertNotContains(page, '>My Profile</a>')
        self.assertContains(page, 'Account setup')

    def test_agent_notification_panel_lists_only_own_due_followups(self):
        CrmContact.objects.create(
            agent=self.agent, name='My Due Client',
            next_follow_up_date=self.today,
        )
        other = create_agent('other.design@cbelite.ca', first='Other', last='Agent')
        CrmContact.objects.create(
            agent=other, name='Other Private Client',
            next_follow_up_date=self.today,
        )
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-files/')
        self.assertEqual(page.context['sidebar_notification_count'], 1)
        self.assertContains(page, 'id="notifications-panel"')
        self.assertContains(page, 'My Due Client')
        self.assertNotContains(page, 'Other Private Client')
        self.assertContains(page, 'aria-controls="notifications-panel"')

    def test_admin_notification_panel_counts_agent_review_queue_only(self):
        create_file(
            self.agent, '90 Review Queue Road', status='pending',
            review_status='under_review', created_by=self.agent.user,
        )
        self.client.force_login(self.admin)
        page = self.client.get('/overview/')
        self.assertEqual(page.context['sidebar_notification_count'], 1)
        self.assertContains(page, 'agent-created file needs review')
        self.assertContains(page, '/files/agent-created/?review=under_review')

    def test_admin_notification_panel_has_truthful_empty_state(self):
        self.client.force_login(self.admin)
        page = self.client.get('/overview/')
        self.assertEqual(page.context['sidebar_notification_count'], 0)
        self.assertContains(page, 'No items need attention')

    def test_login_page_uses_updated_auth_shell(self):
        page = Client().get('/agent-login/')
        self.assertContains(page, 'CB Elite')
        self.assertContains(page, 'Brokerage Portal')
        self.assertContains(page, 'Forgot password?')
        self.assertContains(page, 'btn-lg')
