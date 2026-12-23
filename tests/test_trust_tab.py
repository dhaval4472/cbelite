"""Trust tab: multiple deposits, balance payments, outside brokerage and history."""
from datetime import date
from importlib import import_module

from django.apps import apps
from django.test import Client, TestCase

from core.money import to_cents
from tests.helpers import (
    create_admin, create_agent, create_file, file_form_payload,
)
from transactions.models import TransactionFile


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
            'payer': 'Test Depositor', 'method': 'cheque',
            'reference': '', 'notes': '',
        }
        payload.update(data)
        if not payload.get('method'):
            payload['method'] = 'cheque'
        if not payload.get('reference') and payload.get('amount'):
            payload['reference'] = (
                f"DEP-{payload.get('amount')}-"
                f"{payload.get('date_deposited') or payload.get('date_received')}"
            )
        return self.client.post(f'/files/{self.file.pk}/trust/deposit/', payload)

    def _balance(self, **data):
        payload = {
            'amount': '', 'received_from': '', 'date_received': '',
            'date_deposited': '', 'payer': '', 'method': 'cheque',
            'reference': '', 'notes': '',
        }
        payload.update(data)
        if not payload.get('received_from') and not payload.get('payer'):
            payload['received_from'] = 'Doe Law'
        if not payload.get('method'):
            payload['method'] = 'cheque'
        if not payload.get('reference') and payload.get('amount'):
            payload['reference'] = (
                f"BAL-{payload.get('amount')}-"
                f"{payload.get('date_deposited') or payload.get('date_received')}"
            )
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
        self.assertTrue(deposit.is_posted)

        page = self._tab()
        self.assertContains(page, 'Preserved original records')
        self.assertContains(page, '$10,000.00 CAD')
        self.assertContains(page, 'Deposit')
        self.assertEqual(page.context['trust_rows'][0]['particulars'], 'Trust deposit')

    def test_import_does_not_mark_a_record_deposited_without_a_deposit_date(self):
        self.file.trust_balance_cents = to_cents('5000')
        self.file.date_cheque_received = date(2026, 1, 2)
        self.file.save()

        migration = import_module('transactions.migrations.0011_import_legacy_trust')
        migration.import_legacy_trust(apps, None)

        deposit = self.file.trust_deposits.get()
        self.assertFalse(deposit.is_posted)
        self.assertEqual(self._tab().context['trust_current_cents'], 0)

    def test_a_negative_trust_cheque_is_rejected_on_a_new_file(self):
        response = self.client.post('/files/add/', file_form_payload(
            self.agent, address='11 Negative Cheque Street',
            representation='seller', cheque_amount='-5000',
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'greater than or equal to 0')
        self.assertFalse(TransactionFile.objects.filter(
            address='11 Negative Cheque Street').exists())

    def test_an_original_trust_amount_cannot_be_made_negative(self):
        response = self.client.post(f'/files/{self.file.pk}/trust-record/', {
            'trust_balance': '-5000', 'date_cheque_received': '',
            'date_cheque_deposited': '', 'balance_received_date': '',
            'balance_deposited_date': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'greater than or equal to 0')
        self.file.refresh_from_db()
        self.assertIsNone(self.file.trust_balance_cents)

    # -- deposits --------------------------------------------------------
    def test_multiple_deposits_are_stored_separately(self):
        self._deposit(amount='5000', date_received='2026-02-01')
        self._deposit(
            amount='2500', date_received='2026-02-10',
            date_deposited='2026-02-11',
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
        self.assertContains(page, 'Not counted yet')

    def test_deposited_cheque_and_balance_payment_each_make_one_credit(self):
        self._deposit(
            amount='5000', date_received='2026-02-01',
            date_deposited='2026-02-02',
        )
        self._balance(
            amount='1500', received_from='Doe Law', date_received='2026-02-05',
            date_deposited='2026-02-06',
        )
        page = self._tab()
        rows = page.context['trust_rows']
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row['credit_cents'] for row in rows), to_cents('6500'))
        self.assertEqual(page.context['trust_current_cents'], to_cents('6500'))
        self.assertIn('Balance payment received from Doe Law', rows[1]['particulars'])

    def test_an_entry_without_an_amount_is_rejected(self):
        response = self._deposit(amount='', date_deposited='2026-02-03')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter the amount.')
        self.assertEqual(self.file.trust_deposits.count(), 0)

    def test_a_zero_amount_is_rejected(self):
        response = self._deposit(amount='0', date_deposited='2026-02-03')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'cannot be zero')
        self.assertEqual(self.file.trust_deposits.count(), 0)

    def test_repeated_saves_do_not_duplicate_credits(self):
        self._deposit(amount='5000', date_received='2026-02-02', date_deposited='2026-02-03')
        for _ in range(3):
            self.file.save()
            self._tab()
        rows = self._tab().context['trust_rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['credit_cents'], to_cents('5000'))

    def test_posted_history_is_locked_against_edit_and_delete(self):
        self._deposit(amount='5000', date_received='2026-02-02', date_deposited='2026-02-03')
        deposit = self.file.trust_deposits.get()

        edit_page = self.client.get(f'/files/{self.file.pk}/?tab=trust&deposit={deposit.pk}')
        self.assertIsNone(edit_page.context['trust_deposit_form'])

        self.client.post(f'/files/{self.file.pk}/trust/deposit/', {
            'deposit': deposit.pk, 'amount': '1', 'date_deposited': '2026-02-04',
            'date_received': '', 'reference': '', 'notes': '',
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
    def test_agents_cannot_view_or_change_the_trust_tab(self):
        self._deposit(amount='5000', date_received='2026-02-02', date_deposited='2026-02-03')
        client = Client()
        client.force_login(self.agent.user)

        # Latest client instruction: the Trust tab and trust data are hidden
        # from agents even after finalization; forced ?tab=trust falls back.
        page = client.get(f'/my-files/{self.file.pk}/?tab=trust')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['tab'], 'details')
        self.assertFalse(page.context['trust_visible'])
        self.assertEqual(page.context['trust_rows'], [])
        self.assertNotContains(page, 'Trust History')
        self.assertNotContains(page, '$5,000.00')
        self.assertNotContains(page, 'Add a trust entry')
        self.assertNotContains(page, 'Add Entry')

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


class OpeningTrustDepositTests(TestCase):
    """Current Trust is the deposited value from file creation plus later trust."""

    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('opening@cbelite.ca', first='Open', last='Agent')
        self.client.force_login(self.admin)

    def _create_file(self, **extra):
        payload = file_form_payload(
            self.agent, address='30 Opening Street', representation='seller',
            cheque_amount='5000', date_cheque_received='2026-04-01',
            date_cheque_deposited='2026-04-03', **extra,
        )
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 302)
        return TransactionFile.objects.get(pk=response.url.split('/files/')[1].split('/')[0])

    def test_creating_a_file_records_the_cheque_as_the_opening_deposit(self):
        file = self._create_file()
        deposit = file.trust_deposits.get()
        self.assertTrue(deposit.is_opening)
        self.assertEqual(deposit.amount_cents, to_cents('5000'))
        self.assertEqual(deposit.date_received, date(2026, 4, 1))
        self.assertEqual(deposit.date_deposited, date(2026, 4, 3))
        self.assertTrue(deposit.is_posted)

    def test_current_trust_shows_the_deposited_value_from_file_creation(self):
        file = self._create_file()
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('5000'))
        self.assertEqual(page.context['trust_breakdown']['opening_cents'], to_cents('5000'))
        self.assertEqual(page.context['trust_breakdown']['additional_cents'], 0)
        self.assertContains(page, 'Deposited when the file was created')
        self.assertContains(page, 'Opening')

    def test_further_trust_received_is_added_on_top_of_the_opening_deposit(self):
        file = self._create_file()
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '1250.50', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-10',
            'date_deposited': '2026-04-11',
            'reference': 'CHQ-8891', 'notes': '',
        })
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('6250.50'))
        breakdown = page.context['trust_breakdown']
        self.assertEqual(breakdown['opening_cents'], to_cents('5000'))
        self.assertEqual(breakdown['additional_cents'], to_cents('1250.50'))
        self.assertEqual(breakdown['additional_count'], 1)

    def test_an_entry_records_the_date_received_and_the_date_deposited(self):
        file = self._create_file()
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '750', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-20',
            'date_deposited': '2026-04-22',
            'reference': 'REF-750', 'notes': 'Bank processing delay',
        })
        entry = file.trust_deposits.exclude(is_opening=True).get()
        self.assertEqual(entry.date_received, date(2026, 4, 20))
        self.assertEqual(entry.date_deposited, date(2026, 4, 22))
        self.assertFalse(entry.is_opening)

    def test_a_deposit_date_alone_merges_the_entry_into_current_trust(self):
        """The deposit date is the confirmation; the checkbox must not be a trap."""
        file = self._create_file()
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '2000', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-10',
            'date_deposited': '2026-04-11', 'reference': 'REF-2000', 'notes': '',
        })
        entry = file.trust_deposits.exclude(is_opening=True).get()
        self.assertTrue(entry.is_posted)
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('7000'))
        self.assertEqual(page.context['trust_breakdown']['additional_cents'], to_cents('2000'))

    def test_entries_merge_into_current_trust_one_after_another(self):
        file = self._create_file()
        for amount, received, deposited in (
            ('1000', '2026-04-10', '2026-04-11'),
            ('2500.50', '2026-04-12', '2026-04-13'),
            ('99.99', '2026-04-14', '2026-04-15'),
        ):
            self.client.post(f'/files/{file.pk}/trust/deposit/', {
                'amount': amount, 'payer': 'Test Depositor', 'method': 'cheque',
                'date_received': received,
                'date_deposited': deposited, 'reference': f'REF-{amount}', 'notes': '',
            })
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('8600.49'))
        breakdown = page.context['trust_breakdown']
        self.assertEqual(breakdown['opening_cents'], to_cents('5000'))
        self.assertEqual(breakdown['additional_cents'], to_cents('3600.49'))
        self.assertEqual(breakdown['additional_count'], 3)

    def test_a_balance_payment_with_a_deposit_date_also_merges(self):
        file = self._create_file()
        self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': '500', 'received_from': 'Doe Law', 'method': 'cheque',
            'date_received': '2026-04-20', 'date_deposited': '2026-04-21',
            'reference': 'BAL-500', 'notes': '',
        })
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('5500'))

    def test_an_undeposited_entry_does_not_raise_current_trust(self):
        file = self._create_file()
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '750', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-20',
            'date_deposited': '', 'reference': 'REF-750', 'notes': '',
        })
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('5000'))
        self.assertEqual(page.context['trust_breakdown']['additional_cents'], 0)

    # -- the + control and the entry forms -------------------------------
    def test_the_plus_control_offers_deposit_and_balance(self):
        file = self._create_file()
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Add a trust entry')
        self.assertContains(page, 'deposit=add')
        self.assertContains(page, 'balance=add')
        self.assertContains(page, 'Deposit')
        self.assertContains(page, 'Balance')

    def test_the_plus_control_opens_the_chosen_entry_form(self):
        file = self._create_file()
        deposit_page = self.client.get(f'/files/{file.pk}/?tab=trust&deposit=add')
        self.assertIsNotNone(deposit_page.context['trust_deposit_form'])
        self.assertContains(deposit_page, 'Add a Deposit')

        balance_page = self.client.get(f'/files/{file.pk}/?tab=trust&balance=add')
        self.assertIsNotNone(balance_page.context['trust_balance_form'])
        self.assertContains(balance_page, 'Add a Balance')

    def test_trust_entry_forms_open_in_focused_dialogs(self):
        file = self._create_file()
        page = self.client.get(f'/files/{file.pk}/?tab=trust&deposit=add')
        self.assertContains(page, 'class="app-dialog" data-auto-open')
        self.assertContains(page, 'form="trust-deposit-form"')

        page = self.client.get(f'/files/{file.pk}/?tab=trust&balance=add')
        self.assertContains(page, 'class="app-dialog" data-auto-open')
        self.assertContains(page, 'form="trust-balance-form"')

    def test_outside_brokerage_form_opens_only_when_requested(self):
        file = self._create_file()
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(page, 'Add record')
        self.assertNotContains(page, 'id="outside-brokerage-form"')

        page = self.client.get(f'/files/{file.pk}/?tab=trust&outside=1')
        self.assertContains(page, 'id="outside-brokerage-form"')
        self.assertContains(page, 'class="app-dialog" data-auto-open')

    def test_the_separate_deposit_and_balance_sections_are_gone(self):
        file = self._create_file()
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '1000', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-10',
            'date_deposited': '2026-04-11', 'reference': 'REF-1000', 'notes': '',
        })
        self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': '500', 'received_from': 'Doe Law', 'method': 'cheque',
            'date_received': '2026-04-12', 'date_deposited': '2026-04-13',
            'reference': 'BAL-500', 'notes': '',
        })
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertNotContains(page, 'Balance Received')
        # Video 2 T01 makes Add Deposit obvious; separate old inline sections stay gone.
        self.assertContains(page, 'Add Deposit')
        self.assertNotContains(page, 'Add Balance Payment')
        self.assertContains(page, 'Trust History')
        self.assertContains(page, '$1,000.00')
        self.assertContains(page, '$500.00')

    def test_the_deposited_checkbox_is_gone(self):
        file = self._create_file()
        page = self.client.get(f'/files/{file.pk}/?tab=trust&deposit=add')
        self.assertNotContains(page, 'name="deposited"')
        self.assertNotContains(page, 'id_deposited')

    # -- adjustments ------------------------------------------------------
    def test_a_negative_entry_needs_a_reason(self):
        file = self._create_file()
        response = self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '-1000', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-10',
            'date_deposited': '2026-04-11', 'reference': 'ADJ-1000', 'notes': '',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Give a reason for the adjustment')
        self.assertEqual(file.trust_deposits.exclude(is_opening=True).count(), 0)

    def test_a_negative_entry_with_a_reason_reduces_current_trust(self):
        file = self._create_file()
        opening = file.trust_deposits.get(is_opening=True)
        self.assertEqual(opening.date_cleared, opening.date_deposited)
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '-1000', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-10',
            'date_deposited': '2026-04-11', 'reference': 'ADJ-1000',
            'notes': 'Correction: duplicated amount received',
        })
        entry = file.trust_deposits.exclude(is_opening=True).get()
        self.assertEqual(entry.amount_cents, to_cents('-1000'))
        self.assertTrue(entry.is_posted)
        self.assertTrue(entry.is_adjustment)
        self.assertEqual(entry.entry_type, 'Adjustment')
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('4000'))

    def test_the_worked_example_sums_to_the_expected_current_trust(self):
        file = self._create_file()
        opening = file.trust_deposits.get(is_opening=True)
        self.assertEqual(opening.date_cleared, opening.date_deposited)
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '10000', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-05-01',
            'date_deposited': '2026-05-02', 'reference': 'REF-10000', 'notes': '',
        })
        self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': '3000', 'received_from': 'Doe Law', 'method': 'cheque',
            'date_received': '2026-05-03', 'date_deposited': '2026-05-04',
            'reference': 'BAL-3000', 'notes': '',
        })
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '-1000', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-05-05',
            'date_deposited': '2026-05-06', 'reference': 'ADJ-1000',
            'notes': 'Correction: duplicated amount received',
        })
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '2000', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-05-07',
            'date_deposited': '', 'reference': 'REF-2000', 'notes': '',
        })
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        # 5000 opening + 10000 + 3000 - 1000 = 17000. The undated 2000 waits.
        self.assertEqual(page.context['trust_current_cents'], to_cents('17000'))

    def test_a_negative_entry_appears_as_a_debit_in_the_ledger(self):
        file = self._create_file()
        opening = file.trust_deposits.get(is_opening=True)
        self.assertEqual(opening.date_cleared, opening.date_deposited)
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '-1000', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-10',
            'date_deposited': '2026-04-11', 'reference': 'ADJ-1000',
            'notes': 'Correction: duplicated amount received',
        })
        history = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(history, '>Credited</span>', count=2)
        self.assertContains(history, '>Debited</span>', count=2)
        rows = history.context['trust_rows']
        self.assertEqual(len(rows), 2)
        adjustment = next(row for row in rows if row['debit_cents'])
        self.assertEqual(adjustment['debit_cents'], to_cents('1000'))
        self.assertIsNone(adjustment['credit_cents'])
        self.assertIn('Correction: duplicated amount received', adjustment['particulars'])

    def test_a_negative_entry_may_not_overdraw_a_positive_balance(self):
        file = self._create_file()
        response = self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '-9000', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-10',
            'date_deposited': '2026-04-11', 'reference': 'ADJ-9000',
            'notes': 'Correction: amount returned to the client',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'take Current Trust below zero')
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('5000'))
        self.assertEqual(file.trust_deposits.exclude(is_opening=True).count(), 0)

    def test_the_history_shows_the_type_description_and_running_balance(self):
        file = self._create_file()
        self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': '250', 'received_from': 'Doe Law', 'method': 'cheque',
            'date_received': '2026-04-12', 'date_deposited': '2026-04-13',
            'reference': 'REF-9', 'notes': 'Balance carried forward',
        })
        rows = self.client.get(f'/files/{file.pk}/?tab=trust').context['trust_history_rows']
        balance_row = next(row for row in rows if row['kind'] == 'balance')
        self.assertEqual(balance_row['type_label'], 'Balance')
        self.assertEqual(balance_row['description'], 'Balance carried forward')
        self.assertEqual(balance_row['reference'], 'REF-9')
        self.assertTrue(balance_row['posted'])
        self.assertEqual(balance_row['balance_cents'], to_cents('5250'))

    def test_an_uncounted_entry_stays_visible_in_the_history(self):
        file = self._create_file()
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '750', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-20',
            'date_deposited': '', 'reference': 'REF-750', 'notes': '',
        })
        rows = self.client.get(f'/files/{file.pk}/?tab=trust').context['trust_history_rows']
        pending = next(row for row in rows if not row['posted'])
        self.assertEqual(pending['amount_cents'], to_cents('750'))
        self.assertIsNone(pending['balance_cents'])

    def test_the_add_control_is_shown_to_admins_and_hidden_from_agents(self):
        file = self._create_file()
        self.assertContains(
            self.client.get(f'/files/{file.pk}/?tab=trust'), 'Add a trust entry',
        )

        client = Client()
        client.force_login(self.agent.user)
        page = client.get(f'/my-files/{file.pk}/?tab=trust')
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'Add a trust entry')

    def test_posted_opening_deposit_is_not_rewritten_by_a_later_file_edit(self):
        file = self._create_file()
        deposit = file.trust_deposits.get()
        self.client.post(f'/files/{file.pk}/edit/', file_form_payload(
            self.agent, address='30 Opening Street', representation='seller',
            cheque_amount='9000', date_cheque_received='2026-04-01',
            date_cheque_deposited='2026-04-03',
        ))
        deposit.refresh_from_db()
        self.assertEqual(deposit.amount_cents, to_cents('5000'))
        self.assertTrue(deposit.is_posted)

    def test_the_opening_deposit_is_not_counted_twice_in_the_history(self):
        file = self._create_file()
        rows = self.client.get(f'/files/{file.pk}/?tab=trust').context['trust_rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['credit_cents'], to_cents('5000'))

    def test_a_file_without_a_cheque_has_no_opening_deposit(self):
        payload = file_form_payload(self.agent, address='31 No Cheque Street')
        response = self.client.post('/files/add/', payload)
        file = TransactionFile.objects.get(pk=response.url.split('/files/')[1].split('/')[0])
        self.assertEqual(file.trust_deposits.count(), 0)
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], 0)
        self.assertEqual(page.context['trust_breakdown']['opening_cents'], 0)

    def test_an_entry_without_a_deposit_date_is_saved_but_not_counted(self):
        file = self._create_file()
        response = self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '750', 'payer': 'Test Depositor', 'method': 'cheque',
            'date_received': '2026-04-20',
            'date_deposited': '', 'reference': 'REF-750', 'notes': '',
        })
        self.assertEqual(response.status_code, 302)
        entry = file.trust_deposits.exclude(is_opening=True).get()
        self.assertFalse(entry.is_posted)
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('5000'))
        self.assertContains(page, 'Not counted yet')


