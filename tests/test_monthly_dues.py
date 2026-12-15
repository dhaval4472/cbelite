from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase

from agents.models import AgentMonthlyDue, AgentMonthlyDuePayment
from agents.services import add_monthly_due, monthly_due_ledger
from core.models import AuditLog
from tests.helpers import agent_form_payload, create_admin, create_agent


class MonthlyDueTestBase(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('dues.agent@cbelite.ca', 'Dana', 'Dues')
        self.client.force_login(self.admin)


class MonthlyDueCreatePageTests(MonthlyDueTestBase):
    def test_create_agent_with_optional_first_due(self):
        payload = agent_form_payload(
            email='first.due@cbelite.ca', first='First', last='Due',
            **{'due-period': '2026-12', 'due-amount': '500.00', 'due-note': 'December office due'},
        )
        response = self.client.post('/agents/add/', payload)
        agent = AgentMonthlyDue.objects.get(agent__user__email='first.due@cbelite.ca')
        self.assertEqual(agent.period, date(2026, 12, 1))
        self.assertEqual(agent.amount_cents, 50000)
        self.assertEqual(agent.note, 'December office due')
        self.assertEqual(response.status_code, 302)

    def test_create_agent_without_due_fields_creates_no_due(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='no.due@cbelite.ca', first='No', last='Due',
        ))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            AgentMonthlyDue.objects.filter(agent__user__email='no.due@cbelite.ca').exists()
        )

    def test_prefilled_month_with_blank_amount_creates_no_due(self):
        """The month is pre-filled, but a blank amount must still mean no due."""
        response = self.client.post('/agents/add/', agent_form_payload(
            email='blank.amount@cbelite.ca', first='Blank', last='Amount',
            **{'due-period': '2026-12', 'due-amount': '', 'due-note': ''},
        ))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            AgentMonthlyDue.objects.filter(
                agent__user__email='blank.amount@cbelite.ca',
            ).exists()
        )

    def test_note_without_an_amount_does_not_create_a_due(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='note.only@cbelite.ca', first='Note', last='Only',
            **{'due-period': '2026-12', 'due-amount': '', 'due-note': 'Call about dues'},
        ))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            AgentMonthlyDue.objects.filter(
                agent__user__email='note.only@cbelite.ca',
            ).exists()
        )

    def test_create_agent_with_partial_due_shows_error_and_creates_nothing(self):
        response = self.client.post('/agents/add/', agent_form_payload(
            email='partial.due@cbelite.ca', first='Partial', last='Due',
            **{'due-period': '', 'due-amount': '300.00', 'due-note': ''},
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Choose the month this due covers.')
        self.assertFalse(AgentMonthlyDue.objects.exists())
        self.assertFalse(
            AgentMonthlyDue.objects.filter(agent__user__email='partial.due@cbelite.ca').exists()
        )

    def test_create_page_renders_monthly_dues_panel(self):
        page = self.client.get('/agents/add/')
        self.assertContains(page, 'Monthly Dues')
        self.assertContains(page, 'name="due-period"')
        self.assertContains(page, 'name="due-amount"')
        self.assertContains(page, 'blank to create no due')

    def test_create_page_monthly_brokerage_fee_is_unchanged(self):
        page = self.client.get('/agents/add/')
        self.assertContains(page, 'Monthly Brokerage Fee')
        self.assertContains(page, 'name="monthly_fee"')


class MonthlyDueServiceTests(MonthlyDueTestBase):
    def test_ledger_derives_partial_payment_balance(self):
        due = add_monthly_due(
            self.agent, period=date(2026, 12, 1), amount_cents=50000, actor=self.admin,
        )
        AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=40000, received_on=date(2026, 12, 10),
            recorded_by=self.admin,
        )

        ledger = monthly_due_ledger(self.agent)
        self.assertEqual(ledger['outstanding_cents'], 10000)
        self.assertEqual(ledger['outstanding'], Decimal('100.00'))
        row = ledger['rows'][0]
        self.assertEqual(row['paid_cents'], 40000)
        self.assertEqual(row['remaining_cents'], 10000)
        self.assertEqual(row['status'], 'part_paid')
        self.assertEqual(row['status_label'], 'Part paid')
        self.assertEqual(row['remaining'], Decimal('100.00'))

    def test_second_due_for_same_month_is_rejected(self):
        add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        with self.assertRaisesMessage(ValidationError, 'A monthly due already exists for December 2026.'):
            add_monthly_due(self.agent, period=date(2026, 12, 15), amount_cents=10000)
        self.assertEqual(AgentMonthlyDue.objects.count(), 1)

    def test_zero_amount_is_rejected(self):
        with self.assertRaisesMessage(ValidationError, 'greater than zero'):
            add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=0)


