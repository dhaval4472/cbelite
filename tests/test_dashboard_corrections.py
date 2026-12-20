"""Targeted tests for the Video 1 dashboard corrections."""
from calendar import monthrange
from datetime import timedelta

from django.test import Client, TestCase
from django.utils import timezone

from agents.models import AgentCommissionRecord, CapContribution
from billing.models import BillingSide
from billing.services import ensure_billing_sides
from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file


class HeaderAndAdminDashboardTests(TestCase):
    def setUp(self):
        self.admin = create_admin('jay@cbelite.ca', first='Jay', last='Mehta')
        self.agent = create_agent('aanal@cbelite.ca', first='Aanal', last='Gajjar')
        self.client.force_login(self.admin)

    def _pending(self, address, **extra):
        return create_file(
            self.agent, address, file_number=None, status='pending',
            review_status='under_review', created_by=self.agent.user,
            submitted_at=timezone.now(), **extra,
        )

    def test_shared_top_breadcrumb_layer_is_removed_everywhere(self):
        for url in ('/overview/', '/files/', '/files/add/'):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, 'aria-label="Breadcrumb"')
            self.assertNotContains(page, 'Administrator portal')
            self.assertNotContains(page, 'class="sticky top-0 z-20 h-16')
            self.assertContains(page, 'id="profile-menu"')
            self.assertContains(page, 'id="nav-toggle"')
            self.assertContains(page, 'class="notification-fab"')
            self.assertContains(page, 'id="notifications-panel"')

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        home = agent_client.get('/my-home/')
        self.assertNotContains(home, 'aria-label="Breadcrumb"')
        self.assertNotContains(home, 'Agent portal')
        self.assertNotContains(home, 'Add Agent')
        self.assertContains(home, 'Create File')
        self.assertContains(home, f'/my-files/add/')

    def test_admin_actions_greeting_and_summary_cards(self):
        pending = self._pending('250 Tanager Trail')
        draft = create_file(
            self.agent, '251 Private Draft Trail', file_number=None,
            status='pending', review_status='draft', created_by=self.agent.user,
        )
        create_file(self.agent, '252 Finalized Road', status='active', review_status='approved')
        create_file(self.agent, '253 Sold Road', status='sold', review_status='approved')
        create_file(self.agent, '254 Cancelled Road', status='cancelled', review_status='approved')
        page = self.client.get('/overview/')
        html = page.content.decode()
        self.assertEqual(page.context['pending_agent_count'], 1)
        self.assertEqual(page.context['finalized_count'], 1)
        self.assertContains(page, 'href="/agents/add/"')
        self.assertContains(page, 'href="/files/add/"')
        self.assertContains(page, 'Add Agent')
        self.assertContains(page, 'Add File')
        self.assertIn('id="pending-summary"', html)
        self.assertIn('id="finalized-summary"', html)
        self.assertLess(html.index('id="pending-summary"'), html.index('id="finalized-summary"'))
        self.assertContains(page, '/files/agent-created/?review=under_review')
        self.assertContains(page, '/files/?status=active')
        self.assertContains(page, 'dashboard-status-card-alert')
        self.assertContains(page, 'data-pending-badge')
        # The unreviewed list is no longer duplicated outside For You.
        self.assertNotContains(page, 'id="pending-agent-files"')
        self.assertEqual(html.count('250 Tanager Trail'), 1)
        self.assertNotContains(page, '251 Private Draft Trail')
        self.assertNotContains(page, 'Find a file')
        self.assertNotContains(page, 'Approved files in this status')
        self.assertNotContains(page, 'Assigned Agent')
        self.assertContains(page, '>Agent</th>')
        self.assertIn('data-file-suggest', html)
        self.assertLess(html.index('data-file-suggest'), html.index('<table class="data-table min-w-[620px]">'))
        # Sold/cancelled records remain accessible through Files.
        self.assertContains(self.client.get('/files/?status=sold'), '253 Sold Road')
        self.assertContains(self.client.get('/files/?status=cancelled'), '254 Cancelled Road')

    def test_zero_pending_state_has_no_alert_or_arrows(self):
        page = self.client.get('/overview/')
        self.assertEqual(page.context['pending_agent_count'], 0)
        self.assertContains(page, 'No new files to review.')
        self.assertNotContains(page, 'dashboard-status-card-alert')
        self.assertNotContains(page, 'data-pending-badge')
        self.assertNotContains(page, 'data-for-you-prev')
        self.assertNotContains(page, 'data-for-you-next')
        self.assertContains(page, 'dashboard-status-card')

    def test_for_you_shows_file_number_and_single_slide_with_arrows_for_multiple(self):
        first = self._pending('260 Numbered Submission Road')
        first.file_number = '0042'
        first.save(update_fields=['file_number'])
        second = self._pending('261 Second Submission Road')
        page = self.client.get('/overview/')
        self.assertContains(page, '0042')
        self.assertContains(page, 'data-for-you-prev')
        self.assertContains(page, 'data-for-you-next')
        self.assertContains(page, 'aria-label="Previous file"')
        self.assertContains(page, 'aria-label="Next file"')
        self.assertContains(page, f'/files/{first.pk}/?tab=details')
        self.assertContains(page, f'/files/{second.pk}/?tab=details')
        self.assertContains(page, 'Submitted ')

    def test_upcoming_events_and_recent_search_agent_name(self):
        today = timezone.localdate()
        later = create_file(
            self.agent, '270 Later Possession Road', status='active', review_status='approved',
            possession_date=today + timedelta(days=5), payout_date=today + timedelta(days=8),
        )
        sooner = create_file(
            self.agent, '271 Sooner Payout Road', status='active', review_status='approved',
            payout_date=today + timedelta(days=2),
        )
        page = self.client.get('/overview/')
        items = page.context['upcoming_items']
        self.assertEqual(items, sorted(items, key=lambda row: (row['date'], 0 if row['kind_key'] == 'possession' else 1, row['file'].pk)))
        self.assertContains(page, 'Possession')
        self.assertContains(page, 'Payout')
        self.assertContains(page, later.address)
        self.assertContains(page, sooner.address)
        suggestion = self.client.get('/file-suggestions/?q=Aanal')
        self.assertEqual(suggestion.status_code, 200)
        self.assertTrue(any(item['address'] == '270 Later Possession Road' for item in suggestion.json()['results']))


