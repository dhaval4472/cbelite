"""Client video-note requirements: billing, trust reports, payout Push, completion."""
from datetime import date, timedelta
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from agents.models import FileCapPosting
from agents.reminders import agent_action_items
from billing.models import BillingSide
from billing.reporting import agent_gst_report, agent_period_report
from billing.services import (
    apply_file_cap_charge, billing_sides_summary, ensure_billing_sides,
    office_breakdown_summary, office_breakdowns,
)
from core.models import AuditLog
from core.money import to_cents
from tests.helpers import (
    push_file_payout_with_preview,
    create_admin, create_agent, create_file, file_form_payload,
)
from transactions.models import (
    AgentPayout, FileAgentAllocation, FileReviewComment, NonTrustReceipt,
    SplitWaiver, TransactionFile, TrustDeposit, TrustPayout,
)
from transactions.operations import (
    agent_allocations_plan, complete_file, file_completion_blockers,
    payout_push_preview, push_file_payout, save_agent_allocation,
    sync_file_assignments,
)
from transactions.services import (
    side_agent_lists, start_commission_payout, trust_account_report,
    trust_current_balance_cents, trust_ledger_trial_balance,
    trust_transactions,
)
from transactions.trust_workflow import (
    post_trust_deposit, post_trust_payout, record_non_trust_receipt,
)


def make_billing_side(file, side_name='seller', commission='6000',
                      agent=None, mode='$'):
    ensure_billing_sides(file)
    amount = Decimal(str(commission))
    gst = (amount * Decimal('0.05')).quantize(Decimal('0.01'))
    BillingSide.objects.filter(file=file, side=side_name).update(
        agent=agent or BillingSide.objects.get(file=file, side=side_name).agent,
        commission_mode=mode,
        entered_value=amount,
        commission_amount_cents=to_cents(amount),
        gst_cents=to_cents(gst),
        total_cents=to_cents(amount + gst),
        calculation_state='draft',
        incomplete_reason='',
    )
    # Totals require both sides to have saved draft values; the opposite side
    # is an unrepresented $0 value unless the test sets it explicitly later.
    other_name = 'buyer' if side_name == 'seller' else 'seller'
    other = BillingSide.objects.get(file=file, side=other_name)
    if other.entered_value is None or other.calculation_state != 'draft':
        BillingSide.objects.filter(pk=other.pk).update(
            commission_mode='$', entered_value=Decimal('0'),
            commission_amount_cents=0, gst_cents=0, total_cents=0,
            calculation_state='draft', incomplete_reason='',
        )
    return BillingSide.objects.get(file=file, side=side_name)


def settle_trust_commission(file, admin, amount_cents, deposit_date, transfer_date):
    """Complete the trusted commission collection/transfer prerequisite."""
    post_trust_deposit(
        file, amount_cents=amount_cents, date_received=deposit_date,
        date_deposited=deposit_date, date_cleared=deposit_date,
        payer='Settlement Depositor', method='cheque',
        reference=f'SETTLE-DEP-{file.pk}', actor=admin,
    )
    start_commission_payout(file, actor=admin)
    post_trust_payout(
        file, payment_type='brokerage_account', amount_cents=amount_cents,
        date_paid=transfer_date, paid_to='CB Elite Chequing', method='cheque',
        reference=f'SETTLE-TRF-{file.pk}', actor=admin,
    )


class DealTypeTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('dealtype.agent@cbelite.ca', 'Deal', 'Agent')
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        self.agent_client = Client()
        self.agent_client.force_login(self.agent.user)

    def test_admin_and_agent_forms_expose_new_resale_and_trust_profile_stays_in_sync(self):
        payload = file_form_payload(
            self.agent, address='100 New Home Road', representation='seller',
        )
        payload['deal_type'] = 'new_home'
        response = self.admin_client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='100 New Home Road')
        self.assertEqual(file.deal_type, 'new_home')
        self.assertFalse(file.deal_type_review_flagged)
        self.assertEqual(file.representation, 'seller')

        # A newly created trust profile takes the file's deal type; editing the
        # file updates an existing profile, and editing the profile updates the file.
        from transactions.models import TrustFileProfile
        from transactions.trust_workflow import trust_profile_for
        profile = trust_profile_for(file)
        self.assertEqual(profile.deal_type, 'new_home')
        response = self.admin_client.post(f'/files/{file.pk}/edit/', file_form_payload(
            self.agent, address=file.address, representation='seller',
            deal_type='resale',
        ))
        self.assertEqual(response.status_code, 302)
        file.refresh_from_db()
        profile.refresh_from_db()
        self.assertEqual(file.deal_type, 'resale')
        self.assertEqual(profile.deal_type, 'resale')

        other = create_file(
            self.agent, '101 Legacy Resale Road', representation='seller',
            deal_type='resale', deal_type_review_flagged=True,
        )
        ensure_billing_sides(other)
        trust_profile_for(other)
        response = self.admin_client.post(f'/files/{other.pk}/trust/profile/', {
            'side': 'seller', 'deal_type': 'shay_homes', 'status': 'open',
            'condition_status': 'subject', 'acceptance_date': '2026-06-01',
            'buyer_lawyer': '', 'seller_lawyer': '', 'other_brokerage': '',
            'initial_deposit_held_by_builder': '', 'hold_reason': '',
        })
        self.assertEqual(response.status_code, 302)
        other.refresh_from_db()
        self.assertEqual(other.deal_type, 'shay_homes')
        self.assertFalse(other.deal_type_review_flagged)

        # Agent draft form supports New / Resale and preserves Buyer/Seller/Dual.
        draft_page = self.agent_client.get('/my-files/add/')
        self.assertContains(draft_page, 'name="deal_type"')
        self.assertContains(draft_page, 'New Construction')
        self.assertContains(draft_page, 'Resale')
        response = self.agent_client.post('/my-files/add/', {
            'type': 'residential', 'mls_no': 'ML-NEW', 'agent': self.agent.pk,
            'address': '102 Agent New Home Road', 'city': 'Winnipeg',
            'postal_code': '', 'representation': 'buyer',
            'deal_type': 'new_home',
            'primary_crm_contact': '', 'primary_crm_contact_role': '',
            'offer_date': '2026-11-01', 'condition_removal_date': '',
            'mortgage_condition_date': '', 'inspection_condition_date': '',
            'lawyer_condition_date': '', 'other_condition_date': '',
            'other_condition_text': '', 'possession_date': '2026-12-15',
            'list_date': '', 'sale_price': '400000',
        })
        self.assertEqual(response.status_code, 302)
        draft = TransactionFile.objects.get(address='102 Agent New Home Road')
        self.assertEqual(draft.deal_type, 'new_home')
        self.assertEqual(draft.representation, 'buyer')
        self.assertFalse(draft.deal_type_review_flagged)
        self.assertEqual(draft.sale_price_cents, 40_000_000)


class SplitWaiverTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('waiver.agent@cbelite.ca', 'Waiver', 'Agent')
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        self.agent_client = Client()
        self.agent_client.force_login(self.agent.user)
        self.file = create_file(
            self.agent, '110 Waiver Road', representation='seller',
            status='active', review_status='approved',
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(self.file, 'seller', '10000')
        self.other_file = create_file(
            self.agent, '111 Other Waiver Road', representation='seller',
            status='active', review_status='approved',
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(self.other_file, 'seller', '10000')

    def test_waiver_is_admin_only_reason_required_audited_and_isolated_to_one_file_side(self):
        before = office_breakdown_summary(self.file)
        before_gst = billing_sides_summary(self.file)['seller']['values']['gst_cents']
        self.assertEqual(before['office_split_cents'], to_cents('1417.50'))
        self.assertEqual(before_gst, to_cents('500'))
        self.assertEqual(
            office_breakdown_summary(self.other_file)['office_split_cents'],
            to_cents('1417.50'),
        )
        plan_before = self.agent.plan

        # Agents cannot post a waiver.
        response = self.agent_client.post(f'/files/{self.file.pk}/billing/waivers/add/', {
            'side': 'seller', 'agent': self.agent.pk, 'reason': 'Agent tries',
        })
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        self.assertFalse(SplitWaiver.objects.exists())

        # Reason is required.
        response = self.admin_client.post(f'/files/{self.file.pk}/billing/waivers/add/', {
            'side': 'seller', 'agent': self.agent.pk, 'reason': '  ',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(SplitWaiver.objects.exists())

        response = self.admin_client.post(f'/files/{self.file.pk}/billing/waivers/add/', {
            'side': 'seller', 'agent': self.agent.pk,
            'reason': 'Brokerage-approved client accommodation',
        })
        self.assertEqual(response.status_code, 302)
        waiver = SplitWaiver.objects.get(file=self.file)
        self.assertTrue(waiver.active)
        self.assertEqual(waiver.created_by, self.admin)
        self.assertEqual(waiver.side, 'seller')
        self.assertEqual(waiver.agent, self.agent)
        self.assertEqual(waiver.reason, 'Brokerage-approved client accommodation')
        audit = AuditLog.objects.get(action='Split waiver recorded')
        self.assertIn('Brokerage-approved client accommodation', audit.summary)
        self.assertIn('GST/cap treatment requires brokerage confirmation', audit.summary)

        # Office split is zero in preview, GST calculation is unchanged; the
        # agent's plan and other files are untouched.
        after = office_breakdown_summary(self.file)
        self.assertEqual(after['office_split_cents'], 0)
        self.assertEqual(after['commission_cents'], to_cents('10500'))
        self.assertEqual(after['final_pay_cents'], to_cents('10500'))
        self.assertEqual(after['cap_status'], 'waived')
        self.assertTrue(after['waiver_applied'])
        self.assertTrue(after['cap_treatment_pending'])
        self.assertIn('GST calculation is unchanged', after['note'])
        self.assertEqual(
            billing_sides_summary(self.file)['seller']['values']['gst_cents'],
            before_gst,
        )
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.plan, plan_before)
        self.assertEqual(self.agent.split_percentage, Decimal('13.500'))
        self.assertEqual(
            office_breakdown_summary(self.other_file)['office_split_cents'],
            to_cents('1417.50'),
        )
        self.assertFalse(SplitWaiver.objects.filter(file=self.other_file).exists())

        # Automatic cap posting pauses while the waiver is active.
        cap_before = self.agent.cap_accumulated_cents
        result = apply_file_cap_charge(self.file, actor=self.admin)
        self.assertFalse(result['posted'])
        self.assertIn('split waiver', result['message'])
        self.assertFalse(FileCapPosting.objects.filter(file=self.file).exists())
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, cap_before)
        self.assertFalse(FileCapPosting.objects.filter(file=self.other_file).exists())

        billing_page = self.admin_client.get(f'/files/{self.file.pk}/billing/edit/')
        self.assertContains(billing_page, 'Office-only split waiver')
        self.assertContains(billing_page, 'Brokerage-approved client accommodation')
        self.assertContains(billing_page, 'Deal type: <span class="font-semibold text-ink">Resale</span>')

        # Removing the waiver is audited and restores the normal preview.
        response = self.admin_client.post(
            f'/files/{self.file.pk}/billing/waivers/{waiver.pk}/remove/',
        )
        self.assertEqual(response.status_code, 302)
        waiver.refresh_from_db()
        self.assertFalse(waiver.active)
        self.assertEqual(
            office_breakdown_summary(self.file)['office_split_cents'],
            to_cents('1417.50'),
        )
        self.assertTrue(AuditLog.objects.filter(action='Split waiver removed').exists())

    def test_waiver_blocked_once_cap_charge_has_posted(self):
        FileCapPosting.objects.create(file=self.file, agent=self.agent, amount_cents=100)
        response = self.admin_client.post(f'/files/{self.file.pk}/billing/waivers/add/', {
            'side': 'seller', 'agent': self.agent.pk,
            'reason': 'Trying to rewrite posted charge',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(SplitWaiver.objects.exists())
        self.assertEqual(FileCapPosting.objects.filter(file=self.file).count(), 1)


class CoAgentAllocationTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent_a = create_agent('alloc.a@cbelite.ca', 'Alloc', 'Alpha')
        self.agent_b = create_agent('alloc.b@cbelite.ca', 'Alloc', 'Beta')
        self.other = create_agent('alloc.other@cbelite.ca', 'Other', 'Agent')
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        self.file = create_file(
            self.agent_a, '120 Allocation Road', representation='buyer',
            status='active', review_status='approved',
            sale_price_cents=to_cents('400000'),
        )
        sync_file_assignments(
            self.file, buyer_agents=[self.agent_a, self.agent_b],
            seller_agents=[], actor=None,
        )
        make_billing_side(self.file, 'buyer', '10000', agent=self.agent_a)
        NonTrustReceipt.objects.create(
            file=self.file, source='buyer_commission',
            amount_cents=to_cents('10500'), received_on=date(2026, 12, 1),
            payer='Listing Brokerage', payment_method='e_transfer',
            reference='ALLOC-COM', created_by=self.admin,
        )

    def test_allocations_are_validated_audited_and_never_duplicate_full_commission(self):
        plan = agent_allocations_plan(self.file)
        self.assertTrue(plan['multi_agent_side'])
        self.assertFalse(plan['valid'])
        self.assertTrue(any('no explicit allocation rule' in w for w in plan['warnings']))
        preview = payout_push_preview(self.file)
        self.assertFalse(preview['can_push'])
        self.assertTrue(any('allocation' in b.lower() for b in preview['blockers']))

        # Unassigned agent cannot receive an allocation.
        response = self.admin_client.post(f'/files/{self.file.pk}/allocations/', {
            'agent': self.other.pk, 'side': 'buyer', 'allocation_type': 'percentage',
            'percentage': '10', 'fixed_amount': '', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(FileAgentAllocation.objects.exists())

        # Agent cannot post an allocation.
        agent_client = Client()
        agent_client.force_login(self.agent_a.user)
        agent_client.post(f'/files/{self.file.pk}/allocations/', {
            'agent': self.agent_a.pk, 'side': 'buyer', 'allocation_type': 'percentage',
            'percentage': '100', 'fixed_amount': '', 'notes': '',
        })
        self.assertFalse(FileAgentAllocation.objects.exists())

        # Save 60% / 40% allocations by the administrator. A partial total is
        # not enough for payout until every assigned agent is allocated.
        response = self.admin_client.post(f'/files/{self.file.pk}/allocations/', {
            'agent': self.agent_a.pk, 'side': 'buyer', 'allocation_type': 'percentage',
            'percentage': '60', 'fixed_amount': '', 'notes': 'Agreed split',
        })
        self.assertEqual(response.status_code, 302)
        partial_plan = agent_allocations_plan(self.file)
        self.assertFalse(partial_plan['valid'])
        self.assertTrue(any(
            'needs an allocation' in error or 'must total' in error
            for error in partial_plan['errors']
        ))
        self.assertFalse(payout_push_preview(self.file)['can_push'])
        response = self.admin_client.post(f'/files/{self.file.pk}/allocations/', {
            'agent': self.agent_b.pk, 'side': 'buyer', 'allocation_type': 'percentage',
            'percentage': '40', 'fixed_amount': '', 'notes': 'Agreed split',
        })
        self.assertEqual(response.status_code, 302)
        allocations = {
            row.agent_id: row for row in FileAgentAllocation.objects.filter(file=self.file)
        }
        self.assertEqual(allocations[self.agent_a.pk].percentage, Decimal('60'))
        self.assertEqual(allocations[self.agent_b.pk].percentage, Decimal('40'))
        self.assertTrue(AuditLog.objects.filter(action='Agent allocation recorded').exists())

        plan = agent_allocations_plan(self.file)
        self.assertTrue(plan['valid'])
        buyer_plan = plan['sides']['buyer']
        self.assertEqual(buyer_plan['available_before_gst_cents'], to_cents('10000'))
        self.assertEqual(buyer_plan['total_allocated_before_gst_cents'], to_cents('10000'))
        amounts = {
            row['agent'].pk: row['allocated_before_gst_cents']
            for row in buyer_plan['allocations']
        }
        self.assertEqual(amounts, {
            self.agent_a.pk: to_cents('6000'), self.agent_b.pk: to_cents('4000'),
        })

        # Over-allocation (percentage or fixed) is rejected server-side and
        # leaves the previously saved allocation unchanged.
        response = self.admin_client.post(f'/files/{self.file.pk}/allocations/', {
            'agent': self.agent_a.pk, 'side': 'buyer', 'allocation_type': 'percentage',
            'percentage': '70', 'fixed_amount': '', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        allocations = {
            row.agent_id: row for row in FileAgentAllocation.objects.filter(file=self.file)
        }
        self.assertEqual(allocations[self.agent_a.pk].percentage, Decimal('60'))
        response = self.admin_client.post(f'/files/{self.file.pk}/allocations/', {
            'agent': self.agent_b.pk, 'side': 'buyer', 'allocation_type': 'fixed',
            'percentage': '', 'fixed_amount': '5000', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        allocations = {
            row.agent_id: row for row in FileAgentAllocation.objects.filter(file=self.file)
        }
        self.assertEqual(allocations[self.agent_b.pk].allocation_type, 'percentage')
        self.assertEqual(allocations[self.agent_b.pk].percentage, Decimal('40'))

        # Preview splits the side once; total gross/GST/total equal the side.
        preview = payout_push_preview(self.file)
        self.assertTrue(preview['can_push'])
        rows = {row['agent'].pk: row for row in preview['rows']}
        self.assertEqual(set(rows), {self.agent_a.pk, self.agent_b.pk})
        self.assertEqual(sum(r['gross_before_gst_cents'] for r in rows.values()), to_cents('10000'))
        self.assertEqual(sum(r['gst_cents'] for r in rows.values()), to_cents('500'))
        self.assertEqual(sum(r['gross_including_gst_cents'] for r in rows.values()), to_cents('10500'))
        self.assertEqual(rows[self.agent_a.pk]['gross_before_gst_cents'], to_cents('6000'))
        self.assertEqual(rows[self.agent_a.pk]['gst_cents'], to_cents('300'))
        self.assertEqual(rows[self.agent_b.pk]['gross_before_gst_cents'], to_cents('4000'))
        self.assertEqual(rows[self.agent_b.pk]['gst_cents'], to_cents('200'))
        # Office split is calculated per agent share, not twice on the full side.
        self.assertEqual(
            sum(r['office_split_cents'] for r in rows.values()),
            to_cents('1417.50'),
        )

        # Pushing records one immutable payout per agent, not a duplicated side.
        result = push_file_payout_with_preview(
            self.file, actor=self.admin, payout_date=date(2026, 12, 10),
            confirmed=True,
        )
        self.assertFalse(result['already_posted'])
        payouts = list(AgentPayout.objects.filter(file=self.file, kind='payout'))
        self.assertEqual(len(payouts), 2)
        self.assertEqual(
            sum(p.gross_commission_cents for p in payouts), to_cents('10000'),
        )
        self.assertEqual(sum(p.gross_commission_cents for p in payouts), to_cents('10000'))
        # Once posted, allocations are preserved and ordinary updates are blocked.
        response = self.admin_client.post(f'/files/{self.file.pk}/allocations/', {
            'agent': self.agent_a.pk, 'side': 'buyer', 'allocation_type': 'percentage',
            'percentage': '50', 'fixed_amount': '', 'notes': 'Rewrite',
        })
        self.assertEqual(response.status_code, 302)
        allocations[self.agent_a.pk].refresh_from_db()
        self.assertEqual(allocations[self.agent_a.pk].percentage, Decimal('60'))
        self.assertEqual(TrustDeposit.objects.filter(file=self.file).count(), 0)
        self.assertEqual(TrustPayout.objects.filter(file=self.file).count(), 0)


class PeriodReportAndGstTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('period.agent@cbelite.ca', 'Period', 'Agent')
        self.co_agent = create_agent('period.co@cbelite.ca', 'Period', 'Co')
        self.other = create_agent('period.other@cbelite.ca', 'Other', 'Agent')
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()

        # Active/forecast file (not Sold), possession in period.
        self.forecast_file = create_file(
            self.agent, '130 Forecast Road', representation='seller',
            status='active', review_status='approved',
            possession_date=date(2026, 11, 15),
        )
        make_billing_side(self.forecast_file, 'seller', '6000', agent=self.agent)

        # Sold file; an actual payout Push will be recorded for it.
        self.sold_file = create_file(
            self.agent, '131 Sold Road', representation='seller',
            status='sold', review_status='approved',
            possession_date=date(2026, 11, 10),
            close_date=date(2026, 11, 20),
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(self.sold_file, 'seller', '10000', agent=self.agent)
        settle_trust_commission(
            self.sold_file, self.admin, to_cents('10500'),
            date(2026, 11, 10), date(2026, 11, 20),
        )

        # Two agents share one side; report shares must use the allocation.
        self.co_file = create_file(
            self.agent, '132 Co Sold Road', representation='buyer',
            status='sold', review_status='approved',
            close_date=date(2026, 11, 28),
            possession_date=date(2026, 11, 1),
            sale_price_cents=to_cents('500000'),
        )
        sync_file_assignments(
            self.co_file, buyer_agents=[self.agent, self.co_agent],
            seller_agents=[], actor=None,
        )
        make_billing_side(self.co_file, 'buyer', '8000', agent=self.agent)
        save_agent_allocation(
            self.co_file, agent=self.agent, side='buyer',
            allocation_type='percentage', percentage=Decimal('50'),
            actor=self.admin,
        )
        save_agent_allocation(
            self.co_file, agent=self.co_agent, side='buyer',
            allocation_type='percentage', percentage=Decimal('50'),
            actor=self.admin,
        )

        # Same agent on both sides counts as one unit, not two.
        self.dual_file = create_file(
            self.agent, '133 Dual Sold Road', representation='dual',
            dual_agent_mode='same', status='sold', review_status='approved',
            close_date=date(2026, 11, 29),
            sale_price_cents=to_cents('300000'),
        )
        sync_file_assignments(
            self.dual_file, buyer_agents=[self.agent],
            seller_agents=[self.agent], actor=None,
        )
        make_billing_side(self.dual_file, 'buyer', '3000', agent=self.agent)
        make_billing_side(self.dual_file, 'seller', '3000', agent=self.agent)

        # Excluded from volume/units and reports: cancelled, draft, void, other agent.
        self.cancelled_file = create_file(
            self.agent, '134 Cancelled Road', representation='seller',
            status='cancelled', review_status='approved',
            close_date=date(2026, 11, 25), sale_price_cents=to_cents('200000'),
        )
        self.draft_sold = create_file(
            self.agent, '135 Draft Sold Road', representation='seller',
            status='sold', review_status='draft',
            close_date=date(2026, 11, 26), sale_price_cents=to_cents('210000'),
        )
        self.void_file = create_file(
            self.agent, '136 Void Road', representation='seller',
            status='void', review_status='approved',
            close_date=date(2026, 11, 27), sale_price_cents=to_cents('220000'),
        )
        self.other_file = create_file(
            self.other, '137 Other Secret Road', representation='seller',
            status='sold', review_status='approved',
            close_date=date(2026, 11, 30), sale_price_cents=to_cents('900000'),
        )
        make_billing_side(self.other_file, 'seller', '9000', agent=self.other)
        # Completed/100% active file with close date counts in volume.
        self.completed_file = create_file(
            self.agent, '138 Completed Road', representation='seller',
            status='active', review_status='approved',
            close_date=date(2026, 11, 18), sale_price_cents=to_cents('150000'),
        )
        self.completed_file.completed_at = timezone.now()
        self.completed_file.completed_by = self.admin
        self.completed_file.save(update_fields=['completed_at', 'completed_by', 'updated_at'])

    def test_period_report_reconciles_and_separates_forecast_from_actual_posted(self):
        report = agent_period_report(self.agent, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(report['start'], date(2026, 11, 1))
        rows_by_file = {row['file'].pk: row for row in report['rows']}
        self.assertNotIn(self.other_file.pk, rows_by_file)
        # Totals reconcile gross before GST + GST = gross including GST.
        for totals in (report['totals'], report['forecast_totals']):
            self.assertEqual(
                totals['gross_before_gst_cents'] + totals['gst_cents'],
                totals['gross_including_gst_cents'],
            )
        forecast_row = rows_by_file[self.forecast_file.pk]
        self.assertFalse(forecast_row['is_actual'])
        self.assertIn('Forecast / provisional', forecast_row['basis'])
        self.assertIn('not paid', forecast_row['basis'])
        self.assertIsNone(forecast_row['actual_payout_cents'])
        self.assertEqual(forecast_row['gross_before_gst_cents'], to_cents('6000'))
        self.assertEqual(forecast_row['gst_cents'], to_cents('300'))
        self.assertEqual(forecast_row['gross_including_gst_cents'], to_cents('6300'))
        self.assertEqual(forecast_row['office_split_cents'], to_cents('850.50'))
        self.assertEqual(forecast_row['net_payout_cents'], to_cents('5449.50'))

        sold_row = rows_by_file[self.sold_file.pk]
        self.assertFalse(sold_row['is_actual'])
        self.assertEqual(sold_row['gross_before_gst_cents'], to_cents('10000'))
        self.assertEqual(sold_row['gst_cents'], to_cents('500'))
        self.assertEqual(sold_row['office_split_cents'], to_cents('1417.50'))
        self.assertEqual(sold_row['net_payout_cents'], to_cents('9082.50'))

        # Co-agent row is half the side, not the full side duplicated.
        co_row = rows_by_file[self.co_file.pk]
        self.assertEqual(co_row['gross_before_gst_cents'], to_cents('4000'))
        self.assertEqual(co_row['gst_cents'], to_cents('200'))
        self.assertEqual(co_row['gross_including_gst_cents'], to_cents('4200'))
        self.assertEqual(
            row_total_gross(report, self.co_file, self.co_agent),
            to_cents('4000'),
        )
        self.assertEqual(report['forecast_totals']['gross_before_gst_cents'], report['totals']['gross_before_gst_cents'])
        self.assertEqual(report['actual_rows'], [])
        self.assertEqual(report['actual_totals']['actual_payout_cents'], 0)

        # Push a real office-confirmed payout for the Sold file.
        push_file_payout_with_preview(
            self.sold_file, actor=self.admin, payout_date=date(2026, 11, 25),
            confirmed=True,
        )
        after = agent_period_report(self.agent, date(2026, 11, 1), date(2026, 11, 30))
        rows_by_file = {row['file'].pk: row for row in after['rows']}
        sold_row = rows_by_file[self.sold_file.pk]
        self.assertTrue(sold_row['is_actual'])
        self.assertEqual(sold_row['basis'], 'Posted payout (actual Push record)')
        self.assertEqual(sold_row['actual_payout_date'], date(2026, 11, 25))
        self.assertEqual(sold_row['actual_payout_cents'], to_cents('9082.50'))
        self.assertEqual(sold_row['report_date'], date(2026, 11, 25))
        self.assertEqual(len(after['actual_rows']), 1)
        self.assertEqual(after['actual_totals']['actual_payout_cents'], to_cents('9082.50'))
        self.assertNotIn(self.sold_file.pk, {r['file'].pk for r in after['forecast_rows']})
        # Forecast file remains clearly not paid even after another file is paid.
        forecast_after = next(
            r for r in after['rows'] if r['file'].pk == self.forecast_file.pk
        )
        self.assertFalse(forecast_after['is_actual'])
        self.assertIsNone(forecast_after['actual_payout_cents'])

        page = self.client.get('/my-reports/period/?start=2026-11-01&end=2026-11-30')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Commission period report')
        self.assertContains(page, 'Posted payout (actual Push record)')
        self.assertContains(page, 'Forecast / provisional — not paid')
        self.assertContains(page, self.sold_file.file_number)
        self.assertNotContains(page, '137 Other Secret Road')
        # Other agent's own report contains only their own file.
        other_client = Client()
        other_client.force_login(self.other.user)
        other_page = other_client.get('/my-reports/period/?start=2026-11-01&end=2026-11-30')
        self.assertEqual(other_page.status_code, 200)
        self.assertContains(other_page, '137 Other Secret Road')
        self.assertNotContains(other_page, '131 Sold Road')
        # Administrator cannot open agent-only report.
        admin_client = Client()
        admin_client.force_login(self.admin)
        self.assertEqual(
            admin_client.get('/my-reports/period/?start=2026-11-01&end=2026-11-30').status_code,
            302,
        )

    def test_volume_units_rules_and_cap_progress_separation(self):
        report = agent_period_report(self.self_agent(), date(2026, 11, 1), date(2026, 11, 30))
        volume_by_file = {row['file'].pk: row for row in report['volume_rows']}
        self.assertIn(self.sold_file.pk, volume_by_file)
        self.assertIn(self.co_file.pk, volume_by_file)
        self.assertIn(self.dual_file.pk, volume_by_file)
        self.assertIn(self.completed_file.pk, volume_by_file)
        self.assertNotIn(self.cancelled_file.pk, volume_by_file)
        self.assertNotIn(self.draft_sold.pk, volume_by_file)
        self.assertNotIn(self.void_file.pk, volume_by_file)
        self.assertNotIn(self.other_file.pk, volume_by_file)
        # Same agent on both sides counts one unit, not two.
        self.assertEqual(volume_by_file[self.dual_file.pk]['assigned_agent_count'], 1)
        self.assertEqual(volume_by_file[self.dual_file.pk]['unit_share'], 1.0)
        # Two co-agents share volume/units provisionally (pending Jay confirmation).
        self.assertEqual(volume_by_file[self.co_file.pk]['assigned_agent_count'], 2)
        self.assertEqual(volume_by_file[self.co_file.pk]['unit_share'], 0.5)
        self.assertEqual(
            volume_by_file[self.co_file.pk]['volume_share_cents'], to_cents('250000'),
        )
        self.assertEqual(report['units_full_count'], 4)
        self.assertEqual(report['units_provisional_share'], 3.5)
        self.assertEqual(report['volume_total_cents'], to_cents('1350000'))
        self.assertEqual(report['volume_shared_total_cents'], to_cents('1100000'))
        self.assertNotIn('jay', report['volume_unit_rule_note'].lower())
        self.assertIn('split equally', report['volume_unit_rule_note'])

        # The other agent's report gets only their shared half of the co-file.
        other_report = agent_period_report(
            self.co_agent, date(2026, 11, 1), date(2026, 11, 30),
        )
        self.assertEqual([r['file'].pk for r in other_report['volume_rows']], [self.co_file.pk])
        self.assertEqual(other_report['units_provisional_share'], 0.5)
        self.assertEqual(other_report['volume_shared_total_cents'], to_cents('250000'))
        self.assertEqual(other_report['rows'][0]['gross_before_gst_cents'], to_cents('4000'))
        self.assertEqual(other_report['rows'][0]['gst_cents'], to_cents('200'))

        # Cap progress distinguishes legacy live postings from pre-GST spec previews.
        self.assertIn('accumulated_cents', report['legacy_cap'])
        self.assertIn('annual_cap_cents', report['legacy_cap'])
        self.assertIsNotNone(report['upcoming_cap'])
        self.assertEqual(report['spec_ledger'], [])
        self.assertEqual(report['spec_ledger_total_cents'], 0)

    def self_agent(self):
        return self.agent

    def test_payout_correction_is_separate_signed_row_on_its_own_date(self):
        admin_client = Client()
        admin_client.force_login(self.admin)
        result = push_file_payout_with_preview(
            self.sold_file, actor=self.admin, payout_date=date(2026, 11, 25),
            confirmed=True,
        )
        payout = result['rows'][0]
        response = admin_client.post(
            f'/files/{self.sold_file.pk}/payouts/{payout.pk}/correction/', {
                'adjustment_date': '2026-11-26', 'amount': '-25.00',
                'reason': 'Transfer fee correction', 'reference': 'ADJ-P1',
            },
        )
        self.assertEqual(response.status_code, 302)
        report = agent_period_report(self.agent, date(2026, 11, 1), date(2026, 11, 30))
        sold_rows = [r for r in report['rows'] if r['file'].pk == self.sold_file.pk]
        self.assertEqual(len(sold_rows), 2)
        base = next(r for r in sold_rows if not r['is_adjustment'])
        adjustment = next(r for r in sold_rows if r['is_adjustment'])
        self.assertEqual(base['actual_payout_cents'], to_cents('9082.50'))
        self.assertEqual(base['report_date'], date(2026, 11, 25))
        self.assertEqual(adjustment['report_date'], date(2026, 11, 26))
        self.assertEqual(adjustment['actual_payout_cents'], to_cents('-25'))
        self.assertIn('Posted payout correction', adjustment['basis'])
        self.assertIsNone(adjustment['gross_before_gst_cents'])
        self.assertEqual(report['actual_totals']['actual_payout_cents'], to_cents('9057.50'))
        # A period that excludes the correction still shows the original payout.
        oct_report = agent_period_report(self.agent, date(2026, 10, 1), date(2026, 10, 31))
        self.assertEqual(oct_report['rows'], [])

    def test_gst_report_shows_posted_payout_date_rows_and_gst_privacy(self):
        before = agent_gst_report(self.agent, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(before['payout_count'], 0)
        push_file_payout_with_preview(
            self.sold_file, actor=self.admin, payout_date=date(2026, 11, 25),
            confirmed=True,
        )
        after = agent_gst_report(self.agent, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(after['payout_count'], 1)
        row = after['payout_rows'][0]
        self.assertEqual(row['file'], self.sold_file)
        self.assertEqual(row['date'], date(2026, 11, 25))
        self.assertEqual(row['commission_cents'], to_cents('10000'))
        self.assertEqual(row['gst_cents'], to_cents('500'))
        self.assertEqual(row['total_cents'], to_cents('10500'))
        self.assertEqual(row['net_payout_cents'], to_cents('9082.50'))
        self.assertEqual(after['payout_totals']['gst_cents'], to_cents('500'))
        page = self.client.get('/my-reports/gst/?start=2026-11-01&end=2026-11-30')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Posted payout records — proposed payout-date basis')
        self.assertContains(page, self.sold_file.file_number)
        self.assertNotContains(page, '137 Other Secret Road')
        # Other agent's report contains nothing from this agent's payout.
        other_client = Client()
        other_client.force_login(self.other.user)
        other_page = other_client.get('/my-reports/gst/?start=2026-11-01&end=2026-11-30')
        self.assertNotContains(other_page, self.sold_file.file_number)


def row_total_gross(report, file, agent):
    from billing.reporting import _agent_side_share
    share = _agent_side_share(file, agent)
    return share['gross_before_gst_cents']


class PayoutPushTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.broker = create_admin(
            'push.broker@cbelite.ca', first='Push', last='Broker', designation='broker',
        )
        self.agent = create_agent('push.agent@cbelite.ca', 'Push', 'Agent')
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        self.broker_client = Client()
        self.broker_client.force_login(self.broker)
        self.agent_client = Client()
        self.agent_client.force_login(self.agent.user)
        self.today = timezone.localdate()
        self.file = create_file(
            self.agent, '140 Payout Push Road', representation='seller',
            status='active', review_status='approved',
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(self.file, 'seller', '10000')
        self.settlement_deposit_date = self.today - timedelta(days=10)
        self.settlement_transfer_date = self.today - timedelta(days=9)
        settle_trust_commission(
            self.file, self.admin, to_cents('10500'),
            self.settlement_deposit_date, self.settlement_transfer_date,
        )

    def test_push_requires_explicit_confirmation_is_idempotent_locks_date_and_corrects(self):
        # Agent cannot view or post Push.
        self.assertRedirects(
            self.agent_client.get(f'/files/{self.file.pk}/payout-push/'),
            '/admin-login/', fetch_redirect_response=False,
        )
        preview = payout_push_preview(self.file)
        self.assertTrue(preview['can_push'])
        # Video 2 P01: Broker approval is required for the exact current figures.
        self.broker_client.post(f'/files/{self.file.pk}/payout-review/', {'approved': 'yes'})
        self.assertEqual(preview['rows'][0]['gross_before_gst_cents'], to_cents('10000'))
        self.assertEqual(preview['rows'][0]['gst_cents'], to_cents('500'))
        self.assertEqual(preview['rows'][0]['gross_including_gst_cents'], to_cents('10500'))
        self.assertEqual(preview['rows'][0]['office_split_cents'], to_cents('1417.50'))
        self.assertEqual(preview['rows'][0]['net_payout_cents'], to_cents('9082.50'))

        preview_page = self.admin_client.get(f'/files/{self.file.pk}/payout-push/')
        self.assertEqual(preview_page.status_code, 200)
        preview_token = preview_page.context['preview']['preview_token']
        self.assertContains(preview_page, 'Preview &amp; Push Payout')
        self.assertContains(preview_page, 'This records that funds were actually sent/paid')
        self.assertContains(preview_page, '$9,082.50')

        # Without explicit confirmation, no payout is recorded.
        response = self.admin_client.post(f'/files/{self.file.pk}/payout-push/', {
            'payout_date': self.today.isoformat(), 'payment_method': 'e_transfer',
            'reference': 'ET-1', 'notes': 'Paid',
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AgentPayout.objects.exists())

        # Future date rejected; no claim of money sent.
        response = self.admin_client.post(f'/files/{self.file.pk}/payout-push/', {
            'payout_date': (self.today + timedelta(days=2)).isoformat(),
            'payment_method': 'e_transfer', 'reference': 'ET-FUT',
            'notes': 'Future', 'confirm': 'on', 'preview_token': preview_token,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AgentPayout.objects.exists())

        trust_before = trust_current_balance_cents(self.file)
        trust_deposits_before = TrustDeposit.objects.filter(file=self.file).count()
        trust_payouts_before = TrustPayout.objects.filter(file=self.file).count()
        response = self.admin_client.post(f'/files/{self.file.pk}/payout-push/', {
            'payout_date': self.today.isoformat(), 'payment_method': 'e_transfer',
            'reference': 'ET-100', 'notes': 'Funds sent by brokerage chequing',
            'confirm': 'on', 'preview_token': preview_token,
        })
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=details')
        payout = AgentPayout.objects.get(file=self.file)
        self.assertEqual(payout.kind, 'payout')
        self.assertEqual(payout.agent, self.agent)
        self.assertEqual(payout.gross_commission_cents, to_cents('10000'))
        self.assertEqual(payout.gst_cents, to_cents('500'))
        self.assertEqual(payout.total_commission_cents, to_cents('10500'))
        self.assertEqual(payout.office_split_cents, to_cents('1417.50'))
        self.assertEqual(payout.net_payout_cents, to_cents('9082.50'))
        self.assertEqual(payout.payout_date, self.today)
        self.assertEqual(payout.payment_method, 'e_transfer')
        self.assertEqual(payout.reference, 'ET-100')
        self.assertEqual(payout.created_by, self.admin)
        self.file.refresh_from_db()
        self.assertEqual(self.file.payout_date, self.today)
        # Payout Push creates no new trust ledger entry/debit or real transfer.
        self.assertEqual(trust_current_balance_cents(self.file), trust_before)
        self.assertEqual(TrustDeposit.objects.filter(file=self.file).count(), trust_deposits_before)
        self.assertEqual(TrustPayout.objects.filter(file=self.file).count(), trust_payouts_before)
        audit = AuditLog.objects.get(action='Agent payout pushed')
        self.assertIn('Office-confirmed record only', audit.summary)
        self.assertIn('no bank transfer or trust debit', audit.summary.lower())

        # Repeating the same-date Push is idempotent and creates no duplicate.
        response = self.admin_client.post(f'/files/{self.file.pk}/payout-push/', {
            'payout_date': self.today.isoformat(), 'payment_method': 'e_transfer',
            'reference': 'ET-100', 'notes': 'Repeat', 'confirm': 'on',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(AgentPayout.objects.filter(file=self.file).count(), 1)
        self.assertEqual(AgentPayout.objects.get(file=self.file).pk, payout.pk)

        # A different date cannot rewrite posted history.
        response = self.admin_client.post(f'/files/{self.file.pk}/payout-push/', {
            'payout_date': (self.today - timedelta(days=1)).isoformat(),
            'payment_method': 'e_transfer', 'reference': 'ET-REWRITE',
            'notes': 'Rewrite', 'confirm': 'on',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AgentPayout.objects.filter(file=self.file).count(), 1)
        self.file.refresh_from_db()
        self.assertEqual(self.file.payout_date, self.today)

        # Payout date is locked for ordinary detail edits after posting.
        response = self.admin_client.post(f'/files/{self.file.pk}/details/', {
            'sale_price': '400000', 'list_price': '', 'expected_agent_payout': '',
            'pending_date': '', 'close_date': '', 'payout_date':
                (self.today - timedelta(days=1)).isoformat(),
            'billing_pushed_on': '', 'comments': '', 'commission_note': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'payout date is locked after a payout Push')
        self.file.refresh_from_db()
        self.assertEqual(self.file.payout_date, self.today)

        # Corrections create immutable audited adjustment rows; repeated submit
        # is idempotent; original payout is never edited or deleted; agent denied.
        correction_payload = {
            'adjustment_date': self.today.isoformat(),
            'amount': '-25.00', 'reason': 'Overpaid transfer fee correction',
            'reference': 'ADJ-1',
        }
        response = self.agent_client.post(
            f'/files/{self.file.pk}/payouts/{payout.pk}/correction/', correction_payload,
        )
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        self.assertEqual(AgentPayout.objects.filter(kind='adjustment').count(), 0)
        response = self.admin_client.post(
            f'/files/{self.file.pk}/payouts/{payout.pk}/correction/', correction_payload,
        )
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=details')
        adjustment = AgentPayout.objects.get(kind='adjustment')
        self.assertEqual(adjustment.net_payout_cents, to_cents('-25'))
        self.assertEqual(adjustment.adjusts, payout)
        self.assertEqual(adjustment.reason if hasattr(adjustment, 'reason') else adjustment.notes,
                         'Overpaid transfer fee correction')
        self.assertEqual(adjustment.created_by, self.admin)
        payout.refresh_from_db()
        self.assertEqual(payout.net_payout_cents, to_cents('9082.50'))
        self.assertTrue(AuditLog.objects.filter(action='Agent payout correction recorded').exists())
        response = self.admin_client.post(
            f'/files/{self.file.pk}/payouts/{payout.pk}/correction/', correction_payload,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(AgentPayout.objects.filter(kind='adjustment').count(), 1)
        self.assertEqual(AgentPayout.objects.filter(kind='payout').count(), 1)


class TrustReportConsistencyTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('trust.report@cbelite.ca', 'Trust', 'Agent')
        self.client.force_login(self.admin)
        self.detail_client = Client()

    def _deposit(self, file, amount, deposited, **extra):
        return TrustDeposit.objects.create(
            file=file, amount_cents=to_cents(amount), date_deposited=deposited,
            **extra,
        )

    def test_ledger_and_trial_balance_agree_for_cancelled_void_reversed_and_backdated(self):
        active_file = create_file(
            self.agent, '150 Trust Active Road', representation='seller',
        )
        self._deposit(active_file, '10000', date(2026, 1, 10))
        payout = TrustPayout.objects.create(
            file=active_file, payment_type='other', amount_cents=to_cents('2000'),
            date_paid=date(2026, 1, 20), paid_to='Payee',
        )
        # Reverse a payout with an audited credit (posted history preserved).
        TrustDeposit.objects.create(
            file=active_file, amount_cents=to_cents('2000'),
            date_deposited=date(2026, 1, 25), reverses_payout=payout,
            notes='Reversed payout', is_opening=False,
        )

        cancelled_file = create_file(
            self.agent, '151 Trust Cancelled Road', representation='seller',
            status='cancelled',
        )
        self._deposit(cancelled_file, '5000', date(2026, 2, 5))

        # A backdated entry creates an earlier running balance without changing
        # the final total; void files stay excluded from both reports.
        backdated_file = create_file(
            self.agent, '152 Trust Backdated Road', representation='seller',
        )
        self._deposit(backdated_file, '1000', date(2026, 2, 10))
        self._deposit(backdated_file, '500', date(2026, 1, 5))
        void_file = create_file(
            self.agent, '153 Trust Void Road', representation='seller', status='void',
        )
        self._deposit(void_file, '9999', date(2026, 2, 12))

        # Trial balance as of 2026-02-28 includes the cancelled file, excludes void,
        # and equals the sum of its displayed individual rows.
        tb = trust_ledger_trial_balance(as_of=date(2026, 2, 28))
        balances = {row['file'].pk: row['balance_cents'] for row in tb['rows']}
        self.assertEqual(balances.get(active_file.pk), to_cents('10000'))
        self.assertEqual(balances.get(cancelled_file.pk), to_cents('5000'))
        self.assertEqual(balances.get(backdated_file.pk), to_cents('1500'))
        self.assertNotIn(void_file.pk, balances)
        self.assertEqual(tb['displayed_total_cents'], to_cents('16500'))
        self.assertEqual(
            tb['displayed_total_cents'],
            sum(row['balance_cents'] for row in tb['rows']),
        )
        self.assertEqual(tb['all_total_cents'], to_cents('16500'))

        # A date-filtered ledger includes dormant opening balances (active file
        # had no February activity) and matches the Trial Balance closing total.
        ledger = trust_account_report(
            date_from=date(2026, 2, 1), date_to=date(2026, 2, 28),
        )
        ledger_groups = {group['file'].pk: group for group in ledger['groups']}
        self.assertIn(active_file.pk, ledger_groups)
        self.assertTrue(ledger_groups[active_file.pk]['carried_forward_only'])
        self.assertEqual(ledger_groups[active_file.pk]['rows'], [])
        self.assertEqual(ledger_groups[active_file.pk]['opening_cents'], to_cents('10000'))
        self.assertEqual(ledger_groups[active_file.pk]['closing_cents'], to_cents('10000'))
        self.assertIn(cancelled_file.pk, ledger_groups)
        self.assertIn(backdated_file.pk, ledger_groups)
        self.assertNotIn(void_file.pk, ledger_groups)
        self.assertEqual(ledger['closing_total_cents'], tb['all_total_cents'])
        self.assertEqual(ledger['total_balance_cents'], tb['all_total_cents'])
        self.assertEqual(ledger['closing_total_cents'], to_cents('16500'))

        # The printed ledger page shows carried-forward opening balances too.
        page = self.client.get(
            '/reports/trust-account/?date_from=2026-02-01&date_to=2026-02-28',
        )
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'opening balance carried forward')

        # Reports remain administrator-only.
        self.detail_client.force_login(self.agent.user)
        self.assertRedirects(
            self.detail_client.get('/reports/trust-account/'),
            '/', fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.detail_client.get('/reports/trial-balance/?as_of=2026-02-28'),
            '/', fetch_redirect_response=False,
        )

    def test_nsf_reversal_debit_is_reflected_in_reports_and_negative_flagged(self):
        file = create_file(self.agent, '154 Trust NSF Road', representation='seller')
        deposit = self._deposit(file, '5000', date(2026, 3, 1))
        TrustPayout.objects.create(
            file=file, payment_type='nsf_reversal', amount_cents=to_cents('5000'),
            date_paid=date(2026, 3, 5), paid_to='Returned deposit',
            reverses_deposit=deposit, notes='NSF reversal',
        )
        rows = trust_transactions(file)
        self.assertEqual(rows[0]['balance_cents'], to_cents('5000'))
        self.assertEqual(rows[-1]['balance_cents'], 0)
        as_of_before = trust_ledger_trial_balance(as_of=date(2026, 3, 4))
        self.assertEqual(
            next(r for r in as_of_before['rows'] if r['file'].pk == file.pk)['balance_cents'],
            to_cents('5000'),
        )
        as_of_after = trust_ledger_trial_balance(
            as_of=date(2026, 3, 5), include_zero=True,
        )
        row_after = next(r for r in as_of_after['rows'] if r['file'].pk == file.pk)
        self.assertEqual(row_after['balance_cents'], 0)
        all_rows = trust_ledger_trial_balance(
            as_of=date(2026, 3, 5), include_zero=True,
        )
        zero_row = next(r for r in all_rows['rows'] if r['file'].pk == file.pk)
        self.assertEqual(zero_row['balance_cents'], 0)
        ledger = trust_account_report(
            date_from=date(2026, 3, 1), date_to=date(2026, 3, 5),
        )
        group = next(g for g in ledger['groups'] if g['file'].pk == file.pk)
        self.assertEqual(group['opening_cents'], 0)
        self.assertEqual(group['closing_cents'], 0)
        self.assertEqual(len(group['rows']), 2)
        self.assertEqual(
            trust_ledger_trial_balance(
                as_of=date(2026, 3, 5), include_zero=True,
            )['all_total_cents'],
            0,
        )


class CompletionWorkflowTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('complete.agent@cbelite.ca', 'Complete', 'Agent')
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        self.agent_client = Client()
        self.agent_client.force_login(self.agent.user)
        self.today = timezone.localdate()
        self.file = create_file(
            self.agent, '160 Completion Road', representation='seller',
            status='active', review_status='approved', created_by=self.agent.user,
            sale_price_cents=to_cents('400000'),
            possession_date=date(2026, 11, 10), close_date=date(2026, 11, 20),
            pending_date=date(2026, 11, 1),
        )
        sync_file_assignments(
            self.file, buyer_agents=[], seller_agents=[self.agent], actor=None,
        )
        make_billing_side(self.file, 'seller', '10000')

    def test_completion_blockers_done_lock_reopen_and_audit(self):
        blockers = file_completion_blockers(self.file)
        self.assertTrue(any('payout Push' in b for b in blockers))
        self.assertTrue(any('trust commission settlement' in b.lower() for b in blockers))
        with self.assertRaisesRegex(ValueError, 'trust commission settlement'):
            push_file_payout_with_preview(
                self.file, actor=self.admin, payout_date=date(2026, 12, 10),
                confirmed=True,
            )

        # Complete the trust-to-chequing collection, then pay the agent.
        settle_trust_commission(
            self.file, self.admin, to_cents('10500'),
            date(2026, 11, 25), date(2026, 11, 26),
        )
        push_file_payout_with_preview(
            self.file, actor=self.admin, payout_date=date(2026, 12, 10),
            confirmed=True,
        )
        blockers = file_completion_blockers(self.file)
        self.assertFalse(any('office collection proof' in b.lower() for b in blockers))
        # An unresolved correction request also blocks completion.
        unresolved = FileReviewComment.objects.create(
            file=self.file, author=self.admin, body='Resolve this',
            is_correction_request=True, is_resolved=False,
        )
        blockers = file_completion_blockers(self.file)
        self.assertTrue(any('correction requests' in b.lower() for b in blockers))

        # Agent cannot complete the file.
        agent_blocked = self.agent_client.post(f'/files/{self.file.pk}/complete/')
        self.assertRedirects(agent_blocked, '/admin-login/', fetch_redirect_response=False)
        self.file.refresh_from_db()
        self.assertIsNone(self.file.completed_at)
        self.assertIsNone(self.file.completed_by)

        # Admin Done is rejected while the correction blocker remains.
        blocked = self.admin_client.post(f'/files/{self.file.pk}/complete/')
        self.assertEqual(blocked.status_code, 302)
        self.file.refresh_from_db()
        self.assertIsNone(self.file.completed_at)
        self.assertFalse(AuditLog.objects.filter(action='File completed').exists())

        unresolved.is_resolved = True
        unresolved.resolved_at = timezone.now()
        unresolved.resolved_by = self.admin
        unresolved.save(update_fields=['is_resolved', 'resolved_at', 'resolved_by'])
        record_non_trust_receipt(
            self.file, amount_cents=to_cents('500'),
            received_on=date(2026, 12, 9), source='buyer_commission',
            reference='DEP-500', actor=self.admin,
        )
        # A zero balance is not enough until the bank clears the transfer.
        self.assertTrue(any('bank clearance' in b for b in file_completion_blockers(self.file)))
        billing = self.admin_client.get(f'/files/{self.file.pk}/?tab=billing')
        self.assertFalse(billing.context['ready_to_close'])
        self.admin_client.post(f'/files/{self.file.pk}/complete/')
        self.file.refresh_from_db()
        self.assertIsNone(self.file.completed_at)
        payout = self.file.trust_payouts.get()
        self.admin_client.post(reverse('trust_payout_clear', args=[self.file.pk, payout.pk]),
                               {'cleared_date': '2026-11-26'})
        self.assertEqual(file_completion_blockers(self.file), [])
        response = self.admin_client.post(f'/files/{self.file.pk}/complete/')
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=details')
        self.file.refresh_from_db()
        self.assertTrue(self.file.is_completed)
        self.assertEqual(self.file.completed_by, self.admin)
        self.assertIsNotNone(self.file.completed_at)
        completed_at = self.file.completed_at
        self.assertTrue(AuditLog.objects.filter(action='File completed').exists())
        self.assertContains(
            self.admin_client.get(f'/files/{self.file.pk}/?tab=details'),
            'Completed / 100%',
        )
        agent_detail = self.agent_client.get(f'/my-files/{self.file.pk}/')
        self.assertContains(agent_detail, 'Completed / 100%')

        # Repeated complete is idempotent.
        again = self.admin_client.post(f'/files/{self.file.pk}/complete/')
        self.assertEqual(again.status_code, 302)
        self.file.refresh_from_db()
        self.assertEqual(self.file.completed_at, completed_at)

        # Completed files are locked against ordinary edits, billing, conditions,
        # void/cancel and agent mutations.
        for client, url, payload in (
            (self.admin_client, f'/files/{self.file.pk}/edit/', file_form_payload(
                self.agent, address='Changed Completion Road', representation='seller',
            )),
            (self.admin_client, f'/files/{self.file.pk}/details/', {
                'sale_price': '400000', 'list_price': '', 'expected_agent_payout': '',
                'pending_date': '', 'close_date': '', 'payout_date': '',
                'billing_pushed_on': '', 'comments': 'Changed',
                'commission_note': 'Changed',
            }),
            (self.admin_client, f'/files/{self.file.pk}/conditions/add/', {
                'condition_type': 'lawyer', 'custom_label': '',
                'deadline': self.today.isoformat(), 'notes': '',
            }),
            (self.admin_client, f'/files/{self.file.pk}/void/', {'reason': 'Try void'}),
            (self.admin_client, f'/files/{self.file.pk}/cancel/', {'reason': 'Try cancel'}),
            (self.agent_client, f'/my-files/{self.file.pk}/edit/', file_form_payload(
                self.agent, address='Agent Changed Road', representation='seller',
            )),
            (self.agent_client, f'/my-files/{self.file.pk}/delete/', {}),
        ):
            response = client.post(url, payload)
            self.assertEqual(response.status_code, 302)
        self.file.refresh_from_db()
        self.assertEqual(self.file.address, '160 Completion Road')
        self.assertEqual(self.file.status, 'active')
        self.assertEqual(self.file.comments, '')
        self.assertTrue(self.file.is_completed)
        self.assertRedirects(
            self.admin_client.get(f'/files/{self.file.pk}/billing/edit/'),
            f'/files/{self.file.pk}/?tab=details',
        )
        self.assertRedirects(
            self.agent_client.get(f'/my-files/{self.file.pk}/edit/'),
            f'/my-files/{self.file.pk}/',
        )
        self.assertEqual(TrustDeposit.objects.filter(file=self.file).count(), 1)
        self.assertEqual(TrustPayout.objects.filter(file=self.file).count(), 1)

        # Reopening requires a reason, is audited, and restores authorized edits.
        missing_reason = self.admin_client.post(
            f'/files/{self.file.pk}/reopen-completion/', {'reason': '  '},
        )
        self.assertEqual(missing_reason.status_code, 302)
        self.file.refresh_from_db()
        self.assertTrue(self.file.is_completed)
        response = self.admin_client.post(
            f'/files/{self.file.pk}/reopen-completion/',
            {'reason': 'Commission correction approved'},
        )
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=details')
        self.file.refresh_from_db()
        self.assertFalse(self.file.is_completed)
        self.assertIsNone(self.file.completed_at)
        self.assertIsNone(self.file.completed_by)
        audit = AuditLog.objects.get(action='File completion reopened')
        self.assertIn('Commission correction approved', audit.summary)

    def test_legacy_uncleared_credits_have_clearance_controls_and_reversals_are_excluded(self):
        from transactions.operations import pending_bank_clearance

        day = self.today
        deposit = self.file.trust_deposits.create(amount_cents=500, date_deposited=day, payer='Example')
        balance = self.file.trust_balance_payments.create(amount_cents=200, date_deposited=day)
        self.file.trust_deposits.create(amount_cents=100, date_deposited=day, is_void=True)
        self.file.trust_deposits.create(amount_cents=100)
        reversed_credit = self.file.trust_deposits.create(amount_cents=300, date_deposited=day)
        self.file.trust_payouts.create(payment_type='correction_reversal', date_paid=day,
                                       amount_cents=300, reverses_deposit=reversed_credit)
        self.assertEqual(pending_bank_clearance(self.file), [('deposit', deposit), ('balance', balance)])
        page = self.admin_client.get(f'/files/{self.file.pk}/?tab=billing')
        for kind, row in [('deposit', deposit), ('balance', balance)]:
            url = reverse(f'trust_{kind}_clear', args=[self.file.pk, row.pk])
            self.assertContains(page, url)
            self.assertEqual(self.admin_client.post(url, {'cleared_date': day}).status_code, 302)
        self.assertEqual(pending_bank_clearance(self.file), [])

    def test_nonzero_trust_balance_blocks_completion_without_leaking_amount(self):
        TrustDeposit.objects.create(
            file=self.file, amount_cents=to_cents('1234.56'),
            date_deposited=date(2026, 11, 1),
        )
        with self.assertRaisesRegex(ValueError, 'trust commission settlement'):
            push_file_payout_with_preview(
                self.file, actor=self.admin, payout_date=date(2026, 12, 10),
                confirmed=True,
            )
        record_non_trust_receipt(
            self.file, amount_cents=to_cents('500'),
            received_on=date(2026, 12, 9), source='buyer_commission', actor=self.admin,
        )
        blockers = file_completion_blockers(self.file)
        self.assertTrue(any('Trust balance' in b for b in blockers))
        self.assertFalse(any('1,234.56' in b for b in blockers))
        # Agent detail page never contains the trust amount or blocker reasons.
        agent_detail = self.agent_client.get(f'/my-files/{self.file.pk}/')
        self.assertNotContains(agent_detail, '$1,234.56')
        self.assertNotContains(agent_detail, 'Trust balance')
