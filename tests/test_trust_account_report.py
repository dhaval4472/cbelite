"""Administrator trust account report built from existing trust cheque records."""
from datetime import date

from django.test import Client, TestCase

from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file


class TrustAccountReportTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('trust@cbelite.ca', first='Trust', last='Agent')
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

    def _groups_by_trade(self, response):
        return {group['trade_number']: group for group in response.context['groups']}

    # -- access ----------------------------------------------------------
    def test_admin_can_open_the_report_and_sidebar_link(self):
        page = self.client.get('/reports/trust-account/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Trust Ledger by Trade')
        self.assertContains(page, 'Reports')

    def test_agent_cannot_open_the_report(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get('/reports/trust-account/')
        self.assertRedirects(page, '/', fetch_redirect_response=False)

    def test_agent_sidebar_does_not_show_reports(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get('/my-files/')
        self.assertNotContains(page, 'Trust Ledger by Trade')

    def test_anonymous_visitor_is_sent_to_admin_login(self):
        page = Client().get('/reports/trust-account/')
        self.assertEqual(page.status_code, 302)
        self.assertIn('/admin-login/', page['Location'])

    # -- credits ---------------------------------------------------------
    def test_deposit_particulars_name_the_payer_and_keep_the_receipt_link(self):
        deposit = self.file.trust_deposits.create(
            date_deposited=date(2026, 12, 3), amount_cents=1000000,
            payer='Alex & Sam', reference='0056', deposited=True,
        )
        url = '/reports/trust-account/'
        page = self.client.get(url, HTTP_HX_REQUEST='true')
        row, = self._groups_by_trade(page)['311']['rows']
        self.assertEqual(row['particulars'], "Rec'd deposit from Alex & Sam")
        self.assertEqual(row['balance_cents'], 1000000)
        self.assertContains(page, 'Rec&#x27;d deposit from Alex &amp; Sam')
        self.assertContains(page, f'/files/{self.file.pk}/trust/receipt/deposit/{deposit.pk}/')
        self.assertContains(page, '0056')
        export = self.client.get(url, {'export': 'csv'})
        self.assertIn(b"Rec'd deposit from Alex & Sam", export.content)

    def test_deposit_appears_once_as_a_credit(self):
        page = self.client.get('/reports/trust-account/')
        groups = self._groups_by_trade(page)
        self.assertEqual(len(groups), 1)

        group = groups['311']
        self.assertEqual(group['address'], '106 Douglas Henning Bay')
        self.assertEqual(len(group['rows']), 1)

        row = group['rows'][0]
        self.assertEqual(row['date'], date(2026, 12, 3))
        self.assertEqual(row['particulars'], 'Trust cheque deposited')
        self.assertIsNone(row['debit_cents'])
        self.assertEqual(row['credit_cents'], to_cents('10000'))
        self.assertEqual(row['balance_cents'], to_cents('10000'))
        self.assertEqual(group['balance_cents'], to_cents('10000'))
        self.assertEqual(page.context['total_balance_cents'], to_cents('10000'))

        self.assertContains(page, 'December 3, 2026')
        self.assertContains(page, '$10,000.00')
        self.assertContains(page, 'Trust cheque deposited')

    def test_bank_cutoff_hides_later_clearance_and_exports_a_dormant_trade(self):
        self.file.trust_deposits.create(
            date_deposited=date(2026, 12, 3), amount_cents=1000000,
            payer='Sample Buyer', date_cleared=date(2026, 12, 9),
        )
        url = '/reports/trust-account/'
        page = self.client.get(url, {'date_to': '2026-12-05'})
        self.assertContains(page, 'Not cleared')
        self.assertNotContains(page, 'Cleared Dec 9, 2026')
        export = self.client.get(url, {'date_from': '2026-12-04', 'date_to': '2026-12-05', 'export': 'csv'})
        self.assertContains(export, 'Opening balance')
        self.assertContains(export, '10000.00')
        self.assertNotContains(export, 'Sample Buyer')

    def test_unrelated_pending_receipts_stay_out_of_filtered_reports(self):
        other = create_file(self.agent, '12 Unrelated Road', representation='seller', offer_number=2)
        other.trust_deposits.create(amount_cents=10000, date_received=date(2026, 12, 4))
        for url in ('/reports/trust-account/', '/reports/trial-balance/'):
            with self.subTest(url=url):
                page = self.client.get(url, {'q': self.file.file_number, 'as_of': '2026-12-31'})
                self.assertEqual(page.context['pending_count'], 0)
                self.assertNotContains(page, other.address)

    def test_deposit_date_is_used_not_the_received_date(self):
        page = self.client.get('/reports/trust-account/')
        row = page.context['groups'][0]['rows'][0]
        self.assertEqual(row['date'], date(2026, 12, 3))
        self.assertContains(page, 'December 3, 2026')
        self.assertNotContains(page, 'December 1, 2026')

    def test_missing_deposit_date_creates_no_credit(self):
        no_date = create_file(
            self.agent, '22 Assiniboine Crescent',
            representation='seller',
            trust_balance_cents=to_cents('5000'),
            date_cheque_received=date(2026, 12, 2),
        )
        page = self.client.get('/reports/trust-account/')
        self.assertEqual(len(page.context['groups']), 1)
        self.assertEqual(page.context['total_balance_cents'], to_cents('10000'))
        self.assertEqual(
            [item['trade_number'] for item in page.context['pending_files']],
            [no_date.file_number],
        )

    def test_missing_amount_creates_no_credit(self):
        no_amount = create_file(
            self.agent, '33 Portage Avenue',
            representation='seller',
            trust_balance_cents=None,
            date_cheque_deposited=date(2026, 12, 2),
        )
        zero_amount = create_file(
            self.agent, '44 Main Street',
            representation='seller',
            trust_balance_cents=0,
            date_cheque_deposited=date(2026, 12, 2),
        )
        page = self.client.get('/reports/trust-account/')
        self.assertEqual(len(page.context['groups']), 1)
        self.assertNotContains(page, no_amount.address)
        self.assertNotContains(page, zero_amount.address)
        self.assertEqual(page.context['pending_files'], [])

    def test_a_file_without_a_deposit_does_not_affect_the_report(self):
        create_file(self.agent, '55 Empty Trust Road', representation='buyer')
        page = self.client.get('/reports/trust-account/')
        self.assertEqual(page.context['file_count'], 1)
        self.assertEqual(page.context['entry_count'], 1)
        self.assertEqual(page.context['total_balance_cents'], to_cents('10000'))
        self.assertEqual(page.context['pending_files'], [])

    def test_repeated_saves_do_not_duplicate_the_credit(self):
        for _ in range(3):
            self.file.save()
        page = self.client.get('/reports/trust-account/')
        self.assertEqual(len(page.context['groups'][0]['rows']), 1)
        self.assertEqual(page.context['entry_count'], 1)

    # -- source-of-truth edits -------------------------------------------
    def test_editing_the_deposit_updates_the_same_entry(self):
        self.file.trust_balance_cents = to_cents('12500.50')
        self.file.date_cheque_deposited = date(2026, 12, 5)
        self.file.save()

        page = self.client.get('/reports/trust-account/')
        rows = page.context['groups'][0]['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['credit_cents'], to_cents('12500.50'))
        self.assertEqual(rows[0]['date'], date(2026, 12, 5))
        self.assertContains(page, '$12,500.50')
        self.assertNotContains(page, '$10,000.00')

    def test_removing_the_deposit_date_removes_the_credit(self):
        self.file.date_cheque_deposited = None
        self.file.save()
        page = self.client.get('/reports/trust-account/')
        self.assertEqual(page.context['groups'], [])
        self.assertEqual(page.context['pending_count'], 1)
        self.assertContains(page, 'No deposited credits yet')

    def test_setting_the_amount_to_zero_removes_the_credit(self):
        self.file.trust_balance_cents = 0
        self.file.save()
        page = self.client.get('/reports/trust-account/')
        self.assertEqual(page.context['groups'], [])
        self.assertContains(page, 'No trust deposits yet')

    def test_editing_through_the_trust_record_form_updates_the_report(self):
        page = self.client.post(
            f'/files/{self.file.pk}/trust-record/',
            {
                'trust_balance': '7500.00',
                'date_cheque_received': '2026-12-01',
                'date_cheque_deposited': '2026-12-10',
                'balance_received_date': '',
                'balance_deposited_date': '',
            },
        )
        self.assertEqual(page.status_code, 302)

        report = self.client.get('/reports/trust-account/')
        rows = report.context['groups'][0]['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['credit_cents'], to_cents('7500'))
        self.assertEqual(rows[0]['date'], date(2026, 12, 10))
        self.assertContains(report, '$7,500.00')

    def test_clearing_the_record_form_removes_the_credit(self):
        self.client.post(
            f'/files/{self.file.pk}/trust-record/',
            {
                'trust_balance': '',
                'date_cheque_received': '2026-12-01',
                'date_cheque_deposited': '',
                'balance_received_date': '',
                'balance_deposited_date': '',
            },
        )
        report = self.client.get('/reports/trust-account/')
        self.assertEqual(report.context['groups'], [])
        self.assertContains(report, 'No trust deposits yet')

    # -- pending deposits -------------------------------------------------
    def test_amount_without_deposit_date_is_pending_not_a_credit(self):
        pending = create_file(
            self.agent, '400 Pending Place',
            file_number='400',
            representation='seller',
            trust_balance_cents=to_cents('5000'),
            date_cheque_received=date(2026, 12, 1),
        )
        page = self.client.get('/reports/trust-account/')

        # The deposited file is still the only credit and the only total.
        self.assertEqual(page.context['file_count'], 1)
        self.assertEqual(page.context['entry_count'], 1)
        self.assertEqual(page.context['total_balance_cents'], to_cents('10000'))

        self.assertEqual(page.context['pending_count'], 1)
        self.assertEqual(page.context['pending_total_cents'], to_cents('5000'))
        item = page.context['pending_files'][0]
        self.assertEqual(item['trade_number'], '400')
        self.assertEqual(item['amount_cents'], to_cents('5000'))

        self.assertContains(page, 'with a trust amount but no deposit date')
        self.assertContains(page, '$5,000.00 pending')
        self.assertContains(page, '400 Pending Place')
        self.assertContains(
            page, f'/files/{pending.pk}/?tab=trust&amp;trust_edit=1'
        )

    def test_deposited_file_is_not_pending(self):
        page = self.client.get('/reports/trust-account/')
        self.assertEqual(page.context['pending_files'], [])
        self.assertNotContains(page, 'with a trust amount but no deposit date')

    def test_pending_list_respects_search(self):
        north = create_file(
            self.agent, '401 Pending North',
            file_number='401',
            representation='seller',
            trust_balance_cents=to_cents('100'),
        )
        create_file(
            self.agent, '402 Pending South',
            file_number='402',
            representation='seller',
            trust_balance_cents=to_cents('200'),
        )

        page = self.client.get('/reports/trust-account/?q=North')
        self.assertEqual(
            [item['trade_number'] for item in page.context['pending_files']],
            ['401'],
        )
        self.assertEqual(page.context['pending_total_cents'], to_cents('100'))
        self.assertContains(page, north.address)
        self.assertNotContains(page, '402 Pending South')

    def test_only_pending_files_show_a_notice_and_no_false_credit(self):
        create_file(
            self.agent, '403 Pending Only',
            file_number='403',
            representation='seller',
            trust_balance_cents=to_cents('5000'),
        )
        page = self.client.get('/reports/trust-account/?q=403')

        self.assertEqual(page.context['groups'], [])
        self.assertEqual(page.context['pending_count'], 1)
        self.assertContains(page, 'No deposited credits yet')
        self.assertContains(page, '$5,000.00 pending')
        self.assertNotContains(page, 'No matching trust deposits')
        self.assertNotContains(page, 'Trust cheque deposited')

    def test_adding_the_deposit_date_moves_the_file_out_of_pending(self):
        pending = create_file(
            self.agent, '404 Settled Later',
            file_number='404',
            representation='seller',
            trust_balance_cents=to_cents('5000'),
        )
        page = self.client.get('/reports/trust-account/')
        self.assertEqual(page.context['pending_count'], 1)

        pending.date_cheque_deposited = date(2026, 12, 6)
        pending.save()

        page = self.client.get('/reports/trust-account/')
        self.assertEqual(page.context['pending_files'], [])
        self.assertEqual(page.context['file_count'], 2)
        groups = self._groups_by_trade(page)
        self.assertEqual(groups['404']['balance_cents'], to_cents('5000'))

    # -- separate balances -----------------------------------------------
    def test_each_file_keeps_its_own_balance(self):
        second = create_file(
            self.agent, '77 Sterling Lyon Parkway',
            representation='seller',
            trust_balance_cents=to_cents('4000.25'),
            date_cheque_deposited=date(2026, 12, 4),
        )
        page = self.client.get('/reports/trust-account/')
        groups = self._groups_by_trade(page)

        self.assertEqual(groups['311']['balance_cents'], to_cents('10000'))
        self.assertEqual(
            groups[second.file_number]['balance_cents'], to_cents('4000.25')
        )
        self.assertEqual(page.context['file_count'], 2)
        self.assertEqual(page.context['total_balance_cents'], to_cents('14000.25'))

    def test_groups_are_ordered_by_most_recent_deposit(self):
        older = create_file(
            self.agent, '88 Older Deposit Lane',
            representation='seller',
            trust_balance_cents=to_cents('100'),
            date_cheque_deposited=date(2026, 11, 1),
        )
        page = self.client.get('/reports/trust-account/')
        trades = [group['trade_number'] for group in page.context['groups']]
        self.assertEqual(trades, ['311', older.file_number])

    # -- search ----------------------------------------------------------
    def test_search_by_file_number_and_address(self):
        other = create_file(
            self.agent, '99 Corydon Avenue',
            file_number='900',
            representation='seller',
            trust_balance_cents=to_cents('250'),
            date_cheque_deposited=date(2026, 12, 2),
        )

        page = self.client.get('/reports/trust-account/?q=311')
        self.assertEqual(len(page.context['groups']), 1)
        self.assertContains(page, '106 Douglas Henning Bay')
        self.assertNotContains(page, other.address)

        page = self.client.get('/reports/trust-account/?q=Corydon')
        self.assertEqual(len(page.context['groups']), 1)
        self.assertContains(page, other.address)
        self.assertNotContains(page, '106 Douglas Henning Bay')

    def test_search_without_a_match_shows_a_clear_empty_state(self):
        page = self.client.get('/reports/trust-account/?q=does-not-exist')
        self.assertEqual(page.context['groups'], [])
        self.assertContains(page, 'No matching trust deposits')

    def test_search_totals_reflect_only_matching_files(self):
        create_file(
            self.agent, '101 Matching Meadow',
            representation='seller',
            trust_balance_cents=to_cents('300'),
            date_cheque_deposited=date(2026, 12, 2),
        )
        page = self.client.get('/reports/trust-account/?q=Matching')
        self.assertEqual(page.context['file_count'], 1)
        self.assertEqual(page.context['total_balance_cents'], to_cents('300'))

    # -- rendering -------------------------------------------------------
    def test_htmx_request_returns_only_the_results_partial(self):
        page = self.client.get(
            '/reports/trust-account/', HTTP_HX_REQUEST='true'
        )
        html = page.content.decode()
        self.assertEqual(html.count('id="results"'), 1)
        self.assertNotIn('<html', html)
        self.assertIn('$10,000.00', html)

    def test_amounts_use_two_decimals_without_a_currency_suffix(self):
        self.file.trust_balance_cents = to_cents('12500.5')
        self.file.save()
        page = self.client.get('/reports/trust-account/')
        self.assertContains(page, '$12,500.50')
        self.assertContains(page, 'Trust Balance')
        self.assertContains(page, 'CR')
        self.assertContains(page, 'DR')
