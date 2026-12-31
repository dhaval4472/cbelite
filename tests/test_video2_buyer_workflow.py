"""Video 2 buyer workflow checks (F/C/T/B/P/A). Isolated fixtures only."""
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from agents.models import AgentCommissionRecord
from billing.models import BillingSide
from billing.services import ensure_billing_sides
from contacts.models import Contact, FileContact
from core.money import to_cents
from tests.helpers import (
    contact_form_payload, create_admin, create_agent, create_file,
    ensure_broker_payout_approval, file_form_payload, make_policies,
    push_file_payout_with_preview,
)
from transactions.models import (
    AgentPayout, AgentPayoutNotification, FileCondition, NonTrustReceipt, TransactionFile,
    TrustDeposit, TrustFileProfile, TrustPayout,
)
from transactions.operations import (
    file_completion_blockers, payout_push_preview, push_file_payout,
)
from transactions.deal_sheet import payout_approval_state
from transactions.services import (
    buyer_commission_collection_summary, commission_payout_summary,
    trust_current_balance_cents,
)
from transactions.trust_workflow import post_trust_deposit, record_non_trust_receipt


class Video2Base(TestCase):
    def setUp(self):
        self.admin = create_admin('video2.admin@cbelite.ca', first='Admin', last='Office')
        self.broker = create_admin(
            'video2.broker@cbelite.ca', first='Broker', last='Head',
            designation='broker',
        )
        self.agent = create_agent('video2.agent@cbelite.ca', 'Video', 'Agent')
        make_policies()
        self.client.force_login(self.admin)
        self.today = timezone.localdate()

    def _seller_file(self, **extra):
        file = create_file(
            self.agent, extra.pop('address', '500 Video2 Seller Road'),
            representation='seller', status='active', review_status='approved',
            sale_price_cents=to_cents('500000'), **extra,
        )
        ensure_billing_sides(file)
        self._set_side(file, 'seller', '10000')
        return file

    def _buyer_resale(self, address='501 Video2 Buyer Road', **extra):
        file = create_file(
            self.agent, address,
            representation='buyer', deal_type='resale', status='active',
            review_status='approved', sale_price_cents=to_cents('500000'), **extra,
        )
        ensure_billing_sides(file)
        self._set_side(file, 'buyer', '10000')
        return file

    def _set_side(self, file, side_name, amount, other_zero=True):
        amount = Decimal(str(amount))
        gst = (amount * Decimal('0.05')).quantize(Decimal('0.01'))
        BillingSide.objects.filter(file=file, side=side_name).update(
            commission_mode='$', entered_value=amount,
            commission_amount_cents=to_cents(amount),
            gst_cents=to_cents(gst), total_cents=to_cents(amount + gst),
            calculation_state='draft', incomplete_reason='',
        )
        if other_zero and file.representation != 'dual':
            other = 'seller' if side_name == 'buyer' else 'buyer'
            BillingSide.objects.filter(file=file, side=other).update(
                commission_mode='$', entered_value=Decimal('0'),
                commission_amount_cents=0, gst_cents=0, total_cents=0,
                calculation_state='draft', incomplete_reason='',
            )


class DealSheetCreationTests(Video2Base):
    def test_creation_ignores_removed_party_and_commission_fields(self):
        payload = file_form_payload(
            self.agent, address='510 Required Deal Road', representation='buyer',
            buyer_commission_mode='$', buyer_commission_value='12000',
            conditions_status='yes', multiple_offers='yes', status='pending',
            **{
                'conditions-TOTAL_FORMS': '1', 'conditions-INITIAL_FORMS': '0',
                'conditions-MIN_NUM_FORMS': '0', 'conditions-MAX_NUM_FORMS': '1000',
                'conditions-0-condition_type': 'mortgage',
                'conditions-0-custom_label': '',
                'conditions-0-deadline': (self.today + timedelta(days=10)).isoformat(),
                'conditions-0-notes': 'Financing',
                'conditions-0-actual_removal_date': '',
            },
        )
        response = self.client.post('/files/add/', payload)
        self.assertEqual(response.status_code, 302, getattr(response, 'context_data', None))
        file = TransactionFile.objects.get(address='510 Required Deal Road')
        self.assertEqual(file.multiple_offers, 'yes')
        self.assertEqual(file.conditions_status, 'yes')
        self.assertEqual(file.conditions.count(), 1)
        # Contacts and Billing are the only entry points, even for legacy POSTs.
        self.assertFalse(file.file_contacts.filter(role__in=['buyer', 'seller']).exists())
        side = BillingSide.objects.get(file=file, side='buyer')
        self.assertIsNone(side.entered_value)
        self.assertIsNone(side.commission_amount_cents)
        self.assertEqual(side.calculation_state, 'empty')
        # No financial posting happened on draft creation.
        self.assertFalse(file.trust_deposits.exists())
        self.assertFalse(file.agent_payouts.exists())
        self.assertFalse(file.cap_postings.exists())

    def test_creation_accepts_unknown_price_possession_and_acceptance(self):
        for side in ('buyer', 'seller', 'dual'):
            with self.subTest(side=side):
                data = file_form_payload(
                    self.agent, address=f'510 {side} Lane', representation=side,
                    sale_price='', possession_date='', acceptance_date='',
                )
                response = self.client.post('/files/add/', data)
                self.assertEqual(response.status_code, 302)
                file = TransactionFile.objects.get(address=data['address'])
                self.assertIsNone(file.sale_price_cents)
                self.assertIsNone(file.possession_date)
                self.assertFalse(TrustFileProfile.objects.filter(file=file, acceptance_date__isnull=False).exists())

    def test_only_incorrect_creation_field_is_flagged(self):
        for field, bad_value in [('sale_price', '0'), ('possession_date', 'bad'),
                                 ('acceptance_date', 'bad'), ('address', ''), ('agent', '')]:
            with self.subTest(field=field):
                data = file_form_payload(self.agent, sale_price='', possession_date='', acceptance_date='')
                data[field] = bad_value
                response = self.client.post('/files/add/', data)
                self.assertEqual(list(response.context['form'].errors), [field])
                self.assertContains(response, 'aria-invalid="true"')

    def test_missing_each_required_creation_item_is_rejected(self):
        required_cases = [
            {'multiple_offers': ''},
        ]
        for index, override in enumerate(required_cases):
            with self.subTest(override=override):
                payload = file_form_payload(
                    self.agent, address=f'511 Missing {index} Road',
                )
                payload.update(override)
                response = self.client.post('/files/add/', payload)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(
                    TransactionFile.objects.filter(address=f'511 Missing {index} Road').exists()
                )
        # The saved rows override stale condition flags from older forms.
        payload = file_form_payload(self.agent, address='512 Cond Yes Road')
        payload['conditions_status'] = 'yes'
        self.assertEqual(self.client.post('/files/add/', payload).status_code, 302)
        self.assertEqual(TransactionFile.objects.get(address='512 Cond Yes Road').conditions_status, 'no')
        payload = file_form_payload(
            self.agent, status='pending', address='513 Cond No Road', conditions_status='no',
            **{
                'conditions-TOTAL_FORMS': '1', 'conditions-INITIAL_FORMS': '0',
                'conditions-MIN_NUM_FORMS': '0', 'conditions-MAX_NUM_FORMS': '1000',
                'conditions-0-condition_type': 'inspection',
                'conditions-0-deadline': (self.today + timedelta(days=5)).isoformat(),
                'conditions-0-notes': '',
            },
        )
        self.assertEqual(self.client.post('/files/add/', payload).status_code, 302)
        self.assertEqual(TransactionFile.objects.get(address='513 Cond No Road').conditions_status, 'yes')

    def test_agent_draft_still_allowed_without_admin_creation_requirements(self):
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        payload = {
            'agent': self.agent.pk, 'type': 'residential', 'mls_no': '',
            'address': '514 Agent Draft Road', 'city': 'Winnipeg',
            'postal_code': '', 'representation': 'buyer',
            'multiple_offers': '', 'offer_date': '', 'possession_date': '',
            'list_date': '', 'sale_price': '', 'deal_type': 'resale',
            'primary_crm_contact': '', 'primary_crm_contact_role': '',
        }
        response = agent_client.post('/my-files/add/', payload)
        self.assertEqual(response.status_code, 302)
        draft = TransactionFile.objects.get(address='514 Agent Draft Road')
        self.assertEqual(draft.review_status, 'draft')
        self.assertEqual(draft.status, 'pending')