class TrustPayoutTests(TestCase):
    """A confirmed payout is a trust debit and shares the trust history."""

    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('payout@cbelite.ca', first='Pay', last='Agent')
        self.file = create_file(
            self.agent, '40 Payout Street', representation='buyer',
        )
        from transactions.trust_workflow import trust_profile_for
        profile = trust_profile_for(self.file)
        profile.acceptance_date = date(2026, 5, 1)
        from contacts.models import Contact, FileContact
        link = FileContact(file=self.file, contact=Contact.objects.create(company='Pay Agent'),
                           role='opposite_brokerage')
        link.apply_snapshot()
        link.save()
        profile.other_brokerage = 'Pay Agent'
        profile.save(update_fields=['acceptance_date', 'other_brokerage'])
        self.client.force_login(self.admin)

    def _payout(self, **data):
        payload = {
            'payment_type': 'listing_brokerage', 'method': 'cheque',
            'amount': '', 'paid_to': '', 'date_paid': '',
            'reference': '', 'notes': '',
        }
        payload.update(data)
        if not payload.get('method'):
            payload['method'] = 'cheque'
        if payload.get('date_paid') and not payload.get('reference'):
            payload['reference'] = 'CHQ-7'
        return self.client.post(f'/files/{self.file.pk}/trust/payout/', payload)

    def _deposit(self, amount, deposited):
        return self.client.post(f'/files/{self.file.pk}/trust/deposit/', {
            'amount': amount, 'date_received': '2026-05-01',
            'payer': 'Test Depositor', 'method': 'cheque',
            'date_deposited': deposited, 'date_cleared': deposited,
            'reference': f'DEP-{amount}-{deposited}', 'notes': '',
        })

    def test_a_dated_payout_is_a_debit_and_reduces_current_trust(self):
        self._deposit('5000', '2026-05-02')
        response = self._payout(
            amount='1500', paid_to='Pay Agent', date_paid='2026-05-05',
            reference='CHQ-7', notes='Agent commission payout',
        )
        self.assertEqual(response.status_code, 302)
        payout = self.file.trust_payouts.get()
        self.assertTrue(payout.is_posted)
        self.assertEqual(payout.entry_type, 'Listing brokerage')

        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('3500'))
        rows = page.context['trust_rows']
        debit_row = next(row for row in rows if row['type_label'] == 'Listing brokerage')
        self.assertEqual(debit_row['debit_cents'], to_cents('1500'))
        self.assertIsNone(debit_row['credit_cents'])
        self.assertIn('Deposit transferred to Listing Brokerage', debit_row['particulars'])
        self.assertEqual(page.context['trust_debit_cents'], to_cents('1500'))

    def test_transfer_requires_date_and_undated_refund_is_not_counted(self):
        self._deposit('5000', '2026-05-02')
        response = self._payout(amount='1500', paid_to='Pay Agent')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Transfer Deposit')
        self.assertIn('date_paid', response.context['trust_payout_form'].errors)
        self.assertFalse(self.file.trust_payouts.exists())
        response = self._payout(payment_type='deposit_refund', amount='1500', paid_to='Test Depositor')
        self.assertEqual(response.status_code, 302)
        payout = self.file.trust_payouts.get()
        self.assertFalse(payout.is_posted)
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('5000'))
        self.assertContains(page, 'Deposit refund to Test Depositor')

    def test_a_zero_or_negative_payout_is_rejected(self):
        for amount in ('0', '-100'):
            response = self._payout(amount=amount, paid_to='Pay Agent', date_paid='2026-05-05')
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'must be greater than zero')
        self.assertEqual(self.file.trust_payouts.count(), 0)

    def test_a_payout_may_not_overdraw_current_trust(self):
        self._deposit('1000', '2026-05-02')
        response = self._payout(amount='2500', paid_to='Pay Agent', date_paid='2026-05-05')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Available buyer deposit for transfer: $1,000.00')
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertEqual(page.context['trust_current_cents'], to_cents('1000'))
        self.assertEqual(self.file.trust_payouts.count(), 0)

    def test_a_posted_payout_is_locked_against_edit_and_delete(self):
        self._deposit('5000', '2026-05-02')
        self._payout(amount='1500', paid_to='Pay Agent', date_paid='2026-05-05')
        payout = self.file.trust_payouts.get()

        edit_page = self.client.get(f'/files/{self.file.pk}/?tab=trust&payout={payout.pk}')
        self.assertIsNone(edit_page.context['trust_payout_form'])

        self.client.post(f'/files/{self.file.pk}/trust/payout/', {
            'payout': payout.pk, 'payment_type': 'listing_brokerage',
            'method': 'cheque',
            'amount': '1', 'paid_to': 'Changed',
            'date_paid': '2026-05-06', 'reference': 'CHQ-9', 'notes': '',
        })
        payout.refresh_from_db()
        self.assertEqual(payout.amount_cents, to_cents('1500'))

        self.client.post(f'/files/{self.file.pk}/trust/payout/{payout.pk}/delete/')
        self.assertTrue(self.file.trust_payouts.filter(pk=payout.pk).exists())

    def test_an_unposted_payout_can_be_edited_and_voided_never_deleted(self):
        self._payout(payment_type='deposit_refund', amount='1500', paid_to='Test Depositor')
        payout = self.file.trust_payouts.get()
        edit_page = self.client.get(f'/files/{self.file.pk}/?tab=trust&payout={payout.pk}')
        self.assertIsNotNone(edit_page.context['trust_payout_form'])

        self.client.post(f'/files/{self.file.pk}/trust/payout/', {
            'payout': payout.pk, 'payment_type': 'deposit_refund',
            'method': 'cheque',
            'amount': '1750', 'paid_to': 'Test Depositor',
            'date_paid': '', 'reference': '', 'notes': '',
        })
        payout.refresh_from_db()
        self.assertEqual(payout.amount_cents, to_cents('1750'))
        self.assertFalse(payout.is_posted)

        response = self.client.post(
            f'/files/{self.file.pk}/trust/payout/{payout.pk}/void/',
            {'reason': 'Entered for wrong payment date'},
        )
        self.assertEqual(response.status_code, 302)
        payout.refresh_from_db()
        self.assertTrue(self.file.trust_payouts.filter(pk=payout.pk).exists())
        self.assertTrue(payout.is_void)
        self.assertEqual(payout.void_reason, 'Entered for wrong payment date')
        self.assertEqual(payout.created_by, self.admin)

    def test_the_payout_appears_in_the_ledger_report_as_a_debit(self):
        self._deposit('5000', '2026-05-02')
        self._payout(amount='1500', paid_to='Pay Agent', date_paid='2026-05-05')
        page = self.client.get('/reports/trust-account/')
        self.assertContains(page, 'Deposit transferred to Listing Brokerage')
        group = next(g for g in page.context['groups'] if g['file'].pk == self.file.pk)
        debit_row = next(row for row in group['rows'] if row['type_label'] == 'Listing brokerage')
        self.assertEqual(debit_row['debit_cents'], to_cents('1500'))
        self.assertEqual(group['balance_cents'], to_cents('3500'))

    def test_agents_cannot_record_or_remove_a_payout(self):
        self._deposit('5000', '2026-05-02')
        self._payout(amount='1500', paid_to='Pay Agent', date_paid='2026-05-05')
        payout = self.file.trust_payouts.get()
        client = Client()
        client.force_login(self.agent.user)

        page = client.get(f'/my-files/{self.file.pk}/?tab=trust')
        self.assertEqual(page.status_code, 200)
        # T13: agents get no trust tab, payout data or controls.
        self.assertNotContains(page, 'aria-label="Pay agent review"')
        self.assertNotContains(page, 'Record Payout')
        self.assertNotContains(
            page, f'/files/{self.file.pk}/trust/payout/{payout.pk}/delete/',
        )

        response = client.post(
            f'/files/{self.file.pk}/trust/payout/', {'amount': '10'},
        )
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        response = client.post(
            f'/files/{self.file.pk}/trust/payout/{payout.pk}/delete/',
        )
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        self.assertEqual(self.file.trust_payouts.count(), 1)
