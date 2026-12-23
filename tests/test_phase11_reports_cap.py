"""Agent GST/commission reports and the reviewable client cap-spec engine."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import Client, TestCase
from django.utils import timezone

from agents.cap_engine import (
    calculate_payout_adjustment, calculate_targets, change_plan,
    create_plan_period, plan_for_date, plan_change_effective_date,
    post_cap_payout, post_collapsed_deal_adjustment, preview_charge,
)
from agents.models import CapLedgerEntry, CapPlanPeriod
from billing.models import BillingSide
from billing.reporting import (
    agent_gst_report, agent_upcoming_commission_report,
    file_financials_for_agent,
)
from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file


def side(file, side_name='seller', commission='6000', agent=None):
    from decimal import Decimal
    amount = Decimal(str(commission))
    gst = (amount * Decimal('0.05')).quantize(Decimal('0.01'))
    return BillingSide.objects.create(
        file=file, side=side_name, agent=agent,
        commission_mode='$', entered_value=amount,
        commission_amount_cents=to_cents(amount),
        gst_cents=to_cents(gst),
        total_cents=to_cents(amount + gst),
        calculation_state='draft',
    )


class AgentReportTests(TestCase):
    def setUp(self):
        self.agent = create_agent('gst.agent@cbelite.ca', 'Gst', 'Agent')
        self.other = create_agent('gst.other@cbelite.ca', 'Other', 'Agent')
        self.admin = create_admin()
        self.client.force_login(self.agent.user)

        self.example = create_file(
            self.agent, '10 Example Lane', representation='seller',
            status='active', offer_date=date(2025, 1, 5),
            condition_removal_date=date(2025, 12, 20),
            possession_date=date(2026, 3, 15),
            billing_pushed_on=date(2025, 1, 20),
        )
        side(self.example, 'seller', '6000', agent=self.agent)
        type(self.example).objects.filter(pk=self.example.pk).update(
            created_at=timezone.make_aware(datetime(2025, 1, 5, 9, 0)),
        )
        self.example.refresh_from_db()

        self.closed = create_file(
            self.agent, '20 Closed Lane', representation='seller',
            status='sold', close_date=date(2026, 6, 15),
            possession_date=date(2026, 4, 1),
            billing_pushed_on=date(2026, 4, 2),
        )
        side(self.closed, 'seller', '1000', agent=self.agent)
        self.other_file = create_file(
            self.other, '99 Other Secret Lane', representation='seller',
            status='sold', close_date=date(2026, 7, 1),
        )
        side(self.other_file, 'seller', '9000', agent=self.other)

    def test_client_example_dates_and_forecast_are_separate_by_year(self):
        report_2026 = agent_upcoming_commission_report(self.agent, 2026)
        self.assertEqual(report_2026['upcoming_count'], 1)
        row = report_2026['upcoming_rows'][0]
        self.assertEqual(row['file'], self.example)
        self.assertEqual(row['commission_cents'], to_cents('6000'))
        self.assertEqual(row['gst_cents'], to_cents('300'))
        self.assertEqual(row['total_cents'], to_cents('6300'))
        self.assertEqual(row['created_on'], date(2025, 1, 5))
        self.assertEqual(row['billing_pushed_on'], date(2025, 1, 20))
        self.assertEqual(row['condition_date'], date(2025, 12, 20))
        self.assertEqual(row['possession_date'], date(2026, 3, 15))
        self.assertEqual(report_2026['upcoming_totals']['total_cents'], to_cents('6300'))
        # The file is not in the 2025 upcoming view because possession is 2026.
        report_2025 = agent_upcoming_commission_report(self.agent, 2025)
        self.assertEqual(report_2025['upcoming_count'], 0)
        # 2025 cap preview shows $810 toward the cap from the pushed 2025 file.
        cap_push = report_2025['cap_push']
        self.assertEqual(cap_push['count'], 1)
        self.assertEqual(cap_push['previews'][0]['toward_cap_cents'], to_cents('810'))
        self.assertEqual(cap_push['totals']['toward_cap_cents'], to_cents('810'))
        # The conflicting trigger dates are shown separately and both labelled.
        self.assertEqual(cap_push['date_field'], 'billing_pushed_on')
        cap_condition = report_2025['cap_condition']
        self.assertEqual(cap_condition['count'], 1)
        self.assertEqual(cap_condition['previews'][0]['toward_cap_cents'], to_cents('810'))
        self.assertIn('client example', cap_push['label'].lower())
        self.assertIn('date_field', cap_push)

    def test_gst_report_separates_closed_provisional_from_forecast_and_privacy(self):
        report = agent_gst_report(self.agent, date(2025, 1, 1), date(2026, 12, 31))
        self.assertEqual(report['closed_count'], 1)
        self.assertEqual(report['closed_rows'][0]['file'], self.closed)
        self.assertEqual(report['closed_rows'][0]['date_basis'], 'Close date')
        self.assertEqual(report['closed_rows'][0]['gst_cents'], to_cents('50'))
        self.assertTrue(report['inclusion_rule_unconfirmed'])
        self.assertEqual(report['forecast_count'], 1)
        self.assertEqual(report['forecast_rows'][0]['file'], self.example)
        self.assertEqual(report['forecast_rows'][0]['date_basis'], 'Possession date')
        self.assertEqual(report['forecast_rows'][0]['gst_cents'], to_cents('300'))
        self.assertEqual(report['forecast_rows'][0]['basis_label'], 'Forecast — not paid or received')
        self.assertNotIn(self.other_file.pk, {r['file'].pk for r in report['closed_rows'] + report['forecast_rows']})

        page = self.client.get('/my-reports/gst/?start=2025-01-01&end=2026-12-31')
        self.assertContains(page, 'Agent GST report')
        self.assertContains(page, 'Closed / Sold files — provisional GST basis')
        self.assertContains(page, 'Forecast GST — not paid or received')
        self.assertContains(page, '$300.00')
        self.assertContains(page, '$6,300.00')
        self.assertNotContains(page, '99 Other Secret Lane')
        # Year selector and upcoming page are agent-private.
        commission_page = self.client.get('/my-reports/commission/?year=2026')
        self.assertContains(commission_page, 'Upcoming commission')
        self.assertContains(commission_page, '$6,300.00')
        self.assertNotContains(commission_page, 'Cap trigger date conflict')
        self.assertNotContains(commission_page, 'client confirmation')
        self.assertContains(commission_page, '10 Example Lane')
        self.assertNotContains(commission_page, '99 Other Secret Lane')
        self.assertContains(self.client.get('/my-reports/commission/?year=2025'), '$810.00')

    def test_other_agent_admin_and_anonymous_cannot_view_agent_reports(self):
        other_client = Client()
        other_client.force_login(self.other.user)
        page = other_client.get('/my-reports/gst/?start=2025-01-01&end=2026-12-31')
        self.assertNotContains(page, '10 Example Lane')
        self.assertContains(page, '99 Other Secret Lane')
        self.assertNotContains(page, '$6,300.00')

        admin_client = Client()
        admin_client.force_login(self.admin)
        self.assertRedirects(
            admin_client.get('/my-reports/gst/'), '/', fetch_redirect_response=False,
        )
        self.assertRedirects(
            admin_client.get('/my-reports/commission/'), '/', fetch_redirect_response=False,
        )
        anon = Client()
        response = anon.get('/my-reports/gst/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/agent-login/', response['Location'])

    def test_cap_history_uses_posted_balances_and_original_plan(self):
        from agents.models import CapContribution, FileCapPosting
        from agents.services import record_plan_change, plan_terms_snapshot

        year = timezone.localdate().year
        self.agent.plan_history.update(effective_from=date(year, 1, 1))
        for file, before, amount in [
            (self.example, 800000, 150000), (self.closed, 950000, 50000),
            (self.other_file, 123, 456),
        ]:
            CapContribution.objects.create(
                agent=self.agent, transaction=file, amount_cents=amount,
                idempotency_key=f'file-cap-{file.pk}-{self.agent.pk}',
            )
            FileCapPosting.objects.create(
                agent=self.agent, file=file, cap_before_cents=before, amount_cents=amount,
            )
        old_plan = plan_terms_snapshot(self.agent)
        self.agent.annual_cap_cents = 2000000
        self.agent.save(update_fields=['annual_cap_cents'])
        record_plan_change(self.agent, old_plan)
        page = self.client.get('/my-reports/commission/', {'year': year})
        self.assertContains(page, 'cap history by file')
        self.assertNotContains(page, '99 Other Secret Lane')
        rows = page.context['cap_history']
        self.assertEqual([row['file'] for row in rows], [self.example, self.closed])
        self.assertEqual(rows[0]['before'], 800000)
        self.assertEqual(rows[0]['after'], 950000)
        self.assertEqual(rows[0]['remaining'], 50000)
        self.assertEqual(rows[1]['remaining'], 0)
        self.assertEqual(page.context['legacy_posted_cap_total_cents'], 200000)
        self.assertFalse(agent_upcoming_commission_report(self.agent, year - 1)['cap_history'])
        FileCapPosting.objects.filter(file=self.example).update(cap_before_cents=None)
        old = agent_upcoming_commission_report(self.agent, year)['cap_history'][0]
        self.assertIsNone(old['after'])
        self.assertIsNone(old['remaining'])
        self.assertEqual(old['amount'], 150000)

    def test_cap_history_includes_zero_after_cap_but_skips_backfill_markers(self):
        from agents.models import CapContribution, FileCapPosting

        year = timezone.localdate().year
        self.agent.plan_history.update(effective_from=date(year, 1, 1))
        FileCapPosting.objects.create(agent=self.agent, file=self.example)
        CapContribution.objects.create(
            agent=self.agent, transaction=self.example, amount_cents=1000000,
            idempotency_key='older-contribution',
        )
        FileCapPosting.objects.create(agent=self.agent, file=self.closed, cap_before_cents=1000000)
        rows = agent_upcoming_commission_report(self.agent, year)['cap_history']
        self.assertEqual([row['amount'] for row in rows], [1000000, 0])
        self.assertIsNone(rows[0]['before'])
        self.assertEqual(rows[1]['after'], 1000000)
        self.assertEqual(rows[1]['remaining'], 0)

    def test_report_row_handles_incomplete_billing_without_guessing(self):
        incomplete_file = create_file(
            self.agent, '30 Incomplete Road', representation='seller',
            status='active', possession_date=date(2026, 8, 1),
            billing_pushed_on=date(2026, 5, 1),
        )
        report = agent_upcoming_commission_report(self.agent, 2026)
        row = next(r for r in report['upcoming_rows'] if r['file'] == incomplete_file)
        self.assertFalse(row['has_data'])
        self.assertIsNone(row['commission_cents'])
        self.assertEqual(report['missing_billing_count'], 1)
        # Existing closed totals are not affected by missing/zero values from other rows.
        self.assertEqual(report['upcoming_totals']['total_cents'], to_cents('6300'))


class CapSpecCalculationTests(TestCase):
    def setUp(self):
        self.agent = create_agent('cap.spec@cbelite.ca', 'Cap', 'Spec')
        self.period = create_plan_period(
            self.agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
            gst_rate=Decimal('0.0500'),
        )

    def _deal(self, key, charge_dollars, cap_date, created, collapsed=False, actual=None):
        """10% plan: set commission = charge * 10 so normal charge is exact."""
        commission_cents = to_cents(str(Decimal(str(charge_dollars)) * Decimal('10')))
        data = {
            'key': key,
            'expected_commission_cents': commission_cents,
            'actual_commission_cents': to_cents(str(actual)) if actual is not None else None,
            'cap_date': cap_date,
            'created_at': created,
            'collapsed': collapsed,
        }
        return data

    def test_required_payout_adjustment_examples(self):
        other = self._deal(2, '8300', date(2025, 2, 1), datetime(2025, 1, 10))
        capping = self._deal(3, '1500', date(2025, 6, 1), datetime(2025, 1, 11))
        # Other 8,300 and later capping deal previously charged $700 (paid).
        ledger = {3: {'amount_cents': to_cents('700'), 'gst_cents': to_cents('35')}}
        expected = {
            '800': (to_cents('800'), to_cents('900'), to_cents('1000')),
            '1000': (to_cents('1000'), to_cents('700'), to_cents('1000')),
            '1400': (to_cents('1400'), to_cents('300'), to_cents('1000')),
            '1600': (to_cents('1600'), to_cents('250'), to_cents('1150')),
        }
        for january_charge, (jan_expected, cap_expected, deduction_expected) in expected.items():
            with self.subTest(january_charge=january_charge):
                january = self._deal(1, january_charge, date(2025, 1, 15), datetime(2025, 1, 5))
                targets = calculate_targets(
                    [january, other, capping], self.period,
                    cap_start=date(2025, 1, 1), cap_end=date(2025, 12, 31),
                )
                by_key = {row['key']: row for row in targets}
                self.assertEqual(by_key[1]['target_cents'], jan_expected)
                self.assertEqual(by_key[3]['target_cents'], cap_expected)
                self.assertEqual(
                    by_key[3]['gst_cents'],
                    to_cents((Decimal(cap_expected) / Decimal('100') * Decimal('0.05'))),
                )
                result = calculate_payout_adjustment(
                    targets, ledger, payout_deal_key=1,
                    commission_payout_cents=to_cents('10000'),
                    gst_rate=Decimal('0.0500'),
                )
                self.assertEqual(result['deduction_cents'], deduction_expected)
                self.assertEqual(result['adjustment_total_cents'], cap_expected - to_cents('700'))

    def test_flat_plan_25_deals_and_26th_fee_cap(self):
        agent = create_agent('cap.flat@cbelite.ca', 'Flat', 'Agent', plan='fixed')
        period = create_plan_period(
            agent, plan='fixed', effective_from=date(2025, 1, 1),
            fixed_fee_cents=to_cents('399'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        deals = [
            {
                'key': n, 'expected_commission_cents': to_cents('100000'),
                'cap_date': date(2025, 1, 1) + timedelta(days=n),
                'created_at': datetime(2025, 1, 1) + timedelta(minutes=n),
            } for n in range(1, 27)
        ]
        targets = calculate_targets(deals, period, cap_start=date(2025, 1, 1), cap_end=date(2025, 12, 31))
        self.assertEqual(len(targets), 26)
        self.assertEqual(sum(row['toward_cap_cents'] for row in targets[:25]), to_cents('9975'))
        self.assertEqual(targets[25]['normal_cents'], to_cents('399'))
        self.assertEqual(targets[25]['target_cents'], to_cents('250'))
        self.assertEqual(targets[25]['toward_cap_cents'], to_cents('25'))
        self.assertEqual(targets[25]['remaining_after_cents'], 0)

    def test_percentage_13_5_and_gst_and_collapsed_actual_commission(self):
        agent = create_agent('cap.pct@cbelite.ca', 'Pct', 'Agent')
        period = create_plan_period(
            agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('13.500'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        deal = {
            'key': 1, 'expected_commission_cents': to_cents('1500'),
            'cap_date': date(2025, 2, 1), 'created_at': datetime(2025, 1, 1),
        }
        targets = calculate_targets([deal], period, cap_start=date(2025, 1, 1), cap_end=date(2025, 12, 31))
        self.assertEqual(targets[0]['target_cents'], to_cents('202.50'))
        self.assertEqual(targets[0]['gst_cents'], to_cents('10.13'))
        # $10,000 of cap-counting charges at 5% GST = $500 GST.
        full_cap = create_plan_period(
            agent, plan='split', effective_from=date(2026, 1, 1),
            split_percentage=Decimal('100.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        cap_deal = {
            'key': 2, 'expected_commission_cents': to_cents('10000'),
            'cap_date': date(2026, 2, 1), 'created_at': datetime(2026, 1, 1),
        }
        cap_targets = calculate_targets([cap_deal], full_cap, cap_start=date(2026, 1, 1), cap_end=date(2026, 12, 31))
        self.assertEqual(cap_targets[0]['target_cents'], to_cents('10000'))
        self.assertEqual(cap_targets[0]['gst_cents'], to_cents('500'))
        # Collapsed deal consumes no cap and target is zero.
        collapsed = {
            'key': 3, 'expected_commission_cents': to_cents('5000'),
            'cap_date': date(2026, 3, 1), 'created_at': datetime(2026, 1, 2),
            'collapsed': True,
        }
        after = {
            'key': 4, 'expected_commission_cents': to_cents('1000'),
            'cap_date': date(2026, 4, 1), 'created_at': datetime(2026, 1, 3),
        }
        rest = calculate_targets([cap_deal, collapsed, after], full_cap, cap_start=date(2026, 1, 1), cap_end=date(2026, 12, 31))
        by_key = {row['key']: row for row in rest}
        self.assertEqual(by_key[3]['target_cents'], 0)
        self.assertEqual(by_key[4]['target_cents'], to_cents('250'))  # after cap fee
        self.assertEqual(by_key[4]['toward_cap_cents'], 0)
        # Actual commission overrides expected when known.
        actual_deal = dict(deal, actual_commission_cents=to_cents('2000'))
        actual_targets = calculate_targets([actual_deal], period, cap_start=date(2025, 1, 1), cap_end=date(2025, 12, 31))
        self.assertEqual(actual_targets[0]['target_cents'], to_cents('270'))
        # Two deals on the same cap date sort by created time then stable key.
        same_date = [
            {'key': 10, 'expected_commission_cents': to_cents('1000'), 'cap_date': date(2025, 5, 1), 'created_at': datetime(2025, 1, 2)},
            {'key': 11, 'expected_commission_cents': to_cents('1000'), 'cap_date': date(2025, 5, 1), 'created_at': datetime(2025, 1, 1)},
        ]
        ordered = calculate_targets(same_date, period, cap_start=date(2025, 1, 1), cap_end=date(2025, 12, 31))
        self.assertEqual([row['key'] for row in ordered], [11, 10])

    def test_plan_change_mid_month_starts_next_month_with_fresh_cap(self):
        agent = create_agent('cap.change@cbelite.ca', 'Change', 'Agent')
        old = create_plan_period(
            agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('13.500'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        self.assertEqual(plan_change_effective_date(date(2025, 5, 10)), date(2025, 6, 1))
        new = change_plan(
            agent, date(2025, 5, 10), plan='fixed',
            fixed_fee_cents=to_cents('399'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        self.assertEqual(new.effective_from, date(2025, 6, 1))
        self.assertEqual(new.effective_to, date(2025, 12, 31))
        old.refresh_from_db()
        self.assertEqual(old.effective_to, date(2025, 5, 31))
        may_plan = plan_for_date(agent, date(2025, 5, 25))
        june_plan = plan_for_date(agent, date(2025, 6, 1))
        self.assertEqual(may_plan.plan, 'split')
        self.assertEqual(june_plan.plan, 'fixed')
        self.assertEqual(june_plan.annual_cap_cents, to_cents('10000'))
        # Multiple changes in the same month update the unused future period.
        newer = change_plan(
            agent, date(2025, 5, 20), plan='split',
            split_percentage=Decimal('20.000'),
            annual_cap_cents=to_cents('15000'),
            fee_after_cap_cents=to_cents('300'),
        )
        self.assertEqual(CapPlanPeriod.objects.filter(agent=agent).count(), 2)
        self.assertEqual(newer.annual_cap_cents, to_cents('15000'))
        self.assertEqual(newer.effective_from, date(2025, 6, 1))

    def test_payout_posting_is_idempotent_december_next_year_and_adjustments(self):
        agent = create_agent('cap.ledger@cbelite.ca', 'Ledger', 'Agent')
        period = create_plan_period(
            agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        file1 = create_file(agent, 'Cap Payout Road', representation='seller')
        file2 = create_file(agent, 'Cap Collapse Road', representation='seller')
        deals = [
            {'key': file1.pk, 'deal': file1, 'expected_commission_cents': to_cents('12000'),
             'cap_date': date(2025, 12, 20), 'created_at': datetime(2025, 1, 1)},
            {'key': file2.pk, 'deal': file2, 'expected_commission_cents': to_cents('150000'),
             'cap_date': date(2025, 12, 21), 'created_at': datetime(2025, 1, 2)},
        ]
        # file1 normal charge 1200; file2 normal 15000 capped to remaining 8800?
        # Wait file1 target 1200 uses remaining 8800; file2 target 8800.
        result = post_cap_payout(
            agent, period, file1.pk, deals, 'PAYOUT-2026-01',
            payout_commission_cents=to_cents('5000'), actor=agent.user,
        )
        self.assertFalse(result['already_posted'])
        self.assertEqual(result['deduction_cents'], to_cents('1200'))
        entries = list(CapLedgerEntry.objects.filter(agent=agent, payout_key='PAYOUT-2026-01'))
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].cap_period_start.year, 2025)  # December cap year, paid in 2026
        self.assertEqual(entries[0].gst_cents, to_cents('60'))
        # Same payout reference twice does not double-post.
        again = post_cap_payout(
            agent, period, file1.pk, deals, 'PAYOUT-2026-01',
            payout_commission_cents=to_cents('5000'), actor=agent.user,
        )
        self.assertTrue(again['already_posted'])
        self.assertEqual(CapLedgerEntry.objects.filter(agent=agent, payout_key='PAYOUT-2026-01').count(), 1)
        # Collapsed deal correction is explicit credit/invoice and idempotent.
        collapse = post_collapsed_deal_adjustment(
            agent, period, file1.pk, deals, reference='COLLAPSE-1', actor=agent.user,
        )
        self.assertEqual(collapse['entry'].amount_cents, -to_cents('1200'))
        self.assertEqual(collapse['agreement']['status'], 'invoice_or_credit_required')
        collapse_again = post_collapsed_deal_adjustment(
            agent, period, file1.pk, deals, reference='COLLAPSE-1', actor=agent.user,
        )
        self.assertTrue(collapse_again['already_posted'])
        self.assertEqual(CapLedgerEntry.objects.filter(payout_key='COLLAPSE-1').count(), 1)

    def test_adjustment_exceeds_payout_reports_invoice_and_separate_agents(self):
        # Use the 1,600 example: deduction 1,150 against a 1,000 payout -> invoice 150.
        other = self._deal(2, '8300', date(2025, 2, 1), datetime(2025, 1, 10))
        capping = self._deal(3, '1500', date(2025, 6, 1), datetime(2025, 1, 11))
        january = self._deal(1, '1600', date(2025, 1, 15), datetime(2025, 1, 5))
        targets = calculate_targets([january, other, capping], self.period,
                                    cap_start=date(2025, 1, 1), cap_end=date(2025, 12, 31))
        result = calculate_payout_adjustment(
            targets, {3: {'amount_cents': to_cents('700'), 'gst_cents': to_cents('35')}},
            payout_deal_key=1, commission_payout_cents=to_cents('1000'),
        )
        self.assertEqual(result['deduction_cents'], to_cents('1150'))
        self.assertEqual(result['invoice_cents'], to_cents('150'))
        self.assertEqual(result['credit_cents'], 0)
        # A negative deduction is returned as a credit when prior overcharges
        # on other charged deals exceed the current deal's target.
        other_near_cap = self._deal(2, '9900', date(2025, 2, 1), datetime(2025, 1, 10))
        jan_small = self._deal(1, '100', date(2025, 1, 15), datetime(2025, 1, 5))
        targets2 = calculate_targets([jan_small, other_near_cap, capping], self.period,
                                     cap_start=date(2025, 1, 1), cap_end=date(2025, 12, 31))
        credit_result = calculate_payout_adjustment(
            targets2, {3: {'amount_cents': to_cents('700'), 'gst_cents': to_cents('35')}},
            payout_deal_key=1,
        )
        self.assertEqual(credit_result['credit_cents'], to_cents('350'))
        self.assertEqual(credit_result['deduction_cents'], to_cents('-350'))

    def test_preview_charge_uses_configured_plan_terms(self):
        period = {
            'plan': 'split', 'split_percentage': Decimal('13.500'),
            'fixed_fee_cents': 0, 'annual_cap_cents': to_cents('10000'),
            'fee_after_cap_cents': to_cents('250'), 'gst_rate': Decimal('0.0500'),
        }
        preview = preview_charge(period, to_cents('1500'))
        self.assertEqual(preview['target_cents'], to_cents('202.50'))
        capped = preview_charge(period, to_cents('1000'), prior_accumulated_cents=to_cents('10000'))
        self.assertEqual(capped['target_cents'], to_cents('250'))
        self.assertEqual(capped['toward_cap_cents'], 0)