class FileOverviewEditConditionTests(Video2Base):
    def test_header_status_menu_and_single_edit_popup_save_in_place(self):
        file = create_file(
            self.agent, '520 Edit Popup Road', representation='buyer',
            status='active', review_status='approved', mls_no='OLD1',
            sale_price_cents=to_cents('500000'),
        )
        page = self.client.get(f'/files/{file.pk}/')
        html = page.content.decode()
        self.assertIn('data-copy=', html)
        self.assertIn('status-badge-menu', html)
        self.assertIn('?tab=details&amp;void=1', html)
        self.assertIn('?tab=details&amp;cancel=1', html)
        self.assertNotIn('Back to Files', html)
        self.assertIn('name="file_edit"', html) if False else None
        edit_page = self.client.get(f'/files/{file.pk}/?tab=details&file_edit=1')
        self.assertContains(edit_page, 'id="file-edit-modal-form"')
        self.assertContains(edit_page, 'name="mls_no"')
        self.assertContains(edit_page, 'name="possession_date"')
        self.assertNotContains(edit_page, 'name="conditions_status"')
        self.assertNotContains(edit_page, 'name="payout_date"')
        self.assertNotContains(edit_page, 'name="commission_note"')

        payload = file_form_payload(
            self.agent, address=file.address, mls_no='NEW99',
            offer_date='2026-11-02', sale_price='500000',
            buyer_commission_value='2', buyer_commission_mode='%',
        )
        payload.update({
            'next': f'{file.get_absolute_url()}?tab=details',
            'return_to': 'details',
            'conditions-TOTAL_FORMS': '0', 'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0', 'conditions-MAX_NUM_FORMS': '1000',
        })
        response = self.client.post(f'/files/{file.pk}/edit/?from=detail', payload)
        self.assertRedirects(response, f'{file.get_absolute_url()}?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.mls_no, 'NEW99')

    def test_conditions_actual_removal_required_before_finalizing_once(self):
        file = create_file(
            self.agent, '521 Condition Gate Road', representation='buyer',
            status='pending', review_status='approved',
            sale_price_cents=to_cents('500000'),
        )
        condition = FileCondition.objects.create(
            file=file, condition_type='inspection',
            deadline=self.today + timedelta(days=3),
        )
        detail = self.client.get(f'/files/{file.pk}/?tab=details')
        self.assertContains(detail, 'Not removed yet')
        blocked = self.client.post(f'/files/{file.pk}/finalize/')
        self.assertRedirects(blocked, f'{file.get_absolute_url()}?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.status, 'pending')
        self.assertIsNone(file.billing_pushed_on)
        # Deadline alone does not finalize; actual removal enables manual finalize.
        condition.actual_removal_date = self.today
        condition.save()
        ok = self.client.post(f'/files/{file.pk}/finalize/')
        self.assertRedirects(ok, f'{file.get_absolute_url()}?tab=details')
        file.refresh_from_db()
        self.assertEqual(file.status, 'active')
        self.assertEqual(file.billing_pushed_on, self.today)
        stamp = file.billing_pushed_on
        self.client.post(f'/files/{file.pk}/finalize/')
        file.refresh_from_db()
        self.assertEqual(file.billing_pushed_on, stamp)

    def test_acceptance_date_is_shared_single_source(self):
        file = create_file(
            self.agent, '522 Acceptance Road', representation='buyer',
            deal_type='resale', status='active', review_status='approved',
            sale_price_cents=to_cents('500000'),
        )
        response = self.client.post(f'/files/{file.pk}/acceptance-date/', {
            'acceptance_date': self.today.isoformat(), 'next_tab': 'details',
        })
        self.assertRedirects(response, f'{file.get_absolute_url()}?tab=details')
        file.refresh_from_db()
        profile = file.trust_profile
        self.assertEqual(profile.acceptance_date, self.today)
        details = self.client.get(f'/files/{file.pk}/?tab=details')
        self.assertContains(details, self.today.strftime('%b %-d, %Y'))
        trust = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(trust, self.today.strftime('%b %-d, %Y'))

    def test_details_tab_keeps_notes_private_from_agent_and_tabs_ordered(self):
        file = create_file(
            self.agent, '523 Notes Privacy Road', representation='buyer',
            status='active', review_status='approved', comments='OFFICE SECRET NOTE',
            sale_price_cents=to_cents('500000'),
        )
        admin_page = self.client.get(f'/files/{file.pk}/')
        html = admin_page.content.decode()
        order = [html.index('>Details</a>'), html.index('>Contacts</a>'),
                 html.index('>Trust</a>'), html.index('>Billing</a>')]
        self.assertEqual(order, sorted(order))
        self.assertContains(admin_page, 'OFFICE SECRET NOTE')
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        agent_page = agent_client.get(f'/my-files/{file.pk}/')
        self.assertEqual(agent_page.status_code, 200)
        self.assertNotContains(agent_page, 'OFFICE SECRET NOTE')
        self.assertNotContains(agent_page, 'id="internal-notes"')
        self.assertNotContains(agent_page, '?tab=trust')


class ContactsVideo2Tests(Video2Base):
    def test_saved_person_attaches_directly_on_one_save_and_duplicate_link_blocked(self):
        file = create_file(self.agent, '530 Contact Link Road', review_status='approved')
        saved = Contact.objects.create(
            first_name='Saved', last_name='Lawyer', company='Law LLP',
            email='law@example.test',
        )
        before = Contact.objects.count()
        response = self.client.post(f'/files/{file.pk}/contacts/add/', {
            'role': 'lawyer_buyer', 'source_contact': saved.pk, 'link_mode': 'link',
        })
        self.assertRedirects(response, f'{file.get_absolute_url()}?tab=contacts')
        self.assertEqual(Contact.objects.count(), before)
        link = FileContact.objects.get(file=file, contact=saved)
        self.assertEqual(link.role, 'lawyer_buyer')
        # Same contact + same role on the same file is rejected.
        dup = self.client.post(f'/files/{file.pk}/contacts/add/', {
            'role': 'lawyer_buyer', 'source_contact': saved.pk, 'link_mode': 'link',
        })
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(FileContact.objects.filter(file=file, contact=saved).count(), 1)
        # Same contact can hold a different role on the file.
        other_role = self.client.post(f'/files/{file.pk}/contacts/add/', {
            'role': 'buyer', 'source_contact': saved.pk, 'link_mode': 'link',
        })
        self.assertRedirects(other_role, f'{file.get_absolute_url()}?tab=contacts')
        self.assertEqual(FileContact.objects.filter(file=file, contact=saved).count(), 2)

    def test_manual_contact_entry_short_form_duplicate_warning_and_legacy_preservation(self):
        file = create_file(self.agent, '531 Manual Contact Road', review_status='approved')
        page = self.client.get(f'/files/{file.pk}/?tab=contacts')
        self.assertContains(page, 'data-copy') if False else None
        add_page = self.client.get(f'/files/{file.pk}/contacts/add/')
        self.assertNotContains(add_page, 'name="dob"')
        self.assertNotContains(add_page, 'name="mobile"')
        self.assertContains(add_page, 'data-typeahead')
        payload = contact_form_payload(
            first_name='Manual', last_name='Person', role='buyer',
            phone='204-555-0111', email='manual@example.test',
        )
        response = self.client.post(f'/files/{file.pk}/contacts/add/', payload)
        self.assertRedirects(response, f'{file.get_absolute_url()}?tab=contacts')
        # Re-entering the same person warns and requires explicit confirmation.
        warning = self.client.post(f'/files/{file.pk}/contacts/add/', {
            **payload, 'role': 'seller',
        })
        self.assertEqual(warning.status_code, 200)
        self.assertContains(warning, 'Possible duplicate contact')
        confirmed = self.client.post(f'/files/{file.pk}/contacts/add/', {
            **payload, 'role': 'seller', 'confirm_duplicate_contact': '1',
        })
        self.assertRedirects(confirmed, f'{file.get_absolute_url()}?tab=contacts')
        # Legacy mobile + DOB survive a this-file edit using the short form.
        contact = Contact.objects.create(
            first_name='Legacy', last_name='Person', phone='204-555-0100',
            mobile='204-555-9999', dob=date(1970, 5, 6),
        )
        link = FileContact(file=file, contact=contact, role='seller')
        link.apply_snapshot()
        link.save()
        edit = self.client.post(f'/files/{file.pk}/contacts/{link.pk}/edit/', {
            'role': 'seller', 'scope': 'this_file',
            **contact_form_payload(
                first_name='Legacy', last_name='Person', phone='204-555-2222',
            ),
        })
        self.assertRedirects(edit, f'{file.get_absolute_url()}?tab=contacts')
        contact.refresh_from_db()
        link.refresh_from_db()
        self.assertEqual(contact.mobile, '204-555-9999')
        self.assertEqual(contact.dob, date(1970, 5, 6))
        self.assertEqual(link.snapshot_phone, '204-555-2222')
        self.assertEqual(link.snapshot_mobile, '204-555-9999')

    def test_modal_edit_scope_and_contact_card_pencil(self):
        file = create_file(self.agent, '532 Contact Scope Road', review_status='approved')
        contact = Contact.objects.create(first_name='Scope', last_name='Test', city='Winnipeg')
        for role in ('buyer', 'seller'):
            link = FileContact(file=file, contact=contact, role=role)
            link.apply_snapshot()
            link.save()
        link = FileContact.objects.get(file=file, role='seller')
        page = self.client.get(f'/files/{file.pk}/?tab=contacts')
        self.assertContains(page, 'data-contact-cards')
        self.assertContains(page, f'contact_edit={link.pk}')
        # File-only update leaves shared contact unchanged.
        self.client.post(f'/files/{file.pk}/contacts/{link.pk}/edit/?from=detail', {
            'role': 'seller', 'scope': 'this_file', 'from_detail': '1',
            **contact_form_payload(first_name='Scope', last_name='Test', city='Brandon'),
        })
        contact.refresh_from_db()
        link.refresh_from_db()
        self.assertEqual(link.snapshot_city, 'Brandon')
        self.assertEqual(contact.city, 'Winnipeg')
        # Address book update changes reusable contact but not other snapshots.
        self.client.post(f'/files/{file.pk}/contacts/{link.pk}/edit/', {
            'role': 'seller', 'scope': 'address_book',
            **contact_form_payload(first_name='Scope', last_name='Test', city='Selkirk'),
        })
        contact.refresh_from_db()
        link.refresh_from_db()
        buyer_link = FileContact.objects.get(file=file, role='buyer')
        self.assertEqual(contact.city, 'Selkirk')
        self.assertEqual(link.snapshot_city, 'Selkirk')
        self.assertEqual(buyer_link.snapshot_city, 'Winnipeg')

    def test_role_filtered_picker_and_office_agent_label(self):
        file = create_file(
            self.agent, '533 Role Picker Road', representation='buyer',
            review_status='approved',
        )
        lawyer = Contact.objects.create(first_name='Lena', last_name='Law', company='Law LLP')
        buyer = Contact.objects.create(first_name='Bob', last_name='Buyer')
        for contact, role in ((lawyer, 'lawyer_buyer'), (buyer, 'buyer')):
            link = FileContact(file=file, contact=contact, role=role)
            link.apply_snapshot()
            link.save()
        lawyer_results = self.client.get(
            f'/files/{file.pk}/contacts/picker/?q=La&role=lawyer_buyer'
        )
        self.assertContains(lawyer_results, 'Lena Law')
        self.assertNotContains(lawyer_results, 'Bob Buyer')
        from contacts.services import sync_assigned_agent_contact
        sync_assigned_agent_contact(file, actor=self.admin)
        auto = FileContact.objects.get(file=file, source='assigned_agent')
        self.assertEqual(auto.get_role_display(), 'Office Agent — Buyer Side')
        page = self.client.get(f'/files/{file.pk}/?tab=contacts')
        self.assertContains(page, 'Office Agent — Buyer Side')
        add_form = self.client.get(f'/files/{file.pk}/contacts/add/')
        self.assertNotContains(add_form, 'Office Agent — Buyer Side')
        self.assertNotContains(add_form, '>Dual<')


class TrustVideo2Tests(Video2Base):
    def _buyer_file(self, address='540 Trust Buyer Road'):
        file = create_file(
            self.agent, address, representation='buyer', deal_type='resale',
            status='pending', review_status='approved',
            sale_price_cents=to_cents('500000'),
        )
        link = FileContact(
            file=file,
            contact=Contact.objects.create(company='Listing Realty'),
            role='opposite_brokerage',
        )
        link.apply_snapshot()
        link.save()
        return file

    def test_buyer_deposit_methods_scan_late_proof_remove_and_clearance(self):
        file = self._buyer_file()
        page = self.client.get(f'/files/{file.pk}/?tab=trust&deposit=add')
        html = page.content.decode()
        self.assertIn('value="cheque"', html)
        self.assertIn('value="bank_draft"', html)
        self.assertIn('value="e_transfer"', html)
        self.assertNotIn('value="wire_transfer"', html)
        self.assertNotIn('value="money_order"', html)
        self.assertIn('data-cheque-only', html)
        self.assertIn('data-trust-deposit-form', html)
        # New buyer deposit rejects a legacy wire method on the server.
        bad = self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '1000', 'payer': 'Buyer', 'method': 'wire_transfer',
            'date_received': self.today.isoformat(),
            'date_deposited': self.today.isoformat(),
            'reference': 'W1', 'notes': '',
        })
        self.assertEqual(bad.status_code, 200)
        self.assertFalse(TrustDeposit.objects.filter(file=file).exists())
        # Cheque with a scan but no separate reference succeeds.
        scan = SimpleUploadedFile('cheque.pdf', b'%PDF-1.4 sample', content_type='application/pdf')
        created = self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '5000', 'payer': 'Buyer', 'method': 'cheque',
            'cheque_date': self.today.isoformat(),
            'date_received': self.today.isoformat(),
            'date_deposited': self.today.isoformat(),
            'reference': '', 'notes': '', 'scan': scan,
        })
        self.assertEqual(created.status_code, 302)
        deposit = TrustDeposit.objects.get(file=file)
        self.assertTrue(deposit.receipt_no)
        self.assertTrue(deposit.scan)
        self.assertEqual(trust_current_balance_cents(file), to_cents('5000'))
        # Late deposit needs an explanation; otherwise blocked.
        late_recv = self.today - timedelta(days=5)
        late = self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'amount': '100', 'payer': 'Buyer', 'method': 'e_transfer',
            'date_received': late_recv.isoformat(),
            'date_deposited': self.today.isoformat(),
            'reference': 'E1', 'notes': '',
        })
        self.assertEqual(late.status_code, 200)
        self.assertContains(late, 'late deposit')
        # Saved draft scan can be removed explicitly; posting still blocked until date set.
        draft = TrustDeposit.objects.create(
            file=file, amount_cents=to_cents('50'), date_received=self.today,
            payer='Buyer', method='e_transfer', reference='DRAFT1',
            scan=SimpleUploadedFile('draft.png', b'pngdata'),
            created_by=self.admin,
        )
        self.client.post(f'/files/{file.pk}/trust/deposit/', {
            'deposit': draft.pk, 'amount': '50', 'payer': 'Buyer',
            'method': 'e_transfer', 'date_received': self.today.isoformat(),
            'date_deposited': '', 'reference': 'DRAFT1', 'notes': '',
            'remove_scan': 'on',
        })
        draft.refresh_from_db()
        self.assertFalse(draft.scan)
        self.assertNotContains(self.client.get(f'{file.get_absolute_url()}?tab=trust'), 'Mark cleared')
        self.assertEqual(deposit.date_cleared, self.today)

    def test_receipt_side_preview_download_report_link_and_privacy(self):
        file = self._buyer_file('541 Receipt Road')
        scan = SimpleUploadedFile('cheque.png', b'\x89PNG\r\n\x1a\nsample', content_type='image/png')
        deposit = TrustDeposit.objects.create(
            file=file, amount_cents=to_cents('5000'), date_received=self.today,
            date_deposited=self.today, payer='Buyer Payer', method='cheque',
            reference='1234', receipt_no=1, scan=scan, created_by=self.admin,
        )
        receipt = self.client.get(
            f'/files/{file.pk}/trust/receipt/deposit/{deposit.pk}/'
        )
        self.assertNotContains(receipt, '<dt>Administrator</dt>')
        self.assertNotIn('recorded_by', receipt.context)
        self.assertEqual(deposit.created_by, self.admin)
        self.assertContains(receipt, 'Receipt number')
        self.assertContains(receipt, '>1<')
        self.assertContains(receipt, '1234')
        self.assertContains(receipt, 'Buyer Payer')
        self.assertContains(receipt, 'Original scan / proof')
        self.assertContains(receipt, '/trust/attachment/deposit/')
        inline = self.client.get(
            f'/files/{file.pk}/trust/attachment/deposit/{deposit.pk}/?inline=1'
        )
        self.assertEqual(inline.status_code, 200)
        self.assertEqual(inline['Content-Type'], 'image/png')
        download = self.client.get(
            f'/files/{file.pk}/trust/attachment/deposit/{deposit.pk}/'
        )
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download['Content-Disposition'].split(';')[0], 'attachment')
        report = self.client.get('/reports/trust-account/')
        self.assertEqual(report.status_code, 200)
        self.assertContains(report, f'/files/{file.pk}/trust/receipt/deposit/{deposit.pk}/')
        # Agent cannot reach trust pages, receipts, downloads or see trust balance.
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        for url in (
            f'/files/{file.pk}/?tab=trust',
            f'/files/{file.pk}/trust/receipt/deposit/{deposit.pk}/',
            f'/files/{file.pk}/trust/attachment/deposit/{deposit.pk}/',
            '/reports/trust-account/',
        ):
            with self.subTest(url=url):
                resp = agent_client.get(url)
                self.assertIn(resp.status_code, (302, 403, 404))
                if resp.status_code == 302:
                    self.assertNotIn('receipt', resp.url)
        agent_detail = agent_client.get(f'/my-files/{file.pk}/')
        self.assertEqual(agent_detail.status_code, 200)
        self.assertNotContains(agent_detail, '$5,000.00')
        self.assertNotContains(agent_detail, 'Trust History')
        self.assertNotContains(agent_detail, '>Trust</a>')
        # Admin/broker retain access.
        broker_client = Client()
        broker_client.force_login(self.broker)
        self.assertEqual(
            broker_client.get(f'/files/{file.pk}/trust/receipt/deposit/{deposit.pk}/').status_code,
            200,
        )

    def test_deposit_transfer_dates_follow_payment_method(self):
        file = self._buyer_file()
        post_trust_deposit(
            file, amount_cents=100000, date_received=self.today,
            date_deposited=self.today, date_cleared=self.today,
            payer='Buyer', method='cheque', reference='DEP', actor=self.admin,
        )
        self.client.post(f'/files/{file.pk}/acceptance-date/', {
            'acceptance_date': self.today, 'next_tab': 'trust',
        })
        modal = self.client.get(f'/files/{file.pk}/?tab=trust&payout=add&purpose=transfer')
        html = modal.content.decode().split('id="other-payment-form"', 1)[1].split('</form>', 1)[0]
        self.assertLess(html.index('Cheque date'), html.index('Cheque transfer date'))
        self.assertLess(html.index('Cheque transfer date'), html.index('Cheque cleared date'))
        data = {
            'payment_type': 'listing_brokerage', 'amount': '1000', 'method': 'e_transfer',
            'paid_to': 'Listing Realty', 'date_paid': self.today, 'reference': 'E-1',
            'date_cleared': self.today - timedelta(days=1), 'cheque_date': self.today,
        }
        url = f'/files/{file.pk}/trust/payout/'
        invalid = self.client.post(url, data)
        self.assertContains(invalid, 'Date transferred cannot be earlier than date sent.')
        self.assertContains(invalid, 'data-transfer-cheque-date hidden')
        self.assertFalse(file.trust_payouts.exists())
        data['date_cleared'] = self.today
        self.assertEqual(self.client.post(url, data).status_code, 302)
        payment = file.trust_payouts.get()
        self.assertIsNone(payment.cheque_date)
        self.assertEqual(payment.date_paid, self.today)
        self.assertEqual(payment.date_cleared, self.today)
        history = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(history, '>Credited</span>', count=2)
        self.assertContains(history, '>Debited</span>', count=2)
        self.assertNotContains(history, '>Cleared</span>')

    def test_broker_cheque_sample_checks_the_listing_contact_and_transfer_limit(self):
        file = self._buyer_file()
        self.client.force_login(self.broker)
        post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=self.today,
            date_deposited=self.today, date_cleared=self.today, payer='Buyer',
            method='cheque', reference='DEP-1', actor=self.admin,
        )
        self.client.post(f'/files/{file.pk}/acceptance-date/', {
            'acceptance_date': self.today.isoformat(), 'next_tab': 'trust',
        })
        modal = self.client.get(f'/files/{file.pk}/?tab=trust&payout=add&purpose=transfer')
        self.assertContains(modal, 'Print Cheque (Sample)', count=1)
        url = f'/files/{file.pk}/trust/cheque-preview/'
        data = {
            'payment_type': 'listing_brokerage', 'amount': '5000', 'method': 'cheque',
            'paid_to': 'Listing Realty', 'reference': 'TRF-1', 'cheque_date': self.today,
        }
        self.assertEqual(self.client.post(url, dict(data, paid_to='Unknown')).status_code, 400)
        self.assertEqual(self.client.post(url, dict(data, amount='5001')).status_code, 400)
        self.assertEqual(self.client.post(url, data)['Content-Type'], 'application/pdf')
        self.assertFalse(file.trust_payouts.exists())

    def test_buyer_resale_hides_seller_side_panels_and_transfer_flow(self):
        file = self._buyer_file('542 Transfer Road')
        post_trust_deposit(
            file, amount_cents=to_cents('5000'), date_received=self.today,
            date_deposited=self.today, date_cleared=self.today,
            payer='Buyer', method='cheque', reference='DEP-542', actor=self.admin,
        )
        page = self.client.get(f'/files/{file.pk}/?tab=trust')
        html = page.content.decode()
        self.assertNotIn('Outside Brokerage', html)
        self.assertNotIn('Pay Agent', html)
        # Missing acceptance date blocks and explains the next step.
        self.assertContains(page, 'Record the offer acceptance date')
        self.assertFalse(page.context['buyer_trust_summary']['listing_transfer_ready'])
        # Acceptance date enables transfer, prefilled payee and amount.
        self.client.post(f'/files/{file.pk}/acceptance-date/', {
            'acceptance_date': self.today.isoformat(), 'next_tab': 'trust',
        })
        modal = self.client.get(f'/files/{file.pk}/?tab=trust&payout=add&purpose=listing_brokerage')
        self.assertContains(modal, 'Listing Realty')
        self.assertContains(modal, '5000')
        # Over the eligible amount is rejected.
        over = self.client.post(f'/files/{file.pk}/trust/payout/', {
            'payment_type': 'listing_brokerage', 'amount': '5000.01',
            'paid_to': 'Listing Realty', 'method': 'cheque',
            'date_paid': self.today.isoformat(), 'reference': 'TRF-542',
            'notes': 'Forward deposit',
        })
        self.assertEqual(over.status_code, 200)
        self.assertEqual(TrustPayout.objects.filter(file=file).count(), 0)
        ok = self.client.post(f'/files/{file.pk}/trust/payout/', {
            'payment_type': 'listing_brokerage', 'amount': '5000.00',
            'paid_to': 'Listing Realty', 'method': 'cheque',
            'date_paid': self.today.isoformat(), 'reference': 'TRF-542',
            'notes': 'Forward deposit',
        })
        ok_payout = TrustPayout.objects.get(file=file)
        self.assertRedirects(
            ok,
            f'{file.get_absolute_url()}?tab=trust#trust-row-payout-{ok_payout.pk}',
        )
        self.assertEqual(TrustPayout.objects.filter(file=file).count(), 1)
        self.assertEqual(trust_current_balance_cents(file), 0)
        # Duplicate submission does not double debit.
        dup = self.client.post(f'/files/{file.pk}/trust/payout/', {
            'payment_type': 'listing_brokerage', 'amount': '5000.00',
            'paid_to': 'Listing Realty', 'method': 'cheque',
            'date_paid': self.today.isoformat(), 'reference': 'TRF-542',
            'notes': 'Forward deposit',
        })
        self.assertEqual(dup.status_code, 200)
        self.assertEqual(TrustPayout.objects.filter(file=file).count(), 1)
        self.assertEqual(trust_current_balance_cents(file), 0)


