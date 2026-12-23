"""Section 4 financial paths on disposable fixtures (no payments, no messages)."""
from datetime import date

from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.utils import timezone

from billing.models import BillingSide
from contacts.models import Contact, FileContact
from core.money import to_cents
from tests.helpers import (
    create_admin, create_agent, create_file, ensure_broker_payout_approval,
    make_policies,
)
from tests.test_client_financial_workflow import make_billing_side
from transactions.deal_sheet import payout_approval_state
from transactions.models import TrustDeposit, TrustPayout
from transactions.operations import file_completion_blockers
from transactions.services import (
    buyer_commission_collection_summary, trust_current_balance_cents,
)
from transactions.trust_workflow import (
    post_trust_deposit, post_trust_payout, record_non_trust_receipt,
    trust_profile_for,
)

NOV1 = date(2026, 11, 1)
NOV10 = date(2026, 11, 10)
NOV12 = date(2026, 11, 12)


class FinancialFixtureBase(TestCase):
    def setUp(self):
        self.admin = create_admin('fin.admin@cbelite.ca', first='Admin', last='Office')
        self.broker = create_admin(
            'fin.broker@cbelite.ca', first='Bianca', last='Broker', designation='broker',
        )
        self.agent = create_agent('fin.agent@cbelite.ca', 'Fin', 'Agent')
        self.other = create_agent('fin.other@cbelite.ca', 'Fin', 'Other')
        make_policies()
        self.today = timezone.localdate()

    def _resale(self, address, commission='10000', deal_type='resale'):
        file = create_file(
            self.agent, address, representation='buyer', deal_type=deal_type,
            status='active', review_status='approved',
            sale_price_cents=to_cents('500000'),
        )
        make_billing_side(file, 'buyer', commission, agent=self.agent)
        listing = Contact.objects.create(company='Listing Realty Ltd.')
        FileContact.objects.create(file=file, contact=listing, role='opposite_brokerage')
        profile = trust_profile_for(file)
        profile.acceptance_date = NOV1
        profile.save(update_fields=['acceptance_date'])
        return file

    def _deposit(self, file, amount, payer, reference):
        return post_trust_deposit(
            file, amount_cents=to_cents(amount), date_received=NOV10,
            date_deposited=NOV10, date_cleared=NOV10, payer=payer,
            method='e_transfer', reference=reference, actor=self.admin,
        )

    def _transfer(self, file, amount, paid_to, reference, payment_type='listing_brokerage'):
        return post_trust_payout(
            file, payment_type=payment_type, amount_cents=to_cents(amount),
            date_paid=NOV12, paid_to=paid_to, method='e_transfer',
            reference=reference, actor=self.admin,
        )


class TrustTransferPathTests(FinancialFixtureBase):

    def test_forwarded_deposit_transfers_to_zero_and_repeat_click_is_refused(self):
        file = self._resale('900 Forwarded Deposit Road')
        self._deposit(file, '5000', 'Buyer Depositor', 'FWD-DEP')
        self._transfer(file, '3000', 'Listing Realty Ltd.', 'FWD-1')
        self.assertEqual(trust_current_balance_cents(file), to_cents('2000'))
        self._transfer(file, '2000', 'Listing Realty Ltd.', 'FWD-2')
        self.assertEqual(trust_current_balance_cents(file), 0)
        with self.assertRaises((ValueError, ValidationError)):
            self._transfer(file, '2000', 'Listing Realty Ltd.', 'FWD-REPEAT')
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertEqual(
            TrustPayout.objects.filter(file=file, reference='FWD-REPEAT').count(), 0,
        )

    def test_builder_commission_clears_without_using_regular_deposits(self):
        file = self._resale('901 Builder Road', deal_type='new_home')
        self._deposit(file, '10500', 'Builder Homes Ltd.', 'BLD-DEP')
        self.assertEqual(trust_current_balance_cents(file), to_cents('10500'))
        # An ordinary deposit stays protected even when the payer is a builder.
        with self.assertRaisesMessage(ValueError, 'Only eligible cleared builder commission'):
            self._transfer(file, '10500', 'Coldwell Banker Elite Realty', 'BLD-OUT',
                           payment_type='brokerage_account')
        self.client.force_login(self.admin)
        received = self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': '10500', 'received_from': 'Builder Homes Ltd.', 'source_type': 'builder',
            'method': 'cheque', 'reference': 'BLD-BAL', 'date_received': NOV10,
            'date_deposited': NOV10, 'date_cleared': NOV10,
        })
        self.assertEqual(received.status_code, 302)
        cleared = self.client.post(f'/files/{file.pk}/billing/clear-trust/', {
            'amount': '10500', 'date_paid': NOV12, 'reference': 'BLD-OUT',
            'method': 'direct_transfer',
        })
        self.assertEqual(cleared.status_code, 302)
        self.assertEqual(file.trust_payouts.get().amount_cents, to_cents('10500'))
        self.assertEqual(trust_current_balance_cents(file), to_cents('10500'))
        self.assertEqual(file.trust_deposits.count(), 1)

    def test_file_without_deposit_has_no_trust_blocker_and_no_trust_money(self):
        file = self._resale('902 No Deposit Road')
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertFalse(TrustDeposit.objects.filter(file=file).exists())
        blockers = file_completion_blockers(file)
        self.assertFalse(any('Trust balance' in text for text in blockers))


