"""Trust tab: multiple deposits, balance payments, outside brokerage and history."""
from datetime import date
from importlib import import_module

from django.apps import apps
from django.test import Client, TestCase

from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file


class TrustTabTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('trusttab@cbelite.ca', first='Trust', last='Agent')
        self.file = create_file(
            self.agent, '10 Trust Street', representation='seller',
            sale_price_cents=to_cents('400000'),
        )
        self.client.force_login(self.admin)

    # -- helpers ---------------------------------------------------------
    def _deposit(self, **data):
        payload = {
            'amount': '', 'date_received': '', 'date_deposited': '',
            'reference': '', 'notes': '',
        }
        payload.update({key: value for key, value in data.items() if key != 'deposited'})
        if data.get('deposited'):
            payload['deposited'] = 'on'
        return self.client.post(f'/files/{self.file.pk}/trust/deposit/', payload)

    def _balance(self, **data):
        payload = {
            'amount': '', 'received_from': '', 'date_received': '',
            'date_deposited': '', 'reference': '', 'notes': '',
        }
        payload.update({key: value for key, value in data.items() if key != 'deposited'})
        if data.get('deposited'):
            payload['deposited'] = 'on'
        return self.client.post(f'/files/{self.file.pk}/trust/balance/', payload)

    def _outside(self, **data):
        payload = {
            'brokerage_contact': '', 'brokerage_name': 'Other Brokerage',
            'amount': '', 'cheque_date_sent': '', 'cheque_date_deposited': '',
            'reference': '', 'status': 'pending', 'notes': '',
        }
        payload.update(data)
        return self.client.post(f'/files/{self.file.pk}/trust/outside-brokerage/', payload)

    def _tab(self):
        return self.client.get(f'/files/{self.file.pk}/?tab=trust')

    def _add_billing(self):
        self.client.post(f'/files/{self.file.pk}/billing/edit/', {
            'buyer-commission_mode': '$', 'buyer-entered_value': '',
            'buyer-brokerage_contact': '', 'buyer-percentage_base': '',
            'seller-commission_mode': '$', 'seller-entered_value': '10000',
            'seller-brokerage_contact': '', 'seller-percentage_base': '',
        })

    # -- existing information -------------------------------------------
    def test_existing_trust_record_is_preserved_and_imported_without_inventing_a_deposit(self):
        self.file.trust_balance_cents = to_cents('10000')
        self.file.date_cheque_received = date(2026, 1, 2)
        self.file.date_cheque_deposited = date(2026, 1, 5)
        self.file.save()

        migration = import_module('transactions.migrations.0011_import_legacy_trust')
        migration.import_legacy_trust(apps, None)

        deposit = self.file.trust_deposits.get()
        self.assertTrue(deposit.legacy_imported)
        self.assertEqual(deposit.amount_cents, to_cents('10000'))
        self.assertEqual(deposit.date_received, date(2026, 1, 2))
        self.assertEqual(deposit.date_deposited, date(2026, 1, 5))
        self.assertTrue(deposit.counts_as_credit)

        page = self._tab()
        self.assertContains(page, 'Preserved original records')
        self.assertContains(page, '$10,000.00 CAD')
        self.assertContains(page, 'Trust deposit')

    def test_import_does_not_mark_a_record_deposited_without_a_deposit_date(self):
        self.file.trust_balance_cents = to_cents('5000')
        self.file.date_cheque_received = date(2026, 1, 2)
        self.file.save()

        migration = import_module('transactions.migrations.0011_import_legacy_trust')
        migration.import_legacy_trust(apps, None)

        deposit = self.file.trust_deposits.get()
        self.assertFalse(deposit.deposited)
        self.assertFalse(deposit.counts_as_credit)
        self.assertEqual(self._tab().context['trust_current_cents'], 0)

    # -- deposits --------------------------------------------------------
    def test_multiple_deposits_are_stored_separately(self):
        self._deposit(amount='5000', date_received='2026-02-01')
        self._deposit(
            amount='2500', date_received='2026-02-10',
            date_deposited='2026-02-12', deposited=True,
        )
        self.assertEqual(self.file.trust_deposits.count(), 2)
        page = self._tab()
        self.assertContains(page, '$5,000.00')
        self.assertContains(page, '$2,500.00')

    def test_undeposited_cheque_does_not_increase_current_trust(self):
        self._deposit(amount='5000', date_received='2026-02-01')
        page = self._tab()
        self.assertEqual(page.context['trust_current_cents'], 0)
        self.assertEqual(page.context['trust_rows'], [])
        self.assertContains(page, 'Not deposited')

    def test_deposited_cheque_and_balance_payment_each_make_one_credit(self):
        self._deposit(
            amount='5000', date_received='2026-02-01',
            date_deposited='2026-02-03', deposited=True,
        )
        self._balance(
            amount='1500', received_from='Doe Law', date_received='2026-02-05',
            date_deposited='2026-02-06', deposited=True,
        )
        page = self._tab()
        rows = page.context['trust_rows']
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row['credit_cents'] for row in rows), to_cents('6500'))
        self.assertEqual(page.context['trust_current_cents'], to_cents('6500'))
        self.assertContains(page, 'Balance payment received from Doe Law')

    def test_marking_deposited_without_a_date_or_amount_is_rejected(self):
        response = self._deposit(amount='', deposited=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter a positive amount')
        self.assertEqual(self.file.trust_deposits.count(), 0)

    def test_repeated_saves_do_not_duplicate_credits(self):
        self._deposit(amount='5000', date_deposited='2026-02-03', deposited=True)
        for _ in range(3):
            self.file.save()
            self._tab()
        rows = self._tab().context['trust_rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['credit_cents'], to_cents('5000'))

    def test_posted_history_is_locked_against_edit_and_delete(self):
        self._deposit(amount='5000', date_deposited='2026-02-03', deposited=True)
        deposit = self.file.trust_deposits.get()

        edit_page = self.client.get(f'/files/{self.file.pk}/?tab=trust&deposit={deposit.pk}')
        self.assertIsNone(edit_page.context['trust_deposit_form'])

        self.client.post(f'/files/{self.file.pk}/trust/deposit/', {
            'deposit': deposit.pk, 'amount': '1', 'date_deposited': '2026-02-04',
            'deposited': 'on', 'date_received': '', 'reference': '', 'notes': '',
        })
        deposit.refresh_from_db()
        self.assertEqual(deposit.amount_cents, to_cents('5000'))

        self.client.post(f'/files/{self.file.pk}/trust/deposit/{deposit.pk}/delete/')
        self.assertTrue(self.file.trust_deposits.filter(pk=deposit.pk).exists())

    # -- expected total --------------------------------------------------
    def test_expected_total_is_commission_including_gst(self):
        self._add_billing()
        page = self._tab()
        self.assertEqual(page.context['billing_totals']['commission_cents'], to_cents('10000'))
        self.assertEqual(page.context['billing_totals']['gst_cents'], to_cents('500'))
        self.assertContains(page, '$10,500.00')
        self.assertContains(page, 'not money already received')

    # -- outside brokerage -----------------------------------------------
    def test_blank_outside_amount_differs_from_an_explicit_zero(self):
        self._outside(amount='')
        record = self.file.outside_brokerage
        self.assertEqual(record.amount_state, 'not_entered')
        self.assertContains(self._tab(), 'Not entered')

        self._outside(amount='0', status='pending')
        record.refresh_from_db()
        self.assertEqual(record.amount_state, 'not_required')
        page = self._tab()
        self.assertContains(page, 'No payment required')
        self.assertContains(page, 'text-emerald-700')

    def test_outside_amount_is_displayed_but_creates_no_trust_debit(self):
        self._outside(
            amount='1500', cheque_date_sent='2026-03-01',
            cheque_date_deposited='2026-03-05', status='sent',
            reference='CHQ-77',
        )
        page = self._tab()
        self.assertContains(page, '$1,500.00')
        self.assertContains(page, 'Cheque sent')
        self.assertEqual(page.context['trust_rows'], [])
        self.assertEqual(page.context['trust_debit_cents'], 0)
        self.assertEqual(page.context['trust_current_cents'], 0)

    # -- permissions -----------------------------------------------------
    def test_agents_can_view_their_trust_tab_but_cannot_change_it(self):
        self._deposit(amount='5000', date_deposited='2026-02-03', deposited=True)
        client = Client()
        client.force_login(self.agent.user)

        page = client.get(f'/my-files/{self.file.pk}/?tab=trust')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Trust History')
        self.assertContains(page, '$5,000.00')
        self.assertNotContains(page, 'Add Deposit')
        self.assertNotContains(page, 'Add Balance Payment')

        for url, payload in (
            (f'/files/{self.file.pk}/trust/deposit/', {'amount': '1'}),
            (f'/files/{self.file.pk}/trust/balance/', {'amount': '1'}),
            (f'/files/{self.file.pk}/trust/outside-brokerage/', {'amount': '1'}),
        ):
            response = client.post(url, payload)
            self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        self.assertEqual(self.file.trust_deposits.count(), 1)
        self.assertEqual(self.file.trust_balance_payments.count(), 0)
        self.assertFalse(hasattr(self.file, 'outside_brokerage'))

    def test_agent_cannot_open_another_agents_file(self):
        other = create_agent('other.trust@cbelite.ca', first='Other', last='Agent')
        other_file = create_file(other, '99 Other Road')
        client = Client()
        client.force_login(self.agent.user)
        self.assertEqual(client.get(f'/my-files/{other_file.pk}/?tab=trust').status_code, 404)

    # -- existing features -----------------------------------------------
    def test_details_billing_and_reports_still_render(self):
        self.assertEqual(self.client.get(f'/files/{self.file.pk}/?tab=details').status_code, 200)
        self.assertEqual(self.client.get(f'/files/{self.file.pk}/?tab=billing').status_code, 200)
        self.assertEqual(self.client.get('/reports/trust-account/').status_code, 200)
        self.assertEqual(self.client.get('/reports/trial-balance/').status_code, 200)
