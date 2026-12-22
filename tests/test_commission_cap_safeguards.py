"""Focused regression tests for commission cap financial safeguards (Groups A–E)."""
import io
import threading
import time as time_module
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from agents.cap_engine import (
    CapLedgerEntry, CapObligation, CapObligationSettlement, CapPlanPeriod,
    CapPayoutReceipt, change_plan, create_cap_obligation, create_plan_period,
    get_deal_share, import_opening_cap_balance, preview_cap_period_reconciliation,
    reconcile_legacy_cap_records, record_cap_obligation_settlement,
)
from agents.models import (
    AgentCommissionRecord, CapContribution, CapDealOverride, FileCapPosting,
    CommissionPlanHistory, LegacyCapReconciliation,
)
from agents.reconciliation import (
    BILLING_RECONCILE_MESSAGE, PAYOUT_MISMATCH_MESSAGE, commission_reconciliation,
)
from accounts.models import User
from billing.models import BillingSide, FileMonthlyDueDeduction
from billing.reporting import agent_gst_report, agent_period_report
from billing.services import office_breakdown_summary, save_cap_deal_override
from contacts.models import Contact, FileContact
from core.models import AuditLog, BusinessConfig
from core.money import to_cents
from tests.helpers import (
    create_admin, create_agent, create_file, ensure_broker_payout_approval,
    make_policies,
)
from tests.test_client_financial_workflow import (
    make_billing_side, settle_trust_commission,
)
from tests.test_commission_cap_spec import CapSpecBase, push_with_preview
from transactions.models import (
    AgentPayout, FileAgentAllocation, NonTrustReceipt, TransactionFile,
    TrustDeposit, TrustFileProfile, TrustPayout,
)
from transactions.operations import (
    PreviewConfirmationError, _issue_preview_token, payout_push_preview,
    push_file_payout as _service_push_file_payout, save_agent_allocation,
    sync_file_assignments, verify_preview_confirmation,
)
from transactions.services import (
    commission_payout_summary, recalculate_commission_payout,
    trust_current_balance_cents,
)
from transactions.trust_workflow import (
    post_trust_deposit, post_trust_payout, record_non_trust_receipt,
    reverse_payout as reverse_trust_payout,
)


def record_buyer_receipt(file, amount, when, reference='BUYER-COM', actor=None):
    return record_non_trust_receipt(
        file, source='buyer_commission', amount_cents=to_cents(amount),
        received_on=when, payer='Listing Brokerage', method='e_transfer',
        reference=reference, actor=actor,
    )


def push_file_payout(file, **kwargs):
    """Safeguard fixtures approve current figures before exercising Push."""
    ensure_broker_payout_approval(file, actor=kwargs.get('actor'))
    return _service_push_file_payout(file, **kwargs)


