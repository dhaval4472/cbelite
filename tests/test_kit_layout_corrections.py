"""Tests for the CB Elite Video 1 layout-correction kit requirements."""
import re
from calendar import monthrange
from datetime import date, timedelta

from django.test import Client, TestCase
from django.utils import timezone

from agents.models import AgentCommissionRecord
from billing.services import ensure_billing_sides
from core.models import AuditLog
from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file, file_form_payload
from transactions.models import AgentFileAction, FileCondition, FileInternalComment
from transactions.operations import sync_file_assignments


class AdminKitLayoutTests(TestCase):
    def setUp(self):
        self.admin = create_admin('maya@cbelite.ca', first='Maya', last='Bennett')
        self.agent = create_agent('aarav@cbelite.ca', first='Aarav', last='Mehta')
        self.other_agent = create_agent('priya@cbelite.ca', first='Priya', last='Shah')
        self.client.force_login(self.admin)

    def _pending(self, agent, address, *, hours_ago=1, **extra):
        return create_file(
            agent, address, file_number=None, status='pending',
            review_status='under_review', created_by=agent.user,
            submitted_at=timezone.now() - timedelta(hours=hours_ago), **extra,
        )

    def test_for_you_arrows_hide_for_zero_and_one_and_show_for_multiple(self):
        empty = self.client.get('/overview/')
        self.assertEqual(len(empty.context['pending_agent_submissions']), 0)
        self.assertNotContains(empty, 'data-for-you-prev')
        self.assertNotContains(empty, 'data-for-you-next')
        self.assertContains(empty, 'No new files to review.')

        one = self._pending(self.agent, '10 Single Submission Road')
        one_page = self.client.get('/overview/')
        self.assertEqual(list(one_page.context['pending_agent_submissions']), [one])
        self.assertNotContains(one_page, 'data-for-you-prev')
        self.assertNotContains(one_page, 'data-for-you-next')
        self.assertContains(one_page, f'/files/{one.pk}/?tab=details')
        self.assertContains(one_page, 'data-review-badge')
        self.assertContains(one_page, '>1</span>', html=False)

        second = self._pending(self.agent, '20 Second Submission Road', hours_ago=2)
        three = self._pending(self.other_agent, '30 Third Submission Road', hours_ago=3)
        multiple = self.client.get('/overview/')
        pending = list(multiple.context['pending_agent_submissions'])
        self.assertEqual(set(pending), {one, second, three})
        self.assertEqual(multiple.context['pending_agent_review_count'], 3)
        self.assertContains(multiple, 'data-for-you-prev')
        self.assertContains(multiple, 'data-for-you-next')
        self.assertEqual(len(re.findall(r'data-for-you-slide(?!s)', multiple.content.decode())), 3)
        for item in pending:
            self.assertContains(multiple, f'/files/{item.pk}/?tab=details')
            self.assertContains(multiple, item.address)
        # Latest submitted file appears first in the carousel and list.
        self.assertContains(multiple, 'New submission')
        self.assertContains(multiple, 'data-for-you-position>1 / 3</span>')
        self.assertLess(multiple.content.decode().index('10 Single Submission Road'),
                        multiple.content.decode().index('20 Second Submission Road'))

    def test_upcoming_combines_possessions_and_payouts_in_date_order_below_for_you(self):
        today = timezone.localdate()
        later = create_file(
            self.agent, '41 Later Possession Road', status='active', review_status='approved',
            possession_date=today + timedelta(days=8), payout_date=today + timedelta(days=12),
        )
        sooner = create_file(
            self.agent, '42 Sooner Payout Road', status='active', review_status='approved',
            payout_date=today + timedelta(days=3),
        )
        page = self.client.get('/overview/')
        items = page.context['upcoming_items']
        self.assertEqual([item['date'] for item in items], sorted(item['date'] for item in items))
        self.assertEqual({item['kind'] for item in items}, {'Possession', 'Payout'})
        self.assertEqual(items[0]['file'], sooner)
        html = page.content.decode()
        self.assertLess(html.index('id="dashboard-summary-grid"'), html.index('id="for-you"'))
        self.assertLess(html.index('id="for-you"'), html.index('id="upcoming"'))
        self.assertContains(page, 'id="recent-files"')
        self.assertContains(page, later.address)
        self.assertContains(page, sooner.address)
        self.assertContains(page, 'Upcoming possessions and payouts')

    def test_fixed_notification_button_uses_existing_panel_and_no_sidebar_bell(self):
        page = self.client.get('/overview/')
        self.assertContains(page, 'class="notification-fab"')
        self.assertContains(page, 'data-panel-toggle="notifications-panel"')
        self.assertContains(page, 'id="notifications-panel"')
        html = page.content.decode()
        self.assertNotIn('<span class="material-symbols-outlined text-[21px]" aria-hidden="true">notifications</span>', html)

    def test_files_quick_actions_menu_preserves_admin_controls(self):
        file = create_file(self.agent, '55 Quick Action Lane', status='active', review_status='approved')
        page = self.client.get('/files/')
        self.assertContains(page, 'class="search-pill"')
        self.assertContains(page, 'data-row-actions')
        self.assertContains(page, 'class="row-actions-menu"')
        for label in (
            'Open file', 'Edit file', 'Change status', 'Assign agent',
            'Contacts', 'Trust', 'Void file',
        ):
            self.assertContains(page, label)
        self.assertContains(page, f'/files/{file.pk}/edit/')

    def test_admin_office_file_sheet_has_compact_groups_conditions_and_notes(self):
        file = create_file(
            self.other_agent, '60 Office Sheet Road', status='active', review_status='approved',
            representation='dual', dual_agent_mode='different',
            buyer_agent=self.agent, seller_agent=self.other_agent,
        )
        ensure_billing_sides(file)
        sync_file_assignments(
            file, buyer_agents=[self.agent, self.other_agent],
            seller_agents=[self.other_agent, self.agent], actor=self.admin,
        )
        FileCondition.objects.create(
            file=file, condition_type='mortgage',
            deadline=timezone.localdate() + timedelta(days=4), created_by=self.admin,
        )
        FileInternalComment.objects.create(
            file=file, author=self.admin, body='Office conversation message.',
        )
        page = self.client.get(f'/files/{file.pk}/edit/')
        self.assertContains(page, 'compact-deal-sheet')
        self.assertContains(page, 'data-representation-section')
        self.assertContains(page, 'data-conditional-section data-rep="buyer,dual"')
        self.assertContains(page, 'data-conditional-section data-rep="seller,dual"')
        self.assertContains(page, 'data-agent-multi-picker')
        self.assertContains(page, '+ Add Agent')
        self.assertNotContains(page, self.agent.user.email)
        self.assertContains(page, 'data-condition-add="mortgage"')
        self.assertContains(page, 'data-condition-add="inspection"')
        self.assertContains(page, 'data-condition-add="lawyer"')
        self.assertContains(page, 'data-condition-add="other"')
        self.assertContains(page, 'value="yes"')
        self.assertContains(page, 'value="no"')
        self.assertContains(page, 'data-internal-notes')
        self.assertContains(page, 'data-internal-comment-form')
        self.assertContains(page, 'Office conversation message.')
        self.assertContains(page, 'Print')
        self.assertContains(page, 'Save file')
        self.assertNotContains(page, 'value="void"')
        self.assertNotContains(page, 'value="cancelled"')

    def test_unnumbered_file_number_can_be_assigned_once_from_admin_edit(self):
        file = self._pending(self.agent, '70 Number Assignment Road')
        page = self.client.get(f'/files/{file.pk}/edit/')
        self.assertContains(page, 'name="file_number"')
        payload = file_form_payload(
            self.agent, address='70 Number Assignment Road', status='pending',
            representation='buyer', file_number='0008',
        )
        response = self.client.post(f'/files/{file.pk}/edit/', payload)
        self.assertRedirects(response, f'/files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.file_number, '0008')
        self.assertTrue(AuditLog.objects.filter(
            action='File number assigned', object_id=str(file.pk),
        ).exists())
        # Once numbered, the field is removed and cannot be changed through edit.
        locked = self.client.get(f'/files/{file.pk}/edit/')
        self.assertNotContains(locked, 'name="file_number"')
        self.assertContains(locked, 'File numbers are permanent and cannot be changed.')


class AgentKitLayoutTests(TestCase):
    def setUp(self):
        self.admin = create_admin('maya@cbelite.ca', first='Maya', last='Bennett')
        self.agent = create_agent(
            'aarav@cbelite.ca', first='Aarav', last='Mehta',
            annual_cap_cents=to_cents('20000'),
            cap_accumulated_cents=to_cents('5000'),
            cap_period_start=date(timezone.localdate().year, 1, 1),
        )
        self.other = create_agent('priya@cbelite.ca', first='Priya', last='Shah')
        self.client.force_login(self.agent.user)

    def test_sales_graph_uses_actual_authorized_data_for_week_month_year(self):
        today = timezone.localdate()
        sold_today = create_file(
            self.agent, '80 Sold Today Road', status='sold', review_status='approved',
            close_date=today, sale_price_cents=to_cents('400000'),
        )
        sold_year = create_file(
            self.agent, '81 Sold Earlier Road', status='sold', review_status='approved',
            close_date=date(today.year, 1, 1), sale_price_cents=to_cents('150000'),
        )
        sold_other = create_file(
            self.other, '82 Other Agent Road', status='sold', review_status='approved',
            close_date=today, sale_price_cents=to_cents('999000'),
        )
        for file, commission in ((sold_today, '10000'), (sold_year, '3750'), (sold_other, '20000')):
            AgentCommissionRecord.objects.create(
                agent=file.agent, transaction=file, commission_cents=to_cents(commission),
                office_split_cents=0, final_pay_cents=to_cents(commission),
                plan='split', represented_sides='buyer',
            )

        month_page = self.client.get('/my-home/')
        self.assertEqual(month_page.context['dashboard']['range'], 'month')
        graph = month_page.context['dashboard']['sales_graph']
        self.assertEqual(graph['period'], 'month')
        self.assertEqual(len(graph['points']), monthrange(today.year, today.month)[1])
        self.assertEqual(graph['points'][-1]['label'], str(monthrange(today.year, today.month)[1]))
        self.assertEqual(
            sum(point['volume_cents'] for point in graph['points']),
            month_page.context['dashboard']['total_sales_volume_cents'],
        )
        self.assertNotIn(to_cents('999000'), [point['volume_cents'] for point in graph['points']])
        html = month_page.content.decode()
        for label in ('Week', 'Month', 'Year'):
            self.assertIn(f'>{label}<', html)
            self.assertIn(f'range={label.lower()}', html)
            self.assertIn(f'#sales-volume', html)
        for label in ('Sales volume', 'Upcoming commission', 'Commission earned', 'Commission cap progress', 'Monthly Dues'):
            self.assertIn(label, html)
        self.assertLess(html.index('Sales volume'), html.index('Upcoming commission'))
        self.assertLess(html.index('Upcoming commission'), html.index('Commission earned'))
        self.assertLess(html.index('Commission earned'), html.index('Commission cap progress'))
        self.assertLess(html.index('Commission cap progress'), html.index('Monthly Dues'))

        week_page = self.client.get('/my-home/?range=week')
        week_graph = week_page.context['dashboard']['sales_graph']
        self.assertEqual(week_graph['period'], 'week')
        self.assertEqual(len(week_graph['points']), 7)
        self.assertEqual(
            [point['label'] for point in week_graph['points']],
            ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'],
        )
        self.assertEqual(
            sum(point['volume_cents'] for point in week_graph['points']),
            week_page.context['dashboard']['total_sales_volume_cents'],
        )

        year_page = self.client.get('/my-home/?range=year')
        year_graph = year_page.context['dashboard']['sales_graph']
        self.assertEqual(year_graph['period'], 'year')
        self.assertEqual(len(year_graph['points']), 12)
        self.assertEqual(year_graph['points'][0]['label'], 'Jan')
        self.assertEqual(year_graph['points'][-1]['label'], 'Dec')
        self.assertEqual(
            sum(point['volume_cents'] for point in year_graph['points']),
            year_page.context['dashboard']['total_sales_volume_cents'],
        )
        self.assertEqual(year_page.context['dashboard']['total_sales_volume_cents'], to_cents('550000'))

    def test_agent_file_form_is_simple_private_and_can_save_or_submit(self):
        draft = create_file(
            self.agent, '90 Agent Draft Road', file_number=None, status='pending',
            review_status='draft', created_by=self.agent.user, representation='buyer',
        )
        ensure_billing_sides(draft)
        sync_file_assignments(draft, buyer_agents=[self.agent], seller_agents=[], actor=self.admin)
        page = self.client.get(f'/my-files/{draft.pk}/edit/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Save draft')
        self.assertContains(page, 'Submit for review')
        self.assertContains(page, 'name="action" value="save"')
        self.assertContains(page, 'name="action" value="submit_review"')
        self.assertContains(page, 'compact-deal-sheet', count=1)
        self.assertNotContains(page, 'Internal notes')
        self.assertNotContains(page, 'Internal Notes')
        self.assertNotContains(page, 'data-internal-notes')
        self.assertNotContains(page, 'name="file_number"')
        self.assertNotContains(page, 'name="status"')
        self.assertNotContains(page, 'Official file number')
        self.assertNotContains(page, 'data-agent-static-tag')
        self.assertContains(page, 'name="agent"')

        payload = file_form_payload(self.agent, address='90 Agent Draft Road', representation='buyer', acceptance_date='2026-11-02')
        payload.pop('status', None)
        payload.pop('file_number', None)
        save_response = self.client.post(
            f'/my-files/{draft.pk}/edit/', {**payload, 'action': 'save'},
        )
        self.assertRedirects(save_response, f'/my-files/{draft.pk}/')
        draft.refresh_from_db()
        self.assertEqual(draft.review_status, 'draft')
        self.assertIsNone(draft.file_number)

        submit_response = self.client.post(
            f'/my-files/{draft.pk}/edit/', {**payload, 'action': 'submit_review'},
        )
        self.assertRedirects(submit_response, f'/my-files/{draft.pk}/')
        draft.refresh_from_db()
        self.assertEqual(draft.review_status, 'under_review')
        self.assertIsNone(draft.file_number)
        self.assertEqual(
            AgentFileAction.objects.filter(file=draft, action='submitted').count(), 1,
        )
        admin_client = Client()
        admin_client.force_login(self.admin)
        overview = admin_client.get('/overview/')
        self.assertEqual(overview.context['pending_agent_count'], 1)
        self.assertContains(overview, '90 Agent Draft Road')
        self.assertContains(overview, 'data-for-you-slide')

    def test_agent_files_list_hides_admin_only_actions(self):
        file = create_file(
            self.agent, '91 Agent List Road', status='active', review_status='approved',
        )
        page = self.client.get('/my-files/')
        self.assertContains(page, '91 Agent List Road')
        self.assertContains(page, 'data-row-actions')
        self.assertContains(page, 'class="row-actions-menu"')
        self.assertNotContains(page, f'/files/{file.pk}/edit/')
        self.assertNotContains(page, 'Finalize for billing')
        self.assertNotContains(page, 'Void file')
