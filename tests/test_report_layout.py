"""Report table alignment: numeric headers and amounts share one treatment."""
from datetime import date
from pathlib import Path

from django.conf import settings
from django.test import TestCase

from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file
from transactions.models import TrustDeposit


class ReportAlignmentTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('layout@cbelite.ca', 'Layout', 'Agent')
        self.file = create_file(
            self.agent, '80 Layout Report Road', status='active',
            representation='seller', list_date=date(2026, 2, 1),
            sale_price_cents=to_cents('300000'),
        )
        TrustDeposit.objects.create(
            file=self.file, amount_cents=to_cents('5000'),
            date_deposited=date(2026, 1, 10), is_opening=True,
        )
        self.client.force_login(self.admin)

    def test_trust_ledger_uses_numeric_column_class_for_headers_and_amounts(self):
        page = self.client.get('/reports/trust-account/')
        self.assertContains(page, '<th class="cell-amount">DR</th>', html=True)
        self.assertContains(page, '<th class="cell-amount">CR</th>', html=True)
        self.assertContains(page, '<th class="cell-amount">Trust Balance</th>', html=True)
        self.assertContains(page, 'class="cell-amount num', count=3)
        self.assertContains(page, '$5,000.00')

    def test_trial_balance_uses_numeric_column_class_for_header_and_rows(self):
        page = self.client.get('/reports/trial-balance/?as_of=2026-12-31')
        self.assertContains(page, '<th class="cell-amount">Trust Balance</th>', html=True)
        self.assertContains(page, 'class="cell-amount num font-semibold', count=1)
        self.assertContains(page, 'class="cell-amount num font-bold', count=1)
        self.assertContains(page, '$5,000.00')

    def test_volume_report_uses_numeric_column_class_for_amount_columns(self):
        page = self.client.get('/reports/volume/', {
            'agent': self.agent.pk, 'start': '2026-01-01', 'end': '2026-12-31',
        })
        self.assertContains(page, '<th class="cell-amount">List Price</th>', html=True)
        self.assertContains(page, '<th class="cell-amount">Volume</th>', html=True, count=2)
        self.assertContains(page, '<th class="cell-amount">Commission</th>', html=True, count=2)
        self.assertContains(page, 'class="cell-amount num')

    def test_shared_table_css_overrides_header_alignment_without_losing_it(self):
        css = (Path(settings.BASE_DIR) / 'static/src/app.css').read_text()
        self.assertIn('.data-table thead th.text-right { text-align: right; }', css)
        self.assertIn('.data-table .cell-amount {', css)
        self.assertIn('font-variant-numeric: tabular-nums;', css)
