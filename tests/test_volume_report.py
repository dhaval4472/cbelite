"""Agent volume report: active listings, pending and closed sides."""
from datetime import date

from django.test import Client, TestCase

from agents.models import AgentCommissionRecord
from contacts.models import Contact, FileContact
from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file

START = date(2026, 1, 1)
END = date(2026, 12, 31)


class VolumeReportTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('volume@cbelite.ca', first='Harshdeep', last='Singh')
        self.other = create_agent('other@cbelite.ca', first='Other', last='Agent')
        self.client.force_login(self.admin)

    def _report(self, agent=None, start=START, end=END):
        response = self.client.get('/reports/volume/', {
            'agent': (agent or self.agent).pk,
            'start': start.isoformat(),
            'end': end.isoformat(),
        })
        self.assertEqual(response.status_code, 200)
        return response, response.context['report']

    def _commission(self, file, agent, cents):
        return AgentCommissionRecord.objects.create(
            agent=agent, transaction=file, commission_cents=cents,
            office_split_cents=0, final_pay_cents=cents, plan='split',
        )

    # -- access ----------------------------------------------------------
    def test_admin_can_open_the_report_from_the_reports_home(self):
        page = self.client.get('/reports/volume/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Agent Volume Report')
        self.assertContains(self.client.get('/reports/'), 'Agent Volume Report')

    def test_agent_cannot_open_the_report(self):
        client = Client()
        client.force_login(self.agent.user)
        self.assertRedirects(client.get('/reports/volume/'), '/', fetch_redirect_response=False)

    def test_anonymous_visitor_is_sent_to_admin_login(self):
        page = Client().get('/reports/volume/')
        self.assertEqual(page.status_code, 302)
        self.assertIn('/admin-login/', page['Location'])

    # -- sections --------------------------------------------------------
    def test_active_listings_are_a_snapshot_of_still_open_listings(self):
        still_active = create_file(
            self.agent, 'Old Listing Road', representation='seller',
            status='active', list_date=date(2024, 5, 1),
            list_price_cents=to_cents('499000'),
        )
        pending_in_period = create_file(
            self.agent, 'Now Pending Road', representation='seller',
            status='pending', list_date=date(2025, 3, 1),
            pending_date=date(2026, 4, 2),
        )
        listed_after_period = create_file(
            self.agent, 'Future Listing Road', representation='seller',
            status='active', list_date=date(2027, 1, 5),
        )
        settled = create_file(
            self.agent, 'Settled Road', representation='seller', status='sold',
            list_date=date(2025, 1, 1), close_date=date(2026, 6, 1),
        )

        _, report = self._report()
        active_ids = {row['file_pk']: row for row in report['active_rows']}
        self.assertEqual(set(active_ids), {still_active.pk})
        self.assertEqual(active_ids[still_active.pk]['list_price_cents'], to_cents('499000'))
        self.assertEqual(report['active_count'], 1)
        # A listing that went pending in the period is in Pending, not Active.
        self.assertNotIn(still_active.pk, [row['file_pk'] for row in report['pending_rows']])
        self.assertIn(pending_in_period.pk, [row['file_pk'] for row in report['pending_rows']])
        self.assertNotIn(listed_after_period.pk, active_ids)
        self.assertNotIn(settled.pk, active_ids)

    def test_pending_and_closed_period_boundaries_are_inclusive(self):
        on_start = create_file(
            self.agent, 'Start Boundary Road', status='pending',
            pending_date=START, sale_price_cents=to_cents('100000'),
        )
        on_end = create_file(
            self.agent, 'End Boundary Road', status='sold',
            close_date=END, sale_price_cents=to_cents('250000'),
        )
        before = create_file(
            self.agent, 'Before Road', status='sold',
            close_date=date(2025, 12, 31), sale_price_cents=to_cents('1'),
        )
        after = create_file(
            self.agent, 'After Road', status='sold',
            close_date=date(2027, 1, 1), sale_price_cents=to_cents('2'),
        )

        _, report = self._report()
        self.assertEqual([row['file_pk'] for row in report['pending_rows']], [on_start.pk])
        closed_ids = {row['file_pk'] for row in report['closed_rows']}
        self.assertEqual(closed_ids, {on_end.pk})
        self.assertNotIn(before.pk, closed_ids)
        self.assertNotIn(after.pk, closed_ids)

    def test_pending_listing_moves_out_of_active_before_period_end(self):
        file = create_file(
            self.agent, 'Pending Later Road', representation='seller',
            status='active', list_date=date(2025, 2, 1),
            pending_date=date(2026, 7, 15),
        )
        _, report = self._report()
        self.assertEqual(report['active_rows'], [])
        self.assertEqual([row['file_pk'] for row in report['pending_rows']], [file.pk])

    def test_void_files_are_excluded(self):
        create_file(self.agent, 'Void Road', status='void', close_date=date(2026, 5, 1))
        _, report = self._report()
        self.assertEqual(report['closed_rows'], [])

    # -- commission and totals -------------------------------------------
    def test_dual_file_reports_each_agents_own_commission(self):
        file = create_file(
            self.agent, 'Dual Road', representation='dual', dual_agent_mode='different',
            buyer_agent=self.agent, seller_agent=self.other,
            status='sold', close_date=date(2026, 8, 10),
            sale_price_cents=to_cents('500000'),
        )
        self._commission(file, self.agent, to_cents('5000'))
        self._commission(file, self.other, to_cents('7200'))

        _, own = self._report(self.agent)
        _, other = self._report(self.other)
        self.assertEqual(own['closed_commission_cents'], to_cents('5000'))
        self.assertEqual(other['closed_commission_cents'], to_cents('7200'))
        # Only the seller-side agent owns the active listing when it is open.
        self.assertEqual(own['closed_rows'][0]['commission_cents'], to_cents('5000'))

    def test_missing_values_are_shown_but_excluded_from_totals(self):
        complete = create_file(
            self.agent, 'Complete Road', status='sold',
            close_date=date(2026, 3, 3), sale_price_cents=to_cents('300000'),
        )
        incomplete = create_file(
            self.agent, 'Incomplete Road', status='sold', close_date=date(2026, 4, 4),
        )
        self._commission(complete, self.agent, to_cents('9000'))

        _, report = self._report()
        rows = {row['file_pk']: row for row in report['closed_rows']}
        self.assertIsNone(rows[incomplete.pk]['volume_cents'])
        self.assertIsNone(rows[incomplete.pk]['commission_cents'])
        self.assertEqual(report['closed_volume_cents'], to_cents('300000'))
        self.assertEqual(report['closed_commission_cents'], to_cents('9000'))
        self.assertEqual(report['missing_volume_count'], 1)
        self.assertEqual(report['missing_commission_count'], 1)

    def test_sold_file_without_close_date_is_reported_not_silently_dropped(self):
        create_file(self.agent, 'No Close Road', status='sold')
        page, report = self._report()
        self.assertEqual(report['missing_close_count'], 1)
        self.assertContains(page, 'have no Close Date and are not included')

    def test_seller_name_comes_from_contact_snapshots(self):
        file = create_file(
            self.agent, 'Seller Road', representation='seller', status='active',
            list_date=date(2026, 2, 2),
        )
        contact = Contact.objects.create(first_name='Jane', last_name='Doe')
        FileContact.objects.create(
            file=file, contact=contact, role='seller',
            snapshot_first_name='Jane', snapshot_last_name='Doe',
        )
        _, report = self._report()
        self.assertEqual(report['active_rows'][0]['seller_name'], 'Jane Doe')

    def test_listing_number_falls_back_to_file_number_without_mls(self):
        file = create_file(
            self.agent, 'No MLS Road', representation='seller', status='active',
            list_date=date(2026, 2, 2),
        )
        _, report = self._report()
        self.assertEqual(report['active_rows'][0]['listing_no'], file.file_number)

    # -- PDF -------------------------------------------------------------
    def test_pdf_download_returns_a_pdf_attachment(self):
        create_file(
            self.agent, 'PDF Road', status='sold', close_date=date(2026, 5, 5),
            sale_price_cents=to_cents('410000'),
        )
        response = self.client.get(
            '/reports/volume/pdf/',
            {'agent': self.agent.pk, 'start': START.isoformat(), 'end': END.isoformat()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('attachment', response['Content-Disposition'])
        self.assertTrue(response.content.startswith(b'%PDF'))

    def test_pdf_without_an_agent_redirects_back_with_a_message(self):
        response = self.client.get('/reports/volume/pdf/')
        self.assertRedirects(response, '/reports/volume/', fetch_redirect_response=False)


class FileMilestoneDateTests(TestCase):
    """Pending/Close dates are optional Details fields with an order check."""

    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('dates@cbelite.ca')
        self.file = create_file(self.agent, 'Dates Road')
        self.client.force_login(self.admin)

    def _payload(self, **extra):
        payload = {
            'sale_price': '', 'list_price': '', 'expected_agent_payout': '',
            'pending_date': '', 'close_date': '', 'payout_date': '', 'comments': '',
        }
        payload.update(extra)
        return payload

    def test_close_date_cannot_precede_pending_date(self):
        response = self.client.post(
            f'/files/{self.file.pk}/details/',
            self._payload(pending_date='2026-05-02', close_date='2026-05-01'),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Close Date cannot be earlier than the Pending Date.')
        self.file.refresh_from_db()
        self.assertIsNone(self.file.close_date)

    def test_valid_milestone_dates_are_saved(self):
        response = self.client.post(
            f'/files/{self.file.pk}/details/',
            self._payload(pending_date='2026-05-01', close_date='2026-05-20'),
        )
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=details&edit=1')
        self.file.refresh_from_db()
        self.assertEqual(self.file.pending_date, date(2026, 5, 1))
        self.assertEqual(self.file.close_date, date(2026, 5, 20))
