"""Review, payment and contact journeys demonstrated in Videos 7 and 8."""
from datetime import timedelta
from decimal import Decimal

from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.forms import BillingSideForm
from billing.models import BillingSide
from billing.services import billing_preview_sides
from core.models import AuditLog
from crm.models import CrmContact
from tests.helpers import create_agent, create_file, ensure_broker_payout_approval, file_form_payload
from tests.test_video2_buyer_workflow import Video2Base
from transactions.models import AgentPayout, DealType, TransactionFile, TrustPayout
from transactions.operations import file_completion_blockers
from transactions.services import buyer_commission_collection_summary, trust_current_balance_cents
from transactions.trust_workflow import record_non_trust_receipt


class VideoSevenEightTests(Video2Base):
    def setUp(self):
        super().setUp()
        DealType.objects.get_or_create(key='resale', defaults={'name': 'Resale'})
        self.member = Client()
        self.member.force_login(self.agent.user)

    def test_new_people_survive_invalid_draft_and_stay_private(self):
        other = create_agent('other78@example.test')
        CrmContact.objects.create(agent=other, name='New Buyer')
        primary = CrmContact.objects.create(agent=self.agent, name='Existing Customer')
        data = file_form_payload(self.agent, primary_crm_contact=primary.pk,
                                 new_additional_contacts='New Buyer', save_to_crm='1', sale_price='-1')
        url = reverse('agent_file_create')
        invalid = self.member.post(url, data)
        self.assertContains(invalid, 'value="New Buyer"')
        self.assertFalse(CrmContact.objects.filter(agent=self.agent, name='New Buyer').exists())
        data.update(sale_price='400000', new_additional_contacts='New Buyer\nThird Name')
        self.assertEqual(self.member.post(url, data).status_code, 302)
        file = TransactionFile.objects.get()
        self.assertEqual(file.file_contacts.filter(role='buyer').count(), 3)
        self.assertEqual(set(file.crm_links.values_list('contact__name', flat=True)),
                         {'New Buyer', 'Third Name'})
        self.assertFalse(file.crm_links.exclude(contact__agent=self.agent).exists())
        self.assertFalse(AuditLog.objects.filter(summary__contains='New Buyer',
                                                 object_type='CrmContact').exists())
        edit = reverse('agent_file_edit', args=[file.pk])
        self.assertContains(self.member.post(edit, data), 'Select the existing contact')
        self.assertEqual(CrmContact.objects.filter(agent=self.agent).count(), 3)

    def test_dual_new_seller_is_in_both_crm_and_file_contacts(self):
        data = file_form_payload(self.agent, representation='dual', list_date='2026-10-01', list_price='525000', new_additional_sellers='New Seller', save_to_crm='1')
        self.assertEqual(self.member.post(reverse('agent_file_create'), data).status_code, 302)
        file = TransactionFile.objects.get()
        self.assertEqual(file.crm_links.get().role, 'seller')
        self.assertEqual(file.file_contacts.get(role='seller').snapshot_last_name, 'Seller')

    def test_approval_moves_to_billing_with_review_estimate_only(self):
        file = create_file(self.agent, created_by=self.agent.user, review_status='under_review',
                           status='pending', deal_type='resale')
        url = reverse('agent_created_files')
        self.assertEqual(self.client.get(url).context['review_counts']['all'], 1)
        result = self.client.post(reverse('file_review_finalize', args=[file.pk]), {
            'sale_price': '630000', 'estimate_mode': 'percent', 'expected_agent_payout': '2',
        })
        file.refresh_from_db()
        self.assertRedirects(result, f'/files/{file.pk}/?tab=billing')
        self.assertEqual(file.review_estimate_percent, Decimal('2'))
        self.assertEqual(file.expected_agent_payout_cents, 1260000)
        self.assertFalse(BillingSide.objects.filter(file=file, entered_value__isnull=False).exists())
        self.assertFalse(file.agent_payouts.exists())
        self.assertContains(self.client.get(result.url), '2% of sale price at review')
        page = self.client.get(url)
        self.assertEqual(page.context['review_counts']['all'], 0)
        self.assertNotIn(file, page.context['files'])
        self.assertContains(self.client.get('/files/'), file.address)

    def test_monetary_paste_accepts_only_correct_grouping(self):
        file = self._buyer_resale()
        for raw, valid in [('11,947.62', True), ('11947.62', True), ('1,19,47.62', False)]:
            form = BillingSideForm({'buyer-commission_mode': '$', 'buyer-entered_value': raw},
                                   prefix='buyer', file=file, side='buyer', represented=True,
                                   instance=BillingSide.objects.get(file=file, side='buyer'))
            self.assertEqual(form.is_valid(), valid, form.errors)
            if valid:
                self.assertEqual(form.cleaned_data['entered_value'], Decimal('11947.62'))
                preview = billing_preview_sides(file, {'buyer-commission_mode': '$', 'buyer-entered_value': raw})
                self.assertEqual(preview['buyer']['side'].entered_value, Decimal('11947.62'))

    def test_receipt_dates_validation_and_return_to_billing(self):
        file = self._buyer_resale()
        url = reverse('trust_non_trust_receipt_save', args=[file.pk])
        values = {'source': 'buyer_commission', 'amount': '10500', 'received_on': self.today,
                  'cheque_date': self.today, 'payment_method': 'cheque', 'payer': 'Other office',
                  'reference': 'DC-78', 'from': 'billing'}
        for offset in [-1, 1]:
            result = self.client.post(url, dict(values, deposited_on=self.today + timedelta(days=offset)),
                                      HTTP_X_TRUST_UPLOAD='1')
            self.assertEqual(result.status_code, 422)
            self.assertEqual(set(result.json()['errors']), {'deposited_on'})
        self.assertFalse(file.non_trust_receipts.exists())
        saved = self.client.post(url, dict(values, deposited_on=self.today))
        self.assertRedirects(saved, f'/files/{file.pk}/?tab=billing')
        receipt = file.non_trust_receipts.get()
        self.assertEqual(receipt.cheque_date, self.today)
        self.assertEqual(receipt.deposited_on, self.today)
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertNotContains(self.member.get(f'/my-files/{file.pk}/?tab=billing'), 'DC-78')

    def test_receipt_collection_date_uses_confirmed_deposit(self):
        file = self._buyer_resale()
        receipt = record_non_trust_receipt(
            file, amount_cents=1050000, received_on=self.today - timedelta(days=3),
            cheque_date=self.today - timedelta(days=2), deposited_on=self.today,
            method='cheque', reference='DEP', actor=self.admin,
        )
        self.assertEqual(receipt.collected_on, self.today)
        self.assertEqual(buyer_commission_collection_summary(file)['collection_date'], self.today)
        with self.assertRaisesRegex(ValueError, 'future'):
            record_non_trust_receipt(file, amount_cents=100, received_on=self.today,
                                     cheque_date=self.today + timedelta(days=1), method='cheque',
                                     actor=self.admin)

    def ready_file(self):
        file = self._buyer_resale()
        record_non_trust_receipt(file, amount_cents=1050000, received_on=self.today, actor=self.admin,
                                 payer='Other office', reference='RECEIVED', method='cheque')
        ensure_broker_payout_approval(file, self.broker)
        return file

    def test_payout_planning_posting_and_closing(self):
        file = self.ready_file()
        billing = f'/files/{file.pk}/?tab=billing'
        payment = f'/files/{file.pk}/payout-push/?tab=billing'
        agent_view = f'/my-files/{file.pk}/?tab=billing'
        page = self.client.get(billing)
        self.assertContains(page, 'id="record-payment"')
        self.assertNotContains(self.member.get(agent_view), 'id="record-payment"')
        planned = self.today + timedelta(days=3)
        plan = dict(intent='plan', payout_date=planned,
                    preview_token=page.context['payout_preview']['preview_token'])
        self.assertEqual(self.member.post(payment, plan).status_code, 302)
        file.refresh_from_db()
        self.assertIsNone(file.payout_date)
        self.assertEqual(self.client.post(payment, plan).status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.payout_date, planned)
        reminder = self.client.get('/overview/')
        self.assertContains(reminder, f'/files/{file.pk}/?tab=billing#payout-closing')
        self.assertIn(file, reminder.context['upcoming_payouts'])
        self.assertFalse(file.agent_payouts.exists())
        self.assertTrue(file_completion_blockers(file))
        self.assertContains(self.member.get(agent_view), 'Ready to pay')
        page = self.client.get(billing)
        confirm = dict(intent='record', payout_date=planned, payment_method='payload', confirm='on',
                       preview_token=page.context['payout_preview']['preview_token'])
        self.assertContains(self.client.post(payment, confirm), 'Payout date cannot be in the future')
        self.assertFalse(file.agent_payouts.exists())
        confirm['payout_date'] = self.today
        response = self.client.post(payment, confirm)
        self.assertRedirects(response, billing + '#payout-closing')
        self.client.post(payment, confirm)
        self.assertEqual(file.agent_payouts.get().payment_method, 'payload')
        self.assertNotIn(file, self.client.get('/overview/').context['upcoming_payouts'])
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertContains(self.member.get(agent_view), 'Payout recorded')
        update = self.member.get(reverse('file_message_updates'), {'file': file.pk, 'payment': 1}).json()
        status = update['payment']
        self.assertIn('>Paid</span>', update['payment_badge'])
        self.assertContains(self.member.get(agent_view), '>Paid</span>')
        self.assertContains(self.member.get('/my-files/'), '>Paid</span>')
        self.assertIn('Congratulations! Payout recorded · Paid', status)
        self.assertIn('Payload', status)
        self.assertIn(f'{self.today:%b} {self.today.day}, {self.today.year}', status)
        self.client.post(reverse('file_complete', args=[file.pk]))
        file.refresh_from_db()
        self.assertTrue(file.is_completed)
        self.assertContains(self.member.get('/my-files/?status=closed'), 'Closed</span>')
        self.assertNotIn(file, self.member.get('/my-files/?status=active').context['files'])

    def test_agent_badge_tracks_partial_payment_and_adjustment(self):
        file = self.ready_file()
        payout = AgentPayout.objects.create(
            file=file, agent=self.agent, kind='payout', net_payout_cents=50000,
            payout_date=self.today, payment_method='e_transfer', idempotency_key='badge-amount',
            created_by=self.admin,
        )
        poll = reverse('file_message_updates')
        query = {'file': file.pk, 'payment': 1}
        self.assertContains(self.member.get('/my-files/'), '>Partially paid</span>')
        self.assertIn('>Partially paid</span>', self.member.get(poll, query).json()['payment_badge'])
        AgentPayout.objects.create(
            file=file, agent=self.agent, kind='adjustment', adjusts=payout, net_payout_cents=-50000,
            payout_date=self.today, payment_method='e_transfer', idempotency_key='badge-adjustment',
            created_by=self.admin,
        )
        self.assertIn('>Finalized</span>', self.member.get(poll, query).json()['payment_badge'])
        self.assertNotContains(self.member.get('/my-files/'), 'paid</span>')

    def test_planning_checks_approval_and_signed_preview(self):
        file = self.ready_file()
        url = f'/files/{file.pk}/payout-push/?tab=billing'
        billing = f'/files/{file.pk}/?tab=billing'
        page = self.client.get(billing)
        plan = dict(intent='plan', payout_date=self.today + timedelta(days=2))
        self.assertEqual(self.client.post(url, plan).status_code, 200)
        self._set_side(file, 'buyer', '12000')
        plan['preview_token'] = page.context['payout_preview']['preview_token']
        self.assertEqual(self.client.post(url, plan).status_code, 200)
        file.refresh_from_db()
        self.assertIsNone(file.payout_date)
        self.assertFalse(file.agent_payouts.exists())

    def test_ledger_opens_trust_and_shows_scan_only_to_office(self):
        file = self._buyer_resale()
        debit = TrustPayout.objects.create(
            file=file, payment_type='brokerage_account', amount_cents=500,
            date_paid=self.today, paid_to='Office', reference='REF78', method='direct_transfer',
            scan='trust/payouts/sample.pdf', created_by=self.admin)
        report = self.client.get('/reports/trust-account/')
        self.assertContains(report, f'href="/files/{file.pk}/?tab=trust"')
        self.assertContains(report, f'?tab=trust#trust-row-payout-{debit.pk}')
        link = reverse('trust_attachment_download', kwargs={'pk': file.pk, 'kind': 'payout',
                                                             'entry_pk': debit.pk})
        self.assertContains(report, link + '?inline=1')
        self.assertContains(report, 'data-proof-preview')
        self.assertEqual(self.member.get(link).status_code, 302)
        self.assertContains(self.client.get(f'/files/{file.pk}/?tab=billing'), 'Bank clearance pending')
        self.assertNotContains(self.member.get(f'/my-files/{file.pk}/?tab=billing'), 'REF78')
        TransactionFile.objects.filter(pk=file.pk).update(completed_at=timezone.now())
        trust = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(trust, 'Bank clearance pending on a closed file')
        self.assertNotContains(trust, 'Mark bank cleared')