class ChequingReceiptPathTests(FinancialFixtureBase):

    def test_separate_chequing_receipt_is_partial_then_complete_and_never_trust(self):
        file = self._resale('910 Chequing Receipt Road')
        record_non_trust_receipt(
            file, source='buyer_commission', amount_cents=to_cents('4000'),
            received_on=self.today, payer='Listing Brokerage', method='e_transfer',
            reference='CHQ-PART', actor=self.admin,
        )
        self.assertEqual(trust_current_balance_cents(file), 0)
        partial = buyer_commission_collection_summary(file)
        self.assertTrue(partial['has_eligible_receipt'])
        self.assertFalse(partial['collection_complete'])
        record_non_trust_receipt(
            file, source='buyer_commission', amount_cents=to_cents('6500'),
            received_on=self.today, payer='Listing Brokerage', method='e_transfer',
            reference='CHQ-FULL', actor=self.admin,
        )
        complete = buyer_commission_collection_summary(file)
        self.assertTrue(complete['collection_complete'])
        self.assertEqual(trust_current_balance_cents(file), 0)

    def test_other_source_receipt_never_satisfies_commission_collection(self):
        file = self._resale('911 Other Source Road')
        record_non_trust_receipt(
            file, source='other', amount_cents=to_cents('10500'),
            received_on=self.today, payer='Unknown', method='e_transfer',
            reference='OTHER-1', actor=self.admin,
        )
        summary = buyer_commission_collection_summary(file)
        self.assertFalse(summary['has_eligible_receipt'])
        self.assertFalse(summary['collection_complete'])


class BrokerApprovalStalenessTests(FinancialFixtureBase):

    def test_approval_is_cleared_when_billing_amount_changes(self):
        file = self._resale('920 Approval Road')
        ensure_broker_payout_approval(file, actor=self.broker)
        self.assertTrue(payout_approval_state(file)['approved'])
        make_billing_side(file, 'buyer', '11000', agent=self.agent)
        self.assertFalse(payout_approval_state(file)['approved'])
        self.assertEqual(
            BillingSide.objects.filter(file=file, side='buyer').count(), 1,
        )


class PermissionTests(FinancialFixtureBase):

    def test_agent_cannot_post_trust_entries_for_their_file(self):
        file = self._resale('930 Permission Road')
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        response = agent_client.post(
            f'/files/{file.pk}/trust/deposit/', {
                'amount': '500', 'payer': 'Nobody', 'method': 'e_transfer',
                'date_received': NOV10.isoformat(), 'date_deposited': NOV10.isoformat(),
                'date_cleared': NOV10.isoformat(), 'reference': 'AGENT-DEP',
            },
        )
        self.assertNotEqual(response.status_code, 200)
        self.assertFalse(TrustDeposit.objects.filter(file=file).exists())

    def test_other_agent_cannot_open_file_billing_or_trust(self):
        file = self._resale('931 Scope Road')
        other_client = Client()
        other_client.force_login(self.other.user)
        self.assertIn(
            other_client.get(f'/my-files/{file.pk}/').status_code, {403, 404},
        )


class ReportPathTests(FinancialFixtureBase):

    def test_agent_period_report_renders_with_plan_and_net_totals(self):
        file = self._resale('940 Report Road')
        record_non_trust_receipt(
            file, source='buyer_commission', amount_cents=to_cents('10500'),
            received_on=self.today, payer='Listing Brokerage', method='e_transfer',
            reference='REP-1', actor=self.admin,
        )
        client = Client()
        client.force_login(self.agent.user)
        start = self.today.replace(day=1).isoformat()
        end = self.today.isoformat()
        response = client.get(f'/my-reports/period/?start={start}&end={end}')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Period total')
        self.assertContains(response, '940 Report Road')
