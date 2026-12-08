"""Admin file search: date range on offer, condition removal and possession."""
from datetime import date

from django.test import Client, TestCase

from tests.helpers import create_admin, create_agent, create_file


class FileDateFilterTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('dates@cbelite.ca', first='Date', last='Agent')
        self.client.force_login(self.admin)

        self.jan1 = create_file(self.agent, 'January One Lane', offer_date=date(2026, 1, 1))
        self.jan15 = create_file(self.agent, 'January Fifteen Lane', offer_date=date(2026, 1, 15))
        self.jan31 = create_file(self.agent, 'January Thirty Lane', offer_date=date(2026, 1, 31))
        self.feb1 = create_file(
            self.agent, 'February One Lane', offer_date=date(2026, 2, 1), status='sold',
        )
        self.no_date = create_file(self.agent, 'No Date Lane')

    # -- offer date ------------------------------------------------------
    def test_offer_date_range_is_inclusive(self):
        page = self.client.get(
            '/files/?date_field=offer_date&date_from=2026-01-01&date_to=2026-01-31'
        )
        self.assertContains(page, 'January One Lane')
        self.assertContains(page, 'January Fifteen Lane')
        self.assertContains(page, 'January Thirty Lane')
        self.assertNotContains(page, 'February One Lane')

    def test_only_a_from_date_is_open_ended(self):
        page = self.client.get('/files/?date_field=offer_date&date_from=2026-01-15')
        self.assertNotContains(page, 'January One Lane')
        self.assertContains(page, 'January Fifteen Lane')
        self.assertContains(page, 'January Thirty Lane')
        self.assertContains(page, 'February One Lane')

    def test_only_a_to_date_is_open_ended(self):
        page = self.client.get('/files/?date_field=offer_date&date_to=2026-01-15')
        self.assertContains(page, 'January One Lane')
        self.assertContains(page, 'January Fifteen Lane')
        self.assertNotContains(page, 'January Thirty Lane')
        self.assertNotContains(page, 'February One Lane')

    def test_files_without_the_selected_date_are_excluded(self):
        page = self.client.get(
            '/files/?date_field=offer_date&date_from=2026-01-01&date_to=2026-12-31'
        )
        self.assertNotContains(page, 'No Date Lane')

    # -- other date fields -----------------------------------------------
    def test_condition_removal_date_field(self):
        target = create_file(
            self.agent, 'Condition Road',
            condition_removal_date=date(2026, 3, 10),
        )
        page = self.client.get(
            '/files/?date_field=condition_removal_date'
            '&date_from=2026-03-01&date_to=2026-03-31'
        )
        self.assertContains(page, target.address)
        self.assertContains(page, 'Condition removal')
        self.assertNotContains(page, 'January Fifteen Lane')

    def test_possession_date_field(self):
        target = create_file(
            self.agent, 'Possession Road', possession_date=date(2026, 4, 5),
        )
        page = self.client.get(
            '/files/?date_field=possession_date&date_from=2026-04-01&date_to=2026-04-30'
        )
        self.assertContains(page, target.address)
        self.assertContains(page, 'Possession date')
        self.assertNotContains(page, 'January Fifteen Lane')

    # -- validation ------------------------------------------------------
    def test_invalid_date_shows_a_message_and_keeps_the_full_list(self):
        page = self.client.get('/files/?date_from=not-a-date')
        self.assertContains(page, 'is not a valid From date')
        self.assertContains(page, 'January One Lane')
        self.assertContains(page, 'February One Lane')

    def test_from_after_to_shows_a_message_and_keeps_the_full_list(self):
        page = self.client.get('/files/?date_from=2026-05-01&date_to=2026-01-01')
        self.assertContains(page, 'must be on or before')
        self.assertContains(page, 'January One Lane')

    def test_unknown_date_field_falls_back_to_offer_date(self):
        page = self.client.get(
            '/files/?date_field=evil_field&date_from=2026-01-01&date_to=2026-01-31'
        )
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'January Fifteen Lane')
        self.assertNotContains(page, 'February One Lane')

    # -- combinations ----------------------------------------------------
    def test_combines_with_search_and_status(self):
        page = self.client.get(
            '/files/?q=Lane&status=sold&date_field=offer_date'
            '&date_from=2026-02-01&date_to=2026-02-28'
        )
        self.assertContains(page, 'February One Lane')
        self.assertNotContains(page, 'January Fifteen Lane')

        page = self.client.get(
            '/files/?q=Lane&status=active&date_field=offer_date'
            '&date_from=2026-02-01&date_to=2026-02-28'
        )
        self.assertNotContains(page, 'February One Lane')
        self.assertContains(page, 'No matching files')

    def test_empty_state_mentions_the_date_range(self):
        page = self.client.get(
            '/files/?date_field=offer_date&date_from=2025-01-01&date_to=2025-12-31'
        )
        self.assertContains(page, 'No files match the current search or filters')

    # -- rendering and navigation ----------------------------------------
    def test_results_show_the_selected_date_column(self):
        page = self.client.get(
            '/files/?date_field=offer_date&date_from=2026-01-01&date_to=2026-01-31'
        )
        self.assertContains(page, 'Offer date')
        self.assertContains(page, 'Jan 15, 2026')

    def test_summary_chip_and_remove_link(self):
        page = self.client.get(
            '/files/?q=Lane&status=active&date_field=offer_date'
            '&date_from=2026-01-01&date_to=2026-01-31'
        )
        self.assertContains(page, 'Offer date: Jan 1, 2026 – Jan 31, 2026')
        self.assertContains(page, 'Remove the date filter')
        # The chip keeps the search and status but drops the date range.
        self.assertContains(page, 'q=Lane')
        self.assertContains(page, 'status=active')

    def test_pagination_links_keep_the_date_parameters(self):
        for index in range(14):
            create_file(
                self.agent, f'Paged Date {index} Road',
                offer_date=date(2026, 1, 10),
            )
        page = self.client.get(
            '/files/?date_field=offer_date&date_from=2026-01-01&date_to=2026-01-31'
        )
        self.assertContains(page, 'date_field=offer_date')
        self.assertContains(page, 'date_from=2026-01-01')
        self.assertContains(page, 'date_to=2026-01-31')

    def test_htmx_request_returns_the_results_partial_with_the_date_column(self):
        page = self.client.get(
            '/files/?date_field=offer_date&date_from=2026-01-01&date_to=2026-01-31',
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(page.content.decode().count('id="results"'), 1)
        self.assertContains(page, 'Offer date')
        self.assertNotContains(page, '<html')

    # -- permissions -----------------------------------------------------
    def test_agent_view_ignores_date_parameters(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)

        page = agent_client.get(
            '/my-files/?date_field=offer_date&date_from=2030-01-01&date_to=2030-12-31'
        )
        self.assertContains(page, 'January Fifteen Lane')
        self.assertNotContains(page, 'Filters')
