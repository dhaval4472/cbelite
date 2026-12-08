from decimal import Decimal

from django.test import TestCase

from agents.models import AgentProfile
from core.models import AuditLog
from tests.helpers import (
    agent_form_payload, contact_form_payload, create_admin, create_agent,
    create_file,
)


class AgentObjectIsolationTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent_a = create_agent('a@cbelite.ca', 'Alice', 'Alpha')
        self.agent_b = create_agent('b@cbelite.ca', 'Bob', 'Beta', plan='fixed')
        self.file_a = create_file(self.agent_a, address='10 Alpha Avenue')
        self.file_b = create_file(self.agent_b, address='20 Beta Boulevard')
        self.client.force_login(self.agent_a.user)

    def test_agent_list_shows_only_assigned_files(self):
        response = self.client.get('/my-files/')
        self.assertContains(response, '10 Alpha Avenue')
        self.assertNotContains(response, '20 Beta Boulevard')
        html = response.content.decode()
        self.assertEqual(
            html.count(f'data-row-href="/my-files/{self.file_a.pk}/"'), 2
        )
        self.assertEqual(
            html.count(f'data-row-href="/my-files/{self.file_b.pk}/"'), 0
        )
        self.assertContains(response, 'tabindex="0"')
        self.assertNotContains(response, 'Open File')

    def test_agent_file_search_cannot_reveal_another_agents_file(self):
        response = self.client.get('/my-files/?q=Beta')
        self.assertContains(response, 'No matching files')
        self.assertNotContains(response, '20 Beta Boulevard')

    def test_other_agents_file_returns_404(self):
        self.assertEqual(self.client.get(f'/my-files/{self.file_b.pk}/').status_code, 404)
        self.assertEqual(self.client.get(f'/files/{self.file_b.pk}/').status_code, 302)

    def test_own_file_is_read_only(self):
        response = self.client.get(f'/my-files/{self.file_a.pk}/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Read-only view')
        self.assertNotContains(response, 'Edit File')
        self.assertNotContains(response, 'Edit Billing')
        self.assertNotContains(response, 'Add Contact')

    def test_admin_urls_are_unavailable_to_agents(self):
        cases = [
            ('/overview/', '/'),
            ('/files/', '/'),
            ('/files/add/', '/admin-login/'),
            (f'/files/{self.file_a.pk}/edit/', '/admin-login/'),
            ('/agents/', '/'),
            ('/agents/add/', '/admin-login/'),
            (f'/agents/{self.agent_b.pk}/edit/', '/admin-login/'),
            (f'/files/{self.file_a.pk}/contacts/add/', '/admin-login/'),
            (f'/files/{self.file_a.pk}/contacts/picker/', '/admin-login/'),
            (f'/files/{self.file_a.pk}/billing/edit/', '/admin-login/'),
        ]
        for url, expected_redirect in cases:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, expected_redirect)

    def test_agent_cannot_post_admin_managed_changes(self):
        cases = [
            (f'/files/{self.file_a.pk}/edit/', {'address': 'Hacked Address'}),
            (f'/files/{self.file_a.pk}/details/', {'sale_price': '999999'}),
            (f'/agents/{self.agent_a.pk}/edit/', {'first_name': 'Hacked', 'status': 'moved'}),
            (f'/agents/{self.agent_a.pk}/password/', {'password1': '9999', 'password2': '9999'}),
            (f'/files/{self.file_a.pk}/contacts/add/', dict(contact_form_payload(), role='buyer')),
            (f'/files/{self.file_a.pk}/billing/edit/', {
                'buyer-commission_mode': '$', 'buyer-entered_value': '1000',
                'seller-commission_mode': '$', 'seller-entered_value': '',
            }),
        ]
        for url, payload in cases:
            with self.subTest(url=url):
                response = self.client.post(url, payload)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.url, '/admin-login/')

        self.file_a.refresh_from_db()
        self.agent_a.refresh_from_db()
        self.agent_a.user.refresh_from_db()
        self.assertEqual(self.file_a.address, '10 Alpha Avenue')
        self.assertIsNone(self.file_a.sale_price_cents)
        self.assertEqual(self.agent_a.first_name, 'Alice')
        self.assertEqual(self.agent_a.status, 'active')
        self.assertTrue(self.agent_a.user.check_password('1234'))
        self.assertEqual(self.file_a.file_contacts.count(), 0)
        self.assertEqual(self.file_a.billing_sides.count(), 0)

    def test_agent_can_update_only_own_status(self):
        before = self.agent_a.first_name
        response = self.client.post('/my-profile/status/', {
            'status': 'on_hold',
            'first_name': 'Hacked',
            'mls_id': 'HACKED',
            'plan': 'fixed',
        })
        self.assertRedirects(response, '/my-profile/')
        self.agent_a.refresh_from_db()
        self.assertEqual(self.agent_a.status, 'on_hold')
        self.assertEqual(self.agent_a.first_name, before)
        self.assertNotEqual(self.agent_a.mls_id, 'HACKED')
        self.assertEqual(self.agent_a.plan, 'split')
        self.assertTrue(AuditLog.objects.filter(
            action='Profile status updated', object_type='AgentProfile',
            object_id=str(self.agent_a.pk),
        ).exists())

    def test_split_percentage_is_displayed_as_a_trimmed_percentage(self):
        response = self.client.get('/my-profile/')
        self.assertContains(response, 'Brokerage percentage: 13.5 %')
        self.assertNotContains(response, '13.500')

    def test_invalid_status_is_rejected_without_changing_profile(self):
        response = self.client.post('/my-profile/status/', {'status': 'admin'})
        self.assertRedirects(response, '/my-profile/')
        self.agent_a.refresh_from_db()
        self.assertEqual(self.agent_a.status, 'active')

    def test_status_endpoint_is_post_only_and_admin_cannot_use_it(self):
        self.assertEqual(self.client.get('/my-profile/status/').status_code, 405)
        self.client.force_login(self.admin)
        response = self.client.post('/my-profile/status/', {'status': 'moved'})
        self.assertRedirects(response, '/agent-login/')

    def test_admin_sees_all_files_and_can_open_any_file(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get('/files/'), '10 Alpha Avenue')
        self.assertContains(self.client.get('/files/'), '20 Beta Boulevard')
        self.assertEqual(self.client.get(f'/files/{self.file_b.pk}/').status_code, 200)


class AgentCreationTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.client.force_login(self.admin)

    def test_new_agent_is_available_in_file_dropdown(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='new.agent@cbelite.ca', first='New', last='Agent'
        ))
        self.assertEqual(response.status_code, 302)
        agent = AgentProfile.objects.get(user__email='new.agent@cbelite.ca')
        self.assertEqual(agent.full_name, 'New Agent')
        self.assertEqual(agent.plan, 'split')
        self.assertEqual(agent.split_percentage, Decimal('13.500'))

        form_page = self.client.get('/files/add/')
        self.assertContains(form_page, 'New Agent — new.agent@cbelite.ca')
        self.assertIn(agent, form_page.context['form'].fields['agent'].queryset)

    def test_add_agent_form_defaults_split_percentage_and_allows_editing(self):
        page = self.client.get('/agents/add/')
        self.assertContains(page, 'name="split_percentage"')
        self.assertContains(page, 'value="13.5"')
        self.assertContains(page, ' %</span>')
        for month in ('January', 'February', 'December'):
            self.assertContains(page, f'>{month}</option>')

        response = self.client.post('/agents/add/', agent_form_payload(
            email='custom.split@cbelite.ca', first='Custom', last='Split',
            split_percentage='15.250',
        ))
        agent = AgentProfile.objects.get(user__email='custom.split@cbelite.ca')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f'/agents/{agent.pk}/edit/')
        self.assertEqual(agent.split_percentage, Decimal('15.250'))

    def test_edit_agent_shows_saved_percentage_with_suffix(self):
        agent = create_agent(
            'split.edit@cbelite.ca', 'Split', 'Edit', split_percentage=Decimal('15.250'),
        )
        response = self.client.get(f'/agents/{agent.pk}/edit/')
        self.assertContains(response, 'value="15.25"')
        self.assertContains(response, ' %</span>')

    def test_fixed_plan_monthly_brokerage_fee_is_stored_and_historized(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='monthly.fee@cbelite.ca', first='Monthly', last='Fee',
            plan='fixed', fixed_fee='1500.00', monthly_fee='275.50',
        ))
        self.assertEqual(response.status_code, 302)
        agent = AgentProfile.objects.get(user__email='monthly.fee@cbelite.ca')
        self.assertEqual(agent.monthly_fee_cents, 27550)
        history = agent.plan_history.order_by('id').first()
        self.assertEqual(history.plan, 'fixed')
        self.assertEqual(history.monthly_fee_cents, 27550)
        self.assertContains(self.client.get(f'/agents/{agent.pk}/edit/'), '275.50')

    def test_split_plan_monthly_brokerage_fee_is_stored_and_historized(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='monthly.split@cbelite.ca', first='Monthly', last='Split',
            monthly_fee='125.75',
        ))
        self.assertEqual(response.status_code, 302)
        agent = AgentProfile.objects.get(user__email='monthly.split@cbelite.ca')
        self.assertEqual(agent.plan, 'split')
        self.assertEqual(agent.monthly_fee_cents, 12575)
        history = agent.plan_history.order_by('id').first()
        self.assertEqual(history.plan, 'split')
        self.assertEqual(history.monthly_fee_cents, 12575)
        self.assertContains(self.client.get(f'/agents/{agent.pk}/edit/'), '125.75')

    def test_agent_search_by_name_and_email(self):
        create_agent('search.one@cbelite.ca', 'Sandra', 'Stone')
        create_agent('search.two@cbelite.ca', 'Marta', 'Moss')
        self.assertContains(self.client.get('/agents/?q=Sandra'), 'Sandra Stone')
        self.assertNotContains(self.client.get('/agents/?q=Sandra'), 'Marta Moss')
        self.assertContains(self.client.get('/agents/?q=search.two'), 'Marta Moss')
        self.assertContains(self.client.get('/agents/?status=active'), 'Sandra Stone')

    def test_agent_status_badge_says_active_not_finalized(self):
        create_agent('badge.active@cbelite.ca', 'Badge', 'Active')
        page = self.client.get('/agents/?q=badge.active')
        self.assertContains(page, '>Active</span>')
        self.assertNotContains(page, '>Finalized</span>')

    def test_agent_postal_code_is_saved_and_shown_in_form(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='postal.agent@cbelite.ca', first='Postal', last='Agent',
            postal_code='R3C 9Z9',
        ))
        self.assertEqual(response.status_code, 302)
        agent = AgentProfile.objects.get(user__email='postal.agent@cbelite.ca')
        self.assertEqual(agent.postal_code, 'R3C 9Z9')
        self.assertContains(self.client.get(f'/agents/{agent.pk}/edit/'), 'R3C 9Z9')

    def test_invalid_pilot_password_is_rejected(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='bad@cbelite.ca', password1='abc', password2='abc'
        ))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AgentProfile.objects.filter(user__email='bad@cbelite.ca').exists())
        self.assertContains(response, 'letters or numbers')

    def test_plan_change_creates_history_without_erasing_old_terms(self):
        from agents.services import ensure_initial_history
        agent = create_agent('history@cbelite.ca', 'Hist', 'Ory')
        ensure_initial_history(agent)
        old = agent.plan_history.order_by('id').first()
        self.assertEqual(old.plan, 'split')

        response = self.client.post(f'/agents/{agent.pk}/edit/', {
            'mls_id': agent.mls_id,
            'first_name': 'Hist',
            'last_name': 'Ory',
            'status': 'active',
            'plan': 'fixed',
            'fixed_fee': '1500.00',
            'split_percentage': '13.500',
            'annual_cap': '10000.00',
            'fee_after_cap': '250.00',
        })
        self.assertRedirects(response, f'/agents/{agent.pk}/edit/')
        agent.refresh_from_db()
        self.assertEqual(agent.plan, 'fixed')
        old.refresh_from_db()
        self.assertEqual(old.plan, 'split')
        self.assertEqual(old.split_percentage, Decimal('13.500'))
        self.assertEqual(agent.plan_history.count(), 2)

    def test_fee_after_cap_is_preserved_when_not_submitted(self):
        from core.money import to_cents
        agent = create_agent('capsafe@cbelite.ca', 'Cap', 'Safe')
        self.assertEqual(agent.fee_after_cap_cents, to_cents('250'))
        self.client.post(f'/agents/{agent.pk}/edit/', {
            'mls_id': agent.mls_id,
            'first_name': 'Cap',
            'last_name': 'Safe',
            'status': 'active',
            'plan': 'split',
            'split_percentage': '13.500',
            'annual_cap': '10000.00',
        })
        agent.refresh_from_db()
        self.assertEqual(agent.fee_after_cap_cents, to_cents('250'))

    def test_msc_renewal_validation_and_no_year_field(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='msc@cbelite.ca', msc_renewal_month='2', msc_renewal_day='30'
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter a valid day')
        self.assertFalse(AgentProfile.objects.filter(user__email='msc@cbelite.ca').exists())
        self.assertNotIn('msc_renewal_year', agent_form_payload('x@cbelite.ca'))


class DualAgentAccessTests(TestCase):
    """A Dual file with two agents belongs to both of them."""

    def setUp(self):
        self.admin = create_admin()
        self.agent_a = create_agent('dual.access.a@cbelite.ca', 'Alice', 'Alpha')
        self.agent_b = create_agent('dual.access.b@cbelite.ca', 'Bob', 'Beta')
        self.outsider = create_agent('dual.access.c@cbelite.ca', 'Carol', 'Gamma')
        self.file = create_file(
            self.agent_a, '60 Dual Access Road', representation='dual',
            dual_agent_mode='different', buyer_agent=self.agent_a,
            seller_agent=self.agent_b,
        )

    def test_both_assigned_agents_see_and_open_the_file(self):
        for agent in (self.agent_a, self.agent_b):
            with self.subTest(agent=agent.full_name):
                self.client.force_login(agent.user)
                listing = self.client.get('/my-files/')
                self.assertContains(listing, '60 Dual Access Road')
                detail = self.client.get(f'/my-files/{self.file.pk}/')
                self.assertEqual(detail.status_code, 200)
                self.assertContains(detail, 'Read-only view')
                self.assertContains(detail, 'Alice Alpha')
                self.assertContains(detail, 'Bob Beta')

    def test_unrelated_agent_gets_404(self):
        self.client.force_login(self.outsider.user)
        self.assertEqual(self.client.get(f'/my-files/{self.file.pk}/').status_code, 404)
        self.assertNotContains(self.client.get('/my-files/'), '60 Dual Access Road')

    def test_file_accessible_helper_matches_the_object_permission(self):
        from transactions.services import file_accessible_by

        self.assertTrue(file_accessible_by(self.file, self.agent_a.user))
        self.assertTrue(file_accessible_by(self.file, self.agent_b.user))
        self.assertFalse(file_accessible_by(self.file, self.outsider.user))
        self.assertTrue(file_accessible_by(self.file, self.admin))