class SafeguardBase(CapSpecBase):
    """Shared fixtures for the safeguard regression groups."""

    def _buyer_file(self, *, commission='1000', address='Safeguard Buyer Road',
                    condition_date=date(2025, 3, 1), agent=None, receipt=True,
                    receipt_amount=None, receipt_date=date(2025, 3, 2)):
        agent = agent or self.agent
        file = create_file(
            agent, address, representation='buyer', status='active',
            review_status='approved', condition_removal_date=condition_date,
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(file, 'buyer', commission, agent=agent)
        if receipt:
            total = BillingSide.objects.get(file=file, side='buyer').total_cents
            amount = receipt_amount
            if amount is None:
                amount = f'{Decimal(total) / Decimal("100"):.2f}'
            record_buyer_receipt(
                file, amount, receipt_date,
                reference=f'BUY-{file.pk}', actor=self.admin,
            )
        return file

    def _seller_file(self, *, commission='1000', address='Safeguard Seller Road',
                     condition_date=date(2025, 3, 1), settle=True,
                     settle_amount=None, agent=None, deposit_date=date(2025, 1, 5),
                     transfer_date=date(2025, 1, 6)):
        agent = agent or self.agent
        file = create_file(
            agent, address, representation='seller', status='active',
            review_status='approved', condition_removal_date=condition_date,
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(file, 'seller', commission, agent=agent)
        if settle:
            total = BillingSide.objects.get(file=file, side='seller').total_cents
            amount_cents = to_cents(settle_amount) if settle_amount else total
            settle_trust_commission(
                file, self.admin, amount_cents, deposit_date, transfer_date,
            )
        return file

    def _valid_preview(self, file, actor=None):
        actor = actor or self.admin
        preview = payout_push_preview(file, actor=actor)
        return preview

    def _assert_no_payout_side_effects(self, file, before=None):
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())
        self.assertFalse(CapLedgerEntry.objects.filter(deal=file).exists())
        self.assertFalse(CapPayoutReceipt.objects.filter(file=file).exists())
        self.assertFalse(CapObligation.objects.filter(origin_file=file).exists())
        file.refresh_from_db()
        self.assertIsNone(file.payout_date)
        self.assertFalse(file.is_completed)


class GroupACollectionValidationTests(SafeguardBase):
    def test_a1_actual_increase_above_collection_blocks_payout(self):
        file = self._seller_file(
            commission='1000', address='A1 Override Road',
            condition_date=date(2025, 1, 10),
        )
        self.assertEqual(
            BillingSide.objects.get(file=file, side='seller').total_cents,
            to_cents('1050'),
        )
        save_cap_deal_override(
            file, self.agent, actual_commission_cents=to_cents('10000'),
            note='Administrator actual override', actor=self.admin,
        )
        preview = self._valid_preview(file)
        recon = preview['reconciliation']
        self.assertEqual(recon['saved_billing_commission_cents'], to_cents('1000'))
        self.assertEqual(recon['effective_commission_cents'], to_cents('10000'))
        self.assertEqual(recon['effective_gst_cents'], to_cents('500'))
        self.assertEqual(recon['required_collection_cents'], to_cents('10500'))
        self.assertEqual(recon['confirmed_collection_cents'], to_cents('1050'))
        self.assertEqual(recon['outstanding_collection_cents'], to_cents('9450'))
        self.assertFalse(preview['can_push'])
        self.assertIn(PAYOUT_MISMATCH_MESSAGE, preview['blockers'])
        row = preview['rows'][0]
        self.assertEqual(row['gross_before_gst_cents'], to_cents('10000'))
        self.assertEqual(row['gst_cents'], to_cents('500'))
        self.assertEqual(row['cap_deduction_before_gst_cents'], to_cents('1000'))
        self.assertEqual(row['cap_deduction_gst_cents'], to_cents('50'))
        self.assertEqual(row['net_payout_cents'], to_cents('9450'))
        trust_before = {
            'deposits': TrustDeposit.objects.filter(file=file).count(),
            'payouts': TrustPayout.objects.filter(file=file).count(),
            'balance': trust_current_balance_cents(file),
        }
        with self.assertRaisesRegex(ValueError, 'actual commission exceeds the confirmed commission collection'):
            push_file_payout(
                file, actor=self.admin, payout_date=date(2025, 2, 1),
                payment_method='e_transfer', reference='A1-ATTEMPT',
                confirmed=True, preview_token=preview['preview_token'],
            )
        self._assert_no_payout_side_effects(file)
        self.assertEqual(trust_before, {
            'deposits': TrustDeposit.objects.filter(file=file).count(),
            'payouts': TrustPayout.objects.filter(file=file).count(),
            'balance': trust_current_balance_cents(file),
        })

    def test_a2_reconcile_billing_and_additional_collection_allows_exact_settlement(self):
        file = self._seller_file(
            commission='1000', address='A2 Reconciled Road',
            condition_date=date(2025, 1, 10),
            deposit_date=date(2025, 1, 3), transfer_date=date(2025, 1, 4),
        )
        save_cap_deal_override(
            file, self.agent, actual_commission_cents=to_cents('10000'),
            note='Actual commission confirmed', actor=self.admin,
        )
        blocked = self._valid_preview(file)
        self.assertFalse(blocked['can_push'])
        self.assertEqual(
            blocked['reconciliation']['outstanding_collection_cents'],
            to_cents('9450'),
        )
        # 1) Reconcile Billing through the authorized Billing edit workflow.
        response = self.client.post(f'/files/{file.pk}/billing/edit/', {
            'buyer-commission_mode': '$', 'buyer-entered_value': '0',
            'buyer-brokerage_contact': '', 'buyer-percentage_base': '',
            'seller-commission_mode': '$', 'seller-entered_value': '10000.00',
            'seller-brokerage_contact': '', 'seller-percentage_base': '',
        })
        self.assertEqual(response.status_code, 302)
        side = BillingSide.objects.get(file=file, side='seller')
        self.assertEqual(side.commission_amount_cents, to_cents('10000'))
        self.assertEqual(side.gst_cents, to_cents('500'))
        self.assertEqual(side.total_cents, to_cents('10500'))
        # Trust settlement is now stale; record genuinely received additional
        # funds and recalculate through the established Trust workflow.
        summary = commission_payout_summary(file)
        self.assertTrue(summary['stale_reason'])
        post_trust_deposit(
            file, amount_cents=to_cents('9450'),
            date_received=date(2025, 1, 7), date_deposited=date(2025, 1, 7),
            date_cleared=date(2025, 1, 7), payer='Additional Commission Depositor',
            method='cheque', reference='A2-ADD-DEP', actor=self.admin,
        )
        recalculate_commission_payout(file, actor=self.admin)
        post_trust_payout(
            file, payment_type='brokerage_account', amount_cents=to_cents('9450'),
            date_paid=date(2025, 1, 8), paid_to='CB Elite Chequing',
            method='cheque', reference='A2-ADD-TRF', actor=self.admin,
        )
        preview = self._valid_preview(file)
        self.assertFalse(preview['reconciliation']['blockers'], preview['reconciliation']['blockers'])
        self.assertEqual(preview['reconciliation']['required_collection_cents'], to_cents('10500'))
        self.assertEqual(preview['reconciliation']['confirmed_collection_cents'], to_cents('10500'))
        self.assertEqual(preview['reconciliation']['outstanding_collection_cents'], 0)
        self.assertTrue(preview['can_push'], preview['blockers'])
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            payment_method='e_transfer', reference='A2-PAY',
            confirmed=True, preview_token=preview['preview_token'],
        )
        self.assertFalse(result['already_posted'])
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        payout = result['rows'][0]
        self.assertEqual(payout.gross_commission_cents, to_cents('10000'))
        self.assertEqual(payout.gst_cents, to_cents('500'))
        self.assertEqual(payout.total_commission_cents, to_cents('10500'))
        self.assertEqual(payout.office_split_cents, to_cents('1050'))
        self.assertEqual(payout.net_payout_cents, to_cents('9450'))
        receipt = result['receipts'][0]
        self.assertEqual(receipt.deduction_before_gst_cents, to_cents('1000'))
        self.assertEqual(receipt.deduction_gst_cents, to_cents('50'))
        self.assertEqual(receipt.net_payout_cents, to_cents('9450'))
        self.assertEqual(CapLedgerEntry.objects.filter(settling_payout=payout).count(), 1)
        self.assertEqual(CapPayoutReceipt.objects.filter(file=file).count(), 1)

    def test_a3_actual_decrease_identifies_difference_and_uses_lower_basis(self):
        file = self._seller_file(
            commission='10000', address='A3 Reduction Road',
            condition_date=date(2025, 1, 10),
        )
        save_cap_deal_override(
            file, self.agent, actual_commission_cents=to_cents('8000'),
            note='Reduced actual commission', actor=self.admin,
        )
        preview = self._valid_preview(file)
        recon = preview['reconciliation']
        self.assertEqual(recon['saved_billing_total_cents'], to_cents('10500'))
        self.assertEqual(recon['effective_total_cents'], to_cents('8400'))
        self.assertEqual(recon['billing_difference_cents'], to_cents('-2100'))
        self.assertEqual(recon['overcollection_cents'], to_cents('2100'))
        self.assertEqual(recon['outstanding_collection_cents'], 0)
        self.assertEqual(recon['status_label'], 'Reconciliation required')
        self.assertTrue(any('2,100.00' in item for item in recon['warnings']))
        # No automatic refund, credit or brokerage-income reclassification.
        self.assertFalse(CapObligation.objects.filter(origin_file=file).exists())
        self.assertFalse(TrustPayout.objects.filter(file=file, payment_type__in=['seller_lawyer', 'deposit_refund']).exists())
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        payout = result['rows'][0]
        receipt = result['receipts'][0]
        # Effective lower actual: 8000 + 400 GST; 10% office 800 + 40 GST.
        self.assertEqual(payout.gross_commission_cents, to_cents('8000'))
        self.assertEqual(payout.gst_cents, to_cents('400'))
        self.assertEqual(payout.office_split_cents, to_cents('840'))
        self.assertEqual(payout.net_payout_cents, to_cents('7560'))
        self.assertEqual(receipt.credit_total_cents, 0)
        self.assertEqual(receipt.invoice_total_cents, 0)
        self.assertFalse(CapObligation.objects.filter(origin_file=file).exists())

    def test_a4_explicit_actual_zero_respected_with_fixed_fee_invoice(self):
        fixed_agent = create_agent(
            'safeguard.fixed@cbelite.ca', 'Fixed', 'Zero',
            plan='fixed', fixed_fee_cents=to_cents('399'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        create_plan_period(
            fixed_agent, plan='fixed', effective_from=date(2025, 1, 1),
            fixed_fee_cents=to_cents('399'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
            gst_rate=Decimal('0.0500'),
        )
        file = self._seller_file(
            agent=fixed_agent, commission='1000', address='A4 Zero Fixed Road',
            condition_date=date(2025, 1, 10),
        )
        save_cap_deal_override(
            file, fixed_agent, actual_commission_cents=0,
            note='Confirmed zero commission', actor=self.admin,
        )
        preview = self._valid_preview(file)
        row = preview['rows'][0]
        recon = preview['reconciliation']
        self.assertEqual(recon['effective_commission_cents'], 0)
        self.assertEqual(recon['effective_gst_cents'], 0)
        self.assertEqual(recon['required_collection_cents'], 0)
        self.assertEqual(row['gross_before_gst_cents'], 0)
        self.assertEqual(row['gst_cents'], 0)
        self.assertEqual(row['cap_settlement']['commission_source'], 'actual')
        # Fixed plan still charges its configured fee; commission zero is not
        # silently replaced by expected billing or treated as a free deal.
        self.assertEqual(row['cap_settlement']['normal_cents'], to_cents('399'))
        self.assertEqual(row['cap_deduction_before_gst_cents'], to_cents('399'))
        self.assertEqual(row['cap_deduction_gst_cents'], to_cents('19.95'))
        self.assertEqual(row['invoice_total_cents'], to_cents('418.95'))
        self.assertEqual(row['net_payout_cents'], 0)
        self.assertTrue(preview['can_push'], preview['blockers'])
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        receipt = result['receipts'][0]
        self.assertEqual(receipt.gross_commission_cents, 0)
        self.assertEqual(receipt.invoice_total_cents, to_cents('418.95'))
        self.assertEqual(receipt.net_payout_cents, 0)
        obligation = CapObligation.objects.get(origin_file=file, direction='receivable')
        self.assertEqual(obligation.principal_cents, to_cents('399'))
        self.assertEqual(obligation.gst_cents, to_cents('19.95'))
        self.assertEqual(obligation.total_cents, to_cents('418.95'))
        self.assertFalse(CapObligation.objects.filter(origin_file=file, direction='payable').exists())
        report = agent_period_report(fixed_agent, date(2025, 2, 1), date(2025, 2, 28))
        report_row = next(r for r in report['rows'] if r['file'] == file)
        self.assertEqual(report_row['gross_before_gst_cents'], 0)
        self.assertEqual(report_row['cap_invoice_total_cents'], to_cents('418.95'))

    def test_a5_multiple_agents_one_override_cannot_exceed_supported_basis_or_partially_pay(self):
        co_agent = create_agent(
            'safeguard.co@cbelite.ca', 'Co', 'Alloc',
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        create_plan_period(
            co_agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        file = create_file(
            self.agent, 'A5 Co-Agent Override Road', representation='buyer',
            status='active', review_status='approved',
            condition_removal_date=date(2025, 1, 10),
            sale_price_cents=to_cents('400000'),
        )
        sync_file_assignments(
            file, buyer_agents=[self.agent, co_agent], seller_agents=[], actor=None,
        )
        make_billing_side(file, 'buyer', '10000', agent=self.agent)
        save_agent_allocation(
            file, agent=self.agent, side='buyer', allocation_type='percentage',
            percentage=Decimal('60'), actor=self.admin,
        )
        save_agent_allocation(
            file, agent=co_agent, side='buyer', allocation_type='percentage',
            percentage=Decimal('40'), actor=self.admin,
        )
        record_buyer_receipt(
            file, '10500.00', date(2025, 1, 12),
            reference='A5-COM', actor=self.admin,
        )
        save_cap_deal_override(
            file, self.agent, actual_commission_cents=to_cents('12000'),
            note='One agent override increased', actor=self.admin,
        )
        preview = self._valid_preview(file)
        recon = preview['reconciliation']
        # Agent A effective 12000+600; agent B 4000+200 => total 16800 required.
        self.assertEqual(recon['effective_total_cents'], to_cents('16800'))
        self.assertEqual(recon['required_collection_cents'], to_cents('16800'))
        self.assertEqual(recon['confirmed_collection_cents'], to_cents('10500'))
        self.assertEqual(recon['outstanding_collection_cents'], to_cents('6300'))
        self.assertFalse(preview['can_push'])
        self.assertIn(PAYOUT_MISMATCH_MESSAGE, preview['blockers'])
        with self.assertRaises(ValueError):
            push_file_payout(
                file, actor=self.admin, payout_date=date(2025, 2, 1),
                confirmed=True, preview_token=preview['preview_token'],
            )
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())
        self.assertFalse(CapLedgerEntry.objects.filter(deal=file).exists())
        self.assertFalse(CapPayoutReceipt.objects.filter(file=file).exists())

    def test_a6_dual_same_agent_collection_and_cap_charged_once(self):
        file = create_file(
            self.agent, 'A6 Same Agent Dual Road', representation='dual',
            dual_agent_mode='same', status='active', review_status='approved',
            condition_removal_date=date(2025, 1, 10),
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(file, 'buyer', '1000', agent=self.agent)
        make_billing_side(file, 'seller', '500', agent=self.agent)
        settle_trust_commission(
            file, self.admin, to_cents('1575'), date(2025, 1, 2), date(2025, 1, 3),
        )
        preview = self._valid_preview(file)
        recon = preview['reconciliation']
        self.assertEqual(recon['required_collection_cents'], to_cents('1575'))
        self.assertEqual(recon['confirmed_collection_cents'], to_cents('1575'))
        self.assertEqual(recon['outstanding_collection_cents'], 0)
        self.assertEqual(len(preview['rows']), 1)
        self.assertTrue(preview['can_push'], preview['blockers'])
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        self.assertEqual(len(result['rows']), 1)
        self.assertEqual(len(result['receipts']), 1)
        payout = result['rows'][0]
        self.assertEqual(payout.gross_commission_cents, to_cents('1500'))
        self.assertEqual(payout.gst_cents, to_cents('75'))
        self.assertEqual(payout.office_split_cents, to_cents('157.50'))
        self.assertEqual(CapLedgerEntry.objects.filter(deal=file).count(), 1)
        self.assertEqual(
            sum(e.amount_cents for e in CapLedgerEntry.objects.filter(deal=file)),
            to_cents('150'),
        )

    def test_a7_collection_reversed_after_preview_blocks_and_invalidates(self):
        file = self._seller_file(
            commission='1000', address='A7 Reversal Road',
            condition_date=date(2025, 1, 10),
        )
        preview = self._valid_preview(file)
        self.assertTrue(preview['can_push'], preview['blockers'])
        old_fingerprint = preview['preview_fingerprint']
        transfer = TrustPayout.objects.get(file=file, payment_type='brokerage_account')
        reverse_trust_payout(
            transfer, reversal_date=date(2025, 1, 9), actor=self.admin,
            reason='Transfer returned by bank',
        )
        fresh = self._valid_preview(file)
        self.assertNotEqual(fresh['preview_fingerprint'], old_fingerprint)
        with self.assertRaises(PreviewConfirmationError) as ctx:
            verify_preview_confirmation(
                fresh, preview['preview_token'], actor=self.admin, transaction_file=file,
            )
        self.assertEqual(ctx.exception.code, 'stale')
        self.assertIn('changed since your last review', str(ctx.exception))
        self.assertEqual(fresh['reconciliation']['confirmed_collection_cents'], 0)
        self.assertEqual(fresh['reconciliation']['outstanding_collection_cents'], to_cents('1050'))
        self.assertFalse(fresh['can_push'])
        self.assertIn(PAYOUT_MISMATCH_MESSAGE, fresh['blockers'])
        with self.assertRaises(ValueError):
            push_file_payout(
                file, actor=self.admin, payout_date=date(2025, 2, 1),
                confirmed=True, preview_token=preview['preview_token'],
            )
        self._assert_no_payout_side_effects(file)

    def test_a8_historical_credit_increases_net_payout_and_is_applied_once(self):
        config = BusinessConfig.get_singleton()
        config.cap_collection_policy_enabled = True
        config.save(update_fields=['cap_collection_policy_enabled'])
        origin = self._buyer_file(
            commission='1000', address='A8 Credit Origin Road',
            condition_date=date(2025, 1, 5), receipt=True,
            receipt_date=date(2025, 1, 6),
        )
        credit, _ = create_cap_obligation(
            self.agent, origin_file=origin,
            cap_period_start=self.period.effective_from,
            cap_period_end=self.period.effective_to,
            direction='payable', principal_cents=to_cents('500'),
            gst_cents=to_cents('25'), origin_date=date(2025, 1, 10),
            reason='Historical cap credit', reference='A8-CREDIT',
            idempotency_key='a8-credit', actor=self.admin,
        )
        current = self._buyer_file(
            commission='1000', address='A8 Credit Current Road',
            condition_date=date(2025, 3, 1), receipt=True,
            receipt_date=date(2025, 3, 2),
        )
        preview = self._valid_preview(current)
        self.assertFalse(preview['reconciliation']['blockers'], preview['reconciliation']['blockers'])
        self.assertEqual(preview['reconciliation']['required_collection_cents'], to_cents('1050'))
        self.assertEqual(preview['reconciliation']['confirmed_collection_cents'], to_cents('1050'))
        cap = preview['rows'][0]['cap_settlement']
        self.assertEqual(cap['deduction_before_gst_cents'], to_cents('100'))
        self.assertEqual(cap['deduction_gst_cents'], to_cents('5'))
        self.assertEqual(len(cap['obligation_applications']), 1)
        self.assertEqual(cap['obligation_applications'][0]['amount_cents'], to_cents('525'))
        self.assertEqual(preview['rows'][0]['net_payout_cents'], to_cents('1470'))
        result = push_file_payout(
            current, actor=self.admin, payout_date=date(2025, 4, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        payout = result['rows'][0]
        self.assertEqual(payout.net_payout_cents, to_cents('1470'))
        credit.refresh_from_db()
        self.assertEqual(credit.remaining_cents, 0)
        self.assertEqual(credit.settlements.count(), 1)
        self.assertEqual(credit.settlements.get().amount_cents, to_cents('525'))
        # Replay applies nothing again.
        replay = push_file_payout(
            current, actor=self.admin, payout_date=date(2025, 4, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        self.assertTrue(replay['already_posted'])
        self.assertEqual(AgentPayout.objects.filter(file=current).count(), 1)
        self.assertEqual(credit.settlements.count(), 1)
        self.assertEqual(
            sum(s.amount_cents for s in CapObligationSettlement.objects.filter(payout=payout)),
            to_cents('525'),
        )


class GroupBPreviewConfirmationTests(SafeguardBase):
    def _eligible_seller(self, address='B Preview Road', commission='1000'):
        return self._seller_file(
            commission=commission, address=address,
            condition_date=date(2025, 1, 10),
            deposit_date=date(2025, 1, 5), transfer_date=date(2025, 1, 6),
        )

    def _post(self, file, token=None, *, include_token=True, **overrides):
        payload = {
            'payout_date': '2025-02-01',
            'payment_method': 'e_transfer',
            'reference': 'B-PAY',
            'notes': 'Safeguard confirmation',
            'confirm': 'on',
        }
        if include_token:
            payload['preview_token'] = token if token is not None else (
                payout_push_preview(file, actor=self.admin)['preview_token']
            )
        payload.update(overrides)
        ensure_broker_payout_approval(file, actor=self.admin)
        return self.client.post(f'/files/{file.pk}/payout-push/', payload)

    def test_b1_direct_post_without_opening_preview_rejected(self):
        file = self._eligible_seller('B1 Direct Post Road')
        response = self._post(file, include_token=False)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'preview confirmation is required', status_code=200)
        self._assert_no_payout_side_effects(file)

    def test_b2_missing_token_rejected(self):
        file = self._eligible_seller('B2 Missing Token Road')
        page = self.client.get(f'/files/{file.pk}/payout-push/')
        self.assertEqual(page.status_code, 200)
        response = self._post(file, include_token=False)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'preview confirmation is required', status_code=200)
        self._assert_no_payout_side_effects(file)

    def test_b3_blank_token_rejected(self):
        file = self._eligible_seller('B3 Blank Token Road')
        self.client.get(f'/files/{file.pk}/payout-push/')
        response = self._post(file, token='   ')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'preview confirmation is required', status_code=200)
        self._assert_no_payout_side_effects(file)

    def test_b4_invalid_token_rejected(self):
        file = self._eligible_seller('B4 Invalid Token Road')
        self.client.get(f'/files/{file.pk}/payout-push/')
        response = self._post(file, token='not-a-valid-preview-confirmation')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'confirmation is invalid', status_code=200)
        self._assert_no_payout_side_effects(file)

    def test_b5_expired_token_rejected(self):
        file = self._eligible_seller('B5 Expired Token Road')
        preview = payout_push_preview(file, actor=self.admin)
        expired = _issue_preview_token(
            file, preview, actor=self.admin,
            issued_at=timezone.now() - timedelta(minutes=30),
            expires_in_seconds=900,
        )
        response = self._post(file, token=expired)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'expired', status_code=200)
        self._assert_no_payout_side_effects(file)

    def test_b6_preview_from_different_file_rejected(self):
        file_a = self._eligible_seller('B6 File A Road')
        file_b = self._eligible_seller('B6 File B Road')
        token_a = payout_push_preview(file_a, actor=self.admin)['preview_token']
        response = self._post(file_b, token=token_a)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'another transaction file', status_code=200)
        self._assert_no_payout_side_effects(file_b)
        self._assert_no_payout_side_effects(file_a)

    def test_b7_preview_from_another_administrator_rejected(self):
        other_admin = create_admin('safeguard.admin2@cbelite.ca', first='Other', last='Admin')
        file = self._eligible_seller('B7 Other Admin Road')
        token = payout_push_preview(file, actor=other_admin)['preview_token']
        # Current client is logged in as self.admin.
        response = self._post(file, token=token)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'another administrator', status_code=200)
        self._assert_no_payout_side_effects(file)

    def test_b8_valid_preview_and_confirmed_payout_creates_exactly_one(self):
        file = self._eligible_seller('B8 Valid Preview Road')
        page = self.client.get(f'/files/{file.pk}/payout-push/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Section A — Transaction information')
        self.assertContains(page, 'Section B — Collection verification')
        self.assertContains(page, 'Section C — Commission breakdown')
        self.assertContains(page, 'Section D — Confirmation')
        token = page.context['preview']['preview_token']
        response = self._post(file, token=token)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/payout-push/?recorded=1', response['Location'])
        receipt_page = self.client.get(f'/files/{file.pk}/payout-push/?recorded=1')
        self.assertContains(receipt_page, 'Successful payout receipt')
        payout = AgentPayout.objects.get(file=file, kind='payout')
        self.assertEqual(payout.payout_date, date(2025, 2, 1))
        self.assertEqual(payout.reference, 'B-PAY')
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        self.assertEqual(CapPayoutReceipt.objects.filter(file=file).count(), 1)
        self.assertEqual(CapLedgerEntry.objects.filter(deal=file, settling_payout=payout).count(), 1)

    def test_b9_identical_duplicate_confirmed_request_returns_original_receipt(self):
        file = self._eligible_seller('B9 Duplicate Replay Road')
        preview = payout_push_preview(file, actor=self.admin)
        token = preview['preview_token']
        first = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            payment_method='e_transfer', reference='B9-PAY', notes='First',
            confirmed=True, preview_token=token,
        )
        self.assertFalse(first['already_posted'])
        original_payout = first['rows'][0]
        original_receipt = first['receipts'][0]
        # Service replay (including a stale fingerprint token) returns original.
        replay = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            payment_method='e_transfer', reference='B9-PAY', notes='Retry',
            confirmed=True, preview_token=token,
        )
        self.assertTrue(replay['already_posted'])
        self.assertEqual(replay['rows'][0].pk, original_payout.pk)
        self.assertEqual(replay['receipts'][0].pk, original_receipt.pk)
        # View retry also returns original receipt without duplicate posting.
        response = self._post(
            file, token=token, reference='B9-PAY', notes='Retry',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        self.assertEqual(CapPayoutReceipt.objects.filter(file=file).count(), 1)
        self.assertEqual(CapLedgerEntry.objects.filter(deal=file).count(), 1)
        self.assertEqual(AuditLog.objects.filter(action='Agent payout pushed', object_id=str(file.pk)).count(), 1)

    def test_b10_different_date_method_or_reference_after_posting_rejected(self):
        file = self._eligible_seller('B10 Conflicting Request Road')
        preview = payout_push_preview(file, actor=self.admin)
        token = preview['preview_token']
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            payment_method='e_transfer', reference='B10-PAY',
            confirmed=True, preview_token=token,
        )
        original = result['rows'][0]
        # Different payout date: original preserved, no rewrite.
        response = self._post(
            file, token=token, payout_date='2025-02-02', reference='B10-PAY',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'another date', status_code=200)
        # Different method same date: rejected, not treated as identical retry.
        response = self._post(
            file, token=token, payment_method='cheque', reference='B10-PAY',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'different payment details', status_code=200)
        # Different reference same date: rejected.
        response = self._post(
            file, token=token, reference='B10-OTHER',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'different payment details', status_code=200)
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        payout = AgentPayout.objects.get(file=file, kind='payout')
        self.assertEqual(payout.pk, original.pk)
        self.assertEqual(payout.payout_date, date(2025, 2, 1))
        self.assertEqual(payout.reference, 'B10-PAY')
        self.assertEqual(payout.payment_method, 'e_transfer')

    def test_b12_failure_during_ledger_creation_rolls_back_and_token_remains_usable(self):
        file = self._eligible_seller('B12 Ledger Failure Road')
        preview = payout_push_preview(file, actor=self.admin)
        token = preview['preview_token']
        trust_before = {
            'deposits': TrustDeposit.objects.filter(file=file).count(),
            'payouts': TrustPayout.objects.filter(file=file).count(),
            'balance': trust_current_balance_cents(file),
        }
        with patch(
            'agents.cap_engine.post_cap_plan_entries',
            side_effect=RuntimeError('forced ledger failure'),
        ):
            with self.assertRaisesRegex(RuntimeError, 'forced ledger failure'):
                push_file_payout(
                    file, actor=self.admin, payout_date=date(2025, 2, 1),
                    payment_method='e_transfer', reference='B12-PAY',
                    confirmed=True, preview_token=token,
                )
        self._assert_no_payout_side_effects(file)
        self.assertEqual(trust_before, {
            'deposits': TrustDeposit.objects.filter(file=file).count(),
            'payouts': TrustPayout.objects.filter(file=file).count(),
            'balance': trust_current_balance_cents(file),
        })
        # Same confirmation token still works because the failed transaction did
        # not consume or commit the confirmation.
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            payment_method='e_transfer', reference='B12-PAY',
            confirmed=True, preview_token=token,
        )
        self.assertFalse(result['already_posted'])
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        self.assertEqual(CapPayoutReceipt.objects.filter(file=file).count(), 1)
        self.assertEqual(CapLedgerEntry.objects.filter(deal=file).count(), 1)