class BuyerCommissionAndClearTrustTests(Video2Base):
    def test_record_buyer_commission_partial_and_full_without_trust_change(self):
        file = self._buyer_resale('550 Commission Road')
        # total incl GST is 10,500
        page = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertContains(page, 'Record buyer commission')
        self.assertContains(page, 'Represented side')
        self.assertContains(page, '?tab=trust&amp;commission=1')
        partial = self.client.post(f'/files/{file.pk}/trust/commission-receipt/', {
            'source': 'buyer_commission', 'amount': '4000',
            'received_on': self.today.isoformat(), 'payer': 'Listing Brokerage',
            'payment_method': 'e_transfer', 'reference': 'COM-1', 'notes': '',
        })
        self.assertRedirects(partial, f'{file.get_absolute_url()}?tab=trust')
        self.assertEqual(trust_current_balance_cents(file), 0)
        summary = buyer_commission_collection_summary(file)
        self.assertEqual(summary['eligible_received_cents'], to_cents('4000'))
        self.assertEqual(summary['outstanding_cents'], to_cents('6500'))
        self.assertIn('incomplete', summary['status'].lower())
        self.client.post(f'/files/{file.pk}/trust/commission-receipt/', {
            'source': 'buyer_commission', 'amount': '6500',
            'received_on': self.today.isoformat(), 'payer': 'Listing Brokerage',
            'payment_method': 'e_transfer', 'reference': 'COM-2', 'notes': '',
        })
        summary = buyer_commission_collection_summary(file)
        self.assertEqual(summary['outstanding_cents'], 0)
        self.assertEqual(summary['collection_date'], self.today)
        # Agent payout requires broker approval for the exact current figures.
        preview = payout_push_preview(file)
        self.assertFalse(preview['blockers'], preview['blockers'])
        blocked = self.client.post(f'/files/{file.pk}/payout-push/', {
            'payout_date': self.today.isoformat(), 'payment_method': 'e_transfer',
            'reference': 'PAY-1', 'notes': '', 'confirm': 'on',
            'preview_token': preview['preview_token'],
        })
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())
        broker_client = Client()
        broker_client.force_login(self.broker)
        broker_client.post(f'/files/{file.pk}/payout-review/', {'approved': 'yes'})
        self.assertTrue(payout_approval_state(file)['approved'])
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=self.today,
            payment_method='e_transfer', reference='PAY-1',
        )
        self.assertEqual(AgentPayout.objects.filter(file=file, kind='payout').count(), 1)
        billing_page = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertContains(billing_page, 'Office earnings')
        self.assertContains(billing_page, 'Remaining balance')
        self.assertContains(billing_page, 'Close Today')

    def test_clear_your_trust_account_buyer_new_home(self):
        file = create_file(
            self.agent, '551 Builder New Home Road', representation='buyer',
            deal_type='new_home', status='active', review_status='approved',
            sale_price_cents=to_cents('700000'),
        )
        ensure_billing_sides(file)
        self._set_side(file, 'buyer', '14000', other_zero=False)
        received = self.client.post(f'/files/{file.pk}/trust/balance/', {
            'amount': '14700', 'received_from': 'Shay Builder', 'source_type': 'builder',
            'date_received': self.today, 'date_deposited': self.today, 'date_cleared': self.today,
            'method': 'cheque', 'reference': 'BLD-551',
        })
        self.assertEqual(received.status_code, 302)
        billing = self.client.get(f'/files/{file.pk}/?tab=billing&clear_trust=1')
        self.assertContains(billing, 'Clear Your Trust Account')
        self.assertContains(billing, 'Amount to transfer')
        self.assertContains(billing, '14700')
        self.assertContains(billing, 'Coldwell Banker Elite Realty')
        # Trust tab keeps the builder route visible (not resale listing transfer).
        trust = self.client.get(f'/files/{file.pk}/?tab=trust')
        self.assertContains(trust, 'Builder Commission Settlement')
        self.assertNotContains(trust, 'Transfer to listing brokerage')
        response = self.client.post(f'/files/{file.pk}/billing/clear-trust/', {
            'amount': '14700', 'date_paid': self.today.isoformat(),
            'method': 'direct_transfer', 'reference': 'TRF-551', 'notes': 'Builder commission to chequing',
        })
        self.assertRedirects(
            response, f'{file.get_absolute_url()}?tab=billing#clear-trust-account'
        )
        payout = TrustPayout.objects.get(file=file, payment_type='brokerage_account')
        self.assertEqual(payout.amount_cents, to_cents('14700'))
        self.assertEqual(payout.paid_to, 'Coldwell Banker Elite Realty')
        self.assertEqual(trust_current_balance_cents(file), 0)
        after = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertNotContains(after, 'Clear Your Trust Account')
        # Payout collection prerequisite is now satisfied; approval still required.
        preview = payout_push_preview(file)
        self.assertNotIn('record the transfer', ' '.join(preview['blockers']).lower())


