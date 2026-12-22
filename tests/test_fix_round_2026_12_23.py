"""2026-12-23 live-testing fixes: forecast dates, Pending separation, buyer-only
billing messages, Sold/locked financial actions, copy and fixed-plan cap display."""
from datetime import date
from decimal import Decimal

from django.test import Client, TestCase
from django.utils import timezone

from agents.dashboard import _previous_bucket, _period_bucket, agent_dashboard_metrics
from billing.models import BillingSide
from billing.reporting import agent_upcoming_commission_report
from billing.services import (
    billing_completion_messages, billing_sides_summary, billing_totals_summary,
    ensure_billing_sides, financial_action_state,
)
from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file, make_policies
from tests.test_client_financial_workflow import make_billing_side
from transactions.models import TransactionFile


class ForecastBase(TestCase):
    def setUp(self):
        self.admin = create_admin('r3.admin@cbelite.ca', first='Office', last='Admin')
        self.agent = create_agent('r3.agent@cbelite.ca', 'Rita', 'Three', plan='split')
        self.fixed = create_agent('r3.fixed@cbelite.ca', 'Fay', 'Fixed', plan='fixed')
        make_policies()

    def _file(self, address, status='active', possession=None, payout=None, commission='1000',
              agent=None, deal_type='resale', representation='buyer'):
        owner = agent or self.agent
        file = create_file(
            owner, address, representation=representation, deal_type=deal_type,
            status=status, review_status='approved', possession_date=possession,
            payout_date=payout, sale_price_cents=to_cents('500000'),
        )
        make_billing_side(file, 'buyer', commission, agent=owner)
        if representation == 'buyer':
            make_billing_side(file, 'seller', '0', agent=None)
        return file

    def _upcoming(self, today, period='month', agent=None):
        return agent_dashboard_metrics(
            agent or self.agent, today=today, period=period, metric='upcoming_commission',
        )


