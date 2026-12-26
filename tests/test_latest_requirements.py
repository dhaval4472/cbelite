"""Regression coverage for the latest profile, file, trust and billing changes."""
from datetime import date, timedelta
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from agents.models import AgentMonthlyDuePayment
from agents.services import add_monthly_due
from contacts.models import Contact, FileContact
from core.money import to_cents
from crm.models import CrmActivity, CrmContact, Lead
from tests.helpers import (
    contact_form_payload, create_admin, create_agent, create_file,
    file_form_payload,
)
from transactions.models import (
    OutsideBrokeragePayment, TransactionFile, TrustDeposit, TrustPayout,
    WorkspaceTask,
)


class ProfileAndLoginRequirementTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent(
            'profile.latest@cbelite.ca', 'Profile', 'Agent',
            msc_renewal_month=6, msc_renewal_day=15,
        )
        add_monthly_due(
            self.agent, period=date(2026, 12, 1), amount_cents=50000,
            actor=self.admin,
        )
        due = self.agent.monthly_dues.get()
        AgentMonthlyDuePayment.objects.create(
            due=due, amount_cents=40000, received_on=date(2026, 12, 10),
            recorded_by=self.admin,
        )

    def test_msc_is_admin_only_and_removed_from_agent_profile_and_preferences(self):
        self.client.force_login(self.agent.user)
        profile = self.client.get('/my-profile/')
        self.assertNotContains(profile, 'MSC Renewal Date')
        self.assertNotContains(profile, 'MSC renewal')
        preferences = self.client.get('/my-profile/notifications/')
        self.assertNotContains(preferences, 'notify_msc_renewals')
        self.assertNotContains(preferences, 'My MSC renewal date')

        admin_client = Client()
        admin_client.force_login(self.admin)
        admin_page = admin_client.get(f'/agents/{self.agent.pk}/edit/')
        self.assertContains(admin_page, 'name="msc_renewal_month"')
        self.assertContains(admin_page, 'name="msc_renewal_day"')

    def test_agent_login_retains_forgot_password_and_show_password(self):
        page = self.client.get('/agent-login/')
        self.assertContains(page, 'Forgot password?')
        self.assertContains(page, 'data-password-toggle')
        self.assertContains(page, 'Show password')

    def test_monthly_dues_is_a_profile_tab_without_total_paid_summary(self):
        self.client.force_login(self.agent.user)
        profile = self.client.get('/my-profile/')
        self.assertEqual(profile.context['profile_tab'], 'profile')
        self.assertContains(profile, '?tab=monthly-dues')
        self.assertNotContains(profile, 'December 2026')

        dues = self.client.get('/my-profile/?tab=monthly-dues')
        self.assertEqual(dues.context['profile_tab'], 'monthly-dues')
        self.assertContains(dues, 'December 2026')
        self.assertContains(dues, '10 Dec 2026')
        self.assertNotContains(dues, 'Total paid')

        home = self.client.get('/my-home/')
        self.assertContains(home, 'Outstanding monthly dues')
        self.assertNotContains(home, 'Total dues paid')


class HomeFollowupAndToastTests(TestCase):
    def setUp(self):
        self.agent = create_agent('followups@cbelite.ca', 'Follow', 'Agent')
        self.today = timezone.localdate()
        self.file = create_file(
            self.agent, '77 Followup Lane', status='active',
            condition_removal_date=self.today,
            close_date=self.today + timedelta(days=2),
            possession_date=self.today + timedelta(days=5),
        )
        WorkspaceTask.objects.create(
            file=self.file, name='Collect closing documents',
            due_date=self.today,
        )
        CrmContact.objects.create(
            agent=self.agent, name='Follow Client',
            next_follow_up_date=self.today,
        )
        Lead.objects.create(
            agent=self.agent, name='Follow Lead', status='active',
            next_action='Call about listing', next_action_date=self.today,
        )
        CrmActivity.objects.create(
            agent=self.agent, kind='call', subject='Call Follow Client',
            due_date=self.today,
        )

    def test_agent_home_shows_client_and_file_followups_and_toast(self):
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-home/')
        self.assertContains(page, 'Client follow-ups')
        self.assertContains(page, 'File follow-ups')
        self.assertContains(page, 'Follow Client')
        self.assertContains(page, 'Follow Lead')
        self.assertContains(page, 'Call Follow Client')
        self.assertContains(page, 'Condition removal — 77 Followup Lane')
        self.assertContains(page, 'Closing date — 77 Followup Lane')
        self.assertContains(page, 'Possession date — 77 Followup Lane')
        self.assertContains(page, 'Collect closing documents')
        self.assertTrue(page.context['client_followups'])
        self.assertTrue(page.context['file_followups'])
        self.assertGreaterEqual(page.context['followup_due_count'], 1)
        self.assertContains(page, 'id="toast-stack"')
        self.assertContains(page, 'data-toast')
        self.assertContains(page, 'need attention today')

    def test_flash_messages_render_as_bottom_right_toasts(self):
        self.client.force_login(self.agent.user)
        response = self.client.post(
            reverse('agent_income_goal'), {'yearly_income_goal': '5000'},
            follow=True,
        )
        self.assertContains(response, 'toast-stack')
        self.assertContains(response, 'toast-item')
        self.assertContains(response, 'Your yearly income goal was saved.')


class FilePermissionAndCreationRequirementTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('fileperms@cbelite.ca', 'File', 'Agent')
        self.today = timezone.localdate()

    def test_agent_draft_form_has_no_internal_comments_and_ignores_forged_comment(self):
        self.client.force_login(self.agent.user)
        page = self.client.get('/my-files/add/')
        self.assertNotContains(page, 'name="comments"')
        self.assertNotContains(page, 'Internal notes visible to the brokerage team.')

        payload = file_form_payload(
            self.agent, address='41 No Comments Road', comments='Forged comment',
        )
        response = self.client.post('/my-files/add/', payload)
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='41 No Comments Road')
        self.assertEqual(file.comments, '')

        file.comments = 'Office-only note'
        file.save(update_fields=['comments'])
        edit = self.client.post(
            f'/my-files/{file.pk}/edit/',
            file_form_payload(
                self.agent, address='41 No Comments Road', comments='Changed by agent',
            ),
        )
        self.assertRedirects(edit, f'/my-files/{file.pk}/')
        file.refresh_from_db()
        self.assertEqual(file.comments, 'Office-only note')

    def test_agent_comments_and_trust_are_hidden_until_file_is_finalized(self):
        file = create_file(
            self.agent, '42 Finalize Visibility Road', status='pending',
            review_status='approved', comments='Internal office secret',
            trust_balance_cents=to_cents('500'),
            date_cheque_deposited=self.today,
        )
        self.client.force_login(self.agent.user)
        detail = self.client.get(f'/my-files/{file.pk}/')
        self.assertNotContains(detail, 'Internal Comments')
        self.assertNotContains(detail, 'Internal office secret')
        self.assertNotContains(detail, '?tab=trust')

        forced_trust = self.client.get(f'/my-files/{file.pk}/?tab=trust')
        self.assertEqual(forced_trust.context['tab'], 'details')
        self.assertNotContains(forced_trust, 'Current Trust')

        blocked = self.client.post(
            f'/files/{file.pk}/trust/deposit/',
            {'amount': '100', 'date_deposited': self.today.isoformat()},
        )
        self.assertRedirects(blocked, '/admin-login/', fetch_redirect_response=False)
        self.assertEqual(file.trust_deposits.count(), 0)

        # Latest client instruction supersedes the earlier after-finalization
        # visibility: Internal Comments and Trust stay hidden from agents even
        # after the file is finalized.
        file.status = 'active'
        file.save(update_fields=['status', 'updated_at'])
        detail = self.client.get(f'/my-files/{file.pk}/')
        self.assertNotContains(detail, 'Internal Comments')
        self.assertNotContains(detail, 'Internal office secret')
        self.assertNotContains(detail, '?tab=trust')
        trust = self.client.get(f'/my-files/{file.pk}/?tab=trust')
        self.assertEqual(trust.context['tab'], 'details')
        self.assertNotContains(trust, 'Current Trust')
        self.assertNotContains(trust, 'Trust History')
        self.assertNotContains(trust, '$500.00')
        self.assertFalse(trust.context['trust_visible'])
        self.assertEqual(trust.context['trust_rows'], [])

    def test_new_agent_file_uses_need_review_after_submission(self):
        self.client.force_login(self.agent.user)
        response = self.client.post('/my-files/add/', file_form_payload(
            self.agent, address='43 Need Review Road', acceptance_date='2026-11-02',
        ))
        self.assertEqual(response.status_code, 302)
        file = TransactionFile.objects.get(address='43 Need Review Road')
        self.assertEqual(file.review_status, 'draft')
        self.client.post(f'/my-files/{file.pk}/submit/')
        page = self.client.get(f'/my-files/{file.pk}/')
        self.assertContains(page, 'Need Review')

    def test_admin_duplicate_address_warning_requires_confirmation(self):
        existing = create_file(self.agent, '123 Main St', city='Winnipeg')
        self.client.force_login(self.admin)
        payload = file_form_payload(
            self.agent, address='123 MAIN ST.', representation='buyer',
            city='Winnipeg',
        )
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['duplicate_address_warning'])
        self.assertContains(response, 'This property address already exists in the portal.')
        self.assertContains(response, existing.file_number)
        self.assertFalse(TransactionFile.objects.filter(address='123 MAIN ST.').exists())

        payload['confirm_duplicate_address'] = '1'
        created = self.client.post('/files/add/', payload)
        self.assertEqual(created.status_code, 302)
        self.assertTrue(TransactionFile.objects.filter(address='123 MAIN ST.').exists())

    def test_agent_duplicate_address_warning_is_generic_and_confirmed(self):
        existing = create_file(self.agent, '124 Main St', city='Winnipeg')
        self.client.force_login(self.agent.user)
        payload = file_form_payload(
            self.agent, address='124 MAIN ST.', representation='buyer',
            city='Winnipeg',
        )
        response = self.client.post('/my-files/add/', payload)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['duplicate_address_warning'])
        self.assertContains(response, 'This property address already exists in the portal.')
        self.assertNotContains(response, existing.file_number)
        self.assertFalse(TransactionFile.objects.filter(address='124 MAIN ST.').exists())

        payload['confirm_duplicate_address'] = '1'
        created = self.client.post('/my-files/add/', payload)
        self.assertEqual(created.status_code, 302)
        self.assertTrue(TransactionFile.objects.filter(
            address='124 MAIN ST.', review_status='draft',
        ).exists())


class ChequeDateAndLedgerReportRequirementTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('cheque.latest@cbelite.ca', 'Cheque', 'Agent')
        self.file = create_file(
            self.agent, '60 Cheque Road', representation='seller',
            trust_balance_cents=to_cents('5000'),
            date_cheque_deposited=date(2026, 1, 10),
            status='active',
        )
        self.client.force_login(self.admin)

    def test_trust_entries_and_outside_brokerage_store_cheque_date(self):
        deposit = self.client.post(f'/files/{self.file.pk}/trust/deposit/', {
            'amount': '1000', 'payer': 'Cheque Depositor',
            'date_received': '2026-02-01',
            'date_deposited': '2026-02-02', 'date_cleared': '2026-02-02',
            'cheque_date': '2026-01-30',
            'method': 'cheque', 'reference': 'CHQ-1', 'notes': '',
        })
        self.assertEqual(deposit.status_code, 302)
        entry = self.file.trust_deposits.latest('pk')
        self.assertEqual(entry.cheque_date, date(2026, 1, 30))

        balance = self.client.post(f'/files/{self.file.pk}/trust/balance/', {
            'amount': '500', 'received_from': 'Lawyer', 'method': 'cheque',
            'date_received': '2026-02-03',
            'date_deposited': '2026-02-04', 'date_cleared': '2026-02-04',
            'cheque_date': '2026-02-02',
            'reference': 'CHQ-BAL', 'notes': '',
        })
        self.assertEqual(balance.status_code, 302)
        payment = self.file.trust_balance_payments.latest('pk')
        self.assertEqual(payment.cheque_date, date(2026, 2, 2))

        payout = self.client.post(f'/files/{self.file.pk}/trust/payout/', {
            'payment_type': 'deposit_refund',
            'amount': '250', 'paid_to': 'Cheque Depositor', 'date_paid': '2026-02-10',
            'cheque_date': '2026-02-08', 'reference': 'CHQ-2', 'notes': '',
        })
        self.assertEqual(payout.status_code, 302)
        payout_record = self.file.trust_payouts.latest('pk')
        self.assertEqual(payout_record.cheque_date, date(2026, 2, 8))

        outside = self.client.post(
            f'/files/{self.file.pk}/trust/outside-brokerage/',
            {
                'brokerage_contact': '', 'brokerage_name': 'Outside Realty',
                'amount': '0', 'cheque_date': '2026-02-09',
                'cheque_date_sent': '', 'cheque_date_deposited': '',
                'reference': '', 'status': 'pending', 'notes': '',
            },
        )
        self.assertEqual(outside.status_code, 302)
        record = OutsideBrokeragePayment.objects.get(file=self.file)
        self.assertEqual(record.cheque_date, date(2026, 2, 9))

    def test_monthly_due_payment_stores_cheque_date(self):
        due = add_monthly_due(
            self.agent, period=date(2026, 12, 1), amount_cents=50000,
            actor=self.admin,
        )
        response = self.client.post(f'/agents/{self.agent.pk}/edit/', {
            'due_action': 'pay', 'due': due.pk, 'amount': '500.00',
            'received_on': '2026-12-10', 'cheque_date': '2026-12-08',
            'note': 'Cheque received',
        })
        self.assertRedirects(response, f'/agents/{self.agent.pk}/edit/')
        payment = AgentMonthlyDuePayment.objects.get(due=due)
        self.assertEqual(payment.cheque_date, date(2026, 12, 8))

    def _ledger_file(self):
        file = create_file(
            self.agent, '61 Ledger Range Road', representation='seller',
        )
        TrustDeposit.objects.create(
            file=file, amount_cents=to_cents('10000'),
            date_deposited=date(2026, 1, 10), is_opening=True,
        )
        TrustDeposit.objects.create(
            file=file, amount_cents=to_cents('2000'),
            date_deposited=date(2026, 2, 5),
        )
        TrustPayout.objects.create(
            file=file, payment_type='other', amount_cents=to_cents('1500'),
            date_paid=date(2026, 2, 20), paid_to='Payee',
        )
        return file

    def test_trust_ledger_supports_date_range_with_opening_and_closing_balances(self):
        file = self._ledger_file()
        page = self.client.get(
            '/reports/trust-account/?date_from=2026-02-01&date_to=2026-02-28'
        )
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['entry_count'], 2)
        group = next(g for g in page.context['groups'] if g['file'].pk == file.pk)
        self.assertEqual(group['opening_cents'], to_cents('10000'))
        self.assertEqual(group['balance_cents'], to_cents('10500'))
        self.assertEqual(group['closing_cents'], to_cents('10500'))
        self.assertEqual(len(group['rows']), 2)
        self.assertEqual(group['rows'][0]['credit_cents'], to_cents('2000'))
        self.assertEqual(group['rows'][0]['balance_cents'], to_cents('12000'))
        self.assertEqual(group['rows'][1]['debit_cents'], to_cents('1500'))
        self.assertEqual(group['rows'][1]['balance_cents'], to_cents('10500'))
        # The setUp file carries a legacy 2026-01-10 opening trust balance with
        # no February rows; the date-filtered ledger now includes dormant
        # opening balances so its closing total reconciles with the Trial Balance.
        self.assertEqual(page.context['opening_total_cents'], to_cents('15000'))
        self.assertEqual(page.context['total_balance_cents'], to_cents('15500'))
        self.assertContains(page, 'Opening trust in range')
        self.assertContains(page, 'Closing trust balance')

    def test_trust_ledger_rejects_an_inverted_date_range(self):
        self._ledger_file()
        page = self.client.get(
            '/reports/trust-account/?date_from=2026-03-01&date_to=2026-02-01'
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn('on or before', page.context['date_error'])
        self.assertContains(page, 'on or before')


class PaidToAndAgentPayoutRequirementTests(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('payout.latest@cbelite.ca', 'Payout', 'Agent')
        self.file = create_file(
            self.agent, '62 Payout Latest Road', representation='seller',
            status='active', sale_price_cents=to_cents('400000'),
        )
        self.client.force_login(self.admin)
        opposite = Contact.objects.create(
            first_name='Pat', last_name='Outside', company='Other Brokerage',
        )
        link = FileContact(file=self.file, contact=opposite, role='opposite_brokerage')
        link.apply_snapshot()
        link.save()
        response = self.client.post(f'/files/{self.file.pk}/billing/edit/', {
            'buyer-commission_mode': '$', 'buyer-entered_value': '4285.71',
            'buyer-brokerage_contact': opposite.pk, 'buyer-percentage_base': '',
            'seller-commission_mode': '$', 'seller-entered_value': '10000',
            'seller-brokerage_contact': '', 'seller-percentage_base': '',
        })
        self.assertEqual(response.status_code, 302)
        self.client.post(f'/files/{self.file.pk}/trust/deposit/', {
            'amount': '5000', 'date_received': '2026-05-30',
            'date_deposited': '2026-06-01', 'date_cleared': '2026-06-01',
            'payer': 'Doe Law', 'method': 'cheque',
            'reference': 'LATEST-DEP', 'notes': '',
            'cheque_date': '2026-05-29',
        })
        self.client.post(f'/files/{self.file.pk}/trust/balance/', {
            'amount': '10000', 'received_from': 'Doe Law',
            'date_received': '2026-05-31', 'date_deposited': '2026-06-02',
            'date_cleared': '2026-06-02', 'method': 'cheque',
            'reference': 'LATEST-BAL',
            'notes': 'Courier and bank processing delay',
            'cheque_date': '',
        })

    def test_paid_to_breakdown_shows_applicable_brokerage_for_both_sides(self):
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertContains(page, 'Paid To — applicable brokerage for both sides')
        self.assertContains(page, 'Other Brokerage')
        self.assertContains(page, 'CB Elite')
        rows = page.context['paid_to_rows']
        self.assertEqual(len(rows), 2)
        by_side = {row['side']: row for row in rows}
        self.assertEqual(by_side['buyer']['brokerage_name'], 'Other Brokerage')
        self.assertEqual(by_side['buyer']['amount_cents'], to_cents('4500'))
        self.assertEqual(by_side['seller']['brokerage_name'], 'CB Elite')
        self.assertEqual(by_side['seller']['amount_cents'], to_cents('10500'))

    def test_agent_payout_from_trust_is_disabled_and_cheque_dates_stored(self):
        self.client.post(f'/files/{self.file.pk}/trust/commission-payout/start/')
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertNotContains(page, 'id="agent-payout-button"')
        self.assertNotContains(page, '?tab=trust&amp;agent_payout=1')
        self.client.post(
            f'/files/{self.file.pk}/trust/commission-payout/payment/',
            {
                'payment_type': 'outside_brokerage', 'amount': '4500',
                'paid_to': 'Other Brokerage', 'date_paid': '2026-06-05',
                'cheque_date': '2026-06-04', 'reference': 'CHQ-100', 'notes': '',
            },
        )
        outside = TrustPayout.objects.get(payment_type='outside_brokerage')
        self.assertEqual(outside.cheque_date, date(2026, 6, 4))
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertNotContains(page, '?tab=trust&amp;agent_payout=1')
        dialog = self.client.get(f'/files/{self.file.pk}/?tab=trust&agent_payout=1')
        self.assertNotContains(dialog, 'id="agent-payout-form"')
        # Direct agent-payout from trust remains disabled; agent pay is from chequing.
        response = self.client.post(
            f'/files/{self.file.pk}/trust/commission-payout/payment/',
            {
                'payment_type': 'agent_payout', 'amount': '10500',
                'paid_to': self.agent.full_name, 'date_paid': '2026-06-06',
                'cheque_date': '2026-06-05', 'reference': 'CHQ-AGENT', 'notes': '',
            },
        )
        self.assertRedirects(response, f'/files/{self.file.pk}/?tab=trust')
        self.assertFalse(TrustPayout.objects.filter(payment_type='agent_payout').exists())
        self.client.post(f'/files/{self.file.pk}/trust/payout/{outside.pk}/clear/',
                         {'cleared_date': '2026-06-05'})
        # Transferring the remainder to chequing completes the trust workflow.
        transfer = self.client.post(
            f'/files/{self.file.pk}/trust/commission-payout/payment/',
            {
                'payment_type': 'brokerage_account', 'amount': '10500',
                'paid_to': 'CB Elite Chequing', 'date_paid': '2026-06-06',
                'cheque_date': '2026-06-05', 'reference': 'CHQ-TRF', 'notes': '',
            },
        )
        self.assertEqual(transfer.status_code, 302)
        summary = self.client.get(f'/files/{self.file.pk}/?tab=trust').context[
            'commission_payout'
        ]
        self.assertEqual(summary['current_cents'], 0)
        self.assertEqual(summary['workflow'], 'completed')
        self.assertFalse(summary['can_record_agent_payout'])

    def test_agent_cannot_post_agent_payout(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        response = agent_client.post(
            f'/files/{self.file.pk}/trust/commission-payout/payment/',
            {
                'payment_type': 'agent_payout', 'amount': '1',
                'paid_to': 'Self', 'date_paid': '2026-06-06',
            },
        )
        self.assertRedirects(response, '/admin-login/', fetch_redirect_response=False)
        self.assertFalse(TrustPayout.objects.exists())
