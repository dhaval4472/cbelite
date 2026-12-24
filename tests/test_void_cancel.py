"""Void and Cancel file workflows, visibility and trust-return handling."""
from datetime import date, timedelta

from django.test import Client, TestCase
from django.utils import timezone

from agents.models import AgentCommissionRecord
from core.money import to_cents
from core.models import AuditLog
from tests.helpers import create_admin, create_agent, create_file, file_form_payload
from transactions.models import (
    TransactionFile, TrustDeposit, TrustPayout,
)
from transactions.services import (
    agent_volume_report, duplicate_address_matches, trust_account_report,
    trust_ledger_trial_balance,
)


class VoidFileTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('void.agent@cbelite.ca', 'Void', 'Agent')
        self.file = create_file(
            self.agent, '70 Void Test Road', status='active',
            condition_removal_date=timezone.localdate() + timedelta(days=2),
        )
        self.client.force_login(self.admin)

    def test_admin_sees_buttons_and_agents_do_not(self):
        page = self.client.get(f'/files/{self.file.pk}/')
        self.assertContains(page, 'Void File')
        self.assertContains(page, 'Cancel File')
        self.assertContains(page, '?tab=details&amp;void=1')
        self.assertContains(page, '?tab=details&amp;cancel=1')
        void_dialog = self.client.get(f'/files/{self.file.pk}/?tab=details&void=1')
        self.assertContains(void_dialog, 'id="void-file-form"')
        self.assertContains(void_dialog, f'/files/{self.file.pk}/void/')
        cancel_dialog = self.client.get(f'/files/{self.file.pk}/?tab=details&cancel=1')
        self.assertContains(cancel_dialog, 'id="cancel-file-form"')
        self.assertContains(cancel_dialog, f'/files/{self.file.pk}/cancel/')

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        agent_page = agent_client.get(f'/my-files/{self.file.pk}/')
        self.assertEqual(agent_page.status_code, 200)
        self.assertNotContains(agent_page, f'/files/{self.file.pk}/void/')
        self.assertNotContains(agent_page, f'/files/{self.file.pk}/cancel/')
        self.assertNotContains(agent_page, 'Void File')
        self.assertNotContains(agent_page, 'Cancel File')

    def test_void_requires_reason_and_stores_audit_trail(self):
        response = self.client.post(f'/files/{self.file.pk}/void/', {'reason': '   '})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter a reason before continuing.')
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'active')

        response = self.client.post(
            f'/files/{self.file.pk}/void/', {'reason': 'Duplicate of CBE-000001'},
        )
        self.assertRedirects(response, '/files/')
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'void')
        self.assertEqual(self.file.status_reason, 'Duplicate of CBE-000001')
        self.assertEqual(self.file.status_changed_by, self.admin)
        self.assertIsNotNone(self.file.status_changed_at)
        self.assertTrue(AuditLog.objects.filter(
            action='File voided', object_id=str(self.file.pk),
        ).exists())

    def test_void_file_is_hidden_everywhere_except_admin_archive(self):
        self.client.post(
            f'/files/{self.file.pk}/void/', {'reason': 'Entered by mistake'},
        )
        files = self.client.get('/files/')
        self.assertNotContains(files, '70 Void Test Road')
        self.assertContains(files, 'Voided Files')
        archive = self.client.get('/files/?show_voided=1')
        self.assertContains(archive, '70 Void Test Road')
        self.assertContains(archive, 'Entered by mistake')
        detail = self.client.get(f'/files/{self.file.pk}/')
        self.assertContains(detail, 'This file is Void')
        self.assertContains(detail, 'Entered by mistake')
        self.assertNotContains(detail, '>Trust</a>')
        self.assertNotContains(detail, '>Billing</a>')

        overview = self.client.get('/overview/')
        self.assertNotContains(overview, '70 Void Test Road')
        self.assertNotContains(overview, 'Void</span>')
        suggestions = self.client.get('/file-suggestions/?q=Void Test')
        self.assertEqual(suggestions.json()['results'], [])
        address = self.client.get('/address-suggestions/?q=Void Test')
        self.assertEqual(address.json()['results'], [])

        agent_client = Client()
        agent_client.force_login(self.agent.user)
        self.assertEqual(
            agent_client.get(f'/my-files/{self.file.pk}/').status_code, 404,
        )
        self.assertNotContains(
            agent_client.get('/my-files/'), '70 Void Test Road',
        )
        home = agent_client.get('/my-home/')
        self.assertNotContains(home, '70 Void Test Road')
        self.assertNotContains(home, 'Condition removal')

        # Void files do not trigger duplicate-address warnings or reports.
        self.assertEqual(duplicate_address_matches('70 Void Test Road'), [])
        self.assertEqual(trust_account_report()['groups'], [])
        self.assertEqual(trust_ledger_trial_balance()['rows'], [])
        self.assertEqual(
            agent_volume_report(
                self.agent, date(2026, 1, 1), date(2026, 12, 31),
            )['active_rows'],
            [],
        )

    def test_void_is_blocked_by_posted_trust_or_commission_history(self):
        TrustDeposit.objects.create(
            file=self.file, amount_cents=to_cents('1000'),
            date_deposited=date(2026, 6, 1), is_opening=True,
        )
        response = self.client.post(
            f'/files/{self.file.pk}/void/', {'reason': 'Duplicate'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'posted trust activity')
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'active')

        clean = create_file(self.agent, '71 Void Commission Road', status='sold')
        AgentCommissionRecord.objects.create(
            agent=self.agent, transaction=clean, commission_cents=1000,
            office_split_cents=0, final_pay_cents=1000, plan='split',
        )
        response = self.client.post(
            f'/files/{clean.pk}/void/', {'reason': 'Duplicate'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'saved commission or posted cap history')
        clean.refresh_from_db()
        self.assertEqual(clean.status, 'sold')

    def test_general_file_form_does_not_offer_void_or_cancelled_statuses(self):
        page = self.client.get(f'/files/{self.file.pk}/edit/')
        self.assertNotContains(page, 'value="void"')
        self.assertNotContains(page, 'value="cancelled"')
        add_page = self.client.get('/files/add/')
        self.assertNotContains(add_page, 'value="void"')
        self.assertNotContains(add_page, 'value="cancelled"')

    def test_agent_cannot_void_or_cancel(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        for url in (
            f'/files/{self.file.pk}/void/', f'/files/{self.file.pk}/cancel/',
        ):
            response = agent_client.post(url, {'reason': 'Not allowed'})
            self.assertRedirects(
                response, '/admin-login/', fetch_redirect_response=False,
            )
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'active')


class CancelFileTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('cancel.agent@cbelite.ca', 'Cancel', 'Agent')
        self.file = create_file(
            self.agent, '72 Cancel Test Road', status='active',
            representation='seller', sale_price_cents=to_cents('400000'),
        )
        TrustDeposit.objects.create(
            file=self.file, amount_cents=to_cents('5000'),
            date_received=date(2026, 5, 29), date_deposited=date(2026, 6, 1),
            date_cleared=date(2026, 6, 2), is_opening=True,
        )
        self.client.force_login(self.admin)

    def test_cancel_requires_reason_and_keeps_file_in_lists_and_reports(self):
        response = self.client.post(f'/files/{self.file.pk}/cancel/', {'reason': ''})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Enter a reason before continuing.')
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'active')

        response = self.client.post(
            f'/files/{self.file.pk}/cancel/',
            {'reason': 'Deal fell through; return trust cheque'},
        )
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=details')
        self.file.refresh_from_db()
        self.assertEqual(self.file.status, 'cancelled')
        self.assertEqual(
            self.file.status_reason, 'Deal fell through; return trust cheque',
        )
        self.assertEqual(self.file.status_changed_by, self.admin)
        self.assertTrue(AuditLog.objects.filter(
            action='File cancelled', object_id=str(self.file.pk),
        ).exists())

        files = self.client.get('/files/')
        self.assertContains(files, '72 Cancel Test Road')
        self.assertContains(files, 'Cancelled')
        detail = self.client.get(f'/files/{self.file.pk}/')
        self.assertContains(detail, 'This file is Cancelled')
        self.assertContains(detail, 'Deal fell through; return trust cheque')
        self.assertContains(detail, '?tab=trust')
        self.assertContains(detail, '?tab=billing')
        self.assertNotContains(detail, 'Edit File')
        self.assertNotContains(detail, 'Void File')

        overview = self.client.get('/overview/')
        self.assertEqual(overview.context['status_counts']['cancelled'], 1)
        self.assertEqual(overview.context['status_counts']['active'], 0)
        self.assertNotIn(
            ('void', 'Void'), overview.context['status_labels'],
        )

        # Report data remains available.
        report = trust_account_report()
        self.assertEqual(report['file_count'], 1)
        self.assertEqual(report['total_balance_cents'], to_cents('5000'))
        trial = trust_ledger_trial_balance()
        self.assertEqual(len(trial['rows']), 1)
        self.assertEqual(trial['rows'][0]['balance_cents'], to_cents('5000'))

    def test_trust_return_cheque_preview_is_only_available_after_cancellation(self):
        self.client.force_login(create_admin('broker@example.test', designation='broker'))
        url = f'/files/{self.file.pk}/trust/cheque-preview/'
        data = {
            'payment_type': 'trust_return', 'amount': '5000', 'paid_to': 'Client / Lawyer',
            'method': 'cheque', 'cheque_date': '2026-06-09', 'reference': 'CHQ-RETURN',
        }
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.client.post(f'/files/{self.file.pk}/cancel/', {'reason': 'Cancelled'})
        dialog = self.client.get(f'/files/{self.file.pk}/?tab=trust&return_trust=1')
        self.assertContains(dialog, 'Print Cheque (Sample)')
        self.assertEqual(self.client.post(url, data)['Content-Type'], 'application/pdf')
        self.assertFalse(self.file.trust_payouts.exists())

    def test_cancelled_file_trust_return_workflow(self):
        self.client.post(
            f'/files/{self.file.pk}/cancel/', {'reason': 'Deal cancelled'},
        )
        trust_tab = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertContains(trust_tab, 'Cancelled file — manage trust return')
        self.assertContains(trust_tab, 'Return Trust')
        self.assertContains(trust_tab, 'ordinary commission payout workflow is closed')

        dialog = self.client.get(
            f'/files/{self.file.pk}/?tab=trust&return_trust=1',
        )
        self.assertContains(dialog, 'id="return-trust-form"')
        response = self.client.post(f'/files/{self.file.pk}/trust/payout/', {
            'payment_type': 'trust_return', 'amount': '5000',
            'paid_to': 'Client / Lawyer', 'method': 'cheque',
            'date_paid': '2026-06-10',
            'cheque_date': '2026-06-09', 'reference': 'CHQ-RETURN', 'notes': 'Returned',
        })
        self.assertEqual(response.status_code, 302)
        payout = TrustPayout.objects.get(file=self.file)
        self.assertEqual(payout.payment_type, 'trust_return')
        self.assertEqual(payout.paid_to, 'Client / Lawyer')
        self.assertEqual(payout.cheque_date, date(2026, 6, 9))
        self.assertEqual(payout.amount_cents, to_cents('5000'))
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertContains(page, 'Trust return')
        self.assertEqual(page.context['trust_current_cents'], 0)

        # Commission payout steps are closed on cancelled files.
        response = self.client.post(
            f'/files/{self.file.pk}/trust/commission-payout/payment/',
            {
                'payment_type': 'agent_payout', 'amount': '100',
                'paid_to': 'Agent', 'date_paid': '2026-06-10',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(TrustPayout.objects.filter(
            file=self.file, payment_type='agent_payout',
        ).count(), 0)

        # Cancelled files still appear in the date-range trust ledger.
        report = self.client.get(
            '/reports/trust-account/?date_from=2026-06-01&date_to=2026-06-30'
        )
        self.assertEqual(report.context['file_count'], 1)
        self.assertEqual(report.context['entry_count'], 2)

    def test_trust_return_rejected_on_non_cancelled_file(self):
        response = self.client.post(f'/files/{self.file.pk}/trust/payout/', {
            'payment_type': 'trust_return', 'amount': '100',
            'paid_to': 'Client', 'date_paid': '2026-06-10',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Trust returns are only available on cancelled files.')
        self.assertFalse(TrustPayout.objects.exists())

    def test_cancelled_file_is_read_only_for_assigned_agent(self):
        self.client.post(
            f'/files/{self.file.pk}/cancel/', {'reason': 'Cancelled by office'},
        )
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get(f'/my-files/{self.file.pk}/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Cancelled')
        self.assertContains(page, 'Cancelled by office')
        self.assertNotContains(page, 'Void File')
        self.assertNotContains(page, 'Cancel File')
        self.assertNotContains(page, 'Edit File')
        self.assertNotContains(page, 'id="return-trust-form"')

        for url in (
            f'/files/{self.file.pk}/void/', f'/files/{self.file.pk}/cancel/',
        ):
            response = agent_client.post(url, {'reason': 'Not allowed'})
            self.assertRedirects(
                response, '/admin-login/', fetch_redirect_response=False,
            )

    def test_cancelled_file_cannot_be_edited_but_sold_volume_report_excludes_it(self):
        sold = create_file(
            self.agent, '73 Cancelled Sold Road', status='sold',
            close_date=date(2026, 7, 1), sale_price_cents=to_cents('100000'),
        )
        self.client.post(
            f'/files/{sold.pk}/cancel/', {'reason': 'Cancelled sale'},
        )
        edit = self.client.get(f'/files/{sold.pk}/edit/')
        self.assertRedirects(edit, f'/files/{sold.pk}/?tab=details')
        details = self.client.post(f'/files/{sold.pk}/details/', {
            'sale_price': '999.00', 'list_price': '', 'expected_agent_payout': '',
            'pending_date': '', 'close_date': '', 'payout_date': '', 'comments': '',
        })
        self.assertRedirects(details, f'/files/{sold.pk}/?tab=details')
        report = agent_volume_report(
            self.agent, date(2026, 1, 1), date(2026, 12, 31),
        )
        self.assertEqual(report['closed_rows'], [])
        self.assertEqual(report['closed_volume_cents'], 0)
