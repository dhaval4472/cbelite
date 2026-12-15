"""Today's Actions, reminder completion/postponement and agent dashboard goals."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from agents.models import AgentProfile, AgentCommissionRecord, ReminderAction
from agents.reminders import add_months, agent_action_items
from crm.models import CrmActivity, CrmContact, Lead
from tests.helpers import (
    create_admin, create_agent, create_file, file_form_payload,
)


class ActionsAndDashboardTestBase(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.admin = create_admin()
        self.agent = create_agent(
            'actions.agent@cbelite.ca', 'Action', 'Agent',
            msc_renewal_month=self.today.month,
            msc_renewal_day=self.today.day,
        )
        self.agent.notify_inactivity = True
        self.agent.inactivity_reminder_days = 30
        self.agent.save(update_fields=['notify_inactivity', 'inactivity_reminder_days'])
        self.client.force_login(self.agent.user)

    def approve_file(self, **extra):
        return create_file(
            self.agent, address=extra.pop('address', '60 Action Road'),
            review_status='approved', **extra,
        )

    def _items(self):
        response = self.client.get('/my-home/')
        groups = response.context['action_groups']
        return response, {
            item['key']: item
            for group in groups.values() for item in group
        }


class TodayActionsTests(ActionsAndDashboardTestBase):
    def test_dashboard_shows_action_items_and_upcoming_reminders(self):
        self.approve_file(
            status='pending', condition_removal_date=self.today + timedelta(days=2),
            possession_date=add_months(self.today, -24),
        )
        contact = CrmContact.objects.create(
            agent=self.agent, name='Action Contact',
            birthday=self.today.replace(year=1990),
            next_follow_up_date=self.today,
            last_contacted_at=self.today - timedelta(days=45),
        )
        CrmActivity.objects.create(
            agent=self.agent, crm_contact=contact, kind='call',
            subject='Call Action Contact', due_date=self.today,
        )
        Lead.objects.create(
            agent=self.agent, name='Action Lead', status='active',
            next_action='Follow up', next_action_date=self.today,
        )
        response, items = self._items()
        self.assertContains(response, "Today's Actions")
        self.assertTrue(any(item['kind'] == 'condition_removal' for item in items.values()))
        self.assertTrue(any(item['kind'] == 'activity' for item in items.values()))
        self.assertTrue(any(item['kind'] == 'contact_followup' for item in items.values()))
        self.assertTrue(any(item['kind'] == 'lead_followup' for item in items.values()))
        self.assertTrue(any(item['kind'] == 'birthday' for item in items.values()))
        self.assertTrue(any(item['kind'] == 'home_anniversary' for item in items.values()))
        self.assertTrue(any(item['kind'] == 'inactivity' for item in items.values()))
        # MSC renewal is admin-only and no longer appears in the agent's actions.
        self.assertFalse(any(item['kind'] == 'msc_renewal' for item in items.values()))

    def test_complete_and_postpone_update_the_correct_records(self):
        file = self.approve_file(
            status='pending', condition_removal_date=self.today + timedelta(days=1),
        )
        contact = CrmContact.objects.create(
            agent=self.agent, name='Follow Contact',
            next_follow_up_date=self.today,
        )
        activity = CrmActivity.objects.create(
            agent=self.agent, crm_contact=contact, kind='call',
            subject='Call Follow Contact', due_date=self.today,
        )
        lead = Lead.objects.create(
            agent=self.agent, name='Lead Follow', status='active',
            next_action='Call', next_action_date=self.today,
        )
        _, items = self._items()
        activity_item = next(item for item in items.values() if item['kind'] == 'activity')
        follow_item = next(item for item in items.values() if item['kind'] == 'contact_followup')
        lead_item = next(item for item in items.values() if item['kind'] == 'lead_followup')
        condition_item = next(item for item in items.values() if item['kind'] == 'condition_removal')

        response = self.client.post('/my-home/actions/', {
            'item_key': activity_item['key'], 'action': 'complete',
        })
        self.assertRedirects(response, '/my-home/')
        activity.refresh_from_db()
        self.assertEqual(activity.completed_on, self.today)
        contact.refresh_from_db()
        self.assertEqual(contact.last_contacted_at, self.today)

        response = self.client.post('/my-home/actions/', {
            'item_key': follow_item['key'], 'action': 'postpone',
            'postpone_date': (self.today + timedelta(days=4)).isoformat(),
        })
        self.assertRedirects(response, '/my-home/')
        contact.refresh_from_db()
        self.assertEqual(contact.next_follow_up_date, self.today + timedelta(days=4))

        response = self.client.post('/my-home/actions/', {
            'item_key': lead_item['key'], 'action': 'postpone',
            'postpone_date': (self.today + timedelta(days=3)).isoformat(),
        })
        self.assertRedirects(response, '/my-home/')
        lead.refresh_from_db()
        self.assertEqual(lead.next_action_date, self.today + timedelta(days=3))

        response = self.client.post('/my-home/actions/', {
            'item_key': condition_item['key'], 'action': 'complete',
        })
        self.assertRedirects(response, '/my-home/')
        self.assertTrue(ReminderAction.objects.filter(
            user=self.agent.user, item_key=condition_item['key'], status='done',
        ).exists())
        self.assertTrue(AuditLogCategory.exists('Reminder completed'))

    def test_postpone_condition_changes_effective_date_and_rejects_past_date(self):
        self.approve_file(
            status='pending', condition_removal_date=self.today + timedelta(days=1),
        )
        _, items = self._items()
        item = next(value for value in items.values() if value['kind'] == 'condition_removal')
        new_date = self.today + timedelta(days=7)
        self.client.post('/my-home/actions/', {
            'item_key': item['key'], 'action': 'postpone',
            'postpone_date': new_date.isoformat(),
        })
        self.assertTrue(ReminderAction.objects.filter(
            user=self.agent.user, item_key=item['key'], status='postponed',
            postponed_until=new_date,
        ).exists())
        response = self.client.post('/my-home/actions/', {
            'item_key': item['key'], 'action': 'postpone',
            'postpone_date': (self.today - timedelta(days=1)).isoformat(),
        })
        self.assertRedirects(response, '/my-home/')

    def test_home_anniversary_opt_ins(self):
        create_file(
            self.agent, address='Six Month Road', review_status='approved',
            representation='buyer', possession_date=add_months(self.today, -6),
        )
        create_file(
            self.agent, address='One Year Road', review_status='approved',
            representation='buyer', possession_date=add_months(self.today, -12),
        )
        _, items = self._items()
        titles = ' '.join(item['title'] for item in items.values())
        self.assertNotIn('Six-month home anniversary', titles)
        self.assertNotIn('One-year home anniversary', titles)
        self.agent.notify_home_six_month = True
        self.agent.notify_home_one_year = True
        self.agent.save(update_fields=['notify_home_six_month', 'notify_home_one_year'])
        _, items = self._items()
        titles = ' '.join(item['title'] for item in items.values())
        self.assertIn('Six-month home anniversary', titles)
        self.assertIn('One-year home anniversary', titles)
        # Yearly anniversary is suppressed on the one-year occurrence when the
        # one-year opt-in produces that item.
        self.assertEqual(
            sum(1 for item in items.values() if item['kind'] == 'home_anniversary'
                and 'One Year Road' in item['title']),
            1,
        )

    def test_disconnected_google_does_not_break_portal_reminders(self):
        self.approve_file(status='pending', condition_removal_date=self.today)
        response, items = self._items()
        self.assertContains(response, "Today's Actions")
        self.assertTrue(items)


class AuditLogCategory:
    @staticmethod
    def exists(action):
        from core.models import AuditLog

        return AuditLog.objects.filter(action=action).exists()


class DashboardGoalTests(ActionsAndDashboardTestBase):
    def test_closed_sales_metrics_and_goal_progress(self):
        sold = self.approve_file(
            address='70 Sold Street', status='sold',
            close_date=self.today, sale_price_cents=50_000_000,
        )
        AgentCommissionRecord.objects.create(
            agent=self.agent, transaction=sold, commission_cents=1_500_000,
            office_split_cents=0, final_pay_cents=1_500_000, plan='split',
            represented_sides='buyer',
        )
        # A submitted/under-review sold file must not count as a closed sale.
        create_file(
            self.agent, address='71 Unapproved Street', status='sold',
            close_date=self.today, sale_price_cents=90_000_000,
            review_status='under_review',
        )
        response = self.client.post('/my-home/goal/', {
            'yearly_income_goal': '100000.00',
        })
        self.assertRedirects(response, '/my-home/')
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.yearly_income_goal_cents, 10_000_000)

        page = self.client.get('/my-home/')
        dashboard = page.context['dashboard']
        self.assertEqual(dashboard['homes_sold_count'], 1)
        self.assertEqual(dashboard['total_sales_volume_cents'], 50_000_000)
        self.assertEqual(dashboard['income_cents'], 1_500_000)
        self.assertEqual(dashboard['income_goal_cents'], 10_000_000)
        self.assertEqual(dashboard['income_remaining_cents'], 8_500_000)
        self.assertEqual(dashboard['income_progress_percent'], 15.0)
        self.assertContains(page, '70 Sold Street')
        self.assertContains(page, 'Yearly income goal')
        self.assertContains(page, 'provisional')
        self.assertNotIn(
            '71 Unapproved Street',
            [row['address'] for row in dashboard['volume_rows']],
        )

    def test_draft_and_under_review_files_are_not_counted_as_active_or_closed(self):
        response = self.client.post('/my-files/add/', file_form_payload(
            self.agent, address='72 Draft Street', sale_price='300000',
        ))
        self.assertEqual(response.status_code, 302)
        page = self.client.get('/my-home/')
        dashboard = page.context['dashboard']
        self.assertEqual(dashboard['active_count'], 0)
        self.assertEqual(dashboard['pending_count'], 0)
        self.assertEqual(dashboard['homes_sold_count'], 0)

    def test_preference_form_persists_new_reminder_categories(self):
        response = self.client.post('/my-profile/notifications/', {
            'email_reminders': 'on',
            'notify_condition_reminders': 'on',
            'notify_lead_followups': 'on',
            'notify_inactivity': 'on',
            'notify_home_anniversaries': 'on',
            'notify_home_six_month': 'on',
            'notify_home_one_year': 'on',
            'notify_msc_renewals': 'on',
            'notify_birthdays': 'on',
            'inactivity_reminder_days': '60',
        })
        self.assertRedirects(response, '/my-profile/notifications/')
        self.agent.refresh_from_db()
        self.assertTrue(self.agent.notify_condition_reminders)
        self.assertTrue(self.agent.notify_home_six_month)
        self.assertTrue(self.agent.notify_home_one_year)
        self.assertTrue(self.agent.notify_inactivity)
        self.assertEqual(self.agent.inactivity_reminder_days, 60)
