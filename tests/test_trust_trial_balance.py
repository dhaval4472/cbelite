"""Administrator trust ledger trial balance (per-file balances as of a date)."""
from datetime import date
from unittest.mock import patch

from django.test import Client, TestCase

from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file
from transactions.services import (
    last_day_of_previous_month, shift_month, trust_ledger_trial_balance,
    trust_transactions,
)


class TrialBalanceDateHelpersTests(TestCase):
    def test_default_is_the_last_day_of_the_previous_month(self):
        self.assertEqual(
            last_day_of_previous_month(date(2026, 12, 7)), date(2026, 11, 30)
        )
        self.assertEqual(
            last_day_of_previous_month(date(2026, 3, 1)), date(2026, 2, 28)
        )

    def test_month_navigation_keeps_month_end(self):
        self.assertEqual(shift_month(date(2026, 11, 30), -1), date(2026, 10, 31))
        self.assertEqual(shift_month(date(2026, 11, 30), 1), date(2026, 12, 31))

    def test_month_navigation_preserves_a_normal_day_and_clamps(self):
        self.assertEqual(shift_month(date(2026, 12, 15), -1), date(2026, 11, 15))
        self.assertEqual(shift_month(date(2026, 1, 31), 1), date(2026, 2, 28))


class TrustTrialBalanceTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('trial@cbelite.ca', first='Trial', last='Agent')
        self.file = create_file(
            self.agent,
            '106 Douglas Henning Bay',
            file_number='311',
            representation='seller',
            trust_balance_cents=to_cents('10000'),
            date_cheque_received=date(2026, 12, 1),
            date_cheque_deposited=date(2026, 12, 3),
        )
        self.client.force_login(self.admin)

    def _rows_by_trade(self, response):
        return {row['trade_number']: row for row in response.context['rows']}

    # -- access ----------------------------------------------------------
    def test_admin_can_open_the_report_and_the_reports_home(self):
        page = self.client.get('/reports/trial-balance/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Trust Ledger Trial Balance')
        self.assertContains(page, 'Draft — incomplete trust activity')

        home = self.client.get('/reports/')
        self.assertContains(home, 'Trust Ledger by Trade')
        self.assertContains(home, 'Trust Ledger Trial Balance')

    def test_agent_cannot_open_the_report_or_its_print_view(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        for url in ('/reports/', '/reports/trial-balance/',
                    '/reports/trial-balance/print/'):
            page = agent_client.get(url)
            self.assertRedirects(page, '/', fetch_redirect_response=False)

    def test_anonymous_visitor_is_sent_to_admin_login(self):
        page = Client().get('/reports/trial-balance/')
        self.assertEqual(page.status_code, 302)
        self.assertIn('/admin-login/', page['Location'])

    def test_agent_sidebar_does_not_show_reports(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get('/my-files/')
        self.assertNotContains(page, 'Trust Ledger Trial Balance')

    # -- as-of date ------------------------------------------------------
    def test_default_as_of_is_the_previous_month_end(self):
        page = self.client.get('/reports/trial-balance/')
        self.assertEqual(page.context['as_of'], last_day_of_previous_month())

    def test_credit_is_excluded_the_day_before_its_deposit_date(self):
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-02')
        self.assertEqual(page.context['rows'], [])
        self.assertEqual(page.context['displayed_total_cents'], 0)
        self.assertEqual(page.context['hidden_zero_count'], 1)
        self.assertContains(page, 'All listed balances are zero')

    def test_credit_appears_on_and_after_its_deposit_date(self):
        for value in ('2026-12-03', '2026-12-04', '2026-12-31'):
            page = self.client.get(f'/reports/trial-balance/?as_of={value}')
            rows = self._rows_by_trade(page)
            self.assertEqual(rows['311']['balance_cents'], to_cents('10000'))
            self.assertEqual(rows['311']['balance_type'], 'CR')
            self.assertEqual(
                page.context['displayed_total_cents'], to_cents('10000')
            )
            self.assertContains(page, page.context['as_of'].strftime('%B %-d, %Y'))

    def test_later_transactions_do_not_change_an_earlier_report(self):
        create_file(
            self.agent,
            '77 Later Lane',
            file_number='312',
            representation='seller',
            trust_balance_cents=to_cents('5000'),
            date_cheque_deposited=date(2026, 12, 20),
        )
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-10')
        self.assertEqual(page.context['row_count'], 1)
        self.assertEqual(page.context['displayed_total_cents'], to_cents('10000'))
        self.assertNotContains(page, '77 Later Lane')

    def test_invalid_as_of_falls_back_with_a_message(self):
        page = self.client.get('/reports/trial-balance/?as_of=not-a-date')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['as_of'], last_day_of_previous_month())
        self.assertContains(page, 'Enter the as-of date as YYYY-MM-DD')

    # -- missing data ----------------------------------------------------
    def test_amount_without_deposit_date_is_excluded_and_reported_pending(self):
        pending = create_file(
            self.agent,
            '22 Assiniboine Crescent',
            file_number='313',
            representation='seller',
            trust_balance_cents=to_cents('5000'),
            date_cheque_received=date(2026, 12, 2),
        )
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-31')
        self.assertEqual(page.context['row_count'], 1)
        self.assertEqual(page.context['displayed_total_cents'], to_cents('10000'))
        self.assertEqual(
            [item['trade_number'] for item in page.context['pending_files']],
            ['313'],
        )
        self.assertEqual(page.context['pending_total_cents'], to_cents('5000'))
        self.assertContains(page, pending.address)
        self.assertContains(page, 'with a trust amount but no deposit date')

    def test_missing_or_zero_amount_creates_no_balance(self):
        create_file(
            self.agent, '33 No Amount Way', file_number='314',
            representation='seller', trust_balance_cents=None,
            date_cheque_deposited=date(2026, 12, 2),
        )
        create_file(
            self.agent, '44 Zero Amount Way', file_number='315',
            representation='seller', trust_balance_cents=0,
            date_cheque_deposited=date(2026, 12, 2),
        )
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-31')
        self.assertEqual(page.context['row_count'], 1)
        self.assertEqual(page.context['displayed_total_cents'], to_cents('10000'))
        self.assertNotContains(page, '33 No Amount Way')
        self.assertNotContains(page, '44 Zero Amount Way')

    def test_received_date_alone_is_not_a_credit(self):
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-01')
        self.assertEqual(page.context['rows'], [])

    def test_blank_file_number_and_address_use_placeholders(self):
        blank = create_file(
            self.agent, '', file_number='', representation='seller',
            trust_balance_cents=to_cents('500'),
            date_cheque_deposited=date(2026, 12, 2),
        )
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-31')
        rows = self._rows_by_trade(page)
        row = rows['—']
        self.assertEqual(row['address'], 'Address not recorded')
        self.assertEqual(row['balance_cents'], to_cents('500'))
        self.assertContains(page, 'Address not recorded')
        self.assertEqual(page.context['displayed_total_cents'], to_cents('10500'))

    # -- separate balances and totals ------------------------------------
    def test_each_file_keeps_its_own_balance_and_the_total_is_the_sum(self):
        second = create_file(
            self.agent,
            '2080 Ness Avenue',
            file_number='279',
            representation='seller',
            trust_balance_cents=to_cents('5000'),
            date_cheque_deposited=date(2026, 12, 2),
        )
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-31')
        rows = self._rows_by_trade(page)

        self.assertEqual(rows['311']['balance_cents'], to_cents('10000'))
        self.assertEqual(rows['279']['balance_cents'], to_cents('5000'))
        self.assertEqual(
            page.context['displayed_total_cents'],
            to_cents('10000') + to_cents('5000'),
        )
        self.assertEqual(page.context['displayed_total_type'], 'CR')
        self.assertContains(page, '$15,000.00')

    def test_total_equals_the_sum_of_the_displayed_rows(self):
        create_file(
            self.agent, '27 Elm Grove', file_number='285',
            representation='seller', trust_balance_cents=to_cents('10626'),
            date_cheque_deposited=date(2026, 12, 4),
        )
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-31')
        self.assertEqual(
            page.context['displayed_total_cents'],
            sum(row['balance_cents'] for row in page.context['rows']),
        )
        self.assertEqual(
            page.context['displayed_total_cents'],
            to_cents('10000') + to_cents('10626'),
        )

    # -- filters ---------------------------------------------------------
    def test_search_filters_rows_and_shows_both_totals(self):
        create_file(
            self.agent, '2080 Ness Avenue', file_number='279',
            representation='seller', trust_balance_cents=to_cents('5000'),
            date_cheque_deposited=date(2026, 12, 2),
        )
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-31&q=Ness')
        self.assertEqual(page.context['row_count'], 1)
        self.assertEqual(page.context['displayed_total_cents'], to_cents('5000'))
        self.assertEqual(page.context['all_total_cents'], to_cents('15000'))
        self.assertTrue(page.context['totals_differ'])
        self.assertContains(page, 'Filtered total')
        self.assertContains(page, 'All files total')
        self.assertContains(page, '$15,000.00')

    def test_search_without_matches_shows_a_clear_empty_state(self):
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-31&q=zzz')
        self.assertEqual(page.context['rows'], [])
        self.assertEqual(page.context['displayed_total_cents'], 0)
        self.assertContains(page, 'No files match these filters')

    def test_zero_balances_are_hidden_by_default_and_can_be_shown(self):
        create_file(
            self.agent, '77 Future Lane', file_number='316',
            representation='seller', trust_balance_cents=to_cents('5000'),
            date_cheque_deposited=date(2026, 12, 20),
        )
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-10')
        self.assertEqual(page.context['hidden_zero_count'], 1)
        self.assertNotContains(page, '77 Future Lane')

        shown = self.client.get(
            '/reports/trial-balance/?as_of=2026-12-10&include_zero=1'
        )
        self.assertEqual(shown.context['row_count'], 2)
        row = self._rows_by_trade(shown)['316']
        self.assertEqual(row['balance_cents'], 0)
        self.assertEqual(row['balance_type'], '—')
        self.assertEqual(
            shown.context['displayed_total_cents'], to_cents('10000')
        )
        self.assertContains(shown, '77 Future Lane')

    def test_negative_balance_is_marked_dr_and_highlighted(self):
        negative = create_file(
            self.agent, '27 Elm Grove', file_number='317',
            representation='seller', trust_balance_cents=to_cents('5000'),
            date_cheque_deposited=date(2026, 12, 2),
        )
        real = trust_transactions

        def fake_rows(transaction_file, as_of=None):
            if transaction_file.pk == negative.pk:
                return [{
                    'date': date(2026, 12, 2),
                    'particulars': 'Trust withdrawal',
                    'debit_cents': to_cents('6000'),
                    'credit_cents': None,
                    'balance_cents': -to_cents('1000'),
                }]
            return real(transaction_file, as_of=as_of)

        with patch('transactions.services.trust_transactions', side_effect=fake_rows):
            page = self.client.get('/reports/trial-balance/?as_of=2026-12-31')

        row = self._rows_by_trade(page)['317']
        self.assertEqual(row['balance_cents'], -to_cents('1000'))
        self.assertEqual(row['balance_type'], 'DR')
        self.assertEqual(page.context['negative_count'], 1)
        self.assertContains(page, 'DR')
        self.assertContains(page, 'bg-rose-50')
        self.assertContains(page, 'Negative balances')
        self.assertContains(page, 'needs review')

    def test_negative_only_filter_keeps_negatives_and_their_total(self):
        positive = self.file
        negative = create_file(
            self.agent, '27 Elm Grove', file_number='318',
            representation='seller', trust_balance_cents=to_cents('5000'),
            date_cheque_deposited=date(2026, 12, 2),
        )
        real = trust_transactions

        def fake_rows(transaction_file, as_of=None):
            if transaction_file.pk == negative.pk:
                return [{
                    'date': date(2026, 12, 2),
                    'particulars': 'Trust withdrawal',
                    'debit_cents': to_cents('6500'),
                    'credit_cents': None,
                    'balance_cents': -to_cents('1500'),
                }]
            return real(transaction_file, as_of=as_of)

        with patch('transactions.services.trust_transactions', side_effect=fake_rows):
            page = self.client.get(
                '/reports/trial-balance/?as_of=2026-12-31&only_negative=1'
            )

        self.assertEqual(page.context['row_count'], 1)
        self.assertEqual(page.context['displayed_total_cents'], -to_cents('1500'))
        self.assertEqual(page.context['displayed_total_type'], 'DR')
        self.assertNotContains(page, positive.address)
        self.assertContains(page, '27 Elm Grove')

    # -- no duplicates, no writes ---------------------------------------
    def test_reopening_the_report_does_not_duplicate_or_change_data(self):
        before = list(
            self.file.__class__.objects.values_list(
                'pk', 'trust_balance_cents', 'date_cheque_deposited'
            )
        )
        for _ in range(3):
            page = self.client.get('/reports/trial-balance/?as_of=2026-12-31')
        after = list(
            self.file.__class__.objects.values_list(
                'pk', 'trust_balance_cents', 'date_cheque_deposited'
            )
        )
        self.assertEqual(before, after)
        self.assertEqual(page.context['row_count'], 1)
        self.assertEqual(len(page.context['all_rows']), 1)

    def test_htmx_request_returns_only_the_results_partial(self):
        page = self.client.get(
            '/reports/trial-balance/?as_of=2026-12-31',
            HTTP_HX_REQUEST='true',
        )
        html = page.content.decode()
        self.assertEqual(html.count('id="tb-results"'), 1)
        self.assertNotIn('<html', html)
        self.assertIn('$10,000.00', html)

    # -- print / PDF -----------------------------------------------------
    def test_print_view_uses_the_same_balances_and_totals(self):
        screen = self.client.get('/reports/trial-balance/?as_of=2026-12-31')
        printed = self.client.get(
            '/reports/trial-balance/print/?as_of=2026-12-31'
        )
        self.assertEqual(printed.status_code, 200)
        self.assertEqual(
            printed.context['displayed_total_cents'],
            screen.context['displayed_total_cents'],
        )
        self.assertContains(printed, 'Trust Ledger Trial Balance')
        self.assertContains(printed, 'December 31, 2026')
        self.assertContains(printed, 'Draft — incomplete trust activity')
        self.assertContains(printed, 'Generated')
        self.assertContains(printed, '$10,000.00')
        self.assertContains(printed, '106 Douglas Henning Bay')
        self.assertContains(printed, 'CR')

    def test_print_view_respects_the_as_of_date(self):
        printed = self.client.get(
            '/reports/trial-balance/print/?as_of=2026-12-02'
        )
        self.assertContains(printed, 'No trust balances on this date.')
        self.assertNotContains(printed, '106 Douglas Henning Bay')

    def test_print_view_respects_filters_and_shows_the_all_files_total(self):
        printed = self.client.get(
            '/reports/trial-balance/print/?as_of=2026-12-31&q=no-such-file'
        )
        self.assertContains(printed, 'No trust balances on this date.')
        self.assertContains(printed, 'Filters applied')
        self.assertContains(printed, 'all-files total is $10,000.00 CR')


class TrialBalanceServiceTests(TestCase):
    def test_transactions_after_the_cutoff_are_excluded(self):
        file = create_file(
            create_agent('cutoff@cbelite.ca'),
            '1 Cutoff Road',
            representation='seller',
            trust_balance_cents=to_cents('500'),
            date_cheque_deposited=date(2026, 6, 30),
        )
        self.assertEqual(trust_transactions(file, as_of=date(2026, 6, 29)), [])
        rows = trust_transactions(file, as_of=date(2026, 6, 30))
        self.assertEqual(rows[-1]['balance_cents'], to_cents('500'))

    def test_report_total_is_zero_when_no_files_have_trust_money(self):
        result = trust_ledger_trial_balance(as_of=date(2026, 12, 31))
        self.assertEqual(result['rows'], [])
        self.assertEqual(result['displayed_total_cents'], 0)
        self.assertEqual(result['displayed_total_type'], '—')