class GroupCPreviewInvalidationTests(SafeguardBase):
    def _file_for_c(self, address, *, commission='10000', condition_date=date(2025, 6, 1)):
        return self._seller_file(
            commission=commission, address=address, condition_date=condition_date,
            deposit_date=date(2025, 1, 5), transfer_date=date(2025, 1, 6),
        )

    def _assert_stale(self, old_preview, fresh_preview, file, expected_category=None):
        self.assertNotEqual(
            old_preview['preview_fingerprint'], fresh_preview['preview_fingerprint'],
        )
        with self.assertRaises(PreviewConfirmationError) as ctx:
            verify_preview_confirmation(
                fresh_preview, old_preview['preview_token'],
                actor=self.admin, transaction_file=file,
            )
        self.assertEqual(ctx.exception.code, 'stale')
        self.assertIn(
            'The payout information has changed since your last review. '
            'Please review the updated commission breakdown before confirming payment.',
            str(ctx.exception),
        )
        if expected_category:
            self.assertIn(expected_category, ctx.exception.changed_categories)
        return ctx.exception

    def test_c1_condition_removal_date_change_invalidates_even_with_same_amounts(self):
        file = self._file_for_c('C1 Date Change Road')
        old = payout_push_preview(file, actor=self.admin)
        self.assertTrue(old['can_push'], old['blockers'])
        file.condition_removal_date = date(2025, 6, 2)
        file.save(update_fields=['condition_removal_date', 'updated_at'])
        fresh = payout_push_preview(file, actor=self.admin)
        self.assertEqual(
            old['rows'][0]['net_payout_cents'], fresh['rows'][0]['net_payout_cents'],
        )
        error = self._assert_stale(old, fresh, file, 'qualifying_dates')
        self.assertIn('Commission date changed.', str(error))
        with self.assertRaises(PreviewConfirmationError):
            push_file_payout(
                file, actor=self.admin, payout_date=date(2025, 7, 1),
                confirmed=True, preview_token=old['preview_token'],
            )
        self._assert_no_payout_side_effects(file)
        # Fresh preview confirmation is accepted.
        verify_preview_confirmation(
            fresh, fresh['preview_token'], actor=self.admin, transaction_file=file,
        )

    def test_c2_qualifying_date_source_change_invalidates(self):
        file = self._file_for_c('C2 Source Change Road')
        old = payout_push_preview(file, actor=self.admin)
        save_cap_deal_override(
            file, self.agent, qualifying_date=date(2025, 6, 1),
            qualifying_date_source='admin_confirmed',
            note='Same date, different confirmed source', actor=self.admin,
        )
        fresh = payout_push_preview(file, actor=self.admin)
        self.assertEqual(fresh['rows'][0]['cap_settlement']['cap_date'], date(2025, 6, 1))
        self.assertEqual(
            fresh['rows'][0]['cap_settlement']['cap_date_source'], 'admin_confirmed',
        )
        self.assertEqual(
            old['rows'][0]['net_payout_cents'], fresh['rows'][0]['net_payout_cents'],
        )
        self._assert_stale(old, fresh, file, 'qualifying_dates')

    def test_c3_move_qualifying_date_to_another_calendar_year_new_period_and_preview(self):
        create_plan_period(
            self.agent, plan='split', effective_from=date(2026, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
            gst_rate=Decimal('0.0500'),
        )
        file = self._file_for_c('C3 Year Move Road', condition_date=date(2025, 6, 1))
        old = payout_push_preview(file, actor=self.admin)
        self.assertEqual(old['rows'][0]['cap_settlement']['period_start'], date(2025, 1, 1))
        file.condition_removal_date = date(2026, 6, 1)
        file.save(update_fields=['condition_removal_date', 'updated_at'])
        fresh = payout_push_preview(file, actor=self.admin)
        self.assertEqual(fresh['rows'][0]['cap_settlement']['period_start'], date(2026, 1, 1))
        self.assertEqual(fresh['rows'][0]['cap_settlement']['period_end'], date(2026, 12, 31))
        self.assertEqual(fresh['rows'][0]['cap_settlement']['cap_date'], date(2026, 6, 1))
        self._assert_stale(old, fresh, file, 'qualifying_dates')
        self.assertNotEqual(
            old['preview_fingerprint'], fresh['preview_fingerprint'],
        )

    def test_c4_commission_plan_change_requires_fresh_preview(self):
        file = self._file_for_c('C4 Plan Change Road')
        old = payout_push_preview(file, actor=self.admin)
        period = CapPlanPeriod.objects.get(pk=self.period.pk)
        period.split_percentage = Decimal('12.000')
        period.save()
        fresh = payout_push_preview(file, actor=self.admin)
        self.assertEqual(fresh['rows'][0]['cap_deduction_before_gst_cents'], to_cents('1200'))
        error = self._assert_stale(old, fresh, file, 'cap_plan')
        self.assertIn('Commission plan or cap period changed.', str(error))

    def test_c5_agent_allocation_change_requires_fresh_preview(self):
        co_agent = create_agent(
            'safeguard.c5.co@cbelite.ca', 'C5', 'CoAgent',
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        create_plan_period(
            co_agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        file = create_file(
            self.agent, 'C5 Allocation Change Road', representation='buyer',
            status='active', review_status='approved',
            condition_removal_date=date(2025, 3, 1),
            sale_price_cents=to_cents('400000'),
        )
        sync_file_assignments(
            file, buyer_agents=[self.agent, co_agent], seller_agents=[], actor=None,
        )
        make_billing_side(file, 'buyer', '10000', agent=self.agent)
        save_agent_allocation(
            file, agent=self.agent, side='buyer', allocation_type='percentage',
            percentage=Decimal('60'), actor=self.admin,
        )
        save_agent_allocation(
            file, agent=co_agent, side='buyer', allocation_type='percentage',
            percentage=Decimal('40'), actor=self.admin,
        )
        record_buyer_receipt(
            file, '10500.00', date(2025, 3, 2), reference='C5-COM', actor=self.admin,
        )
        old = payout_push_preview(file, actor=self.admin)
        self.assertTrue(old['can_push'], old['blockers'])
        # Rebalance within available total; required collection stays unchanged.
        save_agent_allocation(
            file, agent=co_agent, side='buyer', allocation_type='percentage',
            percentage=Decimal('39'), actor=self.admin,
        )
        save_agent_allocation(
            file, agent=self.agent, side='buyer', allocation_type='percentage',
            percentage=Decimal('61'), actor=self.admin,
        )
        fresh = payout_push_preview(file, actor=self.admin)
        self.assertEqual(
            fresh['reconciliation']['required_collection_cents'], to_cents('10500'),
        )
        error = self._assert_stale(old, fresh, file)
        self.assertTrue(
            'allocation' in error.changed_categories
            or 'commission' in error.changed_categories,
            error.changed_categories,
        )
        with self.assertRaises(PreviewConfirmationError):
            push_file_payout(
                file, actor=self.admin, payout_date=date(2025, 4, 1),
                confirmed=True, preview_token=old['preview_token'],
            )
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())

    def test_c6_earlier_chronological_commission_change_invalidates_even_if_payable_same(self):
        earlier = self._seller_file(
            commission='1000', address='C6 Earlier Road',
            condition_date=date(2025, 1, 2), settle=False,
        )
        current = self._file_for_c('C6 Current Road', commission='10000', condition_date=date(2025, 6, 1))
        old = payout_push_preview(current, actor=self.admin)
        self.assertTrue(old['can_push'], old['blockers'])
        old_net = old['rows'][0]['net_payout_cents']
        make_billing_side(earlier, 'seller', '2000', agent=self.agent)
        fresh = payout_push_preview(current, actor=self.admin)
        self.assertEqual(fresh['rows'][0]['net_payout_cents'], old_net)
        error = self._assert_stale(old, fresh, current)
        self.assertTrue(
            'cap_calculation' in error.changed_categories
            or 'commission' in error.changed_categories,
            error.changed_categories,
        )

    def test_c7_collapse_another_relevant_transaction_updates_preview(self):
        earlier = self._seller_file(
            commission='10000', address='C7 Collapse Earlier Road',
            condition_date=date(2025, 1, 2), settle=False,
        )
        self._ledger(
            earlier, self.agent, '1000', '50', reference='C7-HIST',
            source_date=date(2025, 1, 2),
        )
        current = self._file_for_c('C7 Current Road', commission='10000', condition_date=date(2025, 6, 1))
        old = payout_push_preview(current, actor=self.admin)
        self.assertTrue(old['can_push'], old['blockers'])
        response = self.client.post(f'/files/{earlier.pk}/cancel/', {
            'reason': 'C7 deal collapsed before closing',
        })
        self.assertEqual(response.status_code, 302)
        earlier.refresh_from_db()
        self.assertEqual(earlier.status, 'cancelled')
        fresh = payout_push_preview(current, actor=self.admin)
        error = self._assert_stale(old, fresh, current)
        self.assertTrue(
            any(key in error.changed_categories for key in (
                'cap_calculation', 'obligations', 'transaction', 'qualifying_dates',
            )),
            error.changed_categories,
        )
        self.assertNotEqual(fresh['preview_fingerprint'], old['preview_fingerprint'])

    def test_c8_outstanding_invoice_or_credit_change_requires_fresh_preview(self):
        config = BusinessConfig.get_singleton()
        config.cap_collection_policy_enabled = True
        config.save(update_fields=['cap_collection_policy_enabled'])
        origin = self._seller_file(
            commission='1000', address='C8 Origin Road',
            condition_date=date(2025, 1, 2), settle=False,
        )
        current = self._file_for_c('C8 Obligation Change Road', commission='10000', condition_date=date(2025, 6, 1))
        old = payout_push_preview(current, actor=self.admin)
        self.assertTrue(old['can_push'], old['blockers'])
        create_cap_obligation(
            self.agent, origin_file=origin,
            cap_period_start=self.period.effective_from,
            cap_period_end=self.period.effective_to,
            direction='payable', principal_cents=to_cents('100'),
            gst_cents=to_cents('5'), origin_date=date(2025, 2, 1),
            reason='C8 credit added after preview', reference='C8-CREDIT',
            idempotency_key='c8-credit', actor=self.admin,
        )
        fresh = payout_push_preview(current, actor=self.admin)
        self.assertNotEqual(
            old['rows'][0]['net_payout_cents'], fresh['rows'][0]['net_payout_cents'],
        )
        self.assertTrue(fresh['rows'][0]['cap_settlement']['obligation_applications'])
        error = self._assert_stale(old, fresh, current, 'obligations')
        self.assertIn('Outstanding balance updated.', str(error))

    def test_c9_possession_date_change_does_not_move_period_or_invalidate_preview(self):
        file = self._file_for_c('C9 Possession Road', commission='1000', condition_date=date(2025, 6, 1))
        old = payout_push_preview(file, actor=self.admin)
        self.assertTrue(old['can_push'], old['blockers'])
        file.possession_date = date(2025, 4, 15)
        file.save(update_fields=['possession_date', 'updated_at'])
        fresh = payout_push_preview(file, actor=self.admin)
        self.assertEqual(old['preview_fingerprint'], fresh['preview_fingerprint'])
        self.assertEqual(fresh['rows'][0]['cap_settlement']['cap_date'], date(2025, 6, 1))
        self.assertEqual(
            fresh['rows'][0]['cap_settlement']['period_start'], date(2025, 1, 1),
        )
        verify_preview_confirmation(
            fresh, old['preview_token'], actor=self.admin, transaction_file=file,
        )
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 7, 1),
            confirmed=True, preview_token=old['preview_token'],
        )
        self.assertFalse(result['already_posted'])
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)

    def test_c10_unrelated_contact_note_change_does_not_invalidate_preview(self):
        from crm.models import CrmContact
        file = self._file_for_c('C10 Contact Note Road', commission='1000', condition_date=date(2025, 6, 1))
        contact = Contact.objects.create(
            first_name='C10', last_name='Client', company='C10 Client Co',
            phone='555-0100',
        )
        FileContact.objects.create(
            file=file, contact=contact, role='seller', source='manual',
            snapshot_first_name='C10', snapshot_last_name='Client',
            snapshot_company='C10 Client Co', snapshot_phone='555-0100',
        )
        crm_contact = CrmContact.objects.create(
            agent=self.agent, name='C10 CRM Client', notes='Initial private note',
        )
        old = payout_push_preview(file, actor=self.admin)
        self.assertTrue(old['can_push'], old['blockers'])
        contact.phone = '555-0199'
        contact.save(update_fields=['phone', 'updated_at'])
        crm_contact.notes = 'Unrelated updated private contact note'
        crm_contact.save(update_fields=['notes', 'updated_at'])
        fresh = payout_push_preview(file, actor=self.admin)
        self.assertEqual(old['preview_fingerprint'], fresh['preview_fingerprint'])
        verify_preview_confirmation(
            fresh, old['preview_token'], actor=self.admin, transaction_file=file,
        )
        self.assertEqual(CapLedgerEntry.objects.filter(deal=file).count(), 0)
        self.assertEqual(AgentPayout.objects.filter(file=file).count(), 0)