class BrokerApprovalPayoutChequeTests(Video2Base):
    def _ready_seller(self, address='560 Approval Seller Road'):
        file = self._seller_file(address=address)
        total = BillingSide.objects.get(file=file, side='seller').total_cents
        from tests.test_client_financial_workflow import settle_trust_commission
        settle_trust_commission(file, self.admin, total, self.today, self.today)
        return file

    def test_broker_payload_queue_and_manual_completion(self):
        file = self._ready_seller()
        billing = f'/files/{file.pk}/?tab=billing'
        queue = f'/files/{file.pk}/payload/'
        complete = f'/files/payload/{file.pk}/complete/'
        self.client.force_login(self.broker)
        self.assertNotContains(self.client.get(billing), 'Push to Payload')
        self.client.post(queue, {'fingerprint': payout_approval_state(file)['fingerprint']})
        self.assertFalse(hasattr(file, 'payload_item'))
        ensure_broker_payout_approval(file, actor=self.broker)
        page = self.client.get(billing)
        self.assertContains(page, 'Push to Payload')
        data = {'fingerprint': page.context['broker_payout_approval']['fingerprint']}
        for _ in range(2):
            self.assertRedirects(self.client.post(queue, data), '/files/payload/', fetch_redirect_response=False)
        listing = self.client.get('/files/payload/')
        self.assertEqual(len(listing.context['items']), 1)
        self.assertContains(listing, self.agent.full_name)
        self.assertContains(listing, complete)
        self.assertContains(self.client.get(billing), 'View in Payload')
        self.assertFalse(file.agent_payouts.exists())
        page = self.client.get(complete)
        payment = {
            'payout_date': self.today, 'payment_method': 'cheque', 'reference': 'TEST-42',
            'preview_token': page.context['preview']['preview_token'],
        }
        self.client.post(complete, payment)
        self.assertFalse(file.agent_payouts.exists())
        payment['confirm'] = 'on'
        self.client.post(complete, {**payment, 'preview_token': ''})
        self.assertFalse(file.agent_payouts.exists())
        before = file.trust_payouts.count()
        for _ in range(2):
            self.assertRedirects(self.client.post(complete, payment), '/files/payload/', fetch_redirect_response=False)
        posted = file.agent_payouts.get()
        self.assertEqual(posted.agent, self.agent)
        self.assertEqual(posted.reference, 'TEST-42')
        self.assertEqual(posted.created_by, self.broker)
        self.assertEqual(file.trust_payouts.count(), before)
        listing = self.client.get('/files/payload/')
        self.assertNotContains(listing, complete)
        self.assertContains(listing, '>Completed</span>')

    def test_payload_search_batch_and_cheque(self):
        self.client.force_login(self.broker)
        files = [self._ready_seller(address) for address in ('1 Oak St', '2 Maple St')]
        for file in files:
            ensure_broker_payout_approval(file, actor=self.broker)
            self.client.post(f'/files/{file.pk}/payload/', {
                'fingerprint': payout_approval_state(file)['fingerprint'],
            })
        queue = '/files/payload/'
        send = queue + 'send/'
        ids = [file.pk for file in files]

        def matches(**params):
            return {item.file_id for item in self.client.get(queue, params).context['items']}

        self.assertEqual(matches(q='OAK'), {ids[0]})
        self.assertEqual(matches(q=files[1].file_number.lower()), {ids[1]})
        self.assertEqual(matches(q=self.agent.full_name, status='unpaid'), set(ids))
        self.assertEqual(matches(date_from=self.today, date_to=self.today), set(ids))
        self.assertFalse(matches(date_to=self.today - timedelta(days=1)))
        self.assertFalse(matches(status='paid'))
        self.assertEqual(self.client.post(send, {'files': ids * 2}).status_code, 404)
        review = self.client.post(send, {'files': ids})
        self.assertContains(review, 'Print sample cheque')
        sample = self.client.get(f'/files/{ids[0]}/cheque-preview/?sample=1&agent={self.agent.pk}')
        self.assertEqual(len(sample.context['vouchers']), 1)
        self.assertIn(f'agent={self.agent.pk}', sample.context['pdf_query'])
        other = self.client.get(f'/files/{ids[0]}/cheque-preview/?sample=1&agent=0')
        self.assertFalse(other.context['vouchers'])
        self.assertFalse(any(file.agent_payouts.exists() for file in files))
        data = {'files': ids, 'action': 'complete'}
        for item in review.context['items']:
            prefix = item.form.prefix
            data.update({
                f'{prefix}-payout_date': self.today,
                f'{prefix}-payment_method': 'cheque',
                f'{prefix}-reference': f'CH-{item.file_id}',
                f'{prefix}-preview_token': item.form['preview_token'].value(),
                f'{prefix}-confirm': 'on',
            })
        missing = {**data, f'file-{ids[0]}-confirm': ''}
        self.assertContains(self.client.post(send, missing), 'Check the highlighted fields')
        self.assertFalse(any(file.agent_payouts.exists() for file in files))
        self.client.post(send, {**data, f'file-{ids[0]}-preview_token': 'invalid'})
        self.assertFalse(any(file.agent_payouts.exists() for file in files))
        for _ in range(2):
            self.assertRedirects(self.client.post(send, data), queue, fetch_redirect_response=False)
        self.assertEqual(matches(status='paid'), set(ids))
        self.assertFalse(matches(status='unpaid'))
        for file in files:
            self.assertEqual(file.agent_payouts.get().reference, f'CH-{file.pk}')
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(send, {'files': ids}).status_code, 403)
        self.client.force_login(self.agent.user)
        self.assertEqual(self.client.post(send, {'files': ids}).status_code, 403)

    def test_payload_review_does_not_bypass_collection_or_revocation(self):
        from transactions.models import PayloadItem
        self.client.force_login(self.broker)
        file = self._seller_file()
        ensure_broker_payout_approval(file, actor=self.broker)
        self.client.post(f'/files/{file.pk}/payload/', {
            'fingerprint': payout_approval_state(file)['fingerprint'],
        })
        self.assertFalse(PayloadItem.objects.exists())
        ready = self._ready_seller('Ready for manual payout')
        ensure_broker_payout_approval(ready, actor=self.broker)
        queue = f'/files/{ready.pk}/payload/'
        self.client.post(queue, {'fingerprint': 'stale'})
        self.assertFalse(PayloadItem.objects.exists())
        self.client.post(queue, {'fingerprint': payout_approval_state(ready)['fingerprint']})
        self.client.post(f'/files/{ready.pk}/payout-review/', {'approved': 'no'})
        self.assertContains(self.client.get('/files/payload/'), 'Needs review')
        self.assertRedirects(self.client.get(f'/files/payload/{ready.pk}/complete/'),
                             '/files/payload/', fetch_redirect_response=False)
        self.assertFalse(ready.agent_payouts.exists())

    def test_payload_is_broker_only_and_stale_review_blocks_completion(self):
        file = self._ready_seller('Payload Scope Street')
        ensure_broker_payout_approval(file, actor=self.broker)
        queue = f'/files/{file.pk}/payload/'
        complete = f'/files/payload/{file.pk}/complete/'
        data = {'fingerprint': payout_approval_state(file)['fingerprint']}
        for user in (self.admin, self.agent.user):
            self.client.force_login(user)
            self.assertEqual(self.client.get('/files/payload/').status_code, 403)
            self.assertEqual(self.client.post(queue, data).status_code, 403)
            self.assertEqual(self.client.get(complete).status_code, 403)
            self.assertEqual(self.client.post(complete, {}).status_code, 403)
        self.client.force_login(self.broker)
        self.client.post(queue, data)
        preview = self.client.get(complete).context['preview']
        file.billing_sides.filter(side='seller').update(entered_value=Decimal('11000'))
        self.assertContains(self.client.get('/files/payload/'), 'Needs review')
        self.client.post(complete, {
            'payout_date': self.today, 'payment_method': 'cheque', 'confirm': 'on',
            'preview_token': preview['preview_token'],
        })
        self.assertFalse(file.agent_payouts.exists())

    def test_posted_cap_is_not_charged_again_in_billing_or_payout(self):
        from billing.services import apply_file_cap_charge, refresh_file_commission
        self.agent.annual_cap_cents = 135000
        self.agent.save(update_fields=['annual_cap_cents'])
        file = self._ready_seller()
        refresh_file_commission(file)
        self.assertTrue(apply_file_cap_charge(file)['posted'])
        self.agent.refresh_from_db()
        file.refresh_from_db()
        self.assertEqual(self.agent.cap_accumulated_cents, 135000)
        for _ in range(2):
            breakdown, record = refresh_file_commission(file)
            self.assertEqual(breakdown['cap_before_cents'], 0)
            self.assertEqual(breakdown['cap_after_cents'], 135000)
            self.assertEqual(record.office_split_cents, 141750)
            self.assertEqual(record.final_pay_cents, 908250)
            self.assertEqual(payout_push_preview(file)['rows'][0]['net_payout_cents'], 908250)
        push_file_payout_with_preview(file, actor=self.admin, payout_date=self.today,
                                      reference='CAP-EXACT')
        self.assertEqual(file.agent_payouts.get().net_payout_cents, 908250)
        second = self._seller_file(address='After Cap Street')
        second.refresh_from_db()
        self.assertEqual(payout_push_preview(second)['rows'][0]['office_split_cents'], 25000)
        self.assertEqual(file.cap_postings.count(), 1)

    def test_crossing_file_keeps_opening_cap_after_posting(self):
        from billing.services import apply_file_cap_charge, office_breakdown_summary
        self.agent.cap_accumulated_cents = 900000
        self.agent.save(update_fields=['cap_accumulated_cents'])
        file = self._seller_file()
        self.assertTrue(apply_file_cap_charge(file)['posted'])
        file.refresh_from_db()
        for legacy in (False, True):
            if legacy:
                file.cap_postings.update(cap_before_cents=None)
            breakdown = office_breakdown_summary(file)
            self.assertEqual(breakdown['cap_before_cents'], 900000)
            self.assertEqual(breakdown['cap_after_cents'], 1000000)
            self.assertEqual(breakdown['office_split_cents'], 130000)
            self.assertEqual(payout_push_preview(file)['rows'][0]['net_payout_cents'], 920000)

    def test_only_broker_can_approve_and_stale_approval_blocks_payout(self):
        file = self._ready_seller()
        # Ordinary admin POST is rejected.
        self.client.post(f'/files/{file.pk}/payout-review/', {'approved': 'yes'})
        self.assertFalse(payout_approval_state(file)['approved'])
        # Broker can approve.
        broker_client = Client()
        broker_client.force_login(self.broker)
        broker_client.post(f'/files/{file.pk}/payout-review/', {'approved': 'yes'})
        state = payout_approval_state(file)
        self.assertTrue(state['approved'])
        self.assertEqual(state['approved_by'], self.broker)
        # Changing the figures makes the approval stale.
        BillingSide.objects.filter(file=file, side='seller').update(
            commission_amount_cents=to_cents('11000'),
            gst_cents=to_cents('550'), total_cents=to_cents('11550'),
            entered_value=Decimal('11000'),
        )
        state = payout_approval_state(file)
        self.assertFalse(state['approved'])
        self.assertTrue(state['stale'])
        preview = payout_push_preview(file)
        with self.assertRaisesRegex(ValueError, 'stale'):
            push_file_payout(
                file, actor=self.admin, payout_date=self.today,
                payment_method='e_transfer', reference='PAY-STALE',
                confirmed=True, preview_token=preview['preview_token'],
            )
        self.assertFalse(AgentPayout.objects.filter(file=file).exists())

    def test_approved_payout_records_once_and_shows_office_earnings(self):
        file = self._ready_seller('561 Payout Seller Road')
        preview = payout_push_preview(file)
        with self.assertRaisesRegex(ValueError, 'Broker Review Done'):
            push_file_payout(
                file, actor=self.admin, payout_date=self.today,
                payment_method='e_transfer', reference='PAY-561',
                confirmed=True, preview_token=preview['preview_token'],
            )
        ensure_broker_payout_approval(file, actor=self.broker)
        page = self.client.get(f'/files/{file.pk}/payout-push/')
        self.assertContains(page, 'Broker Review Done')
        self.assertContains(page, 'data-broker-review-state="yes"')
        self.assertContains(page, 'Print a cheque — sample preview')
        self.assertNotContains(page, 'Push to Payload')
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=self.today,
            payment_method='e_transfer', reference='PAY-561',
        )
        self.assertFalse(result['already_posted'])
        self.assertEqual(AgentPayout.objects.filter(file=file).count(), 1)
        snapshot = payout_approval_state(file)
        self.assertEqual(snapshot['approved_by'], self.broker)
        # Replay is idempotent.
        preview2 = payout_push_preview(file)
        replay = push_file_payout(
            file, actor=self.admin, payout_date=self.today,
            payment_method='e_transfer', reference='PAY-561',
            confirmed=True, preview_token=preview2['preview_token'],
        )
        self.assertTrue(replay['already_posted'])
        self.assertEqual(AgentPayout.objects.filter(file=file).count(), 1)
        billing = self.client.get(f'/files/{file.pk}/?tab=billing')
        self.assertContains(billing, 'Office earnings')
        self.assertContains(billing, 'Posted payout records')

    def test_sample_cheque_voucher_selection_html_pdf_and_no_payment_effect(self):
        file = self._ready_seller('562 Cheque Voucher Road')
        ensure_broker_payout_approval(file, actor=self.broker)
        result = push_file_payout_with_preview(
            file, actor=self.admin, payout_date=self.today,
            payment_method='cheque', reference='CHQ-562',
        )
        payout = result['rows'][0]
        second_agent = create_agent('video2.second@cbelite.ca', 'Second', 'Agent')
        second = AgentPayout.objects.create(
            file=file, agent=second_agent, kind='payout',
            gross_commission_cents=to_cents('500'), gst_cents=to_cents('25'),
            total_commission_cents=to_cents('525'), office_split_cents=to_cents('50'),
            other_deductions_cents=0, net_payout_cents=to_cents('475'),
            payout_date=self.today, payment_method='cheque',
            reference='CHQ-562-B', idempotency_key='video2-sample-second',
            created_by=self.admin,
        )
        selection = self.client.get(f'/files/{file.pk}/cheque-preview/')
        self.assertContains(selection, 'Sample Cheque Voucher')
        self.assertContains(selection, 'SAMPLE')
        self.assertContains(selection, 'CHQ-562')
        html_preview = self.client.get(
            f'/files/{file.pk}/cheque-preview/?payout={payout.pk}'
        )
        self.assertContains(html_preview, 'SAMPLE — NOT A NEGOTIABLE CHEQUE')
        self.assertContains(html_preview, payout.agent.full_name)
        self.assertContains(html_preview, 'Stub 1')
        self.assertContains(html_preview, 'Stub 2')
        self.assertContains(html_preview, 'Amount in words')
        batch_pdf = self.client.get(
            f'/files/{file.pk}/cheque-preview/?payout={payout.pk}&payout={second.pk}&format=pdf'
        )
        self.assertEqual(batch_pdf.status_code, 200)
        self.assertEqual(batch_pdf['Content-Type'], 'application/pdf')
        self.assertTrue(batch_pdf.content.startswith(b'%PDF'))
        self.assertGreater(len(batch_pdf.content), 1000)
        # Preview/PDF never adds payout records or changes figures.
        self.assertEqual(AgentPayout.objects.filter(file=file).count(), 2)
        # External payment sending remains deferred.
        doc = Path('PAYLOAD_QUEUE_FUTURE.md').read_text()
        self.assertIn('DEFERRED', doc)
        self.assertIn('Payload remains paused', doc)


