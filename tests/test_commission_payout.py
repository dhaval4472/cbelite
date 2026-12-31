"""Commission payout workflow for Seller and Dual files.

The equality check between Current Trust and the expected total commission is
a condition for *starting* the payout. After that the stored snapshot drives
the outside-brokerage step and the transfer to the brokerage account.
"""
from datetime import date, timedelta

from django.test import Client, TestCase
from django.urls import reverse

from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file
from transactions.models import TrustDeposit


class CommissionPayoutTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('payoutflow@cbelite.ca', first='Pay', last='Agent')
        self.file = create_file(
            self.agent, '50 Payout Flow Street', representation='seller',
            sale_price_cents=to_cents('400000'),
        )
        self.client.force_login(self.admin)
        # Buyer side belongs to the outside brokerage; seller side is ours.
        # Commission 4,285.71 + GST = 4,500.00 and 10,000.00 + GST = 10,500.00,
        # so the combined expected total is exactly 15,000.00.
        self._set_billing(buyer='4285.71', seller='10000')

    # -- helpers ---------------------------------------------------------
    def _set_billing(self, buyer='', seller=''):
        response = self.client.post(f'/files/{self.file.pk}/billing/edit/', {
            'buyer-commission_mode': '$', 'buyer-entered_value': buyer,
            'buyer-brokerage_contact': '', 'buyer-percentage_base': '',
            'seller-commission_mode': '$', 'seller-entered_value': seller,
            'seller-brokerage_contact': '', 'seller-percentage_base': '',
        })
        self.assertEqual(response.status_code, 302)

    def _deposit(self, amount, deposited='2026-06-01', **extra):
        received = '2026-05-30'
        if deposited:
            received = (date.fromisoformat(deposited) - timedelta(days=1)).isoformat()
        payload = {
            'amount': amount, 'date_received': received,
            'payer': 'Test Depositor', 'method': 'cheque',
            'date_deposited': deposited,
            'date_cleared': deposited,
            'reference': f'DEP-{amount}-{deposited}', 'notes': 'Trust deposit',
        }
        payload.update(extra)
        if not payload.get('method'):
            payload['method'] = 'cheque'
        if not payload.get('reference'):
            payload['reference'] = f'DEP-{amount}-{deposited}'
        return self.client.post(f'/files/{self.file.pk}/trust/deposit/', payload)

    def _balance(self, amount, deposited='2026-06-02', **extra):
        received = '2026-05-31'
        if deposited:
            received = (date.fromisoformat(deposited) - timedelta(days=1)).isoformat()
        payload = {
            'amount': amount, 'received_from': 'Doe Law', 'payer': 'Doe Law',
            'method': 'cheque',
            'date_received': received, 'date_deposited': deposited,
            'date_cleared': deposited,
            'reference': f'BAL-{amount}-{deposited}', 'notes': 'Balance payment',
        }
        payload.update(extra)
        if not payload.get('method'):
            payload['method'] = 'cheque'
        if not payload.get('reference'):
            payload['reference'] = f'BAL-{amount}-{deposited}'
        return self.client.post(f'/files/{self.file.pk}/trust/balance/', payload)

    def _tab(self):
        return self.client.get(f'/files/{self.file.pk}/?tab=trust')

    def _start(self):
        return self.client.post(f'/files/{self.file.pk}/trust/commission-payout/start/')

    def _payment(self, payment_type, amount, paid_to, paid='2026-06-05', **extra):
        payload = {
            'payment_type': payment_type, 'amount': amount, 'paid_to': paid_to,
            'method': 'cheque', 'date_paid': paid,
            'reference': f'REF-{payment_type}-{amount}-{paid}', 'notes': '',
        }
        payload.update(extra)
        if not payload.get('method'):
            payload['method'] = 'cheque'
        if not payload.get('reference'):
            payload['reference'] = f'REF-{payment_type}-{amount}-{paid}'
        return self.client.post(
            f'/files/{self.file.pk}/trust/commission-payout/payment/', payload,
        )

    def _confirm_cheque(self):
        cheque = self.file.trust_payouts.get(method='cheque', date_cleared=None)
        response = self.client.post(reverse('trust_payout_clear', args=[self.file.pk, cheque.pk]),
                                    {'cleared_date': cheque.date_paid.isoformat()})
        self.assertEqual(response.status_code, 302)
        cheque.refresh_from_db()
        self.assertEqual(cheque.date_cleared, cheque.date_paid)

    def _recalculate(self):
        return self.client.post(
            f'/files/{self.file.pk}/trust/commission-payout/recalculate/',
        )

    def _summary(self):
        return self._tab().context['commission_payout']

    def _matched_entries(self):
        self._deposit('5000', '2026-05-20')
        self._balance('10000', '2026-05-25')

    def test_dated_cheques_follow_the_bank_date_through_agent_collection(self):
        from agents.reconciliation import commission_reconciliation
        from transactions.operations import payout_collection_prerequisites
        from transactions.services import commission_received_status, trust_account_report
        from transactions.trust_workflow import reverse_payout

        self._matched_entries()
        self._start()
        issue = date(2026, 6, 5)
        clear = issue + timedelta(days=3)
        response = self._payment('outside_brokerage', '4500', 'Outside Realty',
                                 bank_dates='1', cheque_date=issue, paid='')
        self.assertEqual(response.status_code, 302)
        page = self._tab()
        self.assertContains(page, 'Funds reserved until bank clearance.')
        self.assertContains(page, 'aria-label="Actions for Deposit"')
        self.assertContains(page, 'View receipt')
        self.assertContains(page, 'Confirm clearance')
        self.assertEqual(trust_account_report()['closing_total_cents'], to_cents('15000'))
        self.assertFalse(self._summary()['can_transfer'])
        self.assertNotContains(page, 'Ready to transfer to chequing')
        self._payment('brokerage_account', '10500', 'CB Elite', bank_dates='1',
                      method='direct_transfer', paid='', date_cleared=clear)
        self.assertEqual(self.file.trust_payouts.count(), 1)
        outside = self.file.trust_payouts.get()
        self.client.post(reverse('trust_payout_clear', args=[self.file.pk, outside.pk]), {'cleared_date': clear})
        self.assertTrue(self._summary()['can_transfer'])
        self.assertEqual(trust_account_report(date_to=issue)['closing_total_cents'], to_cents('15000'))
        self.assertEqual(trust_account_report(date_to=clear)['closing_total_cents'], to_cents('10500'))

        self._payment('brokerage_account', '10500', 'CB Elite', bank_dates='1', cheque_date=clear, paid='')
        transfer = self.file.trust_payouts.get(payment_type='brokerage_account')
        self.assertTrue(payout_collection_prerequisites(self.file)['blockers'])
        self.assertEqual(commission_reconciliation(self.file)['confirmed_collection_cents'], 0)
        self.assertFalse(commission_received_status(self.file)['partial'])
        self.assertFalse(self.file.commission_notifications.exists())
        collected = clear + timedelta(days=2)
        for _ in range(2):
            self.client.post(reverse('trust_payout_clear', args=[self.file.pk, transfer.pk]),
                             {'cleared_date': collected})
        self.assertEqual(self.file.commission_notifications.get().agent, self.agent)
        self.assertEqual(commission_received_status(self.file)['due_date'], collected + timedelta(days=5))
        self.assertEqual(payout_collection_prerequisites(self.file)['required_collection_date'], collected)
        reconciliation = commission_reconciliation(self.file)
        self.assertEqual(reconciliation['confirmed_collection_cents'], to_cents('10500'))
        self.assertEqual(reconciliation['required_collection_date'], collected)
        with self.assertRaisesMessage(ValueError, 'original cheque clearance'):
            reverse_payout(transfer, reversal_date=clear, actor=self.admin, reason='Backdated')

    def test_broker_trust_cheque_samples_follow_payment_steps_without_posting(self):
        self._deposit('16000')
        url = reverse('trust_cheque_preview', args=[self.file.pk])
        data = {
            'payment_type': 'seller_lawyer', 'amount': '1000', 'paid_to': 'Law Firm',
            'method': 'cheque', 'cheque_date': '2026-06-05', 'reference': '1234',
        }
        self.assertNotContains(self._tab(), 'Print Cheque (Sample)')
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.force_login(self.agent.user)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.force_login(create_admin('broker@example.test', designation='broker'))
        self.assertContains(self._tab(), 'Print Cheque (Sample)', count=1)
        self.assertEqual(self.client.get(url).status_code, 405)
        for invalid in [
            {'method': 'e_transfer'}, {'amount': '1000.01'}, {'cheque_date': ''},
            {'paid_to': ''}, {'reference': ''}, {'payment_type': 'agent_payout'},
            {'payment_type': 'outside_brokerage'},
        ]:
            with self.subTest(invalid=invalid):
                self.assertEqual(self.client.post(url, {**data, **invalid}).status_code, 400)
        for _ in range(2):
            sample = self.client.post(url, data)
            self.assertEqual(sample['Content-Type'], 'application/pdf', sample.content[:120])
            self.assertTrue(sample.content.startswith(b'%PDF'))
            self.assertIn('no-store', sample['Cache-Control'])
        self.assertFalse(self.file.trust_payouts.exists())
        self.assertEqual(self._summary()['current_cents'], to_cents('16000'))
        self._payment('seller_lawyer', '1000', 'Law Firm')
        self._confirm_cheque()
        self._start()
        self.assertContains(self._tab(), 'Print Cheque (Sample)', count=1)
        data.update(payment_type='outside_brokerage', amount='4500', paid_to='Outside Realty')
        self.assertEqual(self.client.post(url, data)['Content-Type'], 'application/pdf')
        self.assertEqual(self.file.trust_payouts.count(), 1)
        self.assertEqual(self._summary()['outside_remaining_cents'], to_cents('4500'))

        self._payment('outside_brokerage', '4500', 'Outside Realty')
        data.update(payment_type='brokerage_account', amount='10500', paid_to='CB Elite')
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self._confirm_cheque()
        self.assertEqual(self.client.post(url, data)['Content-Type'], 'application/pdf')
        self.assertEqual(self.file.trust_payouts.count(), 2)
        self.assertEqual(self._summary()['current_cents'], to_cents('10500'))

    # -- scenario 1: match ----------------------------------------------
    def test_match_scenario_pays_outside_then_transfers_the_remainder(self):
        self._matched_entries()
        summary = self._summary()
        self.assertEqual(summary['expected_cents'], to_cents('15000'))
        self.assertEqual(summary['current_cents'], to_cents('15000'))
        self.assertEqual(summary['status'], 'matched')
        self.assertTrue(summary['can_start'])
        self.assertFalse(summary['can_record_outside'])
        self.assertEqual(summary['outside_required_cents'], to_cents('4500'))

        page = self._tab()
        self.assertContains(page, 'Matched — Ready for payout review.')

        self._start()
        summary = self._summary()
        self.assertTrue(summary['started'])
        self.assertTrue(summary['can_record_outside'])
        self.assertEqual(summary['snapshot_expected_cents'], to_cents('15000'))
        self.assertEqual(summary['trust_at_start_cents'], to_cents('15000'))

        response = self._payment(
            'outside_brokerage', '4500', 'Outside Brokerage Inc.',
            reference='CHQ-100',
        )
        self.assertEqual(response.status_code, 302)
        summary = self._summary()
        self.assertEqual(summary['outside_paid_cents'], to_cents('4500'))
        self.assertEqual(summary['outside_remaining_cents'], 0)
        self.assertEqual(summary['current_cents'], to_cents('10500'))
        self.assertFalse(summary['can_transfer'])
        self._payment('brokerage_account', '10500', 'CB Elite', method='direct_transfer')
        self.assertEqual(self.file.trust_payouts.count(), 1)
        self._confirm_cheque()
        summary = self._summary()
        self.assertTrue(summary['can_transfer'])
        self.assertFalse(summary['can_record_outside'])

        # The payout was already started from a match, so the reduced balance
        # does not reopen a comparison with the original expected total.
        self.assertEqual(summary['workflow'], 'ready_for_transfer')
        page = self._tab()
        self.assertNotContains(page, 'Shortfall')
        self.assertContains(page, 'Payout started — snapshot recorded')

        self._payment(
            'brokerage_account', '10500', 'CB Elite commission account',
            reference='TRF-1',
        )
        summary = self._summary()
        self.assertEqual(summary['current_cents'], 0)
        self.assertEqual(summary['transfer_paid_cents'], to_cents('10500'))
        self.assertEqual(summary['workflow'], 'completed')
        self.assertContains(self._tab(), 'All trust steps are recorded')

        rows = self._tab().context['trust_rows']
        debits = [row for row in rows if row['debit_cents']]
        self.assertEqual(len(debits), 2)
        self.assertIn('Outside brokerage payment to Outside Brokerage Inc.', rows[2]['particulars'])
        self.assertIn('Transfer to brokerage account', rows[3]['particulars'])

    def test_resale_cheque_must_match_and_notification_waits_for_full_transfer(self):
        from transactions.services import commission_received_status
        self._matched_entries()
        self._start()
        self._payment('outside_brokerage', '4000', 'Outside Brokerage Inc.')
        self.assertFalse(self.file.trust_payouts.exists())
        self._payment('outside_brokerage', '4500', 'Outside Brokerage Inc.')
        self._confirm_cheque()
        self._payment('brokerage_account', '10000', 'CB Elite', method='direct_transfer')
        self.assertTrue(commission_received_status(self.file)['partial'])
        self.assertFalse(self.file.commission_notifications.exists())
        self._payment('brokerage_account', '500', 'CB Elite', method='direct_transfer')
        self.assertTrue(commission_received_status(self.file)['received'])
        self.assertEqual(self.file.commission_notifications.get().agent, self.agent)
        page = self._tab()
        self.assertNotContains(page, '?tab=trust&amp;balance=add')
        self.assertNotContains(page, '?tab=trust&amp;deposit=add')
        self._balance('500')
        self.assertEqual(self._summary()['current_cents'], 0)
        self.client.force_login(self.agent.user)
        page = self.client.get(reverse('agent_file_detail', args=[self.file.pk]))
        self.assertContains(page, 'Expected payout by Jun 10, 2026')

    def test_outside_payment_cannot_exceed_the_remaining_amount(self):
        self._matched_entries()
        self._start()
        response = self._payment('outside_brokerage', '5000', 'Outside Brokerage Inc.')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cannot be more than the remaining')
        self.assertEqual(self.file.trust_payouts.count(), 0)

    def test_a_fully_paid_outside_step_cannot_be_paid_again(self):
        self._matched_entries()
        self._start()
        self._payment('outside_brokerage', '4500', 'Outside Brokerage Inc.')
        self._confirm_cheque()
        response = self._payment('outside_brokerage', '1', 'Outside Brokerage Inc.')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cannot be more than the remaining')
        summary = self._summary()
        self.assertEqual(summary['outside_paid_cents'], to_cents('4500'))
        self.assertEqual(self.file.trust_payouts.filter(
            payment_type='outside_brokerage').count(), 1)

    # -- scenario 2: excess ---------------------------------------------
    def test_excess_scenario_records_a_seller_lawyer_payment_and_unlocks_payout(self):
        self._deposit('5000', '2026-05-20')
        self._balance('20000', '2026-05-25')
        summary = self._summary()
        self.assertEqual(summary['current_cents'], to_cents('25000'))
        self.assertEqual(summary['status'], 'excess')
        self.assertEqual(summary['excess_cents'], to_cents('10000'))
        self.assertTrue(summary['can_record_lawyer'])
        self.assertFalse(summary['can_start'])

        page = self._tab()
        self.assertContains(page, 'Excess')
        self.assertContains(page, "Record Seller's Lawyer Payment")
        self.assertContains(page, 'not a legal determination')


        response = self._payment(
            'seller_lawyer', '10000', 'Seller Lawyer LLP',
            paid='2026-05-26', reference='CHQ-EXCESS',
        )
        self.assertEqual(response.status_code, 302)
        summary = self._summary()
        self.assertEqual(summary['current_cents'], to_cents('15000'))
        self.assertEqual(summary['status'], 'matched')
        self.assertFalse(summary['can_start'])
        self._start()
        self.assertFalse(self._summary()['started'])
        self._confirm_cheque()
        summary = self._summary()
        self.assertTrue(summary['can_start'])
        self.assertFalse(summary['started'])
        payout = self.file.trust_payouts.get()
        self.assertEqual(payout.payment_type, 'seller_lawyer')
        self.assertEqual(payout.entry_type, 'Seller lawyer')

        self._start()
        self.assertTrue(self._summary()['started'])

        # A later change flags the payout for review. The pre-start lawyer
        # payment is already reflected in the trust at start and must not be
        # deducted a second time by the recalculation.
        state = self.file.payout_state
        self.file.trust_deposits.update(
            updated_at=state.checked_at + timedelta(milliseconds=1),
        )
        self.assertTrue(self._summary()['stale_reason'])
        self._recalculate()
        summary = self._summary()
        self.assertFalse(summary['stale_reason'])
        self.assertEqual(summary['trust_at_start_cents'], to_cents('15000'))
        self.assertEqual(summary['current_cents'], to_cents('15000'))

    def test_the_seller_lawyer_action_is_not_offered_when_trust_is_matched(self):
        self._matched_entries()
        page = self._tab()
        self.assertNotContains(page, 'Record Seller&#x27;s Lawyer Payment')
        response = self._payment('seller_lawyer', '1000', 'Seller Lawyer LLP')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'only offered while Current Trust is more')
        self.assertEqual(self.file.trust_payouts.count(), 0)

    # -- scenario 3: shortfall ------------------------------------------
    def test_shortfall_scenario_locks_payout_until_more_money_is_posted(self):
        self._deposit('5000', '2026-05-20')
        self._balance('5000', '2026-05-25')
        summary = self._summary()
        self.assertEqual(summary['current_cents'], to_cents('10000'))
        self.assertEqual(summary['status'], 'shortfall')
        self.assertEqual(summary['shortfall_cents'], to_cents('5000'))
        self.assertFalse(summary['can_start'])
        self.assertContains(self._tab(), 'Shortfall')

        response = self._start()
        self.assertEqual(response.status_code, 302)
        self.assertFalse(hasattr(self.file, 'payout_state'))

        self._balance('5000', '2026-05-27')
        summary = self._summary()
        self.assertEqual(summary['current_cents'], to_cents('15000'))
        self.assertEqual(summary['status'], 'matched')
        self.assertTrue(summary['can_start'])
        self._start()
        self.assertTrue(self._summary()['started'])

    def test_correcting_billing_can_resolve_a_shortfall_instead_of_adding_money(self):
        self._deposit('5000', '2026-05-20')
        self._balance('5000', '2026-05-25')
        self.assertEqual(self._summary()['status'], 'shortfall')

        # Correct the expected total down to the recorded 10,000.00.
        self._set_billing(buyer='2857.14', seller='6666.67')
        summary = self._summary()
        self.assertEqual(summary['expected_cents'], to_cents('10000'))
        self.assertEqual(summary['status'], 'matched')
        self.assertTrue(summary['can_start'])

    # -- pending entries -------------------------------------------------
    def test_pending_deposit_is_excluded_until_a_date_is_entered(self):
        response = self._deposit('5000', deposited='')
        self.assertEqual(response.status_code, 302)
        entry = self.file.trust_deposits.get()
        self.assertFalse(entry.is_posted)
        summary = self._summary()
        self.assertEqual(summary['current_cents'], 0)

        self.client.post(f'/files/{self.file.pk}/trust/deposit/', {
            'deposit': entry.pk, 'amount': '5000',
            'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-05-30', 'date_deposited': '2026-06-01',
            'reference': 'DEP-5000-2026-06-01', 'notes': 'Trust deposit',
        })
        entry.refresh_from_db()
        self.assertTrue(entry.is_posted)
        self.assertEqual(self._summary()['current_cents'], to_cents('5000'))

    def test_repeated_saves_do_not_duplicate_a_pending_entry(self):
        self._deposit('5000', deposited='')
        entry = self.file.trust_deposits.get()
        for _ in range(3):
            self.client.post(f'/files/{self.file.pk}/trust/deposit/', {
                'deposit': entry.pk, 'amount': '5000',
                'payer': 'Test Depositor', 'method': 'cheque',
                'date_received': '2026-05-30', 'date_deposited': '2026-06-01',
                'reference': 'DEP-5000-2026-06-01', 'notes': 'Trust deposit',
            })
        self.assertEqual(self.file.trust_deposits.count(), 1)
        rows = self._tab().context['trust_rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['credit_cents'], to_cents('5000'))

    # -- balance guards --------------------------------------------------
    def test_a_new_posted_debit_cannot_make_the_balance_negative(self):
        self._deposit('5000', '2026-05-20')
        response = self._deposit(
            '-6000', '2026-05-21',
            notes='Correction: amount returned to the client',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'take Current Trust below zero')
        self.assertEqual(self._summary()['current_cents'], to_cents('5000'))
        self.assertEqual(self.file.trust_deposits.count(), 1)

    def test_existing_negative_history_is_preserved_and_flagged(self):
        TrustDeposit.objects.create(
            file=self.file, amount_cents=to_cents('-250'),
            date_deposited=date(2026, 5, 1), notes='Historical overdraft',
        )
        page = self._tab()
        self.assertEqual(page.context['trust_current_cents'], to_cents('-250'))
        self.assertContains(page, 'DR — needs review')
        self.assertContains(page, 'preserved and shown for review')

        response = self._deposit(
            '-1', '2026-05-02', notes='Another correction',
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'take Current Trust below zero')
        self.assertEqual(self._summary()['current_cents'], to_cents('-250'))

    # -- missing expected amount and outside $0 vs missing --------------
    def test_incomplete_billing_locks_payout(self):
        # Blank the buyer side so the expected total cannot be confirmed.
        self._set_billing(buyer='', seller='10000')
        summary = self._summary()
        self.assertFalse(summary['complete'])
        self.assertFalse(summary['can_start'])
        self.assertContains(self._tab(), 'Billing incomplete — payout locked')

        self._matched_entries()
        response = self._start()
        self.assertEqual(response.status_code, 302)
        self.assertFalse(hasattr(self.file, 'payout_state'))

    def test_an_explicit_zero_outside_amount_differs_from_a_missing_amount(self):
        self._set_billing(buyer='0', seller='10000')
        self.assertEqual(self.file.billing_sides.get(side='buyer').total_cents, 0)
        summary = self._summary()
        self.assertTrue(summary['complete'])
        row = next(r for r in summary['outside_rows'] if r['side'] == 'buyer')
        self.assertEqual(row['state'], 'not_required')
        self.assertEqual(summary['outside_required_cents'], 0)
        self.assertContains(self._tab(), 'No payment required')

        # Confirmed $0: the seller side alone is expected and transfer is next.
        self._deposit('10500', '2026-05-20')
        summary = self._summary()
        self.assertEqual(summary['status'], 'matched')
        self._start()
        summary = self._summary()
        self.assertEqual(summary['workflow'], 'ready_for_transfer')
        self.assertTrue(summary['can_transfer'])

        # A missing amount is not treated as zero.
        self._set_billing(buyer='', seller='10000')
        self.assertEqual(self.file.billing_sides.get(side='buyer').total_cents, None)
        summary = self._summary()
        row = next(r for r in summary['outside_rows'] if r['side'] == 'buyer')
        self.assertEqual(row['state'], 'not_entered')
        self.assertFalse(summary['complete'])

    # -- stale snapshot --------------------------------------------------
    def test_changes_after_start_are_flagged_and_can_be_recalculated(self):
        self._matched_entries()
        self._start()
        self.assertTrue(self._summary()['can_record_outside'])

        # Simulate an edit to a posted trust entry that keeps the total equal.
        state = self.file.payout_state
        self.file.trust_deposits.update(
            updated_at=state.checked_at + timedelta(milliseconds=1),
        )
        summary = self._summary()
        self.assertTrue(summary['stale_reason'])
        self.assertEqual(summary['workflow'], 'stale')
        self.assertFalse(summary['can_record_outside'])
        page = self._tab()
        self.assertContains(page, 'Payout flagged for review')

        response = self._recalculate()
        self.assertEqual(response.status_code, 302)
        summary = self._summary()
        self.assertFalse(summary['stale_reason'])
        self.assertTrue(summary['can_record_outside'])
        self.assertIsNotNone(summary['state'].recalculated_at)

    def test_recalculation_keeps_the_original_trust_at_start_snapshot(self):
        self._matched_entries()
        self._start()
        self._payment('outside_brokerage', '4500', 'Outside Brokerage Inc.')

        state = self.file.payout_state
        self.file.trust_deposits.update(
            updated_at=state.checked_at + timedelta(milliseconds=1),
        )
        self.assertTrue(self._summary()['stale_reason'])

        response = self._recalculate()
        self.assertEqual(response.status_code, 302)
        summary = self._summary()
        self.assertFalse(summary['stale_reason'])
        self.assertEqual(summary['trust_at_start_cents'], to_cents('15000'))
        self.assertEqual(summary['current_cents'], to_cents('10500'))

    def test_recalculation_accepts_a_billing_change_matched_by_new_trust(self):
        self._matched_entries()
        self._start()
        self._payment('outside_brokerage', '4500', 'Outside Brokerage Inc.')

        # Raise the expected total by 1,000.00 and record exactly that much
        # additional trust; the outside-brokerage amount is unchanged.
        self._set_billing(buyer='4285.71', seller='10952.38')
        self._balance('1000', '2026-06-10')
        summary = self._summary()
        self.assertTrue(summary['stale_reason'])
        self.assertEqual(summary['expected_cents'], to_cents('16000'))
        self.assertEqual(summary['current_cents'], to_cents('11500'))

        self._recalculate()
        summary = self._summary()
        self.assertFalse(summary['stale_reason'])
        self.assertEqual(summary['expected_cents'], to_cents('16000'))
        self.assertEqual(summary['outside_required_cents'], to_cents('4500'))
        self.assertEqual(summary['trust_at_start_cents'], to_cents('15000'))

    # -- dual and buyer files -------------------------------------------
    def test_dual_file_has_no_outside_brokerage_and_transfers_after_start(self):
        dual = create_file(
            self.agent, '51 Dual Street', representation='dual',
            sale_price_cents=to_cents('400000'),
        )
        response = self.client.post(f'/files/{dual.pk}/billing/edit/', {
            'buyer-commission_mode': '$', 'buyer-entered_value': '7142.86',
            'buyer-brokerage_contact': '', 'buyer-percentage_base': '',
            'seller-commission_mode': '$', 'seller-entered_value': '7142.86',
            'seller-brokerage_contact': '', 'seller-percentage_base': '',
        })
        self.assertEqual(response.status_code, 302)
        page = self.client.get(f'/files/{dual.pk}/?tab=trust')
        summary = page.context['commission_payout']
        self.assertEqual(summary['expected_cents'], to_cents('15000'))
        self.assertEqual(summary['outside_rows'], [])
        self.assertEqual(summary['outside_required_cents'], 0)

        self.client.post(f'/files/{dual.pk}/trust/deposit/', {
            'amount': '15000', 'date_received': '2026-05-30',
            'payer': 'Test Depositor', 'method': 'cheque',
            'date_deposited': '2026-06-01', 'date_cleared': '2026-06-01',
            'reference': 'DEP-15000', 'notes': 'Trust deposit',
        })
        self.client.post(f'/files/{dual.pk}/trust/commission-payout/start/')
        summary = self.client.get(f'/files/{dual.pk}/?tab=trust').context['commission_payout']
        self.assertTrue(summary['started'])
        self.assertEqual(summary['workflow'], 'ready_for_transfer')
        self.assertTrue(summary['can_transfer'])

    def test_buyer_file_has_no_commission_payout_workflow(self):
        buyer_file = create_file(
            self.agent, '52 Buyer Street', representation='buyer',
            sale_price_cents=to_cents('400000'),
        )
        page = self.client.get(f'/files/{buyer_file.pk}/?tab=trust')
        summary = page.context['commission_payout']
        self.assertFalse(summary['applies'])
        self.assertNotContains(page, 'Begin Payout')
        # Video 2 B07 hides seller-side payout/outside brokerage panels on buyer resale.
        self.assertNotContains(page, 'Outside Brokerage')
        self.assertNotContains(page, 'aria-label="Pay agent review"')
        self.assertNotContains(page, 'Pay Agent</h2>')

        response = self.client.post(
            f'/files/{buyer_file.pk}/trust/commission-payout/start/',
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(hasattr(buyer_file, 'payout_state'))

    # -- permissions and audit ------------------------------------------
    def test_agents_cannot_start_pay_or_recalculate_a_payout(self):
        self._matched_entries()
        self._start()
        payout = self._payment(
            'outside_brokerage', '4500', 'Outside Brokerage Inc.',
        )
        self.assertEqual(payout.status_code, 302)

        client = Client()
        client.force_login(self.agent.user)
        page = client.get(f'/my-files/{self.file.pk}/?tab=trust')
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Begin Payout')
        self.assertNotContains(page, 'Record Payment')
        self.assertNotContains(page, 'Recalculate Payout')

        for url, payload in (
            (f'/files/{self.file.pk}/trust/commission-payout/start/', {}),
            (f'/files/{self.file.pk}/trust/commission-payout/recalculate/', {}),
            (f'/files/{self.file.pk}/trust/commission-payout/payment/', {
                'payment_type': 'brokerage_account', 'amount': '1',
                'paid_to': 'Mine', 'date_paid': '2026-06-05',
            }),
        ):
            response = client.post(url, payload)
            self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        self.assertEqual(self.file.trust_payouts.count(), 1)

    def test_payout_records_the_admin_who_recorded_it(self):
        self._matched_entries()
        self._start()
        self._payment('outside_brokerage', '4500', 'Outside Brokerage Inc.')
        payout = self.file.trust_payouts.get()
        self.assertEqual(payout.created_by, self.admin)
        state = self.file.payout_state
        self.assertEqual(state.started_by, self.admin)

    # -- ledger and reports ---------------------------------------------
    def test_typed_payments_appear_in_the_trust_ledger_as_debits(self):
        self._matched_entries()
        self._start()
        self._payment('outside_brokerage', '4500', 'Outside Brokerage Inc.')
        page = self.client.get('/reports/trust-account/')
        self.assertContains(page, 'Outside brokerage payment to Outside Brokerage Inc.')
        group = next(g for g in page.context['groups'] if g['file'].pk == self.file.pk)
        debit = next(row for row in group['rows'] if row['type_label'] == 'Outside brokerage')
        self.assertEqual(debit['debit_cents'], to_cents('4500'))
        self.assertEqual(group['balance_cents'], to_cents('10500'))
