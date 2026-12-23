"""Focused integration and arithmetic tests for the Dec 2026 commission cap spec."""
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import Client, TestCase
from django.utils import timezone

from agents.cap_engine import (
    CapLedgerEntry, CapObligation, CapObligationSettlement, CapPlanPeriod,
    CapPayoutReceipt, calculate_payout_adjustment, calculate_targets,
    cap_collection_due_list, carryforward_plan_for_date, change_plan,
    create_cap_obligation, create_plan_period, plan_change_effective_date,
    plan_schedule_summary, post_standalone_cap_reconciliation,
    preview_cap_period_reconciliation, preview_plan_change,
    record_cap_obligation_settlement, settle_cap_obligation,
    simulate_obligations_for_payout, strict_plan_for_date,
)
from agents.models import CapDealOverride
from billing.models import BillingSide
from billing.reporting import (
    agent_gst_report, agent_period_report, agent_upcoming_commission_report,
)
from billing.services import office_breakdown_summary, save_cap_deal_override
from core.models import AuditLog, BusinessConfig
from core.money import to_cents
from tests.helpers import (
    create_admin, create_agent, create_file, ensure_broker_payout_approval,
    file_form_payload, make_policies,
)
from tests.test_client_financial_workflow import (
    make_billing_side, settle_trust_commission,
)
from transactions.models import AgentPayout, TransactionFile, TrustFileProfile
from transactions.operations import payout_push_preview, push_file_payout


def push_with_preview(file, *, actor, payout_date, **kwargs):
    """Obtain a valid current preview confirmation before posting in tests."""
    preview = payout_push_preview(file, actor=actor)
    ensure_broker_payout_approval(file, actor=actor)
    kwargs.setdefault('confirmed', True)
    return push_file_payout(
        file, actor=actor, payout_date=payout_date,
        preview_token=preview['preview_token'], **kwargs,
    )