class MonthlyDueEditPageTests(MonthlyDueTestBase):
    def test_edit_page_shows_ledger_and_add_form(self):
        add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(page, 'Monthly Dues')
        self.assertContains(page, 'December 2026')
        self.assertContains(page, '$500.00 CAD')
        self.assertContains(page, 'name="period"')
        self.assertContains(page, 'form="due-add-form"')

    def test_add_due_from_edit_page(self):
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'add',
            'period': '2027-01',
            'amount': '425.75',
            'note': 'January',
        })
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        due = AgentMonthlyDue.objects.get(agent=self.agent)
        self.assertEqual(due.period, date(2027, 1, 1))
        self.assertEqual(due.amount_cents, 42575)
        self.assertTrue(AuditLog.objects.filter(action='Monthly due added').exists())

    def test_duplicate_month_from_edit_page_shows_field_error(self):
        add_monthly_due(self.agent, period=date(2027, 1, 1), amount_cents=50000)
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'add', 'period': '2027-01', 'amount': '250.00', 'note': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'A monthly due already exists for January 2027.')
        self.assertEqual(AgentMonthlyDue.objects.count(), 1)

    def test_add_due_preserves_entered_amount_on_error(self):
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'add', 'period': '', 'amount': '123.45', 'note': 'Typo',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="123.45"')
        self.assertContains(response, 'value="Typo"')

    def test_record_partial_payment_and_show_remaining(self):
        due = add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'pay', 'due': due.pk,
            'amount': '400.00', 'received_on': '2026-12-10', 'note': 'First instalment',
        })
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        payment = AgentMonthlyDuePayment.objects.get(due=due)
        self.assertEqual(payment.amount_cents, 40000)
        self.assertEqual(payment.received_on, date(2026, 12, 10))
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(page, '$100.00 CAD')
        self.assertContains(page, 'Part paid')
        self.assertContains(page, '10 Dec 2026')
        self.assertTrue(
            AuditLog.objects.filter(action='Monthly due payment recorded').exists()
        )

    def test_full_payment_marks_due_paid(self):
        due = add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'pay', 'due': due.pk,
            'amount': '500.00', 'received_on': '2026-12-10', 'note': '',
        })
        ledger = monthly_due_ledger(self.agent)
        self.assertEqual(ledger['rows'][0]['status'], 'paid')
        self.assertEqual(ledger['outstanding_cents'], 0)
        self.assertContains(self.client.get(f'/agents/{self.agent.pk}/edit/'), 'Paid')

    def test_overpayment_is_rejected_and_balance_unchanged(self):
        due = add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=40000, received_on=date(2026, 12, 10),
        )
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'pay', 'due': due.pk,
            'amount': '200.00', 'received_on': '2026-12-11', 'note': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cannot exceed the remaining balance of $100.00 CAD')
        self.assertEqual(AgentMonthlyDuePayment.objects.filter(due=due).count(), 1)

    def test_delete_payment_restores_balance_and_audits(self):
        due = add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        payment = AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=40000, received_on=date(2026, 12, 10),
        )
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'delete_payment', 'due': due.pk, 'payment': payment.pk,
        })
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        self.assertFalse(AgentMonthlyDuePayment.objects.filter(pk=payment.pk).exists())
        self.assertEqual(monthly_due_ledger(self.agent)['outstanding_cents'], 50000)
        self.assertTrue(
            AuditLog.objects.filter(action='Monthly due payment deleted').exists()
        )

    def test_payment_against_another_agents_due_is_not_found(self):
        other = create_agent('other.due@cbelite.ca', 'Other', 'Agent')
        due = add_monthly_due(other, period=date(2026, 12, 1), amount_cents=50000)
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'pay', 'due': due.pk,
            'amount': '100.00', 'received_on': '2026-12-10', 'note': '',
        })
        self.assertEqual(response.status_code, 404)
        self.assertFalse(AgentMonthlyDuePayment.objects.exists())