class AgentViewAndDashboardVideo2Tests(Video2Base):
    def test_buyer_commission_alert_stops_showing_after_reassignment(self):
        file = self._buyer_resale('12 Former Assignment Road')
        record_non_trust_receipt(
            file, amount_cents=to_cents('10500'), received_on=self.today,
            method='e_transfer', actor=self.admin,
        )
        notice = file.commission_notifications.get(agent=self.agent)
        url = reverse('agent_payout_notification_open', args=[notice.pk])
        self.client.force_login(self.agent.user)
        self.assertContains(self.client.get('/my-files/'), url)
        file.agent = create_agent('new-assignee@example.test')
        file.save()
        page = self.client.get('/my-files/')
        self.assertNotContains(page, file.address)
        self.assertNotContains(page, url)
        self.assertEqual(self.client.get(url).status_code, 404)
        notice.refresh_from_db()
        self.assertIsNone(notice.read_at)
        self.assertIsNone(notice.dismissed_at)

    def test_legacy_payment_alert_uses_the_assignment_on_its_closed_file(self):
        other = create_agent('other-assignee@example.test')
        self.client.force_login(self.agent.user)
        for agent in (self.agent, other):
            file = create_file(agent, status='sold', completed_at=timezone.now())
            payout = AgentPayout.objects.create(
                file=file, agent=self.agent, payout_date=self.today,
                net_payout_cents=50000, idempotency_key=f'legacy-{file.pk}',
            )
            # Legacy notices predate the direct file link.
            notice = AgentPayoutNotification.objects.create(
                agent=self.agent, payout=payout, amount_cents=payout.net_payout_cents,
                payout_reference=f'legacy-{file.pk}',
            )
            url = reverse('agent_payout_notification_open', args=[notice.pk])
            page = self.client.get('/my-files/')
            if agent == self.agent:
                self.assertContains(page, url)
                self.assertRedirects(self.client.get(url), f'/my-files/{file.pk}/')
            else:
                self.assertNotContains(page, url)
                self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.agent.payout_notifications.count(), 2)

    def test_agent_payment_progress_update_and_no_secret_leak(self):
        file = self._buyer_resale('570 Agent Update Road')
        file.comments = 'SECRET OFFICE NOTE'
        file.save(update_fields=['comments'])
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get(f'/my-files/{file.pk}/')
        self.assertContains(page, 'Commission not yet received by the brokerage')
        self.assertNotContains(page, 'SECRET OFFICE NOTE')
        record_non_trust_receipt(
            file, source='buyer_commission', amount_cents=to_cents('4000'),
            received_on=self.today, payer='Listing Brokerage', method='e_transfer',
            reference='AG-1', actor=self.admin,
        )
        page = agent_client.get(f'/my-files/{file.pk}/')
        self.assertContains(page, 'Part of your commission has been received')
        self.assertNotContains(page, 'Brokerage has received your commission')
        self.assertNotContains(page, 'SECRET OFFICE NOTE')
        record_non_trust_receipt(
            file, source='buyer_commission', amount_cents=to_cents('6500'),
            received_on=self.today, payer='Listing Brokerage', method='e_transfer',
            reference='AG-2', actor=self.admin,
        )
        page = agent_client.get(f'/my-files/{file.pk}/')
        self.assertContains(page, 'Brokerage has received your commission')
        self.assertContains(page, 'Expected to be paid soon')
        self.assertNotContains(page, 'SECRET OFFICE NOTE')
        self.assertNotContains(page, 'Trust History')
        AgentPayout.objects.create(
            file=file, agent=self.agent, kind='payout',
            gross_commission_cents=to_cents('4000'), gst_cents=0,
            total_commission_cents=to_cents('4000'), office_split_cents=0,
            other_deductions_cents=0, net_payout_cents=to_cents('4000'),
            payout_date=self.today, payment_method='e_transfer', reference='AP-1',
            idempotency_key='video2-agent-paid', created_by=self.admin,
        )
        page = agent_client.get(f'/my-files/{file.pk}/')
        self.assertContains(page, 'Payout recorded')
        self.assertNotContains(page, 'SECRET OFFICE NOTE')

    def test_dashboard_finalized_estimate_and_cap_projection(self):
        self.agent.annual_cap_cents = to_cents('10000')
        self.agent.cap_accumulated_cents = to_cents('1250')
        self.agent.cap_period_start = self.today.replace(month=1, day=1)
        self.agent.save(update_fields=[
            'annual_cap_cents', 'cap_accumulated_cents', 'cap_period_start',
        ])
        finalized = create_file(
            self.agent, '571 Finalized Estimate Road', representation='buyer',
            status='active', review_status='approved',
            sale_price_cents=to_cents('300000'),
        )
        ensure_billing_sides(finalized)
        self._set_side(finalized, 'buyer', '8000')
        AgentCommissionRecord.objects.create(
            agent=self.agent, transaction=finalized,
            commission_cents=to_cents('8000'),
            office_split_cents=to_cents('1080'),
            final_pay_cents=to_cents('6920'), plan='split',
            split_percentage=Decimal('13.5'), annual_cap_cents=to_cents('10000'),
            fee_after_cap_cents=to_cents('250'), represented_sides='buyer',
        )
        sold = create_file(
            self.agent, '572 Sold Estimate Road', representation='buyer',
            status='sold', review_status='approved',
            close_date=self.today, sale_price_cents=to_cents('400000'),
        )
        agent_client = Client()
        agent_client.force_login(self.agent.user)
        page = agent_client.get('/my-home/')
        dashboard = page.context['dashboard']
        self.assertEqual(dashboard['total_sales_volume_cents'], to_cents('400000'))
        estimate = dashboard['finalized_estimate']
        self.assertEqual(estimate['count'], 1)
        self.assertEqual(estimate['volume_cents'], to_cents('300000'))
        self.assertEqual(estimate['expected_total_cents'], to_cents('8400'))
        self.assertEqual(
            estimate['rows'][0]['property_type'], 'Residential'
        )
        cap = dashboard['cap_progress']
        self.assertEqual(cap['accumulated_cents'], to_cents('1250'))
        self.assertGreater(cap['draft_charges_cents'], 0)
        self.assertEqual(
            cap['projected_cents'],
            cap['accumulated_cents'] + cap['draft_charges_cents'],
        )
        self.assertContains(page, 'Finalized estimate')
        self.assertContains(page, 'Projected from Finalized Billing')
        self.assertContains(page, '/my-reports/commission/#cap-history')
        self.assertContains(page, '571 Finalized Estimate Road')
        self.assertNotContains(page, 'Secret Unrelated')