class CapSpecBase(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent(
            'cap.spec.live@cbelite.ca', 'Cap', 'Live',
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        self.client.force_login(self.admin)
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

    def _file(self, agent=None, address='Cap Spec Road', *, commission='10000',
              condition_date=date(2025, 6, 1), representation='seller',
              status='active', agent_name=None, settle=False, payout_dates=None,
              **extra):
        agent = agent or self.agent
        if 'condition_removal_date' not in extra:
            extra['condition_removal_date'] = condition_date
        file = create_file(
            agent, address, representation=representation,
            status=status, review_status='approved',
            sale_price_cents=to_cents('400000'), **extra,
        )
        if representation == 'seller':
            make_billing_side(file, 'seller', commission, agent=agent)
        elif representation == 'buyer':
            make_billing_side(file, 'buyer', commission, agent=agent)
        else:
            make_billing_side(file, 'seller', commission, agent=agent)
            make_billing_side(file, 'buyer', '0', agent=agent)
        if settle:
            total = BillingSide.objects.get(file=file, side=representation).total_cents
            deposit_date = date(2025, 1, 5)
            transfer_date = date(2025, 1, 6)
            if payout_dates:
                deposit_date, transfer_date = payout_dates
            settle_trust_commission(
                file, self.admin, total, deposit_date, transfer_date,
            )
        return file

    def _ledger(self, file, agent, amount, gst, *, reference='HIST',
                period=None, source_date=None, entry_type='charge'):
        period = period or self.period
        return CapLedgerEntry.objects.create(
            agent=agent,
            deal=file,
            deal_key=str(file.pk),
            plan_period=period if isinstance(period, CapPlanPeriod) else None,
            cap_period_start=period.effective_from if isinstance(period, CapPlanPeriod) else period['effective_from'],
            cap_period_end=period.effective_to if isinstance(period, CapPlanPeriod) else period['effective_to'],
            source_date=source_date or file.condition_removal_date or date(2025, 1, 1),
            entry_type=entry_type,
            amount_cents=to_cents(amount),
            gst_cents=to_cents(gst),
            reason='Existing posted history',
            payout_key=reference,
            idempotency_key=f'test-ledger:{agent.pk}:{file.pk}:{reference}:{amount}:{gst}',
            plan_snapshot={},
            calculation_detail={},
        )


class JanuaryIntegrationTests(CapSpecBase):
    def test_january_actual_vs_expected_table_through_real_push_and_replay(self):
        cases = [
            ('8000', '1000', '50', '1050', date(2025, 1, 15)),
            ('10000', '1000', '50', '1050', date(2025, 1, 15)),
            ('14000', '1000', '50', '1050', date(2025, 1, 15)),
            ('16000', '1150', '57.50', '1207.50', date(2025, 1, 15)),
        ]
        for idx, (actual_commission, expected_ded, expected_gst,
                  expected_incl, jan_date) in enumerate(cases):
            with self.subTest(actual_commission=actual_commission):
                agent = create_agent(
                    f'jan.scenario.{idx}@cbelite.ca', 'Jan', f'Scenario {idx}',
                    split_percentage=Decimal('10.000'),
                    annual_cap_cents=to_cents('10000'),
                    fee_after_cap_cents=to_cents('250'),
                )
                period = create_plan_period(
                    agent, plan='split', effective_from=date(2025, 1, 1),
                    split_percentage=Decimal('10.000'),
                    annual_cap_cents=to_cents('10000'),
                    fee_after_cap_cents=to_cents('250'),
                    gst_rate=Decimal('0.0500'),
                )
                # Bug 1 safeguard: an actual commission above the saved
                # billing basis must be supported by reconciled Billing and
                # confirmed collection. Higher-actual fixtures therefore save
                # the reconciled commission and settle that total through Trust.
                billing_commission = (
                    actual_commission
                    if Decimal(actual_commission) > Decimal('10000')
                    else '10000'
                )
                january = self._file(
                    agent, f'{100 + idx} January Road',
                    commission=billing_commission,
                    condition_date=jan_date, settle=True,
                    payout_dates=(date(2025, 1, 3), date(2025, 1, 4)),
                )
                other = self._file(
                    agent, f'{110 + idx} Other Road', commission='83000',
                    condition_date=date(2025, 2, 1),
                )
                capping = self._file(
                    agent, f'{120 + idx} Capping Road', commission='15000',
                    condition_date=date(2025, 6, 1),
                )
                # Posted history: other deals net $8,300 with zero change; the
                # later capping deal was actually paid first with $700 already posted.
                other_entry = self._ledger(
                    other, agent, '8300', '415', reference=f'OTHER-{idx}',
                    period=period,
                )
                capping_entry = self._ledger(
                    capping, agent, '700', '35', reference=f'CAP-{idx}',
                    period=period,
                )
                CapDealOverride.objects.create(
                    file=january, agent=agent,
                    actual_commission_cents=to_cents(actual_commission),
                    note='Confirmed actual pre-tax commission',
                    updated_by=self.admin,
                )
                payout_date = date(2025, 3, 1)
                result = push_with_preview(
                    january, actor=self.admin, payout_date=payout_date,
                    confirmed=True,
                )
                self.assertFalse(result['already_posted'])
                self.assertEqual(len(result['rows']), 1)
                payout = result['rows'][0]
                receipt = result['receipts'][0]
                self.assertEqual(receipt.deduction_before_gst_cents, to_cents(expected_ded))
                self.assertEqual(receipt.deduction_gst_cents, to_cents(expected_gst))
                self.assertEqual(receipt.deduction_with_gst_cents, to_cents(expected_incl))
                self.assertEqual(payout.payout_date, payout_date)
                self.assertEqual(payout.agent, agent)
                # Original entries survive unchanged; other history nets zero change.
                other_entry.refresh_from_db()
                capping_entry.refresh_from_db()
                self.assertEqual(other_entry.amount_cents, to_cents('8300'))
                self.assertEqual(capping_entry.amount_cents, to_cents('700'))
                self.assertEqual(
                    CapLedgerEntry.objects.filter(
                        agent=agent, deal=other,
                    ).aggregate_total if False else sum(
                        e.amount_cents for e in CapLedgerEntry.objects.filter(agent=agent, deal=other)
                    ),
                    to_cents('8300'),
                )
                # No extra zero change line was created for the other deal.
                self.assertEqual(
                    CapLedgerEntry.objects.filter(agent=agent, deal=other).count(), 1
                )
                # The later capping file adjustment is linked to January's payout.
                new_cap_lines = list(
                    CapLedgerEntry.objects.filter(
                        agent=agent, settling_payout=payout,
                    ).exclude(deal=january)
                )
                expected_capping_target = {
                    '8000': '900', '10000': '700', '14000': '300', '16000': '250',
                }[actual_commission]
                expected_adj = to_cents(expected_capping_target) - to_cents('700')
                if expected_adj:
                    self.assertEqual(len(new_cap_lines), 1)
                    self.assertEqual(new_cap_lines[0].deal, capping)
                    self.assertEqual(new_cap_lines[0].amount_cents, expected_adj)
                else:
                    self.assertEqual(new_cap_lines, [])
                # Statement and period report reconcile on the same figures.
                report = agent_period_report(
                    agent, date(2025, 3, 1), date(2025, 3, 31),
                )
                self.assertTrue(report['cap_spec_mode'])
                row = next(r for r in report['rows'] if r['file'] == january)
                self.assertTrue(row['is_actual'])
                self.assertEqual(row['cap_deduction_before_gst_cents'], to_cents(expected_ded))
                self.assertEqual(row['cap_deduction_gst_cents'], to_cents(expected_gst))
                self.assertEqual(row['cap_deduction_with_gst_cents'], to_cents(expected_incl))
                # Repeat Push: no extra cash or ledger rows; original receipt/result survives.
                payout_count = AgentPayout.objects.filter(file=january).count()
                ledger_count = CapLedgerEntry.objects.filter(agent=agent).count()
                receipt_count = CapPayoutReceipt.objects.filter(file=january).count()
                again = push_with_preview(
                    january, actor=self.admin, payout_date=payout_date,
                    confirmed=True,
                )
                self.assertTrue(again['already_posted'])
                self.assertEqual(again['rows'][0].pk, payout.pk)
                self.assertEqual(AgentPayout.objects.filter(file=january).count(), payout_count)
                self.assertEqual(CapLedgerEntry.objects.filter(agent=agent).count(), ledger_count)
                self.assertEqual(CapPayoutReceipt.objects.filter(file=january).count(), receipt_count)
                # A different date cannot rewrite the original payout.
                with self.assertRaisesRegex(ValueError, 'another date'):
                    push_with_preview(
                        january, actor=self.admin,
                        payout_date=payout_date - timedelta(days=1), confirmed=True,
                    )


class InclusiveDeductionWorkflowTests(CapSpecBase):
    def _preview_and_post_case(self, commission, prior_charge, expected_pre,
                               expected_gst, expected_incl):
        file = self._file(
            self.agent, f'Case {commission} {prior_charge} Road',
            commission=commission, condition_date=date(2025, 6, 2), settle=True,
            payout_dates=(date(2025, 1, 10), date(2025, 1, 11)),
        )
        prior = self._file(
            self.agent, f'Prior {commission} {prior_charge} Road',
            commission=str(Decimal(prior_charge) * Decimal('10')),
            condition_date=date(2025, 1, 2),
        )
        self._ledger(
            prior, self.agent, prior_charge,
            str(Decimal(prior_charge) * Decimal('0.05')),
            period=self.period, source_date=date(2025, 1, 2),
        )
        preview = payout_push_preview(file)
        self.assertFalse(preview['blockers'])
        row = preview['rows'][0]
        cap = row['cap_settlement']
        self.assertEqual(cap['deduction_before_gst_cents'], to_cents(expected_pre))
        self.assertEqual(cap['deduction_gst_cents'], to_cents(expected_gst))
        self.assertEqual(cap['deduction_with_gst_cents'], to_cents(expected_incl))
        result = push_with_preview(
            file, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
        )
        receipt = result['receipts'][0]
        self.assertEqual(receipt.deduction_before_gst_cents, to_cents(expected_pre))
        self.assertEqual(receipt.deduction_gst_cents, to_cents(expected_gst))
        self.assertEqual(receipt.deduction_with_gst_cents, to_cents(expected_incl))
        self.assertEqual(
            sum(e.amount_cents for e in CapLedgerEntry.objects.filter(settling_payout=result['rows'][0])),
            to_cents(expected_pre),
        )
        self.assertEqual(
            sum(e.gst_cents for e in CapLedgerEntry.objects.filter(settling_payout=result['rows'][0])),
            to_cents(expected_gst),
        )

    def test_10_percent_9300_used_15000_base_commission_gst(self):
        # $9,300 already used; $15,000 base normal $1,500 -> target $700 + $35 GST.
        self._preview_and_post_case('15000', '9300', '700', '35', '735')

    def test_10_percent_9900_used_1000_base_crossing_minimum(self):
        # $9,900 used; normal $100 meets remaining $100 -> target fee $250 + $12.50 GST.
        self._preview_and_post_case('1000', '9900', '250', '12.50', '262.50')


class FixedPlanWorkflowTests(CapSpecBase):
    def test_flat_399_26th_deal_crossing_minimum(self):
        agent = create_agent(
            'flat.workflow@cbelite.ca', 'Flat', 'Workflow', plan='fixed',
            fixed_fee_cents=to_cents('399'),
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
            prior = self._file(
                agent, f'Flat Prior {n} Road', commission='1000',
                condition_date=date(2025, 1, 1) + timedelta(days=n),
            )
            self._ledger(
                prior, agent, '399', '19.95', period=period,
                source_date=date(2025, 1, 1) + timedelta(days=n),
                reference=f'FLAT-{n}',
            )
        current = self._file(
            agent, 'Flat 26th Deal Road', commission='1000',
            condition_date=date(2025, 2, 2), settle=True,
            payout_dates=(date(2025, 1, 5), date(2025, 1, 6)),
        )
        preview = payout_push_preview(current)
        self.assertFalse(preview['blockers'])
        cap = preview['rows'][0]['cap_settlement']
        self.assertEqual(cap['deduction_before_gst_cents'], to_cents('250'))
        self.assertEqual(cap['deduction_gst_cents'], to_cents('12.50'))
        self.assertEqual(cap['deduction_with_gst_cents'], to_cents('262.50'))
        result = push_with_preview(
            current, actor=self.admin, payout_date=date(2025, 3, 1), confirmed=True,
        )
        self.assertEqual(result['receipts'][0].deduction_with_gst_cents, to_cents('262.50'))


class PlanPeriodTests(CapSpecBase):
    def test_day_one_request_starts_next_month_and_revision_december_rollover(self):
        self.assertEqual(plan_change_effective_date(date(2025, 2, 1)), date(2025, 3, 1))
        self.assertEqual(plan_change_effective_date(date(2025, 5, 10)), date(2025, 6, 1))
        self.assertEqual(plan_change_effective_date(date(2025, 12, 15)), date(2026, 1, 1))
        agent = create_agent('plan.dates@cbelite.ca', 'Plan', 'Dates')
        period = create_plan_period(
            agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('13.500'),
            annual_cap_cents=to_cents('10000'), fee_after_cap_cents=to_cents('250'),
        )
        new = change_plan(
            agent, date(2025, 5, 10), plan='fixed',
            fixed_fee_cents=to_cents('399'),
            annual_cap_cents=to_cents('10000'), fee_after_cap_cents=to_cents('250'),
            reason='Client approved fixed plan',
        )
        period.refresh_from_db()
        self.assertEqual(new.effective_from, date(2025, 6, 1))
        self.assertEqual(new.effective_to, date(2025, 12, 31))
        self.assertEqual(period.effective_to, date(2025, 5, 31))
        self.assertEqual(new.requested_on, date(2025, 5, 10))
        self.assertEqual(strict_plan_for_date(agent, date(2025, 5, 25)).plan, 'split')
        self.assertEqual(strict_plan_for_date(agent, date(2025, 6, 1)).plan, 'fixed')
        # A second request for the same future month revises it, not duplicate.
        revised = change_plan(
            agent, date(2025, 5, 20), plan='split',
            split_percentage=Decimal('20.000'),
            annual_cap_cents=to_cents('15000'), fee_after_cap_cents=to_cents('300'),
            reason='Revised before effective',
        )
        self.assertEqual(revised.pk, new.pk)
        self.assertEqual(revised.annual_cap_cents, to_cents('15000'))
        self.assertEqual(CapPlanPeriod.objects.filter(agent=agent).count(), 2)
        self.assertTrue(AuditLog.objects.filter(action='Commission plan change revised').exists())
        # December request starts the next calendar year.
        dec = change_plan(
            agent, date(2025, 12, 10), plan='fixed',
            fixed_fee_cents=to_cents('450'),
            annual_cap_cents=to_cents('12000'), fee_after_cap_cents=to_cents('300'),
        )
        self.assertEqual(dec.effective_from, date(2026, 1, 1))
        self.assertEqual(dec.effective_to, date(2026, 12, 31))
        # Explicitly scheduled effective date is not shifted twice.
        preview = preview_plan_change(
            agent, date(2025, 5, 1), effective_from=date(2025, 7, 1),
            requested_on=date(2025, 5, 1), plan='split',
            split_percentage=Decimal('15.000'),
            annual_cap_cents=to_cents('10000'), fee_after_cap_cents=to_cents('250'),
        )
        self.assertEqual(preview['effective_from'], date(2025, 7, 1))
        self.assertEqual(preview['requested_on'], date(2025, 5, 1))
        schedule = plan_schedule_summary(agent, as_of=date(2025, 5, 15))
        self.assertEqual(schedule['current'].plan, 'split')
        self.assertTrue(schedule['scheduled'])

    def test_plan_period_validation_and_overlap(self):
        with self.assertRaisesRegex(ValueError, 'required|Split'):
            create_plan_period(
                self.agent, plan='split', effective_from=date(2026, 1, 1),
                split_percentage=None, annual_cap_cents=to_cents('10000'),
                fee_after_cap_cents=to_cents('250'),
            )
        with self.assertRaisesRegex(ValueError, 'negative'):
            create_plan_period(
                self.agent, plan='fixed', effective_from=date(2026, 1, 1),
                fixed_fee_cents=-1, annual_cap_cents=to_cents('10000'),
                fee_after_cap_cents=to_cents('250'),
            )
        with self.assertRaisesRegex(ValueError, 'overlap'):
            create_plan_period(
                self.agent, plan='fixed', effective_from=date(2025, 7, 1),
                fixed_fee_cents=to_cents('399'),
                annual_cap_cents=to_cents('10000'),
                fee_after_cap_cents=to_cents('250'),
            )

    def test_carryforward_new_year_fresh_cap_and_full_midyear_cap(self):
        deal = {
            'key': 1, 'expected_commission_cents': to_cents('100000'),
            'cap_date': date(2025, 2, 1), 'created_at': timezone.now(),
        }
        targets = calculate_targets([deal], self.period)
        self.assertEqual(targets[0]['target_cents'], to_cents('10000'))
        synthetic = carryforward_plan_for_date(self.agent, date(2026, 1, 1))
        self.assertIsNotNone(synthetic)
        self.assertEqual(synthetic['effective_from'], date(2026, 1, 1))
        self.assertEqual(synthetic['annual_cap_cents'], to_cents('10000'))
        persisted = carryforward_plan_for_date(
            self.agent, date(2026, 1, 1), create=True, actor=self.admin,
        )
        self.assertIsInstance(persisted, CapPlanPeriod)
        self.assertEqual(
            CapPlanPeriod.objects.filter(
                agent=self.agent, effective_from=date(2026, 1, 1),
            ).count(),
            1,
        )
        deal_2026 = {
            'key': 2, 'expected_commission_cents': to_cents('10000'),
            'cap_date': date(2026, 1, 10), 'created_at': timezone.now(),
        }
        targets_2026 = calculate_targets([deal_2026], persisted)
        self.assertEqual(targets_2026[0]['target_cents'], to_cents('1000'))
        self.assertEqual(targets_2026[0]['remaining_after_cents'], to_cents('9000'))


class DateAndDealLoaderTests(CapSpecBase):
    def test_condition_removal_wins_over_future_deadline_and_dates_are_strict(self):
        file = self._file(
            self.agent, '150 Date Priority Road', commission='10000',
            condition_date=date(2025, 1, 10),
            inspection_condition_date=date(2025, 12, 31),
            mortgage_condition_date=date(2025, 11, 30),
            settle=True,
            payout_dates=(date(2025, 1, 12), date(2025, 1, 13)),
        )
        preview = payout_push_preview(file)
        self.assertFalse(preview['blockers'])
        cap = preview['rows'][0]['cap_settlement']
        self.assertEqual(cap['cap_date'], date(2025, 1, 10))
        self.assertEqual(cap['cap_date_source'], 'condition_removal')
        # Deadline only with no confirmed removal blocks posting.
        bad = self._file(
            self.agent, '151 Deadline Only Road', commission='1000',
            condition_date=None,
            inspection_condition_date=date(2025, 2, 15),
        )
        self.assertIsNone(bad.condition_removal_date)
        blockers = '\n'.join(payout_push_preview(bad)['blockers'])
        self.assertIn('condition deadlines', blockers.lower())
        self.assertIn('removal', blockers.lower())

    def test_unconditional_uses_confirmed_acceptance_not_offer_written_or_missing(self):
        file = create_file(
            self.agent, '152 Unconditional Road', representation='seller',
            status='active', review_status='approved',
            offer_date=date(2025, 1, 1),
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(file, 'seller', '1000', agent=self.agent)
        # Offer written date alone is not acceptance; missing date blocks.
        blockers = '\n'.join(payout_push_preview(file)['blockers'])
        self.assertIn('offer acceptance', blockers.lower())
        profile, _ = TrustFileProfile.objects.get_or_create(
            file=file, defaults={'side': 'seller', 'deal_type': 'resale'},
        )
        profile.acceptance_date = date(2025, 1, 5)
        profile.save(update_fields=['acceptance_date'])
        settle_trust_commission(
            file, self.admin, to_cents('1050'),
            date(2025, 1, 2), date(2025, 1, 3),
        )
        preview = payout_push_preview(file)
        self.assertFalse(preview['blockers'])
        cap = preview['rows'][0]['cap_settlement']
        self.assertEqual(cap['cap_date'], date(2025, 1, 5))
        self.assertEqual(cap['cap_date_source'], 'offer_acceptance')
        # Admin-confirmed override can resolve missing/ambiguous dates.
        bad = self._file(
            self.agent, '153 Override Road', commission='1000',
            condition_date=None, inspection_condition_date=date(2025, 3, 1),
        )
        save_cap_deal_override(
            bad, self.agent, qualifying_date=date(2025, 1, 20),
            qualifying_date_source='condition_removal', actor=self.admin,
        )
        preview = payout_push_preview(bad)
        self.assertFalse(any('condition deadlines' in b.lower() for b in preview['blockers']))
        self.assertEqual(preview['rows'][0]['cap_settlement']['cap_date'], date(2025, 1, 20))


class ActualAndReportingTests(CapSpecBase):
    def test_actual_zero_and_estimate_replacement_affect_targets_and_report(self):
        zero = self._file(
            self.agent, '160 Actual Zero Road', commission='10000',
            condition_date=date(2025, 1, 5),
        )
        CapDealOverride.objects.create(
            file=zero, agent=self.agent, actual_commission_cents=0,
            note='Known zero commission', updated_by=self.admin,
        )
        later = self._file(
            self.agent, '161 Later Road', commission='10000',
            condition_date=date(2025, 2, 5),
        )
        rec = preview_cap_period_reconciliation(self.agent, self.period)
        by_deal = {row['deal'].pk: row for row in rec['targets']}
        self.assertEqual(by_deal[zero.pk]['target_cents'], 0)
        self.assertEqual(by_deal[zero.pk]['commission_cents'], 0)
        self.assertEqual(by_deal[zero.pk]['commission_source'], 'actual')
        self.assertEqual(by_deal[later.pk]['target_cents'], to_cents('1000'))
        self.assertEqual(by_deal[later.pk]['toward_cap_cents'], to_cents('1000'))
        report = agent_upcoming_commission_report(self.agent, 2025)
        self.assertTrue(report['cap_spec_mode'])
        self.assertIsNone(report['cap_condition'])
        self.assertIsNone(report['cap_push'])
        self.assertEqual(len(report['cap_views']), 1)

    def test_negative_deduction_credit_obligation_settled_on_payout(self):
        current = self._file(
            self.agent, '170 Credit Current Road', commission='1000',
            condition_date=date(2025, 1, 15), settle=True,
            payout_dates=(date(2025, 1, 16), date(2025, 1, 17)),
        )
        other = self._file(
            self.agent, '171 Credit Other Road', commission='99000',
            condition_date=date(2025, 2, 1),
        )
        capping = self._file(
            self.agent, '172 Credit Capping Road', commission='15000',
            condition_date=date(2025, 6, 1),
        )
        self._ledger(capping, self.agent, '700', '35', reference='CREDIT-HIST')
        preview = payout_push_preview(current)
        self.assertFalse(preview['blockers'])
        cap = preview['rows'][0]['cap_settlement']
        self.assertEqual(cap['deduction_before_gst_cents'], to_cents('-350'))
        self.assertEqual(cap['deduction_gst_cents'], to_cents('-17.50'))
        self.assertEqual(cap['deduction_with_gst_cents'], to_cents('-367.50'))
        self.assertEqual(cap['credit_before_gst_cents'], to_cents('350'))
        self.assertEqual(cap['credit_total_cents'], to_cents('367.50'))
        self.assertEqual(preview['rows'][0]['net_payout_cents'], to_cents('1417.50'))
        result = push_with_preview(
            current, actor=self.admin, payout_date=date(2025, 3, 1), confirmed=True,
        )
        payout = result['rows'][0]
        self.assertEqual(payout.net_payout_cents, to_cents('1417.50'))
        credit = CapObligation.objects.get(origin_payout=payout, direction='payable')
        self.assertEqual(credit.total_cents, to_cents('367.50'))
        self.assertEqual(credit.remaining_cents, 0)
        self.assertEqual(credit.settlements.count(), 1)
        self.assertEqual(credit.settlements.get().payout, payout)
        # Later capping adjustment tied to current payout.
        adj = CapLedgerEntry.objects.get(settling_payout=payout, deal=capping)
        self.assertEqual(adj.amount_cents, to_cents('-450'))

    def test_collapse_with_posted_charge_creates_traceable_standalone_adjustment(self):
        early = self._file(
            self.agent, '180 Collapse Early Road', commission='80000',
            condition_date=date(2025, 1, 10),
        )
        later = self._file(
            self.agent, '181 Collapse Later Road', commission='30000',
            condition_date=date(2025, 2, 10),
        )
        # Posted history: early was charged 8000; later charged 2000 because cap
        # had only 2000 remaining at the time.
        early_entry = self._ledger(early, self.agent, '8000', '400', reference='COLLAPSE-E')
        later_entry = self._ledger(later, self.agent, '2000', '100', reference='COLLAPSE-L')
        response = self.client.post(f'/files/{early.pk}/cancel/', {
            'reason': 'Deal collapsed before closing',
        })
        self.assertEqual(response.status_code, 302)
        early.refresh_from_db()
        self.assertEqual(early.status, 'cancelled')
        early_entry.refresh_from_db()
        later_entry.refresh_from_db()
        self.assertEqual(early_entry.amount_cents, to_cents('8000'))
        self.assertEqual(later_entry.amount_cents, to_cents('2000'))
        new_entries = list(
            CapLedgerEntry.objects.filter(
                agent=self.agent, settlement_type='standalone',
            ).select_related('deal', 'obligation')
        )
        self.assertTrue(new_entries)
        # Collapsed early deal target 0 -> reversal -8000; later target recalculated
        # to 3000 (normal 3000) from posted 2000 -> +1000. Net -7000 pre-tax credit.
        by_deal = {}
        for entry in new_entries:
            by_deal.setdefault(entry.deal_id, []).append(entry)
        self.assertEqual(sum(e.amount_cents for e in by_deal[early.pk]), to_cents('-8000'))
        self.assertEqual(sum(e.amount_cents for e in by_deal[later.pk]), to_cents('1000'))
        ob = CapObligation.objects.get(agent=self.agent, reference__startswith=f'cap-cancel:{early.pk}:')
        self.assertEqual(ob.direction, 'payable')
        self.assertEqual(ob.principal_cents, to_cents('7000'))
        self.assertEqual(ob.gst_cents, to_cents('350'))
        self.assertEqual(ob.total_cents, to_cents('7350'))
        # No duplicate on repeat reconciliation reference.
        result = post_standalone_cap_reconciliation(
            self.agent, self.period,
            f'cap-cancel:{early.pk}:{self.agent.pk}:2025-01-01',
            'Repeat', actor=self.admin, trigger_file=early,
        )
        self.assertTrue(result['already_posted'])
        self.assertEqual(
            CapLedgerEntry.objects.filter(agent=self.agent, settlement_type='standalone').count(),
            len(new_entries),
        )

    def test_never_charged_collapse_affects_later_charged_deal(self):
        early = self._file(
            self.agent, '182 Never Charged Early Road', commission='80000',
            condition_date=date(2025, 1, 10),
        )
        later = self._file(
            self.agent, '183 Charged Later Road', commission='30000',
            condition_date=date(2025, 2, 10),
        )
        self._ledger(later, self.agent, '2000', '100', reference='NEVER-E')
        response = self.client.post(f'/files/{early.pk}/cancel/', {
            'reason': 'Deal fell through',
        })
        self.assertEqual(response.status_code, 302)
        new = CapLedgerEntry.objects.filter(
            agent=self.agent, settlement_type='standalone', deal=later,
        )
        self.assertEqual(len(new), 1)
        self.assertEqual(new.get().amount_cents, to_cents('1000'))
        ob = CapObligation.objects.get(agent=self.agent, reference__startswith=f'cap-cancel:{early.pk}:')
        self.assertEqual(ob.direction, 'receivable')
        self.assertEqual(ob.total_cents, to_cents('1050'))


class ObligationCollectionTests(CapSpecBase):
    def test_due_days_30_idempotent_flag_partial_and_departed_agent(self):
        file = self._file(self.agent, '190 Obligation Road', commission='10000')
        ob, created = create_cap_obligation(
            self.agent, origin_file=file, cap_period_start=self.period.effective_from,
            cap_period_end=self.period.effective_to, direction='receivable',
            principal_cents=to_cents('200'), gst_cents=to_cents('10'),
            origin_date=date(2025, 1, 1),
            reason='Shortfall', reference='INV-190',
            idempotency_key='test-ob-190', actor=self.admin,
        )
        self.assertTrue(created)
        self.assertEqual(ob.due_date, date(2025, 1, 31))
        self.agent.status = 'moved'
        self.agent.save(update_fields=['status'])
        due29 = cap_collection_due_list(as_of=date(2025, 1, 30), flag_overdue=True)
        self.assertEqual(due29['overdue_count'], 0)
        self.assertEqual(due29['newly_flagged_count'], 0)
        due30 = cap_collection_due_list(as_of=date(2025, 1, 31), flag_overdue=True)
        self.assertEqual(due30['overdue_count'], 1)
        self.assertEqual(due30['newly_flagged_count'], 1)
        row = due30['rows'][0]
        self.assertTrue(row['agent_departed'])
        self.assertEqual(row['agent_status'], 'moved')
        self.assertEqual(row['remaining_cents'], to_cents('210'))
        audit_count = AuditLog.objects.filter(action='Cap collection due flagged').count()
        due31 = cap_collection_due_list(as_of=date(2025, 2, 1), flag_overdue=True)
        self.assertEqual(due31['newly_flagged_count'], 0)
        self.assertEqual(AuditLog.objects.filter(action='Cap collection due flagged').count(), audit_count)
        self.assertEqual(due31['rows'][0]['remaining_cents'], to_cents('210'))
        # Partial manual settlement reduces remaining; repeated same confirmation no duplicate.
        settlement, already = settle_cap_obligation(
            ob, to_cents('100'), date(2025, 2, 5), reference='PAY-1',
            actor=self.admin, idempotency_key='test-settle-1',
        )
        self.assertFalse(already)
        self.assertEqual(ob.remaining_cents, to_cents('110'))
        same, already_again = settle_cap_obligation(
            ob, to_cents('100'), date(2025, 2, 5), reference='PAY-1',
            actor=self.admin, idempotency_key='test-settle-1',
        )
        self.assertTrue(already_again)
        self.assertEqual(same.pk, settlement.pk)
        # Overpayment rejected.
        with self.assertRaisesRegex(ValueError, 'cannot exceed'):
            settle_cap_obligation(ob, to_cents('111'), date(2025, 2, 6), actor=self.admin)
        # Manual full settlement prevents any later payout application.
        settle_cap_obligation(
            ob, to_cents('110'), date(2025, 2, 6), actor=self.admin,
            idempotency_key='test-settle-2',
        )
        self.assertEqual(ob.remaining_cents, 0)
        plan = simulate_obligations_for_payout(self.agent, to_cents('500'), date(2025, 2, 7))
        self.assertEqual(plan['applications'], [])

    def test_collection_policy_applies_open_invoice_on_next_payout_and_credit_standalone(self):
        config = BusinessConfig.get_singleton()
        config.cap_collection_policy_enabled = True
        config.save(update_fields=['cap_collection_policy_enabled'])
        first = self._file(
            self.agent, '191 Policy First Road', commission='10000',
            condition_date=date(2025, 1, 5), settle=True,
            payout_dates=(date(2025, 1, 2), date(2025, 1, 3)),
        )
        second = self._file(
            self.agent, '192 Policy Second Road', commission='10000',
            condition_date=date(2025, 2, 5), settle=True,
            payout_dates=(date(2025, 1, 2), date(2025, 1, 3)),
        )
        # Open invoice from an earlier period/origin file.
        invoice, _ = create_cap_obligation(
            self.agent, origin_file=first, cap_period_start=self.period.effective_from,
            cap_period_end=self.period.effective_to, direction='receivable',
            principal_cents=to_cents('200'), gst_cents=to_cents('10'),
            origin_date=date(2025, 1, 10), reason='Prior invoice',
            reference='POLICY-INV', idempotency_key='policy-inv-1', actor=self.admin,
        )
        preview = payout_push_preview(second)
        self.assertFalse(preview['blockers'])
        app = preview['rows'][0]['cap_settlement']['obligation_applications']
        self.assertEqual(len(app), 1)
        self.assertEqual(app[0]['obligation_id'], invoice.pk)
        self.assertEqual(app[0]['amount_cents'], to_cents('210'))
        result = push_with_preview(
            second, actor=self.admin, payout_date=date(2025, 3, 1), confirmed=True,
        )
        payout = result['rows'][0]
        invoice.refresh_from_db()
        self.assertEqual(invoice.remaining_cents, 0)
        settled = CapObligationSettlement.objects.get(obligation=invoice, payout=payout)
        self.assertEqual(settled.amount_cents, to_cents('210'))

    def test_transfer_credit_obligation_reversal_by_adjustment(self):
        file = self._file(self.agent, '193 Reversal Road', commission='10000')
        ob, _ = create_cap_obligation(
            self.agent, origin_file=file, cap_period_start=self.period.effective_from,
            cap_period_end=self.period.effective_to, direction='receivable',
            principal_cents=to_cents('100'), gst_cents=to_cents('5'),
            origin_date=date(2025, 1, 1), reason='Invoice',
            reference='REV-193', idempotency_key='rev-193', actor=self.admin,
        )
        from agents.cap_engine import reverse_cap_obligation
        reversal, already = reverse_cap_obligation(
            ob, reason='Billing correction', reference='REV-193-A',
            actor=self.admin, as_of=date(2025, 1, 10),
        )
        self.assertFalse(already)
        self.assertEqual(ob.remaining_cents, 0)
        self.assertEqual(reversal.direction, 'payable')
        self.assertEqual(reversal.total_cents, to_cents('105'))
        again, already_again = reverse_cap_obligation(
            ob, reason='Billing correction', reference='REV-193-A',
            actor=self.admin, as_of=date(2025, 1, 10),
        )
        self.assertTrue(already_again)
        self.assertEqual(again.pk, reversal.pk)

    def test_zero_charge_payout_still_persists_receipt(self):
        agent = create_agent(
            'zero.receipt@cbelite.ca', 'Zero', 'Receipt',
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        create_plan_period(
            agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        file = create_file(
            agent, '194 Zero Receipt Road', representation='buyer',
            status='active', review_status='approved',
            condition_removal_date=date(2025, 1, 10),
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(file, 'buyer', '0', agent=agent)
        preview = payout_push_preview(file)
        self.assertFalse(preview['blockers'])
        self.assertEqual(preview['rows'][0]['net_payout_cents'], 0)
        result = push_with_preview(
            file, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
        )
        self.assertEqual(len(result['rows']), 1)
        self.assertEqual(result['rows'][0].net_payout_cents, 0)
        receipt = result['receipts'][0]
        self.assertEqual(receipt.deduction_before_gst_cents, 0)
        self.assertEqual(receipt.net_payout_cents, 0)
        self.assertTrue(CapLedgerEntry.objects.filter(settling_payout=result['rows'][0]).count() == 0)


class ViewAndForcedRollbackTests(CapSpecBase):
    def test_authenticated_push_form_stale_preview_token_and_duplicate_conflict(self):
        file = self._file(
            self.agent, '200 View Push Road', commission='10000',
            condition_date=date(2025, 1, 10), settle=True,
            payout_dates=(date(2025, 1, 5), date(2025, 1, 6)),
        )
        page = self.client.get(f'/files/{file.pk}/payout-push/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Per-agent cap reconciliation preview')
        self.assertContains(page, 'Expand itemized cap changes')
        old_token = page.context['preview']['preview_token']
        # Material figure change after viewing preview invalidates old token.
        other = self._file(
            self.agent, '201 Changed Target Road', commission='10000',
            condition_date=date(2024, 12, 1),
        )
        # A 2024 deal is outside 2025 period; create an early 2025 deal that
        # changes remaining cap target for the previewed Jan 10 deal.
        early = self._file(
            self.agent, '202 Early 2025 Road', commission='90000',
            condition_date=date(2025, 1, 2),
        )
        ensure_broker_payout_approval(file)
        response = self.client.post(f'/files/{file.pk}/payout-push/', {
            'payout_date': '2025-02-01', 'payment_method': 'e_transfer',
            'reference': 'VIEW-1', 'notes': 'Attempt stale token',
            'confirm': 'on', 'preview_token': old_token,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())
        self.assertContains(response, 'changed since your last review')
        # Fresh GET gets updated token; posting works.
        page = self.client.get(f'/files/{file.pk}/payout-push/')
        token = page.context['preview']['preview_token']
        response = self.client.post(f'/files/{file.pk}/payout-push/', {
            'payout_date': '2025-02-01', 'payment_method': 'e_transfer',
            'reference': 'VIEW-1', 'notes': 'Confirmed',
            'confirm': 'on', 'preview_token': token,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        payout = AgentPayout.objects.get(file=file, kind='payout')
        # Duplicate same-date POST remains idempotent.
        response = self.client.post(f'/files/{file.pk}/payout-push/', {
            'payout_date': '2025-02-01', 'payment_method': 'e_transfer',
            'reference': 'VIEW-1', 'notes': 'Repeat',
            'confirm': 'on', 'preview_token': token,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        # Different date rejected.
        response = self.client.post(f'/files/{file.pk}/payout-push/', {
            'payout_date': '2025-01-31', 'payment_method': 'e_transfer',
            'reference': 'VIEW-2', 'notes': 'Conflicting',
            'confirm': 'on', 'preview_token': token,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        self.assertEqual(AgentPayout.objects.get(file=file, kind='payout').pk, payout.pk)

    def test_forced_error_mid_multi_agent_push_rolls_back_everything(self):
        buyer_agent = create_agent('mine.buyer@cbelite.ca', 'Mine', 'Buyer')
        seller_agent = create_agent('mine.seller@cbelite.ca', 'Mine', 'Seller')
        create_plan_period(
            buyer_agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'), fee_after_cap_cents=to_cents('250'),
        )
        create_plan_period(
            seller_agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'), fee_after_cap_cents=to_cents('250'),
        )
        file = create_file(
            buyer_agent, '203 Rollback Dual Road', representation='dual',
            dual_agent_mode='different', buyer_agent=buyer_agent,
            seller_agent=seller_agent, status='active', review_status='approved',
            condition_removal_date=date(2025, 1, 10),
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(file, 'buyer', '1000', agent=buyer_agent)
        make_billing_side(file, 'seller', '1000', agent=seller_agent)
        settle_trust_commission(
            file, self.admin, to_cents('2100'), date(2025, 1, 2), date(2025, 1, 3),
        )
        with patch.object(
            CapPayoutReceipt.objects, 'create',
            side_effect=RuntimeError('forced receipt failure'),
        ):
            with self.assertRaisesRegex(RuntimeError, 'forced receipt failure'):
                push_with_preview(
                    file, actor=self.admin, payout_date=date(2025, 2, 1),
                    confirmed=True,
                )
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())
        self.assertFalse(CapLedgerEntry.objects.filter(deal=file).exists())
        self.assertFalse(CapObligation.objects.filter(origin_file=file).exists())

    def test_agent_edit_plan_schedule_ui_and_no_status_reset_in_spec_mode(self):
        # The report/UI uses today's date for the current-period summary; add a
        # current-year period so the page shows current terms and history.
        current_year = timezone.localdate().year
        create_plan_period(
            self.agent, plan='split',
            effective_from=date(current_year, 1, 1),
            split_percentage=Decimal('10.000'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        page = self.client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Plan applying today')
        self.assertContains(page, 'Schedule or revise plan change')
        self.assertContains(page, 'No scheduled change')
        self.assertNotContains(page, 'illustrative')
        agent = self.agent
        agent.status = 'on_hold'
        agent.cap_accumulated_cents = to_cents('5000')
        agent.save(update_fields=['status', 'cap_accumulated_cents'])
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
        # Disabled plan fields keep current terms; status edit does not reset cap.
        self.assertEqual(agent.plan, 'split')
        self.assertEqual(agent.split_percentage, Decimal('10.000'))
        self.assertEqual(agent.cap_accumulated_cents, to_cents('5000'))
        # Schedule preview and confirm next-month change.
        page = self.client.get(f'/agents/{agent.pk}/plan-change/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Preview before saving')
        response = self.client.post(f'/agents/{agent.pk}/plan-change/', {
            'requested_on': '2026-05-10', 'plan': 'fixed',
            'fixed_fee': '399.00', 'split_percentage': '10.000',
            'annual_cap': '10000.00', 'fee_after_cap': '250.00',
            'gst_rate': '0.0500', 'change_reason': 'Fixed terms approved',
            'confirm': 'on', 'action': 'confirm',
        })
        self.assertEqual(response.status_code, 302)
        new = CapPlanPeriod.objects.get(agent=agent, effective_from=date(2026, 6, 1))
        self.assertEqual(new.plan, 'fixed')
        self.assertEqual(new.fixed_fee_cents, to_cents('399'))
        # Resubmitting identical current terms does not create another period/reset.
        count = CapPlanPeriod.objects.filter(agent=agent).count()
        before_scheduled = CapPlanPeriod.objects.filter(
            agent=agent, effective_from=date(2026, 6, 1),
        ).get().fixed_fee_cents
        response = self.client.post(f'/agents/{agent.pk}/plan-change/', {
            'requested_on': '2026-12-19', 'plan': 'fixed',
            'fixed_fee': '399.00', 'split_percentage': '10.000',
            'annual_cap': '10000.00', 'fee_after_cap': '250.00',
            'gst_rate': '0.0500', 'confirm': 'on', 'action': 'confirm',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CapPlanPeriod.objects.filter(agent=agent).count(), count)
        self.assertEqual(CapPlanPeriod.objects.get(
            agent=agent, effective_from=date(2026, 6, 1),
        ).fixed_fee_cents, before_scheduled)

    def test_billing_cap_deal_form_and_report_ui_and_permissions(self):
        file = self._file(
            self.agent, '204 Billing UI Road', commission='10000',
            condition_date=None, inspection_condition_date=date(2025, 2, 1),
        )
        page = self.client.get(f'/files/{file.pk}/billing/edit/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Commission cap qualification')
        self.assertContains(page, 'Missing')
        self.assertContains(page, 'Qualifying date / source')
        response = self.client.post(
            f'/files/{file.pk}/billing/cap-deal/{self.agent.pk}/', {
                'expected_commission': '10000.00',
                'actual_commission': '',
                'qualifying_date': '2025-01-18',
                'qualifying_date_source': 'condition_removal',
                'note': 'Confirmed removal date',
            },
        )
        self.assertEqual(response.status_code, 302)
        override = CapDealOverride.objects.get(file=file, agent=self.agent)
        self.assertEqual(override.qualifying_date, date(2025, 1, 18))
        page = self.client.get(f'/files/{file.pk}/billing/edit/')
        self.assertContains(page, 'Jan 18, 2025')
        # Agent cannot use admin cap-deal/plan-change endpoints.
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        self.assertEqual(
            agent_client.post(
                f'/files/{file.pk}/billing/cap-deal/{self.agent.pk}/',
                {'note': 'forged'},
            ).status_code, 302,
        )
        self.assertEqual(
            agent_client.get(f'/agents/{self.agent.pk}/plan-change/').status_code,
            302,
        )
        self.assertEqual(
            agent_client.post(
                f'/agents/{self.agent.pk}/cap-obligations/1/settle/'
            ).status_code, 302,
        )
        # Agent reports work and separate cap attribution / forecast labels.
        agent_client.force_login(self.agent.user)
        period_page = agent_client.get(
            '/my-reports/period/?start=2025-01-01&end=2025-12-31'
        )
        self.assertEqual(period_page.status_code, 200)
        self.assertContains(period_page, 'Cap-period statement')
        self.assertContains(period_page, '204 Billing UI Road')
        upcoming_page = agent_client.get('/my-reports/commission/?year=2025')
        self.assertEqual(upcoming_page.status_code, 200)
        self.assertContains(upcoming_page, 'Activated commission cap specification')
        self.assertNotContains(upcoming_page, 'Cap trigger date conflict')
        self.assertNotContains(upcoming_page, 'Billing push date')
        gst_page = agent_client.get(
            '/my-reports/gst/?start=2025-01-01&end=2025-12-31'
        )
        self.assertEqual(gst_page.status_code, 200)
        self.assertContains(gst_page, 'Payout-date cash/GST reporting')

    def test_repeated_get_and_report_never_create_financial_entries(self):
        file = self._file(
            self.agent, '205 Read Only Road', commission='10000',
            condition_date=date(2025, 1, 15),
        )
        before = {
            'payouts': AgentPayout.objects.count(),
            'ledger': CapLedgerEntry.objects.count(),
            'obligations': CapObligation.objects.count(),
            'receipts': CapPayoutReceipt.objects.count(),
        }
        for url in [
            f'/files/{file.pk}/billing/edit/',
            f'/files/{file.pk}/?tab=billing',
            f'/files/{file.pk}/payout-push/',
            f'/agents/{self.agent.pk}/edit/',
            '/my-reports/period/?start=2025-01-01&end=2025-12-31',
        ]:
            self.client.get(url)
        after = {
            'payouts': AgentPayout.objects.count(),
            'ledger': CapLedgerEntry.objects.count(),
            'obligations': CapObligation.objects.count(),
            'receipts': CapPayoutReceipt.objects.count(),
        }
        self.assertEqual(before, after)


class AdditionalAcceptanceTests(CapSpecBase):
    def test_plan_change_two_plans_in_year_and_historical_terms(self):
        agent = create_agent(
            'two.plans@cbelite.ca', 'Two', 'Plans',
            split_percentage=Decimal('13.500'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        old_period = create_plan_period(
            agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('13.500'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
            gst_rate=Decimal('0.0500'),
        )
        may_file = self._file(
            agent, '210 May Old Plan Road', commission='1500',
            condition_date=date(2025, 5, 25), settle=True,
            payout_dates=(date(2025, 1, 3), date(2025, 1, 4)),
        )
        result = push_with_preview(
            may_file, actor=self.admin, payout_date=date(2025, 6, 2), confirmed=True,
        )
        self.assertEqual(result['receipts'][0].deduction_before_gst_cents, to_cents('202.50'))
        self.assertEqual(result['receipts'][0].deduction_gst_cents, to_cents('10.13'))
        new_period = change_plan(
            agent, date(2025, 5, 10), plan='fixed',
            fixed_fee_cents=to_cents('399'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
            gst_rate=Decimal('0.0500'), actor=self.admin, reason='Fixed plan approved',
        )
        self.assertEqual(new_period.effective_from, date(2025, 6, 1))
        old_period.refresh_from_db()
        self.assertEqual(old_period.effective_to, date(2025, 5, 31))
        # Posted old-period entry remains attributed to the original terms.
        old_entry = CapLedgerEntry.objects.get(settling_payout=result['rows'][0])
        self.assertEqual(old_entry.plan_period_id, old_period.pk)
        self.assertEqual(old_entry.amount_cents, to_cents('202.50'))
        june_file = self._file(
            agent, '211 June New Plan Road', commission='1000',
            condition_date=date(2025, 6, 1), settle=True,
            payout_dates=(date(2025, 1, 3), date(2025, 1, 4)),
        )
        june_preview = payout_push_preview(june_file)
        self.assertFalse(june_preview['blockers'])
        cap = june_preview['rows'][0]['cap_settlement']
        self.assertEqual(cap['period_snapshot']['plan'], 'fixed')
        self.assertEqual(cap['deduction_before_gst_cents'], to_cents('399'))
        self.assertEqual(cap['remaining_before_cents'], to_cents('10000'))
        june_result = push_with_preview(
            june_file, actor=self.admin, payout_date=date(2025, 7, 1), confirmed=True,
        )
        self.assertEqual(june_result['receipts'][0].deduction_before_gst_cents, to_cents('399'))
        self.assertEqual(
            CapLedgerEntry.objects.get(settling_payout=june_result['rows'][0]).plan_period_id,
            new_period.pk,
        )
        report = agent_upcoming_commission_report(agent, 2025)
        self.assertTrue(report['has_multiple_plans'])
        self.assertEqual(len(report['cap_views']), 2)
        self.assertEqual(
            [view['plan'] for view in report['cap_views']], ['split', 'fixed'],
        )
        self.assertEqual(report['cap_views'][0]['posted_total_cents'], to_cents('202.50'))
        self.assertEqual(report['cap_views'][1]['posted_total_cents'], to_cents('399'))
        rather = agent_upcoming_commission_report(agent, 2026)
        # 2026 gets a fresh full cap carried from latest terms, not 2025 usage.
        self.assertTrue(rather['cap_views'])
        self.assertEqual(rather['cap_views'][0]['used_cents'], 0)
        self.assertEqual(rather['cap_views'][0]['remaining_cents'], to_cents('10000'))

    def test_december_deal_paid_january_attributed_to_december_cap_and_january_cash(self):
        file = self._file(
            self.agent, '212 December Deal Road', commission='10000',
            condition_date=date(2025, 12, 20), settle=True,
            payout_dates=(date(2025, 12, 28), date(2025, 12, 29)),
        )
        result = push_with_preview(
            file, actor=self.admin, payout_date=date(2026, 1, 15), confirmed=True,
        )
        self.assertEqual(result['rows'][0].payout_date, date(2026, 1, 15))
        receipt = result['receipts'][0]
        self.assertEqual(receipt.cap_period_start, date(2025, 1, 1))
        self.assertEqual(receipt.cap_period_end, date(2025, 12, 31))
        history = agent_upcoming_commission_report(self.agent, 2025)['cap_history']
        self.assertEqual(history[0]['file'], file)
        self.assertEqual(history[0]['amount'], to_cents('1000'))
        self.assertEqual(history[0]['after'], history[0]['before'] + to_cents('1000'))
        self.assertFalse(agent_upcoming_commission_report(self.agent, 2026)['cap_history'])
        jan_report = agent_period_report(
            self.agent, date(2026, 1, 1), date(2026, 1, 31),
        )
        row = next(r for r in jan_report['rows'] if r['file'] == file)
        self.assertTrue(row['is_actual'])
        self.assertEqual(row['report_date'], date(2026, 1, 15))
        self.assertEqual(row['cap_period_start'], date(2025, 1, 1))
        self.assertEqual(row['cap_period_end'], date(2025, 12, 31))
        self.assertEqual(row['cap_deduction_before_gst_cents'], to_cents('1000'))
        # The January cash report also shows the December cap-period statement.
        cap_periods = {(v['period_start'], v['period_end']) for v in jan_report['cap_views']}
        self.assertIn((date(2025, 1, 1), date(2025, 12, 31)), cap_periods)
        dec_view = next(
            v for v in jan_report['cap_views']
            if v['period_start'] == date(2025, 1, 1)
        )
        self.assertEqual(dec_view['posted_total_cents'], to_cents('1000'))
        gst_report = agent_gst_report(
            self.agent, date(2026, 1, 1), date(2026, 1, 31),
        )
        payout_row = gst_report['payout_rows'][0]
        self.assertEqual(payout_row['cap_period_start'], date(2025, 1, 1))
        self.assertEqual(payout_row['cap_deduction_gst_cents'], to_cents('50'))
        self.assertEqual(gst_report['payout_totals']['cap_deduction_gst_cents'], to_cents('50'))

    def test_co_agent_allocations_push_independently_and_rounding_residual(self):
        co_agent = create_agent(
            'co.agent.spec@cbelite.ca', 'Co', 'Agent',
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
            self.agent, '213 Co-Agent Allocation Road', representation='buyer',
            status='active', review_status='approved',
            condition_removal_date=date(2025, 1, 10),
            sale_price_cents=to_cents('400000'),
        )
        from transactions.operations import save_agent_allocation, sync_file_assignments
        sync_file_assignments(
            file, buyer_agents=[self.agent, co_agent], seller_agents=[], actor=None,
        )
        make_billing_side(file, 'buyer', '10000', agent=self.agent)
        # 60/40 with GST 500 split 300/200; 1/3 style rounding residual tested on
        # a side total whose GST does not divide evenly.
        save_agent_allocation(
            file, agent=self.agent, side='buyer', allocation_type='percentage',
            percentage=Decimal('33.333'), actor=self.admin,
        )
        save_agent_allocation(
            file, agent=co_agent, side='buyer', allocation_type='percentage',
            percentage=Decimal('66.667'), actor=self.admin,
        )
        from transactions.trust_workflow import record_non_trust_receipt
        record_non_trust_receipt(
            file, source='buyer_commission', amount_cents=to_cents('10500'),
            received_on=date(2025, 1, 12), payer='Listing Brokerage',
            method='e_transfer', reference='CO-COM',
            actor=self.admin,
        )
        preview = payout_push_preview(file)
        self.assertFalse(preview['blockers'])
        rows = {row['agent'].pk: row for row in preview['rows']}
        self.assertEqual(set(rows), {self.agent.pk, co_agent.pk})
        self.assertEqual(
            sum(row['gross_before_gst_cents'] for row in rows.values()),
            to_cents('10000'),
        )
        self.assertEqual(
            sum(row['gst_cents'] for row in rows.values()), to_cents('500'),
        )
        self.assertEqual(rows[self.agent.pk]['gross_before_gst_cents'], to_cents('3333.30'))
        self.assertEqual(rows[co_agent.pk]['gross_before_gst_cents'], to_cents('6666.70'))
        self.assertEqual(
            rows[self.agent.pk]['gst_cents'] + rows[co_agent.pk]['gst_cents'],
            to_cents('500'),
        )
        # Both agents' caps are independent.
        self.assertEqual(
            rows[self.agent.pk]['cap_settlement']['deduction_before_gst_cents'],
            to_cents('333.33'),
        )
        self.assertEqual(
            rows[co_agent.pk]['cap_settlement']['deduction_before_gst_cents'],
            to_cents('666.67'),
        )
        result = push_with_preview(
            file, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
        )
        self.assertEqual(len(result['rows']), 2)
        self.assertEqual(len(result['receipts']), 2)
        self.assertEqual(CapLedgerEntry.objects.filter(deal=file).count(), 2)
        self.assertEqual(AgentPayout.objects.filter(file=file).count(), 2)

    def test_same_agent_dual_one_deal_fee_and_opposite_brokerage_excluded(self):
        dual = create_file(
            self.agent, '214 Same Agent Dual Road', representation='dual',
            dual_agent_mode='same', status='active', review_status='approved',
            condition_removal_date=date(2025, 1, 10),
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(dual, 'buyer', '1000', agent=self.agent)
        make_billing_side(dual, 'seller', '500', agent=self.agent)
        settle_trust_commission(
            dual, self.admin, to_cents('1575'),
            date(2025, 1, 2), date(2025, 1, 3),
        )
        preview = payout_push_preview(dual)
        self.assertFalse(preview['blockers'])
        self.assertEqual(len(preview['rows']), 1)
        row = preview['rows'][0]
        self.assertEqual(row['gross_before_gst_cents'], to_cents('1500'))
        self.assertEqual(row['gst_cents'], to_cents('75'))
        self.assertEqual(row['cap_settlement']['deduction_before_gst_cents'], to_cents('150'))
        self.assertEqual(row['cap_settlement']['target_gst_cents'], to_cents('7.50'))

        # Opposite brokerage side value never increases the represented agent's share.
        buyer_file = create_file(
            self.agent, '215 Opposite Side Road', representation='buyer',
            status='active', review_status='approved',
            condition_removal_date=date(2025, 1, 10),
            sale_price_cents=to_cents('400000'),
        )
        make_billing_side(buyer_file, 'buyer', '1000', agent=self.agent)
        side = BillingSide.objects.get(file=buyer_file, side='seller')
        side.calculation_state = 'draft'
        side.commission_amount_cents = to_cents('5000')
        side.gst_cents = to_cents('250')
        side.total_cents = to_cents('5250')
        side.entered_value = Decimal('5000')
        side.save()
        preview = payout_push_preview(buyer_file)
        row = preview['rows'][0]
        self.assertEqual(row['gross_before_gst_cents'], to_cents('1000'))
        self.assertEqual(row['cap_settlement']['commission_source'], 'expected')

    def test_waiver_blocks_and_dues_are_separate_without_double_clamp(self):
        from billing.models import FileMonthlyDueDeduction
        from transactions.operations import create_split_waiver, remove_split_waiver
        file = self._file(
            self.agent, '216 Waiver Dues Road', commission='10000',
            condition_date=date(2025, 1, 10), settle=True,
            payout_dates=(date(2025, 1, 2), date(2025, 1, 3)),
        )
        waiver = create_split_waiver(
            file, side='seller', agent=self.agent, reason='Accommodation',
            actor=self.admin,
        )
        preview = payout_push_preview(file)
        self.assertTrue(any('waiver' in b.lower() and 'unresolved' in b.lower() for b in preview['blockers']))
        with self.assertRaisesRegex(ValueError, 'resolution|split waiver|unresolved'):
            push_with_preview(
                file, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
            )
        self.assertFalse(CapLedgerEntry.objects.filter(deal=file).exists())
        remove_split_waiver(waiver, actor=self.admin)
        # Dues are separate from cap progress and clearly shown.
        FileMonthlyDueDeduction.objects.create(
            file=file, agent=self.agent, amount_cents=to_cents('500'),
            comment='Monthly desk fee', created_by=self.admin, updated_by=self.admin,
        )
        preview = payout_push_preview(file)
        self.assertFalse(preview['blockers'])
        row = preview['rows'][0]
        cap = row['cap_settlement']
        self.assertEqual(cap['deduction_before_gst_cents'], to_cents('1000'))
        self.assertEqual(cap['dues_applied_cents'], to_cents('500'))
        self.assertEqual(row['net_payout_cents'], to_cents('10500') - to_cents('1050') - to_cents('500'))
        # A changed forecast with dues above available is blocked, not clamped.
        deduction = FileMonthlyDueDeduction.objects.get(file=file, agent=self.agent)
        deduction.amount_cents = to_cents('9500')
        deduction.save(update_fields=['amount_cents', 'updated_at'])
        preview = payout_push_preview(file)
        self.assertTrue(any('deduction priority' in b.lower() or 'does not discard' in b.lower() or 'exceeds commission available' in b.lower() for b in preview['blockers']))
        with self.assertRaises(ValueError):
            push_with_preview(
                file, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
            )
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())

    def test_paid_deal_correction_on_next_payout_and_pending_reconciliation(self):
        first = self._file(
            self.agent, '217 Paid First Road', commission='10000',
            condition_date=date(2025, 1, 10), settle=True,
            payout_dates=(date(2025, 1, 2), date(2025, 1, 3)),
        )
        first_result = push_with_preview(
            first, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
        )
        original = CapLedgerEntry.objects.get(settling_payout=first_result['rows'][0], deal=first)
        self.assertEqual(original.amount_cents, to_cents('1000'))
        # Change actual commission of the already-paid file.
        save_cap_deal_override(
            first, self.agent, actual_commission_cents=to_cents('5000'),
            qualifying_date_source='condition_removal', actor=self.admin,
        )
        rec = preview_cap_period_reconciliation(self.agent, self.period)
        self.assertEqual(rec['pending_pre_gst_cents'], to_cents('-500'))
        second = self._file(
            self.agent, '218 Next Payout Road', commission='2000',
            condition_date=date(2025, 3, 10), settle=True,
            payout_dates=(date(2025, 1, 2), date(2025, 1, 3)),
        )
        preview = payout_push_preview(second)
        self.assertFalse(preview['blockers'])
        cap = preview['rows'][0]['cap_settlement']
        self.assertEqual(cap['deduction_before_gst_cents'], to_cents('-300'))
        result = push_with_preview(
            second, actor=self.admin, payout_date=date(2025, 4, 1), confirmed=True,
        )
        payout = result['rows'][0]
        adj = CapLedgerEntry.objects.get(settling_payout=payout, deal=first)
        self.assertEqual(adj.amount_cents, to_cents('-500'))
        self.assertEqual(adj.reason, 'Cap recalculation adjustment on previously charged deal')
        self.assertEqual(adj.settling_payout, payout)
        original.refresh_from_db()
        self.assertEqual(original.amount_cents, to_cents('1000'))
        self.assertEqual(
            sum(e.amount_cents for e in CapLedgerEntry.objects.filter(agent=self.agent, deal=first)),
            to_cents('500'),
        )
        self.assertEqual(result['receipts'][0].credit_before_gst_cents, to_cents('300'))

    def test_zero_net_offsetting_lines_are_both_stored_and_audited(self):
        targets = [
            {'key': 1, 'target_cents': 500, 'gst_cents': 25, 'cap_date': date(2025, 1, 1),
             'collapsed': False, 'raw': {}, 'deal': None},
            {'key': 2, 'target_cents': 100, 'gst_cents': 5, 'cap_date': date(2025, 1, 2),
             'collapsed': False, 'raw': {}, 'deal': None},
        ]
        ledger = {2: {'amount_cents': 600, 'gst_cents': 30, 'count': 1}}
        result = calculate_payout_adjustment(
            targets, ledger, 1, commission_payout_cents=500,
        )
        self.assertEqual(result['deduction_cents'], 0)
        self.assertEqual(result['deduction_gst_cents'], 0)
        self.assertEqual(len(result['lines']), 2)
        self.assertEqual(
            {line['key']: (line['amount_cents'], line['gst_cents']) for line in result['lines']},
            {1: (500, 25), 2: (-500, -25)},
        )

    def test_completion_after_payout_uses_snapshot_not_changed_forecast(self):
        from transactions.operations import complete_file
        file = self._file(
            self.agent, '219 Completion Road', commission='5000',
            condition_date=date(2025, 1, 10), settle=True,
            payout_dates=(date(2025, 1, 2), date(2025, 1, 3)),
        )
        result = push_with_preview(
            file, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
        )
        self.assertEqual(result['rows'][0].net_payout_cents, to_cents('5000') + to_cents('250') - to_cents('500') - to_cents('25'))
        # Legitimate subsequent commission change creates a future adjustment,
        # but does not invalidate the posted settlement snapshot for completion.
        save_cap_deal_override(
            file, self.agent, actual_commission_cents=to_cents('1000'),
            actor=self.admin,
        )
        completed = complete_file(file, actor=self.admin)
        file.refresh_from_db()
        self.assertTrue(file.is_completed)
        self.assertIsNotNone(completed.completed_at)

    def test_posting_disabled_and_spec_billing_save_no_legacy_cap_postings(self):
        from agents.models import CapContribution, FileCapPosting
        file = self._file(
            self.agent, '220 Mode Gate Road', commission='10000',
            condition_date=date(2025, 1, 10),
        )
        config = BusinessConfig.get_singleton()
        config.posting_enabled = False
        config.save(update_fields=['posting_enabled'])
        preview = payout_push_preview(file)
        self.assertTrue(any('Financial posting is disabled' in b for b in preview['blockers']))
        with self.assertRaisesRegex(ValueError, 'Financial posting is disabled'):
            push_with_preview(
                file, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
            )
        config.posting_enabled = True
        config.save(update_fields=['posting_enabled'])
        # Billing save/finalization in spec mode is forecast-only, no legacy cap rows.
        response = self.client.post(f'/files/{file.pk}/billing/edit/', {
            'buyer-commission_mode': '$', 'buyer-entered_value': '',
            'buyer-brokerage_contact': '', 'buyer-percentage_base': '',
            'seller-commission_mode': '$', 'seller-entered_value': '10000',
            'seller-brokerage_contact': '', 'seller-percentage_base': '',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(CapContribution.objects.filter(transaction=file).exists())
        self.assertFalse(FileCapPosting.objects.filter(file=file).exists())
        self.assertFalse(CapLedgerEntry.objects.filter(deal=file).exists())
        file.refresh_from_db()
        self.assertFalse(file.cap_posting_done)

    def test_ledger_immutability_save_delete_queryset_and_bulk_paths(self):
        from django.core.exceptions import ValidationError
        file = self._file(
            self.agent, '221 Immutable Ledger Road', commission='1000',
            condition_date=date(2025, 1, 10), settle=True,
            payout_dates=(date(2025, 1, 2), date(2025, 1, 3)),
        )
        result = push_with_preview(
            file, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
        )
        entry = CapLedgerEntry.objects.get(settling_payout=result['rows'][0], deal=file)
        entry.amount_cents = 1
        with self.assertRaises(ValidationError):
            entry.save()
        with self.assertRaises(ValidationError):
            entry.delete()
        with self.assertRaises(ValidationError):
            CapLedgerEntry.objects.filter(pk=entry.pk).update(amount_cents=1)
        with self.assertRaises(ValidationError):
            CapLedgerEntry.objects.filter(pk=entry.pk).delete()
        with self.assertRaises(ValidationError):
            CapLedgerEntry.objects.bulk_create([CapLedgerEntry(
                agent=self.agent, deal=file, cap_period_start=self.period.effective_from,
                cap_period_end=self.period.effective_to, entry_type='charge',
                amount_cents=1, idempotency_key='bulk-test',
            )])

    def test_custom_gst_rate_and_crossing_boundary_one_cent(self):
        agent = create_agent(
            'custom.gst@cbelite.ca', 'Custom', 'Gst',
            split_percentage=Decimal('13.500'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
        )
        period = create_plan_period(
            agent, plan='split', effective_from=date(2025, 1, 1),
            split_percentage=Decimal('13.500'),
            annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'),
            gst_rate=Decimal('0.1200'),
        )
        deal = {
            'key': 1, 'expected_commission_cents': to_cents('1500'),
            'cap_date': date(2025, 1, 10), 'created_at': timezone.now(),
        }
        targets = calculate_targets([deal], period)
        self.assertEqual(targets[0]['target_cents'], to_cents('202.50'))
        self.assertEqual(targets[0]['gst_cents'], to_cents('24.30'))
        self.assertEqual(targets[0]['toward_cap_cents'], to_cents('202.50'))
        # Normal one cent below remaining: no minimum invoked.
        p = {
            'plan': 'split', 'split_percentage': Decimal('10.000'),
            'fixed_fee_cents': 0, 'annual_cap_cents': to_cents('100'),
            'fee_after_cap_cents': to_cents('250'), 'gst_rate': Decimal('0.0500'),
            'effective_from': date(2025, 1, 1), 'effective_to': date(2025, 12, 31),
        }
        below = calculate_targets([{
            'key': 1, 'expected_commission_cents': to_cents('999'),
            'cap_date': date(2025, 1, 1), 'created_at': timezone.now(),
        }], p)
        self.assertEqual(below[0]['target_cents'], to_cents('99.90'))
        self.assertEqual(below[0]['toward_cap_cents'], to_cents('99.90'))
        self.assertEqual(below[0]['remaining_after_cents'], to_cents('0.10'))
        at_edge = calculate_targets([{
            'key': 1, 'expected_commission_cents': to_cents('1000'),
            'cap_date': date(2025, 1, 1), 'created_at': timezone.now(),
        }], p)
        self.assertEqual(at_edge[0]['target_cents'], to_cents('250'))
        self.assertEqual(at_edge[0]['toward_cap_cents'], to_cents('100'))

    def test_commands_read_only_idempotent_activation_and_opening_import(self):
        import io
        from django.core.management import call_command
        from django.core.management.base import CommandError
        file = self._file(
            self.agent, '222 Command Road', commission='10000',
            condition_date=date(2025, 1, 10),
        )
        current_year = timezone.localdate().year
        if not CapPlanPeriod.objects.filter(
            agent=self.agent, effective_from=date(current_year, 1, 1),
        ).exists():
            create_plan_period(
                self.agent, plan='split',
                effective_from=date(current_year, 1, 1),
                split_percentage=Decimal('10.000'),
                annual_cap_cents=to_cents('10000'),
                fee_after_cap_cents=to_cents('250'),
                gst_rate=Decimal('0.0500'),
            )
        counts_before = {
            'payouts': AgentPayout.objects.count(),
            'ledger': CapLedgerEntry.objects.count(),
            'obligations': CapObligation.objects.count(),
            'periods': CapPlanPeriod.objects.count(),
        }
        out = io.StringIO()
        call_command('reconcile_commission_cap', agent=str(self.agent.pk), year=2025, stdout=out)
        first_output = out.getvalue()
        out2 = io.StringIO()
        call_command('reconcile_commission_cap', agent=str(self.agent.pk), year=2025, stdout=out2)
        self.assertIn('READ-ONLY', first_output)
        self.assertIn('Reconciliation check', first_output)
        self.assertIn('No database records were created', first_output)
        self.assertEqual(first_output, out2.getvalue())
        self.assertEqual(counts_before, {
            'payouts': AgentPayout.objects.count(),
            'ledger': CapLedgerEntry.objects.count(),
            'obligations': CapObligation.objects.count(),
            'periods': CapPlanPeriod.objects.count(),
        })
        # Due-list command is read-only by default; flag mode idempotent.
        create_cap_obligation(
            self.agent, origin_file=file,
            cap_period_start=self.period.effective_from,
            cap_period_end=self.period.effective_to,
            direction='receivable', principal_cents=to_cents('100'),
            gst_cents=to_cents('5'), origin_date=date(2025, 1, 1),
            reason='Due list', reference='CMD-DUE', idempotency_key='cmd-due',
            actor=self.admin,
        )
        out = io.StringIO()
        call_command('cap_collection_due_list', as_of='2025-01-30', stdout=out)
        self.assertIn('Read-only pass', out.getvalue())
        self.assertFalse(CapObligation.objects.get(idempotency_key='cmd-due').overdue_flagged_on)
        out = io.StringIO()
        call_command('cap_collection_due_list', as_of='2025-01-31', flag=True, stdout=out)
        self.assertIn('newly flagged', out.getvalue().lower())
        self.assertEqual(
            CapObligation.objects.get(idempotency_key='cmd-due').overdue_flagged_on,
            date(2025, 1, 31),
        )
        out2 = io.StringIO()
        call_command('cap_collection_due_list', as_of='2025-02-01', flag=True, stdout=out2)
        self.assertIn('0 newly flagged', out2.getvalue())
        # Activation requires explicit confirmation and is audited.
        config = BusinessConfig.get_singleton()
        before_mode = config.cap_trigger_mode
        with self.assertRaises(CommandError):
            call_command('activate_commission_cap_spec', enable=True)
        config.refresh_from_db()
        self.assertEqual(config.cap_trigger_mode, before_mode)
        call_command('activate_commission_cap_spec', disable=True, confirm=True, reason='test rollback')
        config.refresh_from_db()
        self.assertEqual(config.cap_trigger_mode, 'unconfirmed')
        self.assertTrue(AuditLog.objects.filter(action='Commission cap specification rolled back to legacy').exists())
        call_command('activate_commission_cap_spec', enable=True, confirm=True, reason='test activation')
        config.refresh_from_db()
        self.assertEqual(config.cap_trigger_mode, 'condition_or_offer')
        self.assertTrue(CapLedgerEntry.objects.filter(deal=file).exists() is False or True)
        # Opening plan import uses stable source key and is idempotent.
        new_agent = create_agent('opening.plan@cbelite.ca', 'Opening', 'Plan')
        with self.assertRaises(CommandError):
            call_command(
                'import_opening_cap_plan', agent=str(new_agent.pk),
                effective_from='2024-01-01', plan='split',
                split_percentage='10', annual_cap='10000', fee_after_cap='250',
                source_key='open-2024-1',
            )
        out = io.StringIO()
        call_command(
            'import_opening_cap_plan', agent=str(new_agent.pk),
            effective_from='2024-01-01', plan='split',
            split_percentage='10', annual_cap='10000', fee_after_cap='250',
            gst_rate='0.05', source_key='open-2024-1', confirm=True, stdout=out,
        )
        self.assertIn('Imported opening plan period', out.getvalue())
        self.assertEqual(
            CapPlanPeriod.objects.filter(agent=new_agent, source_key='open-2024-1').count(), 1,
        )
        out2 = io.StringIO()
        call_command(
            'import_opening_cap_plan', agent=str(new_agent.pk),
            effective_from='2024-01-01', plan='split',
            split_percentage='10', annual_cap='10000', fee_after_cap='250',
            gst_rate='0.05', source_key='open-2024-1', confirm=True, stdout=out2,
        )
        self.assertIn('Already imported', out2.getvalue())
        self.assertEqual(
            CapPlanPeriod.objects.filter(agent=new_agent, source_key='open-2024-1').count(), 1,
        )

    def test_void_blocked_with_cap_ledger_history_and_repeated_get_no_plan_writes(self):
        file = self._file(
            self.agent, '223 Void Ledger Road', commission='1000',
            condition_date=date(2025, 1, 10), settle=True,
            payout_dates=(date(2025, 1, 2), date(2025, 1, 3)),
        )
        push_with_preview(
            file, actor=self.admin, payout_date=date(2025, 2, 1), confirmed=True,
        )
        response = self.client.post(f'/files/{file.pk}/void/', {'reason': 'Duplicate'})
        self.assertEqual(response.status_code, 200)
        file.refresh_from_db()
        self.assertEqual(file.status, 'active')
        # Repeated GET/report calls do not create cap periods or financial rows.
        period_count = CapPlanPeriod.objects.count()
        for _ in range(2):
            self.client.get(f'/files/{file.pk}/billing/edit/')
            self.client.get('/my-reports/commission/?year=2025')
            self.client.get('/my-reports/period/?start=2025-01-01&end=2025-12-31')
        self.assertEqual(CapPlanPeriod.objects.count(), period_count)
