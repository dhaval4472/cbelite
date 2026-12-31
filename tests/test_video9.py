"""Regression checks for the listing, open house and bank-date workflows."""
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core import mail
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from contacts.models import FileContact
from core.models import AuditLog
from crm.models import CrmContact, OpenHouseEvent
from tests.helpers import create_admin, create_agent, create_file, file_form_payload, make_policies
from transactions.forms import TrustPayoutForm
from transactions.models import DealType, FileCondition, TransactionFile, TrustBalancePayment, TrustDeposit, TrustPayout
from transactions.trust_workflow import receipts_journal
from transactions.services import (
    expire_listing, file_notices, previous_offer_unsettled, trust_account_report, trust_current_balance_cents,
    trust_history_rows, trust_ledger_trial_balance, trust_transactions,
)


class VideoNineTests(TestCase):
    def setUp(self):
        make_policies()
        DealType.objects.get_or_create(key='resale', defaults={'name': 'Resale'})
        self.admin = create_admin()
        self.office = Client()
        self.office.force_login(self.admin)
        self.agent = create_agent('agent9@example.test')
        self.client.force_login(self.agent.user)
        self.today = timezone.localdate()
        self.written = self.today - timedelta(days=5)
        self.accepted = self.today - timedelta(days=4)
        self.listed = self.today - timedelta(days=50)
        self.data = file_form_payload(
            self.agent, representation='seller', address='9 Sample Street', offer_date='',
            sale_price='', possession_date='', list_price='500000', list_date=self.listed,
            listing_expiry=self.today + timedelta(days=7), new_additional_contacts='First Seller\nSecond Seller',
        )

    def draft(self):
        response = self.client.post(reverse('agent_file_create'), self.data)
        self.assertEqual(response.status_code, 302)
        return TransactionFile.objects.get(address=self.data['address'])

    def offer(self, file):
        return self.client.post(reverse('listing_update', args=[file.pk]), {
            'action': 'offer', 'number': file.offer_number, 'sale_price': '482000',
            'offer_date': self.written, 'same_date': 'on', 'multiple_offers': 'no',
            'possession_date': self.today + timedelta(days=45),
        })

    def test_open_house_email_only_after_consent_and_date_filter(self):
        self.agent.open_house_signature = 'Test Agent\nCall me anytime'
        self.agent.save()
        page = self.client.get(reverse('crm_open_house_list'))
        self.assertContains(page, '13:00')
        response = self.client.post(reverse('crm_open_house_list'), {
            'property_address': '9 Open Street', 'event_date': self.today, 'start_time': '13:00', 'end_time': '15:00',
        })
        event = OpenHouseEvent.objects.get()
        url = reverse('crm_visitor_sign_in', args=[event.pk])
        self.assertEqual(response.url, url + '?setup=1')
        for represented, wants in [('yes', 'yes'), ('no', 'no'), ('no', 'yes')]:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, {
                    'name': 'Dee James', 'email': 'visitor@example.test', 'phone': '2045550100',
                    'represented': represented, 'listings': wants,
                })
            self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Call me anytime', mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ['visitor@example.test'])
        page = self.client.get(reverse('crm_open_house_list'), {'date_to': self.written})
        self.assertNotContains(page, event.property_address)

    def test_listing_requirements_and_expiry(self):
        bad = self.client.post('/my-files/add/', dict(self.data, list_price='', list_date=''))
        self.assertTrue({'list_price', 'list_date'} <= set(bad.context['form'].errors))
        file = self.draft()
        self.assertEqual(file.file_contacts.filter(role='seller').count(), 2)
        self.assertContains(self.client.get('/my-files/'), 'Listing expires soon')
        self.assertContains(self.office.get('/overview/'), 'New listing')
        warning = next(row for row in file_notices(self.agent.user) if row['kind_label'] == 'Listing expires soon')
        self.client.post(reverse('file_notice_read'), {'notice': warning['notice']})
        file.listing_expiry = self.today
        file.save()
        for _ in range(2):
            call_command('expire_listings', stdout=StringIO())
        file.refresh_from_db()
        self.assertEqual(file.status, 'void')
        self.assertIsNone(file.status_changed_by)
        self.assertEqual(AuditLog.objects.filter(action='Listing automatically voided').count(), 1)
        event = file.agent_actions.get(action='expired')
        self.assertContains(self.office.get(reverse('agent_created_files')), 'By System')
        notice, = file_notices(self.agent.user)
        self.assertTrue(notice['unread'])
        self.assertEqual(notice['kind_label'], 'Listing expired')
        self.assertEqual(self.client.post(reverse('file_notice_read'), {'notice': notice['notice']}).status_code, 200)
        self.assertFalse(file_notices(self.agent.user)[0]['unread'])
        self.assertNotContains(self.client.get('/my-files/'), 'data-file-id="%s"' % file.pk)
        self.assertContains(self.client.get('/my-files/voided/'), 'Automatically voided')
        self.assertContains(self.client.get(notice['url']), 'Extend and reopen')
        self.assertEqual(self.offer(file).status_code, 302)
        url = reverse('listing_update', args=[file.pk])
        data = {'action': 'renew', 'expiry_event': event.pk, 'listing_expiry': self.today}
        self.assertContains(self.client.post(url, data), 'Choose an expiry date after today.')
        self.office.post(reverse('file_reactivate', args=[file.pk]))
        file.refresh_from_db()
        self.assertEqual(file.status, 'void')
        other = create_agent('other-expiry@example.test')
        stranger = Client()
        stranger.force_login(other.user)
        self.assertFalse(file_notices(other.user))
        data['listing_expiry'] = self.today + timedelta(days=15)
        self.assertEqual(stranger.post(url, data).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.listing_status, 'Active')
        self.assertEqual(file.file_contacts.filter(role='seller').count(), 2)
        self.assertFalse(file_notices(self.agent.user))
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertEqual(file.agent_actions.filter(action='renewed').count(), 1)
        self.client.post(url, {'action': 'listing', 'number': 1, 'list_price': '470000',
                               'list_date': self.listed, 'listing_expiry': data['listing_expiry']})
        file.refresh_from_db()
        self.assertEqual(file.list_price_cents, 47000000)
        self.assertEqual(self.offer(file).status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.trust_profile.acceptance_date, self.written)

    def test_saving_due_listing_voids_it_immediately_but_blank_expiry_is_optional(self):
        self.data.update(listing_expiry=self.today, representation='dual')
        due = self.draft()
        self.assertEqual(due.status, 'void')
        self.assertContains(self.client.get('/my-files/'), 'Automatically voided on expiry')
        self.data.update(listing_expiry='', address='10 Open Listing')
        active = self.draft()
        self.assertEqual(active.status, 'pending')
        self.assertFalse(expire_listing(active.pk))
        self.client.post(reverse('listing_update', args=[active.pk]), {
            'action': 'listing', 'number': 1, 'list_price': '460000',
            'list_date': self.listed, 'listing_expiry': self.written,
        })
        active.refresh_from_db()
        self.assertEqual(active.status, 'void')

    def test_expiry_catch_up_preserves_crm_and_follows_the_latest_date(self):
        person = CrmContact.objects.create(agent=self.agent, name='Test seller', classification='customer')
        listing = create_file(self.agent, created_by=self.agent.user, status='pending', review_status='draft',
                              representation='seller', primary_crm_contact=person, listing_expiry=self.written)
        with patch.object(AuditLog, 'record', side_effect=RuntimeError('Audit write failed')):
            with self.assertRaises(RuntimeError):
                expire_listing(listing.pk)
        listing.refresh_from_db()
        self.assertEqual(listing.status, 'pending')
        self.assertFalse(listing.agent_actions.filter(action='expired').exists())
        call_command('expire_listings', stdout=StringIO())
        listing.refresh_from_db()
        person.refresh_from_db()
        self.assertEqual(listing.status, 'void')
        self.assertEqual(person.classification, 'customer')
        self.assertEqual(listing.primary_crm_contact, person)
        url = reverse('listing_update', args=[listing.pk])
        renewal = {'action': 'renew', 'expiry_event': listing.agent_actions.get(action='expired').pk,
                   'listing_expiry': self.today + timedelta(days=10)}
        self.assertEqual(self.office.post(url, renewal).status_code, 302)
        self.assertFalse(expire_listing(listing.pk))
        listing.refresh_from_db()
        self.assertEqual(listing.listing_expiry, renewal['listing_expiry'])
        self.assertEqual(listing.status, 'pending')

    def test_automatic_void_uses_winnipeg_midnight_and_skips_protected_files(self):
        midnight = datetime(2027, 1, 6, tzinfo=ZoneInfo('America/Winnipeg'))
        defaults = dict(created_by=self.agent.user, status='pending', review_status='draft',
                        representation='seller', listing_expiry=midnight.date())
        due = create_file(self.agent, **defaults)
        protected = [create_file(self.agent, **{**defaults, **changes}) for changes in (
            {'representation': 'buyer'}, {'offer_date': self.written}, {'review_status': 'approved'},
            {'review_status': 'under_review'}, {'listing_withdrawn': True}, {'completed_at': timezone.now()},
            {'billing_pushed_on': self.today}, {'listing_expiry': None}, {'status': 'cancelled'},
            {'status': 'void', 'status_changed_by': self.agent.user}, {}, {},
        )]
        TrustDeposit.objects.create(file=protected[-1], amount_cents=10000, date_deposited=self.today)
        TrustDeposit.objects.create(file=protected[-2], amount_cents=5000, date_received=self.today)
        with patch('django.utils.timezone.now', return_value=midnight.astimezone(UTC) - timedelta(seconds=1)):
            self.assertFalse(expire_listing(due.pk))
        with patch('django.utils.timezone.now', return_value=midnight.astimezone(UTC)):
            call_command('expire_listings', stdout=StringIO())
        due.refresh_from_db()
        self.assertEqual(due.status, 'void')
        for old in protected:
            self.assertEqual(TransactionFile.objects.get(pk=old.pk).status, old.status)
            self.assertFalse(old.agent_actions.filter(action='expired').exists())
        manual = protected[-3]
        self.assertNotContains(self.client.get(reverse('agent_file_detail', args=[manual.pk])), 'Extend and reopen')
        self.assertEqual(self.client.post(reverse('listing_update', args=[manual.pk]), {
            'action': 'renew', 'expiry_event': due.agent_actions.get(action='expired').pk,
            'listing_expiry': self.today + timedelta(days=30),
        }).status_code, 403)

    def test_listing_alerts_follow_the_specific_office_viewer_and_offer(self):
        file = self.draft()
        poll = reverse('file_message_updates')
        read = reverse('file_notice_read')
        queue = reverse('agent_created_files')
        old = file.office_notice_key
        self.assertContains(self.client.get(reverse('agent_file_detail', args=[file.pk])), 'New Listing')
        self.assertContains(self.office.get(queue), f'data-queue-key="{old}"', count=2)
        self.assertEqual(self.office.get(queue).context['unread_queue_count'], 1)
        self.assertIn(f'data-notice="{old}"', self.office.get(poll).json()['notices'])
        self.assertNotIn(old, self.client.get(poll).json()['notices'])
        self.assertEqual(self.client.post(read, {'notice': old}).status_code, 404)
        self.assertEqual(self.office.post(read, {'notice': old, 'viewer': self.agent.user_id}).status_code, 403)
        self.assertEqual(self.office.post(read, {'notice': old}).status_code, 200)
        self.assertEqual(self.office.get(queue).context['unread_queue_count'], 0)
        second = Client()
        second.force_login(create_admin('admin2@example.test'))
        self.assertEqual(second.get(queue).context['unread_queue_count'], 1)
        self.assertEqual(self.offer(file).status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'draft')
        self.assertFalse(file.is_new_listing)
        self.assertNotEqual(file.office_notice_key, old)
        self.assertEqual(self.office.post(read, {'notice': old}).status_code, 404)
        notices = self.office.get(poll).json()['notices']
        self.assertIn('Offer accepted', notices)
        self.assertIn(f'{file.get_absolute_url()}?tab=trust', notices)
        self.assertContains(self.office.get(file.get_absolute_url() + '?tab=trust'), 'Add Deposit')
        self.assertNotIn('tab=trust', self.client.get(poll).json()['notices'])
        self.assertEqual(self.office.get(queue).context['pending_agent_review_count'], 0)
        deposit = dict(amount='7000', payer='Example payer', method='e_transfer',
                       date_received=self.today, date_deposited=self.today)
        url = reverse('trust_deposit_save', args=[file.pk])
        self.client.post(url, deposit)
        self.assertFalse(file.trust_deposits.exists())
        self.assertEqual(self.office.post(url, deposit).status_code, 302)
        self.assertEqual(file.trust_deposits.get().amount_cents, 700000)
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'draft')

    def test_full_edits_preserve_accepted_offer_and_enforce_the_popup_dates(self):
        file = self.draft()
        self.assertEqual(self.offer(file).status_code, 302)
        for client, name in ((self.office, 'file_edit'), (self.client, 'agent_file_edit')):
            url = reverse(name, args=[file.pk])
            data = dict(self.data, status='pending', offer_date=self.written,
                        acceptance_date=self.accepted, possession_date=self.today, sale_price='482000')
            for field, value in (('offer_date', ''), ('acceptance_date', ''),
                                 ('acceptance_date', self.listed), ('possession_date', self.written)):
                page = client.post(url, {**data, field: value})
                self.assertIn(field, page.context['form'].errors)
        file.refresh_from_db()
        self.assertEqual(file.offer_date, self.written)
        self.assertEqual(file.trust_profile.acceptance_date, self.written)
        self.assertFalse(file.cancelled_offers.exists())
        page = self.client.post(reverse('listing_update', args=[file.pk]), {
            'action': 'listing', 'number': 1, 'list_date': self.listed, 'list_price': '478000',
            'listing_expiry': self.written - timedelta(days=1),
        })
        self.assertContains(page, 'Expiry cannot be before the current offer date.')
        file.refresh_from_db()
        self.assertEqual(file.listing_expiry, self.data['listing_expiry'])

    def test_agent_can_correct_offer_with_office_opening_deposit_without_changing_it(self):
        file = self.draft()
        self.offer(file)
        file.refresh_from_db()
        file.trust_balance_cents = 250000
        file.date_cheque_received = file.date_cheque_deposited = self.today
        file.save()
        TrustDeposit.objects.create(file=file, is_opening=True, amount_cents=250000,
                                    date_received=self.today, date_deposited=self.today)
        data = dict(self.data, sale_price='490000', offer_date=self.written, acceptance_date=self.accepted,
                    possession_date=self.today, new_additional_contacts='', cheque_amount='1')
        self.assertEqual(self.client.post(reverse('agent_file_edit', args=[file.pk]), data).status_code, 302)
        file.refresh_from_db()
        self.assertEqual(file.sale_price_cents, 49000000)
        self.assertEqual(file.trust_balance_cents, 250000)
        self.assertEqual(file.trust_deposits.get().amount_cents, 250000)
        self.assertEqual(file.date_cheque_deposited, self.today)

    def test_new_offer_keeps_sellers_and_number_and_cannot_use_stale_review(self):
        first, second = [CrmContact.objects.create(agent=self.agent, name=name)
                         for name in ('Seller One', 'Seller Two')]
        self.data.update(primary_crm_contact=first.pk, additional_contacts=[second.pk],
                         new_additional_contacts='', edit_contacts=1)
        file = self.draft()
        self.office.post(reverse('file_assign_number', args=[file.pk]), {'file_number': '013'})
        self.offer(file)
        submit = reverse('agent_file_submit', args=[file.pk])
        self.client.post(submit)
        file.refresh_from_db()
        review = reverse('file_review_finalize', args=[file.pk])
        old = file.office_notice_key
        self.assertContains(self.office.get(review), f'name="review_key" value="{old}"')
        self.office.post(reverse('listing_update', args=[file.pk]), {'number': 1, 'action': 'cancel'})
        file.refresh_from_db()
        self.assertEqual((file.listing_status, file.review_status), ('Active', 'draft'))
        self.assertEqual(file.cancelled_offers.get().label, '013A')
        self.assertEqual(file.trade_label(file.offer_number), '013B')
        self.assertEqual(self.offer(file).status_code, 302)
        self.client.post(submit)
        self.office.post(review, {'review_key': old, 'sale_price': '100000'})
        file.refresh_from_db()
        self.assertEqual((file.review_status, file.sale_price_cents), ('under_review', 48200000))
        data = {'review_key': file.office_notice_key, 'sale_price': '482000', 'file_number': '999'}
        self.assertRedirects(self.office.post(review, data), file.get_absolute_url() + '?tab=billing',
                             fetch_redirect_response=False)
        file.refresh_from_db()
        self.assertEqual((file.file_number, file.review_status), ('013', 'approved'))
        self.assertCountEqual(file.file_contacts.filter(role='seller').values_list('snapshot_last_name', flat=True),
                              ['One', 'Two'])

    def test_protected_expiries_and_office_void_are_not_agent_voided_drafts(self):
        file = self.draft()
        file.listing_expiry = self.today
        file.cheque_amount_cents = 100
        file.save()
        self.assertFalse(expire_listing(file.pk))
        file.cheque_amount_cents = None
        file.save()
        file.billing_sides.filter(side='seller').update(entered_value='2')
        self.assertFalse(expire_listing(file.pk))
        office_void = create_file(self.agent, status='void', review_status='approved',
                                  created_by=self.agent.user, status_changed_by=self.admin)
        self.assertEqual(self.client.get('/my-files/').context['voided_file_count'], 0)
        self.assertNotContains(self.client.get('/my-files/voided/'), office_void.address)
        self.assertEqual(self.client.get(reverse('agent_file_detail', args=[office_void.pk])).status_code, 404)

    def test_office_form_also_requires_an_extension_for_late_removal(self):
        payload = file_form_payload(self.agent, representation='seller', address='Late Listed Road',
                                    status='active', list_date=self.listed, offer_date=self.written,
                                    acceptance_date=self.accepted, possession_date=self.today)
        payload.update({
            'conditions-TOTAL_FORMS': '1', 'conditions-INITIAL_FORMS': '0',
            'conditions-0-condition_type': 'mortgage', 'conditions-0-deadline': self.accepted,
            'conditions-0-actual_removal_date': self.today,
        })
        response = self.office.post(reverse('file_add'), payload)
        self.assertContains(response, 'Extend any deadline that was missed.')
        self.assertFalse(TransactionFile.objects.filter(address='Late Listed Road').exists())
        payload['conditions-0-extended_to'] = self.today
        self.assertEqual(self.office.post(reverse('file_add'), payload).status_code, 302)
        self.assertEqual(TransactionFile.objects.get(address='Late Listed Road').status, 'active')

    def test_late_condition_cannot_submit_until_extended(self):
        file = self.draft()
        self.offer(file)
        condition = FileCondition.objects.create(file=file, condition_type='mortgage',
                                                 deadline=self.accepted, actual_removal_date=self.today)
        submit = reverse('agent_file_submit', args=[file.pk])
        self.assertNotContains(self.client.get(reverse('agent_file_detail', args=[file.pk])), 'action="'+submit+'"')
        self.client.post(submit)
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'draft')
        self.client.post(reverse('file_condition_update', args=[file.pk, condition.pk]), {'extended_to': self.today})
        self.client.post(submit)
        file.refresh_from_db()
        self.assertEqual(file.review_status, 'under_review')
        alert = self.office.get('/overview/').context['sidebar_notifications'][0]
        self.office.post(reverse('file_notice_read'), {'notice': alert['notice']})
        page = self.office.get('/overview/')
        self.assertEqual(page.context['pending_agent_review_count'], 1)
        self.assertEqual(page.context['unread_review_count'], 0)
        self.assertNotContains(page, 'data-pending-badge')
        self.assertEqual(page.context['unread_queue_count'], 0)
        self.assertEqual(page.context['sidebar_notification_count'], 0)
        self.client.post(reverse('listing_update', args=[file.pk]), {'action': 'cancel', 'number': 1})
        file.refresh_from_db()
        self.assertEqual(file.offer_number, 1)
        self.assertEqual(file.review_status, 'under_review')

    def test_failed_condition_preserves_listing_and_reserves_issued_refund_until_bank_clearance(self):
        file = self.draft()
        self.offer(file)
        file.refresh_from_db()
        condition = FileCondition.objects.create(file=file, condition_type='inspection', deadline=self.today)
        receipt = TrustDeposit.objects.create(file=file, amount_cents=75000, date_received=self.accepted,
                                              payer='Demo Depositor', date_deposited=self.accepted, date_cleared=self.accepted)
        self.client.post(reverse('listing_update', args=[file.pk]), {
            'action': 'failed', 'number': 1, 'condition': condition.pk,
        })
        file.refresh_from_db()
        self.assertFalse(file.offer_date)
        self.assertIsNone(file.trust_profile.acceptance_date)
        self.assertFalse(file.conditions.exists())
        self.assertEqual(file.cancelled_offers.get().details['conditions'][0]['condition_type'], 'inspection')
        self.assertEqual(file.file_contacts.filter(role='seller').count(), 2)
        self.assertTrue(previous_offer_unsettled(file))
        self.assertContains(self.office.get('/overview/'), 'Priority · return deposit')
        self.assertNotContains(self.client.get(reverse('agent_file_detail', args=[file.pk])), 'Demo Depositor')
        issue = self.today - timedelta(days=2)
        payment = dict(amount='750', method='cheque', reference='R100', paid_to=receipt.payer,
                       payment_type='deposit_refund', bank_dates='1', cheque_date=issue,
                       refund_of_deposit=receipt.pk, refund_recipient_type='original_depositor',
                       notes='Condition not satisfied')
        response = self.office.post(reverse('trust_payout_save', args=[file.pk]), payment)
        if response.status_code != 302:
            self.fail(str(response.context['trust_payout_form'].errors))
        cheque = file.trust_payouts.get()
        self.assertEqual(cheque.offer_number, 1)
        self.assertEqual(cheque.date_paid, issue)
        self.assertTrue(previous_offer_unsettled(file))
        self.assertEqual(trust_current_balance_cents(file), 0)
        self.assertEqual(trust_history_rows(file)[-1]['balance_cents'], 75000)
        self.assertContains(self.office.get('/overview/'), 'R100')
        self.assertEqual(self.offer(file).status_code, 200)
        edit = reverse('file_edit', args=[file.pk])
        payload = dict(self.data, offer_number=2, offer_date=self.written, status='pending')
        self.assertContains(self.office.post(edit, payload), 'The office must finish the previous offer')
        file.refresh_from_db()
        self.assertIsNone(file.offer_date)
        clear = reverse('trust_payout_clear', args=[file.pk, cheque.pk])
        self.office.post(clear)
        self.assertTrue(TrustPayout.pending_cheques().exists())
        self.office.post(clear, {'cleared_date': self.today})
        self.assertFalse(TrustPayout.pending_cheques().exists())
        self.assertFalse(previous_offer_unsettled(file))
        self.assertEqual(trust_transactions(file)[-1]['date'], self.today)
        self.assertEqual(trust_transactions(file, as_of=issue)[-1]['balance_cents'], 75000)
        self.assertEqual(trust_account_report(date_to=issue)['closing_total_cents'], 75000)
        from transactions.trust_workflow import disbursements_journal
        self.assertFalse(disbursements_journal(date_to=issue)['rows'])
        self.assertEqual(disbursements_journal()['rows'][0]['date'], self.today)
        report = trust_ledger_trial_balance(as_of=issue)
        self.assertEqual(report['rows'][0]['balance_cents'], 75000)
        self.assertEqual(self.offer(file).status_code, 302)
        file.refresh_from_db()
        TrustDeposit.objects.create(file=file, amount_cents=83000, date_deposited=self.today,
                                    payer='Second', date_cleared=self.today)
        groups = trust_account_report()['groups']
        self.assertEqual({g['trade_number'][-1]: g['balance_cents'] for g in groups}, {'A': 0, 'B': 83000})
        page = self.office.get(reverse('trust_account_report'))
        self.assertContains(page, 'Cancelled offer</span>', count=1)
        self.assertContains(page, f'Cheque issued {issue:%b} {issue.day}, {issue.year}', count=2)
        self.assertContains(page, f'Cleared {self.today:%b} {self.today.day}, {self.today.year}')
        self.assertEqual([g['trade_number'][-1] for g in groups if g['cancelled_offer']], ['A'])
        for trade, label in ((1, '13A'), (2, '13B')):
            self.office.post(reverse('listing_update', args=[file.pk]), {
                'action': 'reference', 'trade': trade, 'reference': label, 'number': 2,
            })
        self.assertEqual({g['trade_number'] for g in trust_account_report()['groups']}, {'13A', '13B'})
        self.assertEqual(trust_account_report(search='13B')['closing_total_cents'], 83000)

    def test_filtered_reports_export_only_the_selected_period_and_search(self):
        file = create_file(self.agent, '9 Sample Road', representation='seller')
        for day, payer in ((self.written, 'First deposit'), (self.today, 'Later deposit')):
            TrustDeposit.objects.create(file=file, amount_cents=10000, payer=payer, date_deposited=day,
                                        date_received=day, date_cleared=day)
        other = create_file(self.agent, '10 Excluded Road', representation='seller')
        TrustDeposit.objects.create(file=other, amount_cents=50000, date_deposited=self.written)
        for route, filters in (
            ('trust_account_report', dict(date_from=self.written, date_to=self.accepted)),
            ('trust_trial_balance', dict(as_of=self.accepted, include_zero='1')),
        ):
            url = reverse(route)
            params = dict(filters, q='Sample Road')
            fragment = self.office.get(url, params, HTTP_HX_REQUEST='true')
            self.assertContains(fragment, 'id="trust-exports"')
            self.assertContains(fragment, 'hx-swap-oob="true"')
            self.assertContains(fragment, 'q=Sample+Road')
            export = self.office.get(url, dict(params, export='csv'))
            self.assertContains(export, '9 Sample Road')
            self.assertNotContains(export, 'Excluded Road')
            self.assertNotContains(export, 'Later deposit')
            self.assertContains(export, '100.00')
        for invalid in ({'date_from': '2026-02-31'}, {'date_to': self.written, 'date_from': self.today}):
            url = reverse('trust_account_report')
            self.assertNotContains(self.office.get(url, invalid), 'export=csv')
            self.assertEqual(self.office.get(url, dict(invalid, export='csv')).status_code, 400)

    def test_non_cheque_uses_only_clearance_and_rejects_missing_date(self):
        self.assertIn('inputmode="decimal"', str(TrustPayoutForm()['amount']))
        self.assertNotIn('type="number"', str(TrustPayoutForm()['amount']))
        for method in ('direct_transfer', 'e_transfer'):
            data = dict(bank_dates='1', method=method, amount='45', paid_to='Recipient', reference='D1')
            self.assertIn('date_cleared', TrustPayoutForm(data).errors)
            form = TrustPayoutForm(dict(data, date_cleared=self.today, cheque_date=self.written))
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.cleaned_data['date_paid'], self.today)
            self.assertIsNone(form.cleaned_data['cheque_date'])

    def test_billing_professional_and_lawyer_status(self):
        file = create_file(self.agent, representation='seller', sale_price_cents=45000000, possession_date=self.today)
        url = file.get_absolute_url() + 'billing/edit/'
        data = {
            'buyer-commission_mode': '%', 'buyer-entered_value': '1.5',
            'seller-commission_mode': '%', 'seller-entered_value': '1.7',
            'buyer-outside_company': 'Professional Realty', 'buyer-outside_agent': 'Dan Lee James',
        }
        for _ in range(2):
            self.assertEqual(self.office.post(url, data).status_code, 302)
        link = FileContact.objects.get(role='opposite_brokerage', file=file)
        self.assertEqual((link.snapshot_first_name, link.snapshot_last_name), ('Dan Lee', 'James'))
        self.assertContains(self.office.get(url), 'Professional Realty')
        TrustBalancePayment.objects.create(file=file, amount_cents=63000, date_deposited=self.today,
                                           date_cleared=self.today, source_type='lawyer', received_from='Private Payee')
        page = self.client.get(reverse('agent_file_detail', args=[file.pk]))
        self.assertContains(page, 'Money received from the lawyer')
        self.assertContains(page, 'Possession complete')
        self.assertNotContains(page, 'Private Payee')
        params = {'file': file.pk, 'payment': '1'}
        poll = reverse('file_message_updates')
        status = self.client.get(poll, params).json()['payment']
        notice = self.client.get(poll).json()['notices']
        self.assertIn('Money received from the lawyer', notice)
        self.assertNotIn('Private Payee', notice)
        self.assertNotIn('630.00', notice)
        self.assertIn('Money received from the lawyer', status)
        self.assertIn('Waiting for the other brokerage', status)
        self.assertNotIn('Private Payee', status)
        self.assertNotIn('630.00', status)
        self.assertNotIn('payment', self.office.get(poll, params).json())
        other = Client()
        other.force_login(create_agent('other9@example.test').user)
        self.assertNotIn(file.address, other.get(poll).json()['notices'])
        self.assertEqual(other.get(poll, params).status_code, 404)

    def test_dual_payment_update_waits_for_clearance_without_outside_brokerage(self):
        file = create_file(self.agent, representation='dual', sale_price_cents=45000000)
        poll = reverse('file_message_updates')
        params = {'file': file.pk, 'payment': '1'}
        self.assertIn('Commission not yet received', self.client.get(poll, params).json()['payment'])
        TrustBalancePayment.objects.create(file=file, amount_cents=45000, date_deposited=self.today,
                                           source_type='lawyer', received_from='Private Payee')
        banner = self.client.get(poll, params).json()['payment']
        self.assertIn('Waiting for clearance.', banner)
        self.assertNotIn('other brokerage', banner)
        self.assertNotIn('Private Payee', banner)

    def test_contact_only_save_never_changes_commission_or_represented_side(self):
        file = create_file(self.agent, representation='seller', sale_price_cents=45000000)
        url = file.get_absolute_url() + 'billing/edit/'
        data = dict(contact_side='buyer')
        data.update({'buyer-outside_company': 'Demo Realty', 'buyer-outside_agent': 'Sam Test',
                     'buyer-entered_value': '4000', 'buyer-commission_mode': '$'})
        self.client.post(url, data)
        self.assertFalse(file.file_contacts.filter(role='opposite_brokerage').exists())
        self.assertEqual(self.office.post(url, dict(data, contact_side='seller')).status_code, 403)
        response = self.office.post(url, data)
        self.assertEqual(response.status_code, 200)
        from billing.models import BillingSide
        side = BillingSide.objects.get(file=file, side='buyer')
        self.assertIsNone(side.entered_value)
        self.assertEqual(side.brokerage_contact_id, response.json()['id'])
        file.refresh_from_db()
        self.assertIsNone(file.billing_pushed_on)

    def test_draft_and_numbered_receipts_can_share_a_journal_date(self):
        draft = self.draft()
        numbered = create_file(self.agent)
        for file in (draft, numbered):
            TrustDeposit.objects.create(file=file, amount_cents=10000, date_received=self.today,
                                        date_deposited=self.today, date_cleared=self.today)
        journal = receipts_journal(self.today, self.today)
        self.assertCountEqual([row['file_number'] for row in journal['rows']],
                              [f'Draft {draft.pk}', numbered.file_number])
        self.assertEqual(journal['total_cents'], 20000)

    def test_saved_payer_is_suggested_to_office_only(self):
        file = self.draft()
        TrustDeposit.objects.create(file=file, amount_cents=10000, date_received=self.today,
                                    date_deposited=self.today, date_cleared=self.today, payer='Demo Payer')
        page = self.office.get(file.get_absolute_url() + '?tab=trust&balance=add')
        self.assertContains(page, 'list="saved-trust-payers"')
        self.assertContains(page, '<option value="Demo Payer">')
        self.assertNotContains(self.client.get(reverse('agent_file_detail', args=[file.pk])), 'Demo Payer')