class MonthlyDueListTests(MonthlyDueTestBase):
    def test_list_shows_monthly_due_column_and_inline_form(self):
        add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        page = self.client.get('/agents/?due_month=2026-12')
        self.assertContains(page, 'Monthly Due')
        self.assertContains(page, 'outstanding')
        self.assertContains(page, '$500.00 CAD')
        self.assertContains(page, f'name="agent" value="{self.agent.pk}"')

    def test_row_and_name_are_clickable(self):
        page = self.client.get('/agents/')
        self.assertContains(page, f'data-row-href="/agents/{self.agent.pk}/edit/"')
        self.assertContains(page, f'href="/agents/{self.agent.pk}/edit/"')

    def test_add_due_inline_from_list_preserves_filters(self):
        response = self.client.post('/agents/', {
            'agent': self.agent.pk, 'period': '2027-02', 'amount': '310.25',
            'q': 'Dana', 'status': 'active', 'page': '1',
        })
        due = AgentMonthlyDue.objects.get(agent=self.agent)
        self.assertEqual(due.period, date(2027, 2, 1))
        self.assertEqual(due.amount_cents, 31025)
        self.assertEqual(response.status_code, 302)
        self.assertIn('q=Dana', response.url)
        self.assertIn('status=active', response.url)
        self.assertIn('page=1', response.url)

    def test_inline_duplicate_month_shows_error(self):
        add_monthly_due(self.agent, period=date(2027, 2, 1), amount_cents=50000)
        response = self.client.post('/agents/', {
            'agent': self.agent.pk, 'period': '2027-02', 'amount': '200.00',
            'q': '', 'status': '', 'page': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'A monthly due already exists for February 2027.')
        self.assertEqual(AgentMonthlyDue.objects.count(), 1)

    def test_inline_invalid_amount_shows_error_and_preserves_value(self):
        response = self.client.post('/agents/', {
            'agent': self.agent.pk, 'period': '2027-03', 'amount': 'abc',
            'q': 'Dana', 'status': '', 'page': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter a number')
        self.assertContains(response, 'value="abc"')
        self.assertFalse(AgentMonthlyDue.objects.exists())


class MonthlyDuePermissionTests(MonthlyDueTestBase):
    def test_agent_cannot_add_due_from_edit_page(self):
        self.client.force_login(self.agent.user)
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'add', 'period': '2027-01', 'amount': '500.00', 'note': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/admin-login/')
        self.assertFalse(AgentMonthlyDue.objects.exists())

    def test_agent_cannot_add_due_from_list(self):
        self.client.force_login(self.agent.user)
        response = self.client.post('/agents/', {
            'agent': self.agent.pk, 'period': '2027-01', 'amount': '500.00',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(AgentMonthlyDue.objects.exists())

    def test_anonymous_cannot_add_due_from_list(self):
        self.client.logout()
        response = self.client.post('/agents/', {
            'agent': self.agent.pk, 'period': '2027-01', 'amount': '500.00',
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn('/admin-login/', response.url)
        self.assertFalse(AgentMonthlyDue.objects.exists())

    def test_get_on_edit_page_does_not_create_a_due(self):
        page = self.client.get(f'/agents/{self.agent.pk}/edit/?due_action=add')
        self.assertEqual(page.status_code, 200)
        self.assertFalse(AgentMonthlyDue.objects.exists())


class MyProfileDuesTests(MonthlyDueTestBase):
    def setUp(self):
        super().setUp()
        self.due = add_monthly_due(
            self.agent, period=date(2026, 12, 1), amount_cents=50000, actor=self.admin,
        )
        AgentMonthlyDuePayment.objects.create(
            due=self.due, amount_cents=40000, received_on=date(2026, 12, 10),
            recorded_by=self.admin,
        )

    def test_agent_sees_own_dues_and_remaining_read_only(self):
        self.client.force_login(self.agent.user)
        profile_page = self.client.get('/my-profile/')
        self.assertContains(profile_page, 'Monthly Dues')
        self.assertContains(profile_page, '?tab=monthly-dues')
        self.assertNotContains(profile_page, 'December 2026')
        page = self.client.get('/my-profile/?tab=monthly-dues')
        self.assertContains(page, 'Monthly Dues')
        self.assertContains(page, 'December 2026')
        self.assertContains(page, '$100.00 CAD')
        self.assertContains(page, 'Part paid')
        self.assertContains(page, '10 Dec 2026')
        self.assertContains(page, 'This section is read-only')
        self.assertNotContains(page, 'name="due_action"')

    def test_agent_does_not_see_another_agents_dues(self):
        other = create_agent('hidden.due@cbelite.ca', 'Hidden', 'Agent')
        add_monthly_due(other, period=date(2026, 11, 1), amount_cents=99900)
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-profile/?tab=monthly-dues')
        self.assertContains(page, 'December 2026')
        self.assertNotContains(page, 'November 2026')
        self.assertNotContains(page, '$999.00 CAD')


class MonthlyDueListWorkflowTests(MonthlyDueTestBase):
    def current_month(self):
        return date.today().replace(day=1)

    def test_month_picker_defaults_to_current_month(self):
        page = self.client.get('/agents/')
        self.assertEqual(page.context['due_month'], self.current_month())
        self.assertContains(page, f'value="{date.today():%Y-%m}"')
        self.assertContains(page, 'Monthly dues for')

    def test_month_picker_selects_requested_month(self):
        add_monthly_due(self.agent, period=date(2027, 3, 1), amount_cents=50000)
        page = self.client.get('/agents/?due_month=2027-03')
        self.assertEqual(page.context['due_month'], date(2027, 3, 1))
        self.assertContains(page, 'March 2027')
        self.assertContains(page, '$500.00 CAD')

    def test_invalid_month_falls_back_to_current_month(self):
        page = self.client.get('/agents/?due_month=nonsense')
        self.assertEqual(page.context['due_month'], self.current_month())

    def test_no_due_row_offers_only_the_amount(self):
        page = self.client.get('/agents/')
        self.assertContains(page, 'No due set for')
        self.assertContains(page, 'Set due')
        self.assertContains(page, 'name="due_action" value="add"')
        self.assertContains(page, f'name="period" value="{date.today():%Y-%m}"')
        self.assertNotContains(page, 'name="due_action" value="pay"')

    def test_unpaid_row_offers_mark_received(self):
        due = add_monthly_due(
            self.agent, period=self.current_month(), amount_cents=50000,
        )
        page = self.client.get('/agents/')
        self.assertContains(page, 'Mark received')
        self.assertContains(page, 'Unpaid')
        self.assertContains(page, f'name="due" value="{due.pk}"')
        self.assertContains(page, 'Records $500.00 CAD')

    def test_part_paid_row_shows_remaining_and_mark_received(self):
        due = add_monthly_due(
            self.agent, period=self.current_month(), amount_cents=50000,
        )
        AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=40000, received_on=date(2026, 12, 5),
        )
        page = self.client.get('/agents/')
        self.assertContains(page, 'Part paid')
        self.assertContains(page, '$100.00 CAD')
        self.assertContains(page, 'Mark received')

    def test_paid_row_shows_received_date_without_action(self):
        due = add_monthly_due(
            self.agent, period=self.current_month(), amount_cents=50000,
        )
        AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=50000, received_on=date(2026, 12, 10),
        )
        page = self.client.get('/agents/')
        self.assertContains(page, 'received')
        self.assertContains(page, '10 Dec 2026')
        self.assertNotContains(page, 'Mark received')

    def test_earlier_outstanding_is_shown_separately(self):
        add_monthly_due(self.agent, period=date(2026, 11, 1), amount_cents=25000)
        page = self.client.get('/agents/?due_month=2026-12')
        self.assertContains(page, 'Earlier outstanding')
        self.assertContains(page, '$250.00 CAD')

    def test_summary_counts_charged_agents_for_the_month(self):
        add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        create_agent('second.due@cbelite.ca', 'Second', 'Agent')
        page = self.client.get('/agents/?due_month=2026-12')
        summary = page.context['due_summary']
        self.assertEqual(summary['charged_agents'], 1)
        self.assertEqual(summary['agent_count'], 2)
        self.assertEqual(summary['outstanding_cents'], 50000)
        self.assertContains(page, '1</span> of 2 agents charged')

    def test_mark_received_from_list_records_full_balance_and_keeps_month(self):
        due = add_monthly_due(
            self.agent, period=date(2026, 12, 1), amount_cents=50000,
        )
        response = self.client.post('/agents/', {
            'agent': self.agent.pk, 'due_action': 'pay', 'due': due.pk,
            'received_on': '2026-12-15', 'due_month': '2026-12',
            'q': '', 'status': '', 'page': '1',
        })
        payment = AgentMonthlyDuePayment.objects.get(due=due)
        self.assertEqual(payment.amount_cents, 50000)
        self.assertEqual(payment.received_on, date(2026, 12, 15))
        self.assertIn('due_month=2026-12', response.url)
        self.assertTrue(
            AuditLog.objects.filter(action='Monthly due payment recorded').exists()
        )

    def test_mark_received_on_part_paid_records_only_remainder(self):
        due = add_monthly_due(
            self.agent, period=date(2026, 12, 1), amount_cents=50000,
        )
        AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=40000, received_on=date(2026, 12, 5),
        )
        self.client.post('/agents/', {
            'agent': self.agent.pk, 'due_action': 'pay', 'due': due.pk,
            'received_on': '2026-12-15', 'due_month': '2026-12',
            'q': '', 'status': '', 'page': '1',
        })
        payments = AgentMonthlyDuePayment.objects.filter(due=due)
        self.assertEqual(payments.count(), 2)
        self.assertEqual(monthly_due_ledger(self.agent)['outstanding_cents'], 0)

    def test_mark_received_on_paid_due_shows_error(self):
        due = add_monthly_due(
            self.agent, period=date(2026, 12, 1), amount_cents=50000,
        )
        AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=50000, received_on=date(2026, 12, 5),
        )
        response = self.client.post('/agents/', {
            'agent': self.agent.pk, 'due_action': 'pay', 'due': due.pk,
            'received_on': '2026-12-15', 'due_month': '2026-12',
            'q': '', 'status': '', 'page': '1',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'This due is already paid.')
        self.assertEqual(AgentMonthlyDuePayment.objects.filter(due=due).count(), 1)

    def test_list_pay_rejects_due_from_another_agent(self):
        other = create_agent('other.pay@cbelite.ca', 'Other', 'Agent')
        due = add_monthly_due(other, period=date(2026, 12, 1), amount_cents=50000)
        response = self.client.post('/agents/', {
            'agent': self.agent.pk, 'due_action': 'pay', 'due': due.pk,
            'received_on': '2026-12-15', 'due_month': '2026-12',
        })
        self.assertEqual(response.status_code, 404)
        self.assertFalse(AgentMonthlyDuePayment.objects.exists())


class MonthlyDueAmountEditTests(MonthlyDueTestBase):
    def test_edit_amount_before_payment_saves_and_audits(self):
        due = add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'update_amount', 'due': due.pk, 'amount': '450.00',
        })
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        due.refresh_from_db()
        self.assertEqual(due.amount_cents, 45000)
        self.assertTrue(
            AuditLog.objects.filter(action='Monthly due amount updated').exists()
        )

    def test_edit_amount_is_locked_after_any_payment(self):
        due = add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=10000, received_on=date(2026, 12, 5),
        )
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'update_amount', 'due': due.pk, 'amount': '450.00',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, 'cannot be changed after a payment has been recorded',
        )
        due.refresh_from_db()
        self.assertEqual(due.amount_cents, 50000)

    def test_edit_amount_rejects_another_agents_due(self):
        other = create_agent('other.amount@cbelite.ca', 'Other', 'Agent')
        due = add_monthly_due(other, period=date(2026, 12, 1), amount_cents=50000)
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'update_amount', 'due': due.pk, 'amount': '450.00',
        })
        self.assertEqual(response.status_code, 404)
        due.refresh_from_db()
        self.assertEqual(due.amount_cents, 50000)

    def test_edit_amount_action_is_hidden_once_paid(self):
        due = add_monthly_due(self.agent, period=date(2026, 12, 1), amount_cents=50000)
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(page, 'Edit amount')
        self.assertContains(page, 'value="500.00"')
        AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=50000, received_on=date(2026, 12, 5),
        )
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertNotContains(page, 'Edit amount')