class GroupDClientExamplePreservationTests(SafeguardBase):
    def test_d1_13_5_percent_1500_through_payout_receipt_ledger_and_report(self):
        agent = create_agent(
            'safeguard.d1@cbelite.ca', 'D1', 'Split',
            split_percentage=Decimal('13.500'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        create_plan_period(
            agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('13.500'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
            gst_rate=Decimal('0.0500'),
        )
        file = self._seller_file(
            agent=agent, commission='1500', address='D1 Example Road',
            condition_date=date(2025, 1, 15),
        )
        preview = payout_preview = payout_push_preview(file, actor=self.admin)
        self.assertTrue(preview['can_push'], preview['blockers'])
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        receipt = result['receipts'][0]
        payout = result['rows'][0]
        self.assertEqual(receipt.gross_commission_cents, to_cents('1500'))
        self.assertEqual(receipt.gst_cents, to_cents('75'))
        self.assertEqual(receipt.deduction_before_gst_cents, to_cents('202.50'))
        self.assertEqual(receipt.deduction_gst_cents, to_cents('10.13'))
        self.assertEqual(receipt.deduction_with_gst_cents, to_cents('212.63'))
        self.assertEqual(payout.net_payout_cents, to_cents('1362.37'))
        entry = CapLedgerEntry.objects.get(settling_payout=payout, deal=file)
        self.assertEqual(entry.amount_cents, to_cents('202.50'))
        self.assertEqual(entry.gst_cents, to_cents('10.13'))
        report = agent_period_report(agent, date(2025, 2, 1), date(2025, 2, 28))
        row = next(r for r in report['rows'] if r['file'] == file)
        self.assertEqual(row['cap_deduction_before_gst_cents'], to_cents('202.50'))
        self.assertEqual(row['cap_deduction_gst_cents'], to_cents('10.13'))
        self.assertEqual(row['cap_deduction_with_gst_cents'], to_cents('212.63'))
        self.assertEqual(row['net_payout_cents'], to_cents('1362.37'))
        gst_report = agent_gst_report(agent, date(2025, 2, 1), date(2025, 2, 28))
        self.assertEqual(
            gst_report['payout_totals']['cap_deduction_gst_cents'], to_cents('10.13'),
        )

    def test_d3_fixed_399_deal_26_and_27_crossing_and_post_cap(self):
        agent = create_agent(
            'safeguard.d3@cbelite.ca', 'D3', 'Fixed',
            plan='fixed', fixed_fee_cents=to_cents('399'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        period = create_plan_period(
            agent, plan='fixed', effective_from=date(2025, 1, 1),
            fixed_fee_cents=to_cents('399'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
            gst_rate=Decimal('0.0500'),
        )
        for n in range(1, 26):
            prior = self._seller_file(
                agent=agent, commission='1000',
                address=f'D3 Prior {n} Road',
                condition_date=date(2025, 1, 1) + timedelta(days=n),
                settle=False,
            )
            self._ledger(
                prior, agent, '399', '19.95', period=period,
                source_date=date(2025, 1, 1) + timedelta(days=n),
                reference=f'D3-FLAT-{n}',
            )
        deal_26 = self._seller_file(
            agent=agent, commission='1000', address='D3 Deal 26 Road',
            condition_date=date(2025, 2, 2),
        )
        preview_26 = payout_push_preview(deal_26, actor=self.admin)
        self.assertTrue(preview_26['can_push'], preview_26['blockers'])
        cap_26 = preview_26['rows'][0]['cap_settlement']
        self.assertEqual(cap_26['remaining_before_cents'], to_cents('25'))
        self.assertEqual(cap_26['target_cents'], to_cents('250'))
        self.assertEqual(cap_26['target_gst_cents'], to_cents('12.50'))
        self.assertEqual(cap_26['toward_cap_cents'], to_cents('25'))
        self.assertEqual(cap_26['remaining_after_cents'], 0)
        result_26 = push_file_payout(
            deal_26, actor=self.admin, payout_date=date(2025, 3, 1),
            confirmed=True, preview_token=preview_26['preview_token'],
        )
        receipt_26 = result_26['receipts'][0]
        self.assertEqual(receipt_26.deduction_before_gst_cents, to_cents('250'))
        self.assertEqual(receipt_26.deduction_gst_cents, to_cents('12.50'))
        self.assertEqual(receipt_26.deduction_with_gst_cents, to_cents('262.50'))
        self.assertEqual(
            receipt_26.receipt_data['target_row']['toward_cap_cents'], to_cents('25'),
        )
        self.assertEqual(result_26['rows'][0].net_payout_cents, to_cents('787.50'))

        deal_27 = self._seller_file(
            agent=agent, commission='1000', address='D3 Deal 27 Road',
            condition_date=date(2025, 2, 3),
        )
        preview_27 = payout_push_preview(deal_27, actor=self.admin)
        self.assertTrue(preview_27['can_push'], preview_27['blockers'])
        cap_27 = preview_27['rows'][0]['cap_settlement']
        self.assertEqual(cap_27['remaining_before_cents'], 0)
        self.assertEqual(cap_27['target_cents'], to_cents('250'))
        self.assertEqual(cap_27['target_gst_cents'], to_cents('12.50'))
        self.assertEqual(cap_27['toward_cap_cents'], 0)
        result_27 = push_file_payout(
            deal_27, actor=self.admin, payout_date=date(2025, 4, 1),
            confirmed=True, preview_token=preview_27['preview_token'],
        )
        receipt_27 = result_27['receipts'][0]
        self.assertEqual(receipt_27.deduction_before_gst_cents, to_cents('250'))
        self.assertEqual(receipt_27.deduction_gst_cents, to_cents('12.50'))
        self.assertEqual(receipt_27.deduction_with_gst_cents, to_cents('262.50'))
        self.assertEqual(
            receipt_27.receipt_data['target_row']['toward_cap_cents'], 0,
        )
        self.assertEqual(result_27['rows'][0].net_payout_cents, to_cents('787.50'))

    def test_d4_10_percent_9900_used_1000_crossing_minimum_counts_100(self):
        prior = self._seller_file(
            commission='99000', address='D4 Prior Road',
            condition_date=date(2025, 1, 2), settle=False,
        )
        self._ledger(
            prior, self.agent, '9900', '495', reference='D4-HIST',
            source_date=date(2025, 1, 2),
        )
        current = self._seller_file(
            commission='1000', address='D4 Crossing Road',
            condition_date=date(2025, 2, 1),
        )
        preview = payout_push_preview(current, actor=self.admin)
        self.assertTrue(preview['can_push'], preview['blockers'])
        cap = preview['rows'][0]['cap_settlement']
        self.assertEqual(cap['remaining_before_cents'], to_cents('100'))
        self.assertEqual(cap['target_cents'], to_cents('250'))
        self.assertEqual(cap['target_gst_cents'], to_cents('12.50'))
        self.assertEqual(cap['toward_cap_cents'], to_cents('100'))
        self.assertEqual(cap['remaining_after_cents'], 0)
        result = push_file_payout(
            current, actor=self.admin, payout_date=date(2025, 3, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        receipt = result['receipts'][0]
        self.assertEqual(receipt.deduction_before_gst_cents, to_cents('250'))
        self.assertEqual(receipt.deduction_gst_cents, to_cents('12.50'))
        self.assertEqual(receipt.deduction_with_gst_cents, to_cents('262.50'))
        self.assertEqual(receipt.receipt_data['target_row']['toward_cap_cents'], to_cents('100'))
        self.assertEqual(result['rows'][0].net_payout_cents, to_cents('787.50'))


class GroupEActivationAndHistoricalDataTests(SafeguardBase):
    def _ready_agent_current_period(self, agent=None):
        agent = agent or self.agent
        year = timezone.localdate().year
        if not CapPlanPeriod.objects.filter(
            agent=agent, effective_from__lte=timezone.localdate(),
            effective_from__gte=date(year, 1, 1),
        ).exists():
            create_plan_period(
                agent, plan='split', effective_from=date(year, 1, 1),
                split_percentage=Decimal('10.000'),
                annual_cap_cents=to_cents('10000'),
                fee_after_cap_cents=to_cents('250'),
                gst_rate=Decimal('0.0500'),
            )

    def test_e1_legacy_mode_remains_functional_before_activation(self):
        config = BusinessConfig.get_singleton()
        config.cap_trigger_mode = 'unconfirmed'
        config.save(update_fields=['cap_trigger_mode'])
        file = self._seller_file(
            commission='10000', address='E1 Legacy Road',
            condition_date=date(2025, 1, 10),
        )
        preview = payout_push_preview(file, actor=self.admin)
        self.assertFalse(preview['cap_spec_mode'])
        self.assertTrue(preview['can_push'], preview['blockers'])
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            payment_method='e_transfer', reference='E1-LEGACY',
            confirmed=True, preview_token=preview['preview_token'],
        )
        self.assertFalse(result['already_posted'])
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        self.assertFalse(CapLedgerEntry.objects.filter(deal=file).exists())
        self.assertFalse(CapPayoutReceipt.objects.filter(file=file).exists())

    def test_e2_specification_mode_uses_new_engine(self):
        file = self._seller_file(
            commission='1000', address='E2 Spec Mode Road',
            condition_date=date(2025, 1, 10),
        )
        preview = payout_push_preview(file, actor=self.admin)
        self.assertTrue(preview['cap_spec_mode'])
        self.assertTrue(preview['can_push'], preview['blockers'])
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        self.assertFalse(result['already_posted'])
        self.assertEqual(CapLedgerEntry.objects.filter(deal=file).count(), 1)
        self.assertEqual(CapPayoutReceipt.objects.filter(file=file).count(), 1)
        report = agent_period_report(self.agent, date(2025, 2, 1), date(2025, 2, 28))
        self.assertTrue(report['cap_spec_mode'])

    def test_e3_missing_financial_configuration_blocks_posting(self):
        config = BusinessConfig.get_singleton()
        config.percentage_base_mode = ''
        config.save(update_fields=['percentage_base_mode'])
        file = self._seller_file(
            commission='1000', address='E3 Missing Config Road',
            condition_date=date(2025, 1, 10),
        )
        preview = payout_push_preview(file, actor=self.admin)
        self.assertFalse(preview['can_push'])
        self.assertTrue(any(
            'Financial posting is disabled or business policies are not configured' in b
            for b in preview['blockers']
        ))
        with self.assertRaisesRegex(ValueError, 'Financial posting is disabled'):
            push_file_payout(
                file, actor=self.admin, payout_date=date(2025, 2, 1),
                confirmed=True, preview_token=preview['preview_token'],
            )
        self._assert_no_payout_side_effects(file)

    def test_e4_readiness_command_performs_no_financial_writes(self):
        self._seller_file(
            commission='1000', address='E4 Read Only Road',
            condition_date=date(2025, 1, 10),
        )
        config = BusinessConfig.objects.get(pk=1)
        before_config_updated = config.updated_at
        models_to_count = [
            AgentPayout, CapLedgerEntry, CapObligation, CapObligationSettlement,
            CapPayoutReceipt, TrustDeposit, TrustPayout, NonTrustReceipt,
            CapPlanPeriod, CapContribution, FileCapPosting, AgentCommissionRecord,
            LegacyCapReconciliation, AuditLog,
        ]
        before = {model.__name__: model.objects.count() for model in models_to_count}
        out = io.StringIO()
        call_command('check_commission_cap_readiness', as_of='2026-06-01', stdout=out)
        first = out.getvalue()
        out2 = io.StringIO()
        call_command('check_commission_cap_readiness', as_of='2026-06-01', stdout=out2)
        self.assertEqual(first, out2.getvalue())
        self.assertIn('READ-ONLY', first)
        self.assertIn('no database records were created, changed or deleted', first)
        self.assertIn('NOT READY FOR ACTIVATION', first)
        self.assertIn('no effective-dated commission plan period', first)
        after = {model.__name__: model.objects.count() for model in models_to_count}
        self.assertEqual(before, after)
        config.refresh_from_db()
        self.assertEqual(config.updated_at, before_config_updated)

    def test_e5_missing_periods_identified_and_activation_blocked_despite_confirm(self):
        config = BusinessConfig.get_singleton()
        config.cap_trigger_mode = 'unconfirmed'
        config.save(update_fields=['cap_trigger_mode'])
        out = io.StringIO()
        call_command('check_commission_cap_readiness', as_of='2026-06-01', stdout=out)
        output = out.getvalue()
        self.assertIn('NOT READY FOR ACTIVATION', output)
        self.assertIn('active agent(s) have no effective-dated commission plan period', output)
        self.assertIn(self.agent.full_name, output)
        counts_before = {
            'ledger': CapLedgerEntry.objects.count(),
            'periods': CapPlanPeriod.objects.count(),
        }
        with self.assertRaisesRegex(CommandError, 'NOT READY FOR ACTIVATION'):
            call_command(
                'activate_commission_cap_spec', enable=True, confirm=True,
                reason='Attempt despite missing plan periods',
            )
        config.refresh_from_db()
        self.assertEqual(config.cap_trigger_mode, 'unconfirmed')
        self.assertEqual(counts_before, {
            'ledger': CapLedgerEntry.objects.count(),
            'periods': CapPlanPeriod.objects.count(),
        })
        self.assertFalse(AuditLog.objects.filter(
            action='Commission cap specification enabled',
        ).exists())

    def test_e6_unresolved_historical_records_are_identified(self):
        file = self._seller_file(
            commission='1000', address='E6 Legacy History Road',
            condition_date=date(2025, 1, 10), settle=False,
        )
        contribution = CapContribution.objects.create(
            agent=self.agent, transaction=file,
            amount_cents=to_cents('1000'), period_label='2025',
            idempotency_key='e6-legacy-contribution',
        )
        posting = FileCapPosting.objects.create(
            file=file, agent=self.agent, amount_cents=to_cents('1000'),
        )
        payout = AgentPayout.objects.create(
            file=file, agent=self.agent, kind='payout',
            net_payout_cents=to_cents('500'), payout_date=date(2025, 2, 1),
            idempotency_key='e6-legacy-payout', created_by=self.admin,
        )
        self._ready_agent_current_period()
        out = io.StringIO()
        call_command('check_commission_cap_readiness', as_of='2026-06-01', stdout=out)
        output = out.getvalue()
        self.assertIn('NOT READY FOR ACTIVATION', output)
        self.assertIn('Legacy cap history requires mapping/reconciliation', output)
        self.assertIn('previously paid file(s) have no recognized settlement history', output)
        contribution.refresh_from_db()
        posting.refresh_from_db()
        payout.refresh_from_db()
        self.assertEqual(contribution.amount_cents, to_cents('1000'))
        self.assertEqual(posting.amount_cents, to_cents('1000'))
        self.assertEqual(payout.net_payout_cents, to_cents('500'))
        self.assertFalse(CapLedgerEntry.objects.filter(settlement_type='import').exists())

    def test_e7_historical_opening_import_dry_run_confirm_and_repeat(self):
        file = self._seller_file(
            commission='1000', address='E7 Opening Import Road',
            condition_date=date(2025, 1, 10), settle=False,
        )
        contribution = CapContribution.objects.create(
            agent=self.agent, transaction=file,
            amount_cents=to_cents('4202.89'), period_label='2025',
            idempotency_key='e7-legacy-contribution',
        )
        before_contribution = {
            'amount_cents': contribution.amount_cents,
            'period_label': contribution.period_label,
            'idempotency_key': contribution.idempotency_key,
        }
        base_args = {
            'agent': str(self.agent.pk),
            'source_key': 'e7-opening-1',
            'amount': '4202.89',
            'gst': '210.14',
            'year': '2025',
            'source_date': '2025-01-10',
            'transaction_file': str(file.pk),
            'legacy_contribution': str(contribution.pk),
            'reason': 'Verified legacy collected cap balance',
            'operator': 'QA Administrator',
            'actor': str(self.admin.pk),
        }
        out = io.StringIO()
        call_command('import_opening_cap_balance', stdout=out, **base_args)
        self.assertIn('DRY RUN', out.getvalue())
        self.assertFalse(CapLedgerEntry.objects.filter(settlement_type='import').exists())
        out = io.StringIO()
        call_command('import_opening_cap_balance', confirm=True, stdout=out, **base_args)
        self.assertIn('IMPORTED', out.getvalue())
        entries = list(CapLedgerEntry.objects.filter(settlement_type='import'))
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.agent, self.agent)
        self.assertEqual(entry.deal, file)
        self.assertEqual(entry.plan_period_id, self.period.pk)
        self.assertEqual(entry.amount_cents, to_cents('4202.89'))
        self.assertEqual(entry.gst_cents, to_cents('210.14'))
        self.assertEqual(entry.source_date, date(2025, 1, 10))
        self.assertEqual(entry.idempotency_key, 'cap-opening-import:e7-opening-1')
        self.assertEqual(
            entry.calculation_detail.get('legacy_record_type'), 'legacy_contribution',
        )
        self.assertEqual(
            str(entry.calculation_detail.get('legacy_record_id')), str(contribution.pk),
        )
        self.assertEqual(entry.calculation_detail.get('operator'), 'QA Administrator')
        self.assertIn('Verified legacy collected cap balance', entry.reason)
        self.assertTrue(AuditLog.objects.filter(action='Cap opening balance imported').exists())
        contribution.refresh_from_db()
        self.assertEqual(before_contribution, {
            'amount_cents': contribution.amount_cents,
            'period_label': contribution.period_label,
            'idempotency_key': contribution.idempotency_key,
        })
        # Repeat with identical source key: no duplicate, existing entry returned.
        out2 = io.StringIO()
        call_command('import_opening_cap_balance', confirm=True, stdout=out2, **base_args)
        self.assertIn('Already imported', out2.getvalue())
        self.assertEqual(CapLedgerEntry.objects.filter(settlement_type='import').count(), 1)
        # Same legacy record under another source key is rejected as double mapping.
        conflicting = dict(base_args)
        conflicting['source_key'] = 'e7-opening-2'
        with self.assertRaisesRegex(CommandError, 'already mapped'):
            call_command('import_opening_cap_balance', confirm=True, stdout=io.StringIO(), **conflicting)
        self.assertEqual(CapLedgerEntry.objects.filter(settlement_type='import').count(), 1)

    def test_e8_previously_paid_legacy_file_not_charged_twice_after_mapping(self):
        prior = self._seller_file(
            commission='10000', address='E8 Prior Legacy Road',
            condition_date=date(2025, 1, 5), settle=False,
        )
        legacy_posting = FileCapPosting.objects.create(
            file=prior, agent=self.agent, amount_cents=to_cents('1000'),
        )
        legacy_payout = AgentPayout.objects.create(
            file=prior, agent=self.agent, kind='payout',
            gross_commission_cents=to_cents('10000'),
            gst_cents=to_cents('500'),
            total_commission_cents=to_cents('10500'),
            office_split_cents=to_cents('1000'),
            net_payout_cents=to_cents('9500'),
            payout_date=date(2025, 2, 1),
            payment_method='e_transfer', reference='E8-LEGACY-PAY',
            idempotency_key='e8-legacy-payout', created_by=self.admin,
        )
        result = import_opening_cap_balance(
            self.agent,
            source_key='e8-opening-prior',
            amount_cents=to_cents('1000'), gst_cents=to_cents('50'),
            reason='Confirmed legacy collected cap for previously paid file',
            operator='QA Administrator',
            source_date=date(2025, 1, 5),
            plan_period=self.period,
            source_transaction=prior,
            legacy_record_type='legacy_file_cap_posting',
            legacy_record_id=legacy_posting.pk,
            actor=self.admin, dry_run=False,
        )
        self.assertFalse(result['already_imported'])
        imported_entry = result['entry']
        current = self._seller_file(
            commission='10000', address='E8 Current Payout Road',
            condition_date=date(2025, 2, 1),
            deposit_date=date(2025, 1, 10), transfer_date=date(2025, 1, 11),
        )
        preview = payout_push_preview(current, actor=self.admin)
        self.assertTrue(preview['can_push'], preview['blockers'])
        self.assertEqual(preview['rows'][0]['cap_deduction_before_gst_cents'], to_cents('1000'))
        result = push_file_payout(
            current, actor=self.admin, payout_date=date(2025, 3, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        payout = result['rows'][0]
        self.assertEqual(CapLedgerEntry.objects.filter(settling_payout=payout, deal=prior).count(), 0)
        self.assertEqual(CapLedgerEntry.objects.filter(deal=prior).count(), 1)
        imported_entry.refresh_from_db()
        self.assertEqual(imported_entry.amount_cents, to_cents('1000'))
        self.assertEqual(imported_entry.gst_cents, to_cents('50'))
        self.assertEqual(CapLedgerEntry.objects.filter(deal=current).count(), 1)
        self.assertEqual(
            CapLedgerEntry.objects.get(deal=current).amount_cents, to_cents('1000'),
        )
        legacy_posting.refresh_from_db()
        legacy_payout.refresh_from_db()
        self.assertEqual(legacy_posting.amount_cents, to_cents('1000'))
        self.assertEqual(legacy_payout.net_payout_cents, to_cents('9500'))
        self.assertEqual(AgentPayout.objects.filter(file=prior).count(), 1)
        self.assertEqual(CapPayoutReceipt.objects.filter(file=prior).count(), 0)

    def test_e9_activation_does_not_rewrite_history_or_enable_posting(self):
        config = BusinessConfig.get_singleton()
        config.cap_trigger_mode = 'unconfirmed'
        config.posting_enabled = False
        config.save(update_fields=['cap_trigger_mode', 'posting_enabled'])
        self._ready_agent_current_period()
        file = self._seller_file(
            commission='1000', address='E9 Activation History Road',
            condition_date=date(2025, 1, 10), settle=False,
        )
        contribution = CapContribution.objects.create(
            agent=self.agent, transaction=file,
            amount_cents=to_cents('100'), period_label='2025',
            idempotency_key='e9-legacy-contribution',
        )
        legacy_before = {
            'amount_cents': contribution.amount_cents,
            'period_label': contribution.period_label,
            'idempotency_key': contribution.idempotency_key,
        }
        import_result = import_opening_cap_balance(
            self.agent,
            source_key='e9-opening-1', amount_cents=to_cents('100'),
            gst_cents=to_cents('5'),
            reason='Confirmed opening mapping for activation test',
            operator='QA Administrator', source_date=date(2025, 1, 10),
            plan_period=self.period, source_transaction=file,
            legacy_record_type='legacy_contribution',
            legacy_record_id=contribution.pk, actor=self.admin, dry_run=False,
        )
        imported = import_result['entry']
        ledger_snapshot = {
            'count': CapLedgerEntry.objects.count(),
            'amount': imported.amount_cents,
            'gst': imported.gst_cents,
        }
        out = io.StringIO()
        call_command(
            'activate_commission_cap_spec', enable=True, confirm=True,
            reason='E9 authorized activation test', stdout=out,
        )
        self.assertIn('cap_trigger_mode=condition_or_offer', out.getvalue())
        config.refresh_from_db()
        self.assertEqual(config.cap_trigger_mode, 'condition_or_offer')
        self.assertFalse(config.posting_enabled)
        contribution.refresh_from_db()
        self.assertEqual(legacy_before, {
            'amount_cents': contribution.amount_cents,
            'period_label': contribution.period_label,
            'idempotency_key': contribution.idempotency_key,
        })
        imported.refresh_from_db()
        self.assertEqual(imported.amount_cents, ledger_snapshot['amount'])
        self.assertEqual(imported.gst_cents, ledger_snapshot['gst'])
        self.assertEqual(CapLedgerEntry.objects.count(), ledger_snapshot['count'])
        self.assertTrue(AuditLog.objects.filter(
            action='Commission cap specification enabled',
        ).exists())

    def test_e10_safe_deactivation_preserves_new_ledger_records(self):
        file = self._seller_file(
            commission='1000', address='E10 Deactivation Road',
            condition_date=date(2025, 1, 10),
        )
        preview = payout_push_preview(file, actor=self.admin)
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 2, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        payout = result['rows'][0]
        entry = CapLedgerEntry.objects.get(settling_payout=payout, deal=file)
        receipt = CapPayoutReceipt.objects.get(file=file)
        snapshot = {
            'entry_pk': entry.pk,
            'entry_amount': entry.amount_cents,
            'entry_gst': entry.gst_cents,
            'receipt_pk': receipt.pk,
            'receipt_net': receipt.net_payout_cents,
            'payout_pk': payout.pk,
            'ledger_count': CapLedgerEntry.objects.count(),
            'receipt_count': CapPayoutReceipt.objects.count(),
        }
        call_command(
            'activate_commission_cap_spec', disable=True, confirm=True,
            reason='E10 safe rollback test',
        )
        config = BusinessConfig.get_singleton()
        self.assertEqual(config.cap_trigger_mode, 'unconfirmed')
        entry.refresh_from_db()
        receipt.refresh_from_db()
        payout.refresh_from_db()
        self.assertEqual(snapshot, {
            'entry_pk': entry.pk,
            'entry_amount': entry.amount_cents,
            'entry_gst': entry.gst_cents,
            'receipt_pk': receipt.pk,
            'receipt_net': receipt.net_payout_cents,
            'payout_pk': payout.pk,
            'ledger_count': CapLedgerEntry.objects.count(),
            'receipt_count': CapPayoutReceipt.objects.count(),
        })
        self.assertTrue(AuditLog.objects.filter(
            action='Commission cap specification rolled back to legacy',
        ).exists())

    def test_e11_on_hold_to_active_preserves_spec_cap_usage(self):
        file = self._seller_file(
            commission='10000', address='E11 Status Preserve Road',
            condition_date=date(2025, 6, 1),
        )
        preview = payout_push_preview(file, actor=self.admin)
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 7, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        payout = result['rows'][0]
        entry = CapLedgerEntry.objects.get(settling_payout=payout, deal=file)
        self.assertEqual(entry.amount_cents, to_cents('1000'))
        agent = self.agent
        agent.status = 'on_hold'
        agent.save(update_fields=['status'])
        payload = {
            'mls_id': agent.mls_id, 'first_name': agent.first_name,
            'last_name': agent.last_name, 'status': 'active',
            'plan': 'fixed', 'fixed_fee': '999.00',
            'split_percentage': '13.500', 'annual_cap': '9999.00',
            'fee_after_cap': '111.00',
        }
        response = self.client.post(f'/agents/{agent.pk}/edit/', payload)
        self.assertEqual(response.status_code, 302)
        agent.refresh_from_db()
        self.assertEqual(agent.status, 'active')
        entry.refresh_from_db()
        self.assertEqual(entry.amount_cents, to_cents('1000'))
        recomputed = preview_cap_period_reconciliation(agent, self.period)
        self.assertEqual(recomputed['ledger_total_cents'], to_cents('1000'))
        self.assertEqual(
            recomputed['targets'][-1]['remaining_after_cents'], to_cents('9000'),
        )

    def test_e12_repeated_gets_and_reports_create_no_financial_postings(self):
        file = self._seller_file(
            commission='10000', address='E12 Read Only Report Road',
            condition_date=date(2025, 1, 10),
        )
        models_to_count = [
            AgentPayout, CapLedgerEntry, CapObligation, CapPayoutReceipt,
            TrustDeposit, TrustPayout, NonTrustReceipt, CapPlanPeriod,
        ]
        before = {model.__name__: model.objects.count() for model in models_to_count}
        urls = [
            f'/files/{file.pk}/billing/edit/',
            f'/files/{file.pk}/?tab=billing',
            f'/files/{file.pk}/?tab=trust',
            f'/files/{file.pk}/payout-push/',
            f'/files/{file.pk}/payout-push/',
            f'/agents/{self.agent.pk}/edit/',
            '/my-reports/period/?start=2025-01-01&end=2025-12-31',
            '/my-reports/commission/?year=2025',
            '/my-reports/gst/?start=2025-01-01&end=2025-12-31',
        ]
        page = self.client.get(f'/files/{file.pk}/billing/edit/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Commission reconciliation')
        for url in urls:
            response = self.client.get(url)
            self.assertIn(response.status_code, (200, 302))
        after = {model.__name__: model.objects.count() for model in models_to_count}
        self.assertEqual(before, after)


class GroupBConcurrencyTests(TransactionTestCase):
    """Concurrency check for B11 (TransactionTestCase uses committed rows)."""

    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent(
            'safeguard.concurrent@cbelite.ca', 'Concurrent', 'Agent',
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        config = make_policies()
        config.cap_trigger_mode = 'condition_or_offer'
        config.cap_collection_policy_enabled = False
        config.cap_collection_due_days = 30
        config.posting_enabled = True
        config.save()
        self.period = create_plan_period(
            self.agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
            gst_rate=Decimal('0.0500'),
        )
        self.file = create_file(
            self.agent, 'B11 Concurrent Road', representation='seller',
            status='active', review_status='approved',
            condition_removal_date=date(2025, 1, 10),
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(self.file, 'seller', '1000', agent=self.agent)
        settle_trust_commission(
            self.file, self.admin, to_cents('1050'),
            date(2025, 1, 5), date(2025, 1, 6),
        )

    def test_b11_simultaneous_duplicate_confirmation_creates_exactly_one_settlement(self):
        preview = payout_push_preview(self.file, actor=self.admin)
        token = preview['preview_token']
        ensure_broker_payout_approval(self.file, actor=self.admin)
        barrier = threading.Barrier(2)
        results = []
        errors = []
        admin_pk = self.admin.pk
        file_pk = self.file.pk

        def worker():
            connections.close_all()
            try:
                barrier.wait(timeout=10)
                actor = User.objects.get(pk=admin_pk)
                file_obj = TransactionFile.objects.get(pk=file_pk)
                # SQLite's shared-cache test connection raises SQLITE_LOCKED
                # instead of waiting on the file-database busy timeout; retry
                # the same simultaneous request like a real network retry.
                last_error = None
                for _attempt in range(20):
                    try:
                        result = push_file_payout(
                            file_obj, actor=actor, payout_date=date(2025, 2, 1),
                            payment_method='e_transfer', reference='B11-PAY',
                            confirmed=True, preview_token=token,
                        )
                        results.append(bool(result['already_posted']))
                        last_error = None
                        break
                    except Exception as exc:
                        if 'locked' in str(exc).lower():
                            last_error = exc
                            time_module.sleep(0.05)
                            continue
                        raise
                if last_error is not None:
                    raise last_error
            except Exception as exc:  # pragma: no cover - surfaced in assertion
                errors.append(repr(exc))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(AgentPayout.objects.filter(file_id=file_pk, kind='payout').count(), 1)
        self.assertEqual(CapPayoutReceipt.objects.filter(file_id=file_pk).count(), 1)
        self.assertEqual(CapLedgerEntry.objects.filter(deal_id=file_pk).count(), 1)


class AllocationResidualSafeguardTests(SafeguardBase):
    def test_percentage_allocation_residual_is_deterministic_and_reconciles(self):
        co_1 = create_agent(
            'safeguard.res1@cbelite.ca', 'Residual', 'One',
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        co_2 = create_agent(
            'safeguard.res2@cbelite.ca', 'Residual', 'Two',
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        for member in (co_1, co_2):
            create_plan_period(
                member, plan='split', effective_from=date(2025, 1, 1),
                split_percentage=Decimal('10.000'),
                annual_cap_cents=to_cents('10000'),
                fee_after_cap_cents=to_cents('250'),
            )
        file = create_file(
            self.agent, 'Residual Cents Road', representation='buyer',
            status='active', review_status='approved',
            condition_removal_date=date(2025, 3, 1),
            sale_price_cents=to_cents('400000'),
        )
        sync_file_assignments(
            file, buyer_agents=[self.agent, co_1, co_2], seller_agents=[], actor=None,
        )
        make_billing_side(file, 'buyer', '1', agent=self.agent)
        save_agent_allocation(
            file, agent=self.agent, side='buyer', allocation_type='percentage',
            percentage=Decimal('33.333'), actor=self.admin,
        )
        save_agent_allocation(
            file, agent=co_1, side='buyer', allocation_type='percentage',
            percentage=Decimal('33.333'), actor=self.admin,
        )
        save_agent_allocation(
            file, agent=co_2, side='buyer', allocation_type='percentage',
            percentage=Decimal('33.334'), actor=self.admin,
        )
        record_buyer_receipt(
            file, '1.05', date(2025, 3, 2), reference='RES-COM', actor=self.admin,
        )
        preview = payout_push_preview(file, actor=self.admin)
        self.assertTrue(preview['can_push'], preview['blockers'])
        rows = {row['agent'].pk: row for row in preview['rows']}
        self.assertEqual(set(rows), {self.agent.pk, co_1.pk, co_2.pk})
        gross = [rows[a.pk]['gross_before_gst_cents'] for a in (self.agent, co_1, co_2)]
        self.assertEqual(gross, [33, 33, 34])
        self.assertEqual(sum(gross), 100)
        self.assertEqual(
            sum(row['gst_cents'] for row in rows.values()), 5,
        )
        self.assertEqual(
            sum(row['gross_including_gst_cents'] for row in rows.values()), 105,
        )
        result = push_file_payout(
            file, actor=self.admin, payout_date=date(2025, 4, 1),
            confirmed=True, preview_token=preview['preview_token'],
        )
        self.assertEqual(len(result['rows']), 3)
        self.assertEqual(len(result['receipts']), 3)
        self.assertEqual(
            sum(p.gross_commission_cents for p in result['rows']), 100,
        )
        self.assertEqual(CapLedgerEntry.objects.filter(deal=file).count(), 3)


class HistoricalLegacyReconciliationTests(SafeguardBase):
    def _legacy_pair(self, *, file=None, amount='1000.00', address='Legacy Pair Road',
                     condition_date=date(2025, 1, 10), status='active'):
        file = file or self._seller_file(
            commission='10000', address=address,
            condition_date=condition_date, settle=False,
        )
        if file.status != status:
            file.status = status
            file.save(update_fields=['status', 'updated_at'])
        contribution = CapContribution.objects.create(
            agent=self.agent, transaction=file, amount_cents=to_cents(amount),
            period_label=f'File {file.file_number}',
            idempotency_key=f'legacy-pair-contrib-{file.pk}',
        )
        posting = FileCapPosting.objects.create(
            file=file, agent=self.agent, amount_cents=to_cents(amount),
        )
        return file, contribution, posting

    def _mapping_cli_args(self, file, contribution=None, posting=None, *,
                          source_key='legacy-pair-1', disposition='opening_balance',
                          amount='1000.00', gst='50.00', **extra):
        args = {
            'agent': str(self.agent.pk),
            'source_key': source_key,
            'disposition': disposition,
            'transaction_file': str(file.pk),
            'source_date': '2025-01-10',
            'reason': 'Reviewed legacy pair evidence',
            'operator': 'QA Administrator',
            'actor': str(self.admin.pk),
        }
        if contribution is not None:
            args['legacy_contribution'] = str(contribution.pk)
        if posting is not None:
            args['legacy_posting'] = str(posting.pk)
        if disposition == 'opening_balance':
            args['amount'] = amount
            args['gst'] = gst
        args.update(extra)
        return args

    def test_paired_legacy_records_are_one_audited_mapping_without_double_counting(self):
        self.ready_agent_current_period()
        file, contribution, posting = self._legacy_pair(
            address='Paired Legacy Road', amount='1008.75',
        )
        self.ready_agent_current_period()  # already exists; idempotent helper
        # Use 2025 as-of because the test file is a 2025 deal.
        # Ensure the 2025 cap period covers the file and target matches 10%.
        out = io.StringIO()
        call_command('check_commission_cap_readiness', as_of='2025-06-01', stdout=out)
        self.assertIn('Legacy cap history requires mapping/reconciliation', out.getvalue())
        args = self._mapping_cli_args(
            file, contribution, posting, source_key='paired-opening-1',
            amount='1000.00', gst='50.00',
        )
        dry = io.StringIO()
        call_command('import_opening_cap_balance', stdout=dry, **args)
        self.assertIn('DRY RUN', dry.getvalue())
        self.assertFalse(LegacyCapReconciliation.objects.exists())
        self.assertFalse(CapLedgerEntry.objects.filter(settlement_type='import').exists())
        out = io.StringIO()
        call_command('import_opening_cap_balance', confirm=True, stdout=out, **args)
        self.assertIn('IMPORTED', out.getvalue())
        mapping = LegacyCapReconciliation.objects.get(source_key='paired-opening-1')
        self.assertEqual(mapping.disposition, 'opening_balance')
        self.assertEqual(mapping.legacy_contribution, contribution)
        self.assertEqual(mapping.legacy_file_cap_posting, posting)
        self.assertEqual(mapping.transaction_file, file)
        self.assertEqual(mapping.pre_gst_cents, to_cents('1000'))
        self.assertEqual(mapping.gst_cents, to_cents('50'))
        self.assertIsNotNone(mapping.ledger_entry)
        entries = list(CapLedgerEntry.objects.filter(settlement_type='import'))
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.pk, mapping.ledger_entry.pk)
        self.assertEqual(entry.amount_cents, to_cents('1000'))
        self.assertEqual(entry.gst_cents, to_cents('50'))
        self.assertEqual(entry.deal, file)
        self.assertEqual(entry.calculation_detail.get('legacy_contribution_id'), contribution.pk)
        self.assertEqual(entry.calculation_detail.get('legacy_file_cap_posting_id'), posting.pk)
        self.assertEqual(
            entry.calculation_detail.get('legacy_record_type'), 'paired_legacy_records',
        )
        # Legacy rows preserved unchanged.
        contribution.refresh_from_db()
        posting.refresh_from_db()
        self.assertEqual(contribution.amount_cents, to_cents('1008.75'))
        self.assertEqual(posting.amount_cents, to_cents('1008.75'))
        # Repeat same stable source key: no duplicate mapping or ledger entry.
        repeat = io.StringIO()
        call_command('import_opening_cap_balance', confirm=True, stdout=repeat, **args)
        self.assertIn('Already imported', repeat.getvalue())
        self.assertEqual(LegacyCapReconciliation.objects.count(), 1)
        self.assertEqual(CapLedgerEntry.objects.filter(settlement_type='import').count(), 1)
        # Different source key for either source record is rejected as double mapping.
        for idx, key in enumerate(('paired-dup-contrib', 'paired-dup-posting')):
            dup = dict(args)
            dup['source_key'] = key
            dup['legacy_contribution'] = args['legacy_contribution'] if idx == 0 else ''
            dup['legacy_posting'] = args['legacy_posting'] if idx == 1 else ''
            if idx == 1:
                dup.pop('legacy_contribution')
            else:
                dup.pop('legacy_posting')
            with self.assertRaisesRegex(CommandError, 'already mapped'):
                call_command('import_opening_cap_balance', confirm=True, stdout=io.StringIO(), **dup)
        self.assertEqual(LegacyCapReconciliation.objects.count(), 1)
        self.assertEqual(CapLedgerEntry.objects.filter(settlement_type='import').count(), 1)
        # Same source key with different details is rejected.
        changed = dict(args)
        changed['amount'] = '1001.00'
        with self.assertRaisesRegex(CommandError, 'different details'):
            call_command('import_opening_cap_balance', confirm=True, stdout=io.StringIO(), **changed)
        # Paired mapping resolves both source records and the file target (10% of 10000).
        out = io.StringIO()
        call_command('check_commission_cap_readiness', as_of='2025-06-01', stdout=out)
        self.assertIn('READY FOR ACTIVATION', out.getvalue())
        self.assertNotIn('Legacy cap history requires mapping/reconciliation', out.getvalue())

    def ready_agent_current_period(self):
        year = timezone.localdate().year
        if not CapPlanPeriod.objects.filter(
            agent=self.agent, effective_from=date(year, 1, 1),
        ).exists():
            create_plan_period(
                self.agent, plan='split', effective_from=date(year, 1, 1),
                split_percentage=Decimal('10.000'),
                annual_cap_cents=to_cents('10000'),
                fee_after_cap_cents=to_cents('250'),
                gst_rate=Decimal('0.0500'),
            )

    def test_pair_requires_both_records_in_single_mapping(self):
        file, contribution, posting = self._legacy_pair(
            address='Pair Requirement Road', amount='1000.00',
        )
        with self.assertRaisesRegex(ValueError, 'paired legacy records'):
            reconcile_legacy_cap_records(
                self.agent,
                source_key='single-pair-1',
                disposition='uncollected_charge',
                reason='Attempted single source mapping',
                operator='QA Administrator',
                source_transaction=file,
                legacy_contribution=contribution,
                legacy_file_cap_posting=None,
                actor=self.admin,
                dry_run=False,
            )
        self.assertFalse(LegacyCapReconciliation.objects.exists())
        self.assertFalse(CapLedgerEntry.objects.filter(settlement_type='import').exists())

    def test_opening_balance_warns_when_no_payout_push_recorded(self):
        file, contribution, posting = self._legacy_pair(
            address='No Payout Warning Road', amount='1000.00',
        )
        out = io.StringIO()
        args = self._mapping_cli_args(
            file, contribution, posting, source_key='no-payout-warning-1',
            amount='1000.00', gst='50.00',
        )
        call_command('import_opening_cap_balance', stdout=out, **args)
        self.assertIn('No recorded Payout Push exists', out.getvalue())
        preview = reconcile_legacy_cap_records(
            self.agent,
            source_key='no-payout-warning-1',
            disposition='opening_balance',
            amount_cents=to_cents('1000'),
            gst_cents=to_cents('50'),
            reason='Reviewed legacy pair evidence',
            operator='QA Administrator',
            source_transaction=file,
            source_date=date(2025, 1, 10),
            plan_period=self.period,
            legacy_contribution=contribution,
            legacy_file_cap_posting=posting,
            actor=self.admin,
            dry_run=True,
        )
        self.assertTrue(any('No recorded Payout Push exists' in item for item in preview['warnings']))
        self.assertFalse(LegacyCapReconciliation.objects.exists())

    def test_uncollected_historical_charges_full_history_dispositions_no_financial_posting(self):
        self.ready_agent_current_period()
        for index, disposition in enumerate((
            'forecast', 'uncollected_charge', 'duplicate_reference', 'zero_value',
        )):
            file, contribution, posting = self._legacy_pair(
                address=f'Uncollected {index} Road', amount='708.75',
            )
            before_contrib = (contribution.amount_cents, contribution.idempotency_key)
            before_posting = posting.amount_cents
            counts_before = {
                'ledger': CapLedgerEntry.objects.count(),
                'obligations': CapObligation.objects.count(),
                'payouts': AgentPayout.objects.count(),
                'trust_deposits': TrustDeposit.objects.count(),
                'trust_payouts': TrustPayout.objects.count(),
                'receipts': CapPayoutReceipt.objects.count(),
            }
            out = io.StringIO()
            args = self._mapping_cli_args(
                file, contribution, posting,
                source_key=f'uncollected-{disposition}', disposition=disposition,
            )
            call_command('import_opening_cap_balance', stdout=out, **args)
            self.assertIn('DRY RUN', out.getvalue())
            self.assertIn('No recorded Payout Push exists', out.getvalue())
            self.assertFalse(LegacyCapReconciliation.objects.filter(source_key=f'uncollected-{disposition}').exists())
            out = io.StringIO()
            call_command('import_opening_cap_balance', confirm=True, stdout=out, **args)
            self.assertIn('RECONCILED', out.getvalue())
            mapping = LegacyCapReconciliation.objects.get(
                source_key=f'uncollected-{disposition}',
            )
            self.assertEqual(mapping.disposition, disposition)
            self.assertEqual(mapping.legacy_contribution, contribution)
            self.assertEqual(mapping.legacy_file_cap_posting, posting)
            self.assertIsNone(mapping.ledger_entry)
            self.assertEqual(mapping.pre_gst_cents, 0)
            self.assertEqual(mapping.gst_cents, 0)
            self.assertFalse(mapping.detail.get('payout_push_recorded'))
            self.assertEqual(CapLedgerEntry.objects.count(), counts_before['ledger'])
            self.assertEqual(CapObligation.objects.count(), counts_before['obligations'])
            self.assertEqual(AgentPayout.objects.count(), counts_before['payouts'])
            self.assertEqual(TrustDeposit.objects.count(), counts_before['trust_deposits'])
            self.assertEqual(TrustPayout.objects.count(), counts_before['trust_payouts'])
            self.assertEqual(CapPayoutReceipt.objects.count(), counts_before['receipts'])
            contribution.refresh_from_db()
            posting.refresh_from_db()
            self.assertEqual((contribution.amount_cents, contribution.idempotency_key), before_contrib)
            self.assertEqual(posting.amount_cents, before_posting)
            # Repeating non-financial mapping is idempotent.
            repeat = io.StringIO()
            call_command('import_opening_cap_balance', confirm=True, stdout=repeat, **args)
            self.assertIn('Already imported', repeat.getvalue())
            self.assertEqual(
                LegacyCapReconciliation.objects.filter(
                    source_key=f'uncollected-{disposition}',
                ).count(), 1,
            )
        # Non-financial mappings cannot carry financial amounts/GST.
        file, contribution, posting = self._legacy_pair(
            address='Nonfinancial Amount Guard Road', amount='500.00',
        )
        bad_args = self._mapping_cli_args(
            file, contribution, posting, source_key='bad-nonfinancial-amount',
            disposition='uncollected_charge',
        )
        bad_args['amount'] = '500.00'
        bad_args['gst'] = '25.00'
        with self.assertRaisesRegex(CommandError, 'Non-financial'):
            call_command(
                'import_opening_cap_balance', confirm=True, stdout=io.StringIO(),
                **bad_args,
            )
        self.assertFalse(LegacyCapReconciliation.objects.filter(
            source_key='bad-nonfinancial-amount',
        ).exists())
        call_command(
            'import_opening_cap_balance', confirm=True, stdout=io.StringIO(),
            **self._mapping_cli_args(
                file, contribution, posting, source_key='guard-reconciled',
                disposition='uncollected_charge',
            ),
        )
        # After all paired legacy records are reconciled non-financially, the
        # activation readiness check no longer reports a legacy mapping blocker.
        out = io.StringIO()
        call_command('check_commission_cap_readiness', as_of='2025-06-01', stdout=out)
        readiness_text = out.getvalue()
        self.assertNotIn('Legacy cap history requires mapping/reconciliation', readiness_text)
        self.assertIn('READY FOR ACTIVATION', readiness_text)
        self.assertIn('non-financial', readiness_text)

    def test_cancelled_file_preserves_history_reconciles_target_zero_without_refund_or_credit(self):
        file, contribution, posting = self._legacy_pair(
            address='Cancelled Legacy Road', amount='708.75', status='cancelled',
        )
        # Financial opening balance is blocked for cancelled transactions.
        with self.assertRaisesRegex(ValueError, 'Cancelled transactions cannot receive'):
            reconcile_legacy_cap_records(
                self.agent,
                source_key='cancelled-financial-attempt',
                disposition='opening_balance',
                amount_cents=to_cents('675'),
                gst_cents=to_cents('33.75'),
                reason='Attempted collected mapping',
                operator='QA Administrator',
                source_transaction=file,
                source_date=date(2025, 1, 10),
                plan_period=self.period,
                legacy_contribution=contribution,
                legacy_file_cap_posting=posting,
                actor=self.admin,
                dry_run=False,
            )
        self.assertFalse(LegacyCapReconciliation.objects.exists())
        self.assertFalse(CapLedgerEntry.objects.exists())
        out = io.StringIO()
        args = self._mapping_cli_args(
            file, contribution, posting, source_key='cancelled-legacy-1',
            disposition='cancelled_transaction',
        )
        call_command('import_opening_cap_balance', confirm=True, stdout=out, **args)
        self.assertIn('RECONCILED', out.getvalue())
        mapping = LegacyCapReconciliation.objects.get(source_key='cancelled-legacy-1')
        self.assertEqual(mapping.disposition, 'cancelled_transaction')
        self.assertEqual(mapping.legacy_contribution, contribution)
        self.assertEqual(mapping.legacy_file_cap_posting, posting)
        self.assertIsNone(mapping.ledger_entry)
        self.assertEqual(mapping.pre_gst_cents, 0)
        self.assertEqual(mapping.gst_cents, 0)
        # Complete history/legacy records stay unchanged; no automatic money entries.
        contribution.refresh_from_db()
        posting.refresh_from_db()
        file.refresh_from_db()
        self.assertEqual(contribution.amount_cents, to_cents('708.75'))
        self.assertEqual(posting.amount_cents, to_cents('708.75'))
        self.assertEqual(file.status, 'cancelled')
        self.assertFalse(CapLedgerEntry.objects.filter(deal=file).exists())
        self.assertFalse(CapObligation.objects.filter(origin_file=file).exists())
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())
        self.assertFalse(TrustDeposit.objects.filter(file=file).exists())
        self.assertFalse(TrustPayout.objects.filter(file=file).exists())
        self.assertFalse(CapPayoutReceipt.objects.filter(file=file).exists())
        # Cancelled file has a zero target and consumes zero cap in spec calculation.
        recomputed = preview_cap_period_reconciliation(self.agent, self.period)
        target = next(row for row in recomputed['targets'] if row['deal'] == file)
        self.assertTrue(target['collapsed'])
        self.assertEqual(target['target_cents'], 0)
        self.assertEqual(target['toward_cap_cents'], 0)
        self.assertEqual(recomputed['ledger_total_cents'], 0)
        # Readiness recognises the non-financial cancellation reconciliation.
        out = io.StringIO()
        call_command('check_commission_cap_readiness', as_of='2025-06-01', stdout=out)
        self.assertNotIn('Legacy cap history requires mapping/reconciliation', out.getvalue())
        self.assertIn('cancelled-transaction legacy reconciliation', out.getvalue())

    def test_unresolved_file_002_qualifying_date_remains_blocker_after_legacy_reconciliation(self):
        file, contribution, posting = self._legacy_pair(
            address='Unresolved Date Road', amount='500.00',
            condition_date=None,
        )
        # Seller file with offer written date only is unconditional/missing acceptance.
        file.condition_removal_date = None
        file.offer_date = date(2026, 10, 7)
        file.save(update_fields=['condition_removal_date', 'offer_date', 'updated_at'])
        # Map legacy pair non-financially first.
        reconcile_legacy_cap_records(
            self.agent,
            source_key='unresolved-date-legacy-1',
            disposition='uncollected_charge',
            reason='Uncollected legacy record; qualifying date still under review',
            operator='QA Administrator',
            source_transaction=file,
            legacy_contribution=contribution,
            legacy_file_cap_posting=posting,
            actor=self.admin,
            dry_run=False,
        )
        mapping = LegacyCapReconciliation.objects.get(source_key='unresolved-date-legacy-1')
        self.assertIsNone(mapping.source_date)
        file.refresh_from_db()
        self.assertIsNone(file.condition_removal_date)
        self.assertEqual(file.offer_date, date(2026, 10, 7))
        self.assertFalse(CapDealOverride.objects.filter(file=file, agent=self.agent).exists())
        self.assertFalse(TrustFileProfile.objects.filter(file=file, acceptance_date__isnull=False).exists())
        # File is not 2025-dated and still lacks confirmed acceptance; readiness
        # still blocks activation for the unresolved qualifying date.
        out = io.StringIO()
        call_command('check_commission_cap_readiness', as_of='2025-06-01', stdout=out)
        text = out.getvalue()
        self.assertNotIn('Legacy cap history requires mapping/reconciliation', text)
        self.assertIn('missing a confirmed qualifying date', text)
        self.assertIn(file.file_number, text)
        self.assertIn('NOT READY FOR ACTIVATION', text)
        self.assertNotIn('offer written date is acceptance', text)

    def test_commission_plan_terms_report_read_only_and_dates(self):
        active_2 = create_agent(
            'legacy.report.active2@cbelite.ca', 'Report', 'Active2',
            split_percentage=Decimal('12.500'),
            annual_cap_cents=to_cents('12000'),
            fee_after_cap_cents=to_cents('300'),
        )
        create_plan_period(
            active_2, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('12.500'),
            annual_cap_cents=to_cents('12000'),
            fee_after_cap_cents=to_cents('300'),
            gst_rate=Decimal('0.0500'),
        )
        CommissionPlanHistory.objects.create(
            agent=active_2, effective_from=date(2025, 1, 1), plan='split',
            split_percentage=Decimal('12.500'),
            annual_cap_cents=to_cents('12000'),
            fee_after_cap_cents=to_cents('300'),
        )
        moved = create_agent(
            'legacy.report.moved@cbelite.ca', 'Report', 'Moved',
            status='moved', split_percentage=Decimal('13.500'),
        )
        models_to_count = [
            AgentPayout, CapLedgerEntry, CapObligation, CapPayoutReceipt,
            CapPlanPeriod, LegacyCapReconciliation, AuditLog,
        ]
        before = {model.__name__: model.objects.count() for model in models_to_count}
        out = io.StringIO()
        call_command('commission_plan_terms_report', as_of='2025-06-01', stdout=out)
        text = out.getvalue()
        self.assertIn('READ-ONLY', text)
        self.assertIn('Current profile terms', text)
        self.assertIn('CommissionPlanHistory', text)
        self.assertIn('effective 2025-01-01', text)
        self.assertIn('CapPlanPeriod rows', text)
        self.assertIn('split=12.500%', text)
        self.assertIn('annual_cap=$12,000.00', text)
        self.assertIn('Applicable CapPlanPeriod on 2025-06-01', text)
        self.assertNotIn('Report Moved', text)
        out2 = io.StringIO()
        call_command('commission_plan_terms_report', as_of='2025-06-01', stdout=out2)
        self.assertEqual(text, out2.getvalue())
        out3 = io.StringIO()
        call_command('commission_plan_terms_report', as_of='2025-06-01', all=True, stdout=out3)
        self.assertIn('Report Moved', out3.getvalue())
        after = {model.__name__: model.objects.count() for model in models_to_count}
        self.assertEqual(before, after)
        self.assertIn('No database records were created, changed or deleted', text)