class AgentPerformanceDashboardTests(TestCase):
    def setUp(self):
        self.admin = create_admin('jay@cbelite.ca', first='Jay', last='Mehta')
        self.agent = create_agent(
            'aanal@cbelite.ca', first='Aanal', last='Gajjar',
            annual_cap_cents=to_cents('10000'),
            cap_accumulated_cents=to_cents('1250'),
            cap_period_start=timezone.localdate().replace(month=1, day=1),
        )
        self.other = create_agent('other.dash@cbelite.ca', first='Other', last='Agent')
        self.client.force_login(self.agent.user)

    def _sold(self, agent, address, when, price='400000', commission='10000'):
        file = create_file(
            agent, address, status='sold', review_status='approved',
            close_date=when, sale_price_cents=to_cents(price),
        )
        AgentCommissionRecord.objects.create(
            agent=agent, transaction=file, commission_cents=to_cents(commission),
            office_split_cents=0, final_pay_cents=to_cents(commission),
            plan='split', represented_sides='buyer',
        )
        return file

    def test_metrics_timeframes_graph_values_and_isolation(self):
        today = timezone.localdate()
        self._sold(self.agent, '300 Today Sold Road', today, '400000', '10000')
        self._sold(self.other, '301 Other Agent Road', today, '900000', '20000')
        page = self.client.get('/my-home/')
        dashboard = page.context['dashboard']
        self.assertEqual(dashboard['metric'], 'sales_volume')
        self.assertEqual(dashboard['range'], 'month')
        self.assertEqual(dashboard['graph_total_cents'], to_cents('400000'))
        self.assertEqual(dashboard['total_sales_volume_cents'], to_cents('400000'))
        self.assertEqual([value for value, _ in dashboard['metric_options']], [
            'sales_volume', 'commission_earned', 'cap_contributions', 'upcoming_commission',
        ])
        for metric in ('sales_volume', 'commission_earned', 'cap_contributions', 'upcoming_commission'):
            for period, expected_points in (
                ('week', 7), ('month', monthrange(today.year, today.month)[1]), ('year', 12),
            ):
                response = self.client.get(f'/my-home/?metric={metric}&range={period}')
                data = response.context['dashboard']
                self.assertEqual(data['metric'], metric)
                self.assertEqual(data['range'], period)
                self.assertEqual(len(data['sales_graph']['points']), expected_points)
                self.assertEqual(
                    sum(point['value_cents'] for point in data['sales_graph']['points']),
                    data['graph_total_cents'],
                )
        commission = self.client.get('/my-home/?metric=commission_earned&range=month').context['dashboard']
        self.assertEqual(commission['graph_total_cents'], to_cents('10000'))
        self.assertNotContains(self.client.get('/my-home/'), '301 Other Agent Road')
        # Invalid parameters fall back safely without exposing other agents.
        fallback = self.client.get('/my-home/?metric=unknown&range=decade').context['dashboard']
        self.assertEqual(fallback['metric'], 'sales_volume')
        self.assertEqual(fallback['range'], 'month')

    def test_insights_compare_and_upcoming_and_cap_graphs(self):
        today = timezone.localdate()
        sold = self._sold(self.agent, '310 Compare Sold Road', today, '400000', '10000')
        self._sold(self.agent, '311 Previous Week Sold Road', today - timedelta(days=7), '200000', '5000')
        upcoming = create_file(
            self.agent, '312 Upcoming Commission Road', status='active', review_status='approved',
            representation='buyer', possession_date=today,
        )
        ensure_billing_sides(upcoming)
        BillingSide.objects.filter(file=upcoming, side='buyer').update(
            commission_amount_cents=to_cents('7500'), gst_cents=to_cents('375'),
            total_cents=to_cents('7875'), calculation_state='draft',
        )
        contribution = CapContribution.objects.create(
            agent=self.agent, transaction=sold, amount_cents=to_cents('4200'),
            period_label='2026', idempotency_key='dashboard-cap-1',
        )
        CapContribution.objects.filter(pk=contribution.pk).update(created_at=timezone.now())

        upcoming_dashboard = self.client.get(
            '/my-home/?metric=upcoming_commission&range=week',
        ).context['dashboard']
        self.assertEqual(upcoming_dashboard['graph_total_cents'], to_cents('7875'))
        self.assertEqual(upcoming_dashboard['compare_available'], False)
        upcoming_page = self.client.get('/my-home/?metric=upcoming_commission&range=week')
        self.assertContains(upcoming_page, 'Expected commission')
        self.assertContains(upcoming_page, '312 Upcoming Commission Road')
        self.assertContains(upcoming_page, 'View insights')

        cap_page = self.client.get('/my-home/?metric=cap_contributions&range=year&compare=1')
        cap = cap_page.context['dashboard']
        self.assertEqual(cap['graph_total_cents'], to_cents('4200'))
        self.assertFalse(cap['compare_enabled'])
        self.assertFalse(cap['compare_available'])
        for label in ('Annual cap', 'Contributed to date', 'Remaining cap', 'Progress'):
            self.assertContains(cap_page, label)
        self.assertContains(cap_page, 'Commission Earned')

        compare_page = self.client.get('/my-home/?metric=sales_volume&range=week&compare=1')
        compare = compare_page.context['dashboard']
        self.assertTrue(compare['compare_available'])
        self.assertTrue(compare['compare_enabled'])
        self.assertEqual(compare['graph_total_cents'], to_cents('400000'))
        self.assertEqual(compare['comparison']['previous_total_cents'], to_cents('200000'))
        self.assertEqual(compare['comparison']['difference_cents'], to_cents('200000'))
        self.assertEqual(compare['comparison']['percentage'], 100.0)
        self.assertContains(compare_page, 'data-comparison-summary')
        self.assertContains(compare_page, 'Previous week')
        self.assertTrue(compare_page.context['dashboard']['sales_graph']['compare_line_path'])
        self.assertContains(compare_page, 'Total sales volume')
        self.assertContains(compare_page, 'Completed sales')

        # Default comparison off.
        off_page = self.client.get('/my-home/?metric=sales_volume&range=week')
        self.assertFalse(off_page.context['dashboard']['compare_enabled'])
        self.assertNotContains(off_page, 'data-comparison-summary')

    def test_fixed_plan_hides_cap_option_and_unavailable_history_is_honest(self):
        fixed = create_agent('fixed@cbelite.ca', first='Fixed', last='Agent', plan='fixed')
        fixed_client = Client()
        fixed_client.force_login(fixed.user)
        fixed_page = fixed_client.get('/my-home/?metric=cap_contributions&range=year')
        fixed_dashboard = fixed_page.context['dashboard']
        self.assertEqual(fixed_dashboard['metric'], 'sales_volume')
        self.assertNotIn('cap_contributions', [value for value, _ in fixed_dashboard['metric_options']])
        self.assertContains(fixed_page, 'Fixed commission plan')

        # A split agent with stored accumulated balance but no CapContribution
        # rows gets an honest unavailable state instead of a fabricated graph.
        legacy = create_agent(
            'legacy@cbelite.ca', first='Legacy', last='Agent',
            annual_cap_cents=to_cents('10000'),
            cap_accumulated_cents=to_cents('1250'),
        )
        legacy_client = Client()
        legacy_client.force_login(legacy.user)
        legacy_page = legacy_client.get('/my-home/?metric=cap_contributions&range=year&compare=1')
        legacy_dashboard = legacy_page.context['dashboard']
        self.assertFalse(legacy_dashboard['graph_has_data'])
        self.assertFalse(legacy_dashboard['compare_enabled'])
        self.assertContains(legacy_page, 'Cap contribution history is unavailable for this period.')

    def test_dashboard_get_is_read_only_and_dues_are_secondary(self):
        today = timezone.localdate()
        sold = self._sold(self.agent, '320 Read Only Road', today, '300000', '7500')
        before = (
            AgentCommissionRecord.objects.count(),
            CapContribution.objects.count(),
            sold.__class__.objects.count(),
            self.agent.__class__.objects.get(pk=self.agent.pk).cap_accumulated_cents,
        )
        response = self.client.get('/my-home/?metric=commission_earned&range=year&compare=1')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Create File')
        self.assertContains(response, 'Monthly Office Dues')
        html = response.content.decode()
        self.assertLess(html.index('id="sales-volume"'), html.index('id="monthly-dues"'))
        self.assertLess(html.index('id="today-actions"'), html.index('id="monthly-dues"'))
        after = (
            AgentCommissionRecord.objects.count(),
            CapContribution.objects.count(),
            sold.__class__.objects.count(),
            self.agent.__class__.objects.get(pk=self.agent.pk).cap_accumulated_cents,
        )
        self.assertEqual(before, after)
