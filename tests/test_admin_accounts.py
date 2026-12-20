"""Administrator accounts: names on the sidebar, create/edit, disable/enable."""
from django.test import Client, TestCase

from accounts.models import User
from core.models import AuditLog
from tests.helpers import create_admin, create_agent


ADMIN_FORM = {
    'first_name': 'Dana',
    'last_name': 'Director',
    'email': 'dana@cbelite.ca',
    'password1': 'abcd1234',
    'password2': 'abcd1234',
}


class AdminAccountTests(TestCase):
    def setUp(self):
        self.admin = create_admin(
            'owner@cbelite.ca', first='Owner', last='Admin',
            designation='broker',
        )
        self.client.force_login(self.admin)

    # -- sidebar ---------------------------------------------------------
    def test_sidebar_shows_admin_name_and_role(self):
        page = self.client.get('/overview/')
        self.assertContains(page, 'Owner Admin')
        self.assertContains(page, 'Broker')
        self.assertNotContains(page, 'owner@cbelite.ca')

    def test_sidebar_shows_agent_name_and_role(self):
        agent = create_agent('desk.agent@cbelite.ca', first='Desk', last='Agent')
        client = Client()
        client.force_login(agent.user)

        page = client.get('/my-files/')
        self.assertContains(page, 'Desk Agent')
        self.assertContains(page, 'Agent</p>')
        self.assertNotContains(page, 'desk.agent@cbelite.ca')

    def test_admin_without_a_name_falls_back_to_administrator(self):
        nameless = create_admin('nameless@cbelite.ca')
        client = Client()
        client.force_login(nameless)

        page = client.get('/overview/')
        self.assertContains(page, 'Administrator')
        self.assertNotContains(page, 'nameless@cbelite.ca')

    # -- list ------------------------------------------------------------
    def test_list_shows_only_administrators(self):
        create_agent('not.an.admin@cbelite.ca', first='Not', last='Admin')
        create_admin('second@cbelite.ca', first='Second', last='Admin')

        page = self.client.get('/manage-admins/')
        self.assertContains(page, 'Owner Admin')
        self.assertContains(page, 'Second Admin')
        self.assertNotContains(page, 'not.an.admin@cbelite.ca')

    def test_agent_cannot_open_the_admin_list(self):
        agent = create_agent('blocked.agent@cbelite.ca')
        client = Client()
        client.force_login(agent.user)

        response = client.get('/manage-admins/')
        self.assertEqual(response.status_code, 302)

    def test_anonymous_visitor_is_sent_to_admin_login(self):
        self.client.logout()
        response = self.client.get('/manage-admins/')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('/admin-login/'))

    # -- create ----------------------------------------------------------
    def test_create_admin_saves_the_name_and_can_sign_in(self):
        response = self.client.post('/manage-admins/add/', ADMIN_FORM)
        self.assertRedirects(response, '/manage-admins/')

        created = User.objects.get(email='dana@cbelite.ca')
        self.assertEqual(created.role, 'admin')
        self.assertEqual(created.first_name, 'Dana')
        self.assertEqual(created.last_name, 'Director')
        self.assertEqual(created.get_full_name(), 'Dana Director')
        self.assertTrue(created.check_password('abcd1234'))
        self.assertTrue(
            AuditLog.objects.filter(action='Admin account created', object_id=str(created.pk)).exists()
        )

        fresh = Client()
        response = fresh.post('/admin-login/', {
            'email': 'dana@cbelite.ca', 'password': 'abcd1234',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/overview/')

    def test_duplicate_email_is_rejected_case_insensitively(self):
        response = self.client.post(
            '/manage-admins/add/', {**ADMIN_FORM, 'email': 'OWNER@cbelite.ca'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already uses that email')
        self.assertEqual(User.objects.filter(role='admin').count(), 1)

    def test_password_rule_is_enforced_on_create(self):
        response = self.client.post(
            '/manage-admins/add/', {**ADMIN_FORM, 'password1': 'abc', 'password2': 'abc'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'letters, numbers or symbols')
        self.assertFalse(User.objects.filter(email='dana@cbelite.ca').exists())

    def test_mismatched_passwords_are_rejected(self):
        response = self.client.post(
            '/manage-admins/add/', {**ADMIN_FORM, 'password2': 'different1'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'passwords do not match')
        self.assertFalse(User.objects.filter(email='dana@cbelite.ca').exists())

    def test_agent_cannot_create_an_admin(self):
        agent = create_agent('sneaky.agent@cbelite.ca')
        client = Client()
        client.force_login(agent.user)

        client.post('/manage-admins/add/', ADMIN_FORM)
        self.assertFalse(User.objects.filter(email='dana@cbelite.ca').exists())

    # -- edit ------------------------------------------------------------
    def test_edit_updates_name_and_email(self):
        target = create_admin('old.admin@cbelite.ca', first='Old', last='Name')

        response = self.client.post(f'/manage-admins/{target.pk}/edit/', {
            'first_name': 'New', 'last_name': 'Name', 'email': 'new.admin@cbelite.ca',
        })
        self.assertRedirects(response, f'/manage-admins/{target.pk}/edit/')

        target.refresh_from_db()
        self.assertEqual(target.first_name, 'New')
        self.assertEqual(target.email, 'new.admin@cbelite.ca')
        self.assertTrue(
            AuditLog.objects.filter(action='Admin account updated', object_id=str(target.pk)).exists()
        )

    def test_edit_rejects_an_email_used_by_another_account(self):
        target = create_admin('first.admin@cbelite.ca')
        create_admin('second.admin@cbelite.ca')

        response = self.client.post(f'/manage-admins/{target.pk}/edit/', {
            'first_name': 'First', 'last_name': 'Admin', 'email': 'second.admin@cbelite.ca',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'already uses that email')

    def test_cannot_edit_an_agent_through_the_admin_screen(self):
        agent = create_agent('agent.target@cbelite.ca')
        response = self.client.get(f'/manage-admins/{agent.user.pk}/edit/')
        self.assertEqual(response.status_code, 404)

    # -- password --------------------------------------------------------
    def test_replace_another_admins_password(self):
        target = create_admin('target.admin@cbelite.ca')
        response = self.client.post(f'/manage-admins/{target.pk}/password/', {
            'password1': 'newpass12', 'password2': 'newpass12',
        })
        self.assertRedirects(response, f'/manage-admins/{target.pk}/edit/')

        target.refresh_from_db()
        self.assertTrue(target.check_password('newpass12'))
        self.assertTrue(
            AuditLog.objects.filter(action='Admin password replaced', object_id=str(target.pk)).exists()
        )

    def test_replacing_your_own_password_keeps_this_session(self):
        response = self.client.post(f'/manage-admins/{self.admin.pk}/password/', {
            'password1': 'newpass12', 'password2': 'newpass12',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get('/manage-admins/').status_code, 200)

    def test_password_replacement_rejects_a_bad_password(self):
        target = create_admin('rule.admin@cbelite.ca')
        self.client.post(f'/manage-admins/{target.pk}/password/', {
            'password1': 'x', 'password2': 'x',
        })
        target.refresh_from_db()
        self.assertFalse(target.check_password('x'))

    # -- disable / enable ------------------------------------------------
    def test_disable_another_admin_blocks_the_login(self):
        target = create_admin('gone.admin@cbelite.ca', first='Gone', last='Admin')
        response = self.client.post(
            f'/manage-admins/{target.pk}/toggle/', {'action': 'disable'},
        )
        self.assertRedirects(response, '/manage-admins/')

        target.refresh_from_db()
        self.assertFalse(target.is_active)
        self.assertTrue(
            AuditLog.objects.filter(action='Admin deactivated', object_id=str(target.pk)).exists()
        )

        response = Client().post('/admin-login/', {
            'email': 'gone.admin@cbelite.ca', 'password': '1234',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Invalid email or password')

    def test_admin_cannot_disable_themselves(self):
        response = self.client.post(
            f'/manage-admins/{self.admin.pk}/toggle/', {'action': 'disable'},
        )
        self.assertEqual(response.status_code, 302)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_disabled_admin_can_be_enabled_again(self):
        target = create_admin('paused.admin@cbelite.ca', first='Paused', last='Admin')
        target.is_active = False
        target.save(update_fields=['is_active'])

        self.client.post(f'/manage-admins/{target.pk}/toggle/', {'action': 'enable'})

        target.refresh_from_db()
        self.assertTrue(target.is_active)
        self.assertTrue(
            AuditLog.objects.filter(action='Admin reactivated', object_id=str(target.pk)).exists()
        )

    def test_agent_cannot_disable_an_admin(self):
        agent = create_agent('attacker.agent@cbelite.ca')
        client = Client()
        client.force_login(agent.user)

        client.post(f'/manage-admins/{self.admin.pk}/toggle/', {'action': 'disable'})
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

    def test_toggle_is_post_only(self):
        target = create_admin('get.admin@cbelite.ca')
        response = self.client.get(f'/manage-admins/{target.pk}/toggle/')
        self.assertEqual(response.status_code, 405)
