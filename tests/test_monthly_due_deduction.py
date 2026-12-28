"""Admin-only monthly due deduction withheld from an agent's final pay.

The deduction is a free amount plus an optional comment. It is snapshotted on
the agent's commission record so agent-wide totals stay correct, and the
comment is shown to the agent on the file's Billing tab.
"""
from django.test import TestCase

from agents.models import AgentCommissionRecord
from billing.models import FileMonthlyDueDeduction
from core.models import AuditLog
from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file


class MonthlyDueDeductionTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('deduction.agent@cbelite.ca', 'Dana', 'Deduct')
        self.client.force_login(self.admin)
        self.file = create_file(
            self.agent, '60 Deduction Road', status='active', representation='seller',
        )
        # $5,000 commission + 5% GST = $5,250.00; 13.5% split = $708.75;
        # final pay before deductions = $4,541.25.
        self._save_billing('5000')

    def _save_billing(self, seller):
        response = self.client.post(f'/files/{self.file.pk}/billing/edit/', {
            'buyer-commission_mode': '$',
            'buyer-entered_value': '',
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': seller,
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        })
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=billing')

    def _deduction_url(self, agent=None):
        agent = agent or self.agent
        return f'/files/{self.file.pk}/billing/deduction/{agent.pk}/'

    def _post_deduction(self, amount, comment='Monthly desk fee', **extra):
        payload = {'amount': amount, 'comment': comment}
        payload.update(extra)
        return self.client.post(self._deduction_url(), payload)

    def test_edit_billing_dialog_previews_and_saves_dues_with_commission(self):
        url = f'/files/{self.file.pk}/billing/'
        edit = url + 'edit/?tab=billing&dialog=1'
        page = self.client.get(edit)
        self.assertContains(page, 'data-billing-return=')
        self.assertContains(page, 'Edit monthly dues deduction')
        amount = f'dues-{self.agent.pk}-amount'
        comment = f'dues-{self.agent.pk}-comment'
        payload = {'buyer-commission_mode': '$', 'buyer-entered_value': '',
                   'seller-commission_mode': '$', 'seller-entered_value': '6,000',
                   amount: '350', comment: 'Monthly desk fee'}
        preview = self.client.post(url + 'preview/', payload)
        self.assertContains(preview, '$5,099.50 CAD')
        self.assertFalse(FileMonthlyDueDeduction.objects.exists())
        self.assertEqual(self.file.billing_sides.get(side='seller').commission_amount_cents, 500000)
        invalid = self.client.post(edit, {**payload, amount: '6000'})
        self.assertContains(invalid, 'The deduction cannot exceed')
        self.assertContains(invalid, 'Monthly desk fee')
        self.assertFalse(FileMonthlyDueDeduction.objects.exists())
        self.assertEqual(self.file.billing_sides.get(side='seller').commission_amount_cents, 500000)
        self.assertRedirects(self.client.post(edit, payload), f'/files/{self.file.pk}/?tab=billing')
        self.assertEqual(self.file.billing_sides.get(side='seller').commission_amount_cents, 600000)
        self.assertEqual(FileMonthlyDueDeduction.objects.get().amount_cents, 35000)
        self.assertContains(self.client.get(edit), 'Monthly desk fee')
        self.client.post(edit, payload)
        self.assertEqual(AuditLog.objects.filter(action='Monthly due deduction recorded').count(), 1)
        # Retaining the saved deduction is also invalid when the new pay is too low.
        reduced = {**payload, 'seller-entered_value': '10'}
        self.assertContains(self.client.post(url + 'preview/', reduced), 'The deduction cannot exceed')
        self.assertContains(self.client.post(edit, reduced), 'The deduction cannot exceed')
        self.assertEqual(self.file.billing_sides.get(side='seller').commission_amount_cents, 600000)

    def test_blank_editor_dues_are_optional_and_scoped_to_represented_agents(self):
        url = f'/files/{self.file.pk}/billing/edit/?tab=billing&dialog=1'
        other = create_agent('other.due@example.test')
        data = {'buyer-commission_mode': '$', 'seller-commission_mode': '$',
                'seller-entered_value': '5000', f'dues-{self.agent.pk}-amount': '',
                f'dues-{other.pk}-amount': '50'}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertFalse(FileMonthlyDueDeduction.objects.exists())
        self.client.force_login(self.agent.user)
        data[f'dues-{self.agent.pk}-amount'] = '400'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertFalse(FileMonthlyDueDeduction.objects.exists())

    def test_admin_sets_a_deduction_and_the_commission_record_updates(self):
        response = self._post_deduction('500.00', comment='November desk fee')
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=billing')

        deduction = FileMonthlyDueDeduction.objects.get()
        self.assertEqual(deduction.file, self.file)
        self.assertEqual(deduction.agent, self.agent)
        self.assertEqual(deduction.amount_cents, to_cents('500'))
        self.assertEqual(deduction.comment, 'November desk fee')
        self.assertEqual(deduction.created_by, self.admin)
        self.assertEqual(deduction.updated_by, self.admin)

        record = AgentCommissionRecord.objects.get(transaction=self.file, agent=self.agent)
        self.assertEqual(record.final_pay_cents, 454_125)
        self.assertEqual(record.deduction_cents, 50_000)
        self.assertEqual(record.deduction_comment, 'November desk fee')

        page = self.client.get(f'/files/{self.file.pk}/?tab=billing')
        self.assertContains(page, 'Deducted from this file:')
        self.assertContains(page, '-$500.00 CAD')
        self.assertContains(page, 'November desk fee')
        self.assertContains(page, '$4,041.25 CAD')
        self.assertContains(page, 'Final pay (after deduction)')

        self.assertTrue(AuditLog.objects.filter(
            action='Monthly due deduction recorded', object_id=str(self.file.pk),
        ).exists())

    def test_editing_replaces_the_amount_instead_of_stacking_it(self):
        self._post_deduction('500.00', comment='First amount')
        self._post_deduction('250.00', comment='Corrected amount')

        self.assertEqual(FileMonthlyDueDeduction.objects.count(), 1)
        deduction = FileMonthlyDueDeduction.objects.get()
        self.assertEqual(deduction.amount_cents, to_cents('250'))
        self.assertEqual(deduction.comment, 'Corrected amount')

        record = AgentCommissionRecord.objects.get(transaction=self.file, agent=self.agent)
        self.assertEqual(record.deduction_cents, 25_000)

    def test_admin_can_clear_the_deduction(self):
        self._post_deduction('500.00')
        response = self.client.post(self._deduction_url(), {'action': 'clear'})
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=billing')

        self.assertFalse(FileMonthlyDueDeduction.objects.exists())
        record = AgentCommissionRecord.objects.get(transaction=self.file, agent=self.agent)
        self.assertEqual(record.deduction_cents, 0)
        self.assertEqual(record.deduction_comment, '')
        self.assertTrue(AuditLog.objects.filter(
            action='Monthly due deduction removed', object_id=str(self.file.pk),
        ).exists())

    def test_deduction_cannot_exceed_the_final_pay(self):
        response = self.client.post(
            self._deduction_url(),
            {'amount': '9999.00', 'comment': 'Too much'}, follow=True,
        )
        self.assertContains(response, 'value="9999.00"')
        self.assertIn('amount', response.context['deduction_form'].errors)
        self.assertFalse(FileMonthlyDueDeduction.objects.exists())
        self.assertContains(response, 'cannot exceed the final pay of $4,541.25 CAD')

    def test_completed_file_blocks_deduction_changes_and_cap_overrides(self):
        from django.utils import timezone
        from agents.models import CapDealOverride
        self._post_deduction('100')
        self.file.completed_at = timezone.now()
        self.file.save(update_fields=['completed_at'])
        for action in ('save', 'clear'):
            self._post_deduction('500', action=action)
            self.assertEqual(FileMonthlyDueDeduction.objects.get().amount_cents, 10000)
        response = self.client.post(
            f'/files/{self.file.pk}/billing/cap-deal/{self.agent.pk}/',
            {'expected_commission': '2500'},
        )
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=billing')
        self.assertFalse(CapDealOverride.objects.filter(file=self.file).exists())

    def test_a_comment_is_optional_routine_explanation(self):
        response = self.client.post(
            self._deduction_url(), {'amount': '500.00', 'comment': '   '},
        )
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=billing')
        deduction = FileMonthlyDueDeduction.objects.get()
        self.assertEqual(deduction.amount_cents, to_cents('500.00'))
        self.assertEqual(deduction.comment, '')

    def test_billing_figures_must_be_complete(self):
        file = create_file(
            self.agent, '61 Incomplete Road', status='active', representation='seller',
        )
        response = self.client.post(
            f'/files/{file.pk}/billing/deduction/{self.agent.pk}/',
            {'amount': '100.00', 'comment': 'No figures yet'}, follow=True,
        )
        self.assertContains(response, 'value="100.00"')
        self.assertIn('amount', response.context['deduction_form'].errors)
        self.assertFalse(FileMonthlyDueDeduction.objects.exists())
        self.assertContains(response, 'before deducting a monthly due')

    def test_agent_cannot_set_or_clear_a_deduction(self):
        self._post_deduction('500.00')
        self.client.force_login(self.agent.user)

        for payload in (
            {'amount': '100.00', 'comment': 'Agent change'},
            {'action': 'clear'},
        ):
            with self.subTest(payload=payload):
                response = self.client.post(self._deduction_url(), payload)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response['Location'], '/admin-login/')

        deduction = FileMonthlyDueDeduction.objects.get()
        self.assertEqual(deduction.amount_cents, to_cents('500'))

    def test_agent_sees_the_amount_and_comment_without_edit_controls(self):
        self._post_deduction('500.00', comment='Monthly desk fee for November')
        self.client.force_login(self.agent.user)

        page = self.client.get(f'/my-files/{self.file.pk}/?tab=billing')
        self.assertContains(page, '-$500.00 CAD')
        self.assertContains(page, 'Monthly desk fee for November')
        self.assertContains(page, '$4,041.25 CAD')
        self.assertNotContains(page, 'deduction_edit')
        self.assertNotContains(page, 'Save Deduction')
        self.assertNotContains(page, '>Edit<')

    def test_agent_earnings_page_includes_the_deduction(self):
        self._post_deduction('500.00', comment='Monthly desk fee')

        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(page, 'Monthly due deductions')
        self.assertContains(page, '-$500.00 CAD')
        self.assertContains(page, 'Net final pay (draft)')
        self.assertContains(page, '$4,041.25 CAD')

    def test_deduction_only_affects_the_named_agent(self):
        buyer_agent = create_agent('deduction.buyer@cbelite.ca', 'Bea', 'Buyer')
        seller_agent = create_agent('deduction.seller@cbelite.ca', 'Sam', 'Seller')
        dual = create_file(
            buyer_agent, '62 Dual Deduction Road', status='active',
            representation='dual', dual_agent_mode='different',
            buyer_agent=buyer_agent, seller_agent=seller_agent,
        )
        response = self.client.post(f'/files/{dual.pk}/billing/edit/', {
            'buyer-commission_mode': '$',
            'buyer-entered_value': '1000',
            'buyer-brokerage_contact': '',
            'buyer-percentage_base': '',
            'seller-commission_mode': '$',
            'seller-entered_value': '500',
            'seller-brokerage_contact': '',
            'seller-percentage_base': '',
        })
        self.assertRedirects(response, f'/files/{dual.pk}/?tab=billing')

        response = self.client.post(
            f'/files/{dual.pk}/billing/deduction/{buyer_agent.pk}/',
            {'amount': '100.00', 'comment': 'Buyer agent desk fee'},
        )
        self.assertRedirects(response, f'/files/{dual.pk}/?tab=billing')

        buyer_record = AgentCommissionRecord.objects.get(
            transaction=dual, agent=buyer_agent,
        )
        seller_record = AgentCommissionRecord.objects.get(
            transaction=dual, agent=seller_agent,
        )
        self.assertEqual(buyer_record.deduction_cents, 10_000)
        self.assertEqual(seller_record.deduction_cents, 0)
        self.assertEqual(buyer_record.final_pay_cents, 90_825)
        self.assertEqual(seller_record.final_pay_cents, 45_412)