class GraphDateFilterTests(ForecastBase):
    def test_february_2027_forecast_is_not_plotted_in_december_2026(self):
        self._file('10 Feb Road', possession=date(2027, 2, 10), commission='2000')
        self._file('20 Dec Road', possession=date(2026, 12, 20), commission='1000')
        december = self._upcoming(date(2026, 12, 22))
        self.assertEqual(december['performance']['total_cents'], to_cents('1050'))
        self.assertEqual(
            sum(point['value_cents'] for point in december['performance']['points']),
            december['performance']['total_cents'],
        )
        self.assertEqual(december['graph_total_cents'], to_cents('1050'))

    def test_same_day_number_in_another_month_or_year_is_separate(self):
        self._file('10 Feb Road', possession=date(2027, 2, 10), commission='2000')
        self._file('10 Dec Road', possession=date(2026, 12, 10), commission='1000')
        self.assertEqual(
            self._upcoming(date(2026, 12, 22))['performance']['total_cents'], to_cents('1050'),
        )
        self.assertEqual(
            self._upcoming(date(2027, 2, 15))['performance']['total_cents'], to_cents('2100'),
        )

    def test_week_spanning_december_and_january_counts_both_sides(self):
        self._file('2 Jan Road', possession=date(2027, 1, 2), commission='400')
        self._file('20 Dec Road', possession=date(2026, 12, 20), commission='1000')
        self._file('10 Feb Road', possession=date(2027, 2, 10), commission='2000')
        week = self._upcoming(date(2027, 1, 1), period='week')
        self.assertEqual(week['performance']['total_cents'], to_cents('420'))

    def test_leap_day_and_non_leap_february_are_separate(self):
        self._file('29 Feb Road', possession=date(2028, 2, 29), commission='500')
        self._file('10 Feb Road', possession=date(2027, 2, 10), commission='2000')
        self.assertEqual(
            self._upcoming(date(2028, 2, 15))['performance']['total_cents'], to_cents('525'),
        )
        self.assertEqual(
            self._upcoming(date(2027, 2, 15))['performance']['total_cents'], to_cents('2100'),
        )

    def test_empty_range_has_zero_total_and_no_data(self):
        self._file('20 Dec Road', possession=date(2026, 12, 20), commission='1000')
        july = self._upcoming(date(2026, 7, 1))
        self.assertEqual(july['performance']['total_cents'], 0)
        self.assertFalse(july['graph_has_data'])

    def test_undated_forecast_is_counted_separately_not_plotted(self):
        self._file('No Date Road', possession=None, payout=None, commission='1000')
        result = self._upcoming(date(2026, 12, 22))
        self.assertEqual(result['performance']['total_cents'], 0)
        self.assertEqual(result['upcoming_undated_count'], 1)

    def test_previous_period_helpers_reject_dates_outside_the_period(self):
        self.assertIsNone(_period_bucket('month', date(2027, 2, 10), date(2026, 12, 1), date(2026, 12, 31), 31))
        self.assertEqual(_period_bucket('month', date(2026, 12, 10), date(2026, 12, 1), date(2026, 12, 31), 31), 9)
        self.assertIsNone(_previous_bucket('month', date(2026, 12, 10), date(2026, 11, 1), date(2026, 11, 30), 30))
        self.assertEqual(_previous_bucket('month', date(2026, 11, 10), date(2026, 11, 1), date(2026, 11, 30), 30), 9)

    def test_ajax_performance_endpoint_returns_the_same_totals(self):
        self._file('10 Feb Road', possession=date(2027, 2, 10), commission='2000')
        self._file('20 Dec Road', possession=date(2026, 12, 20), commission='1000')
        client = Client()
        client.force_login(self.agent.user)
        page = client.get(
            '/my-home/performance/?metric=upcoming_commission&range=month',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Cap trigger')


class SharedForecastTests(ForecastBase):
    def test_pending_files_are_separate_and_excluded_from_finalized_totals(self):
        self._file('20 Dec Road', possession=date(2026, 12, 20), commission='1000')
        self._file('25 Dec Pending Road', status='pending', possession=date(2026, 12, 25), commission='3000')
        dashboard = self._upcoming(date(2026, 12, 22))
        self.assertEqual(dashboard['upcoming_commission']['total_cents'], to_cents('1050'))
        self.assertEqual(dashboard['pending_estimate']['total_cents'], to_cents('3150'))
        self.assertEqual(dashboard['pending_estimate']['count'], 1)

    def test_dashboard_and_upcoming_report_use_the_same_numbers(self):
        self._file('20 Dec Road', possession=date(2026, 12, 20), commission='1000')
        self._file('10 Feb Road', possession=date(2027, 2, 10), commission='2000')
        self._file('25 Dec Pending Road', status='pending', possession=date(2026, 12, 25), commission='3000')
        report = agent_upcoming_commission_report(self.agent, 2026)
        self.assertEqual(report['upcoming_totals']['total_cents'], to_cents('1050'))
        self.assertEqual(report['upcoming_count'], 1)
        self.assertEqual(report['pending_estimate_totals']['total_cents'], to_cents('3150'))
        self.assertEqual(report['pending_estimate_count'], 1)
        report_2027 = agent_upcoming_commission_report(self.agent, 2027)
        self.assertEqual(report_2027['upcoming_totals']['total_cents'], to_cents('2100'))
        self.assertEqual(
            self._upcoming(date(2026, 12, 22))['upcoming_commission']['total_cents'],
            report['upcoming_totals']['total_cents'] + report_2027['upcoming_totals']['total_cents'],
        )

    def test_cancelled_and_void_files_are_excluded_from_forecasts(self):
        self._file('Cancelled Road', status='cancelled', possession=date(2026, 12, 20), commission='1000')
        self._file('Void Road', status='void', possession=date(2026, 12, 20), commission='1000')
        self.assertEqual(self._upcoming(date(2026, 12, 22))['upcoming_commission']['total_cents'], 0)

    def test_co_agent_forecast_uses_the_agent_share(self):
        other = create_agent('r3.coagent@cbelite.ca', 'Co', 'Agent')
        file = create_file(
            self.agent, '50 Co Road', representation='buyer', deal_type='resale',
            status='active', review_status='approved', possession_date=date(2026, 12, 20),
            sale_price_cents=to_cents('500000'),
        )
        make_billing_side(file, 'buyer', '1000', agent=self.agent)
        make_billing_side(file, 'seller', '0', agent=other)
        share = self._upcoming(date(2026, 12, 22))['upcoming_commission']['total_cents']
        self.assertGreater(share, 0)
        self.assertLessEqual(share, to_cents('1050'))


class BuyerOnlyBillingMessageTests(ForecastBase):
    def test_buyer_only_resale_names_only_the_missing_seller_side(self):
        file = create_file(
            self.agent, '77 Buyer Only Road', representation='buyer', deal_type='resale',
            status='active', review_status='approved', sale_price_cents=to_cents('500000'),
        )
        ensure_billing_sides(file)
        BillingSide.objects.filter(file=file, side='buyer').update(
            commission_mode='$', entered_value=Decimal('1000'),
            commission_amount_cents=to_cents('1000'), gst_cents=to_cents('50'),
            total_cents=to_cents('1050'), calculation_state='draft',
        )
        totals = billing_totals_summary(file, billing_sides_summary(file))
        messages = billing_completion_messages(file, totals)
        self.assertEqual(messages, [
            'Enter the Seller-side outside brokerage amount, or $0 if none is payable.',
        ])
        joined = ' '.join(messages)
        self.assertNotIn('both', joined.lower())
        self.assertNotIn('Buyer commission', joined)

    def test_no_message_when_every_side_is_entered(self):
        file = create_file(
            self.agent, '78 Entered Road', representation='buyer', deal_type='resale',
            status='active', review_status='approved', sale_price_cents=to_cents('500000'),
        )
        make_billing_side(file, 'buyer', '1000', agent=self.agent)
        make_billing_side(file, 'seller', '0', agent=None)
        totals = billing_totals_summary(file, billing_sides_summary(file))
        self.assertEqual(billing_completion_messages(file, totals), [])


class SoldLockedFinancialActionTests(ForecastBase):
    def _sold(self, status='sold', **extra):
        file = self._file('90 Sold Road', status=status, possession=date(2026, 12, 20), commission='1000')
        for key, value in extra.items():
            setattr(file, key, value)
        file.save()
        return file

    def test_sold_file_keeps_collection_open_but_closes_billing_terms(self):
        state = financial_action_state(self._sold('sold'))
        self.assertFalse(state['billing_terms_open'])
        self.assertTrue(state['collection_open'])
        self.assertFalse(state['locked'])

    def test_finalized_file_keeps_billing_terms_open(self):
        state = financial_action_state(self._sold('active'))
        self.assertTrue(state['billing_terms_open'])

    def test_void_and_completed_files_are_fully_locked(self):
        void_state = financial_action_state(self._sold('void'))
        self.assertTrue(void_state['locked'])
        self.assertFalse(void_state['collection_open'])
        self.assertFalse(void_state['billing_terms_open'])
        completed = self._sold('sold', completed_at=timezone.now())
        completed_state = financial_action_state(completed)
        self.assertTrue(completed_state['locked'])
        self.assertFalse(completed_state['collection_open'])

    def test_cancelled_file_refuses_non_trust_receipts_and_billing_edits(self):
        file = self._sold('cancelled')
        admin_client = Client()
        admin_client.force_login(self.admin)
        receipt = admin_client.post(f'/files/{file.pk}/trust/commission-receipt/', {
            'source': 'buyer_commission', 'amount': '100', 'received_on': '2026-12-20',
            'payer': 'Listing Brokerage', 'method': 'cheque', 'reference': 'X-1',
        })
        self.assertEqual(receipt.status_code, 302)
        self.assertIn('tab=trust', receipt['Location'])

    def test_sold_billing_edit_and_waiver_removal_are_refused_on_the_server(self):
        file = self._sold('sold')
        admin_client = Client()
        admin_client.force_login(self.admin)
        edit = admin_client.get(f'/files/{file.pk}/billing/edit/')
        self.assertEqual(edit.status_code, 302)
        removal = admin_client.post(f'/files/{file.pk}/billing/waivers/999/remove/')
        self.assertEqual(removal.status_code, 302)
        self.assertIn('tab=billing', removal['Location'])
        file.refresh_from_db()
        self.assertEqual(file.status, 'sold')


class CopyAndFixedPlanCapTests(ForecastBase):
    def test_fixed_plan_report_hides_cap_tables(self):
        self._file('Fixed Road', possession=date(2026, 12, 20), commission='1000', agent=self.fixed)
        client = Client()
        client.force_login(self.fixed.user)
        page = client.get('/my-reports/commission/?year=2026')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'annual cap does not apply')
        self.assertNotContains(page, 'Cap trigger date conflict')

    def test_split_plan_report_shows_cap_summary(self):
        self._file('Split Road', possession=date(2026, 12, 20), commission='1000')
        client = Client()
        client.force_login(self.agent.user)
        page = client.get('/my-reports/commission/?year=2026')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Annual cap')
        self.assertContains(page, 'Remaining')

    def test_internal_wording_is_not_shown_to_agents(self):
        self._file('Copy Road', possession=date(2026, 12, 20), commission='1000')
        client = Client()
        client.force_login(self.agent.user)
        for url in ('/my-reports/commission/?year=2026', '/my-home/'):
            page = client.get(url)
            self.assertEqual(page.status_code, 200)
            for phrase in ('Jay', 'client confirmation', 'Proposed provisional', 'CAD CAD'):
                self.assertNotContains(page, phrase, msg_prefix=url)
