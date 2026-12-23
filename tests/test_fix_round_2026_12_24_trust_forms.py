"""Add Deposit / Add Balance form cleanup: blank plain-text payer, one cheque
upload, specific errors only, and 10 MB file limit."""
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file, make_policies
from transactions.models import TrustBalancePayment, TrustDeposit


class TrustFormBase(TestCase):
    def setUp(self):
        self.admin = create_admin('rtf.admin@cbelite.ca', first='Admin', last='Office')
        self.agent = create_agent('rtf.agent@cbelite.ca', 'Rita', 'Form')
        make_policies()
        self.file = create_file(
            self.agent, '30 Plain Trust Road', representation='seller',
            sale_price_cents=to_cents('400000'),
        )
        self.client.force_login(self.admin)
        self.today = timezone.localdate()

    def _deposit(self, **extra):
        data = {
            'amount': '1000', 'payer': 'Depositor', 'method': 'e_transfer',
            'date_received': self.today.isoformat(),
            'date_deposited': self.today.isoformat(),
            'reference': 'REF-1', 'notes': '',
        }
        data.update(extra)
        return self.client.post(f'/files/{self.file.pk}/trust/deposit/', data)

    def _balance(self, **extra):
        data = {
            'amount': '500', 'received_from': 'Doe Law', 'method': 'e_transfer',
            'date_received': self.today.isoformat(),
            'date_deposited': self.today.isoformat(),
            'reference': 'BAL-1', 'notes': '',
        }
        data.update(extra)
        return self.client.post(f'/files/{self.file.pk}/trust/balance/', data)

    def _cleanup_scan(self, record, field):
        file = getattr(record, field, None)
        if file:
            file.delete(save=False)


class TrustFormFieldsTests(TrustFormBase):
    def test_add_deposit_and_balance_have_one_cheque_upload_and_no_extra_copy(self):
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust&deposit=add')
        form = page.context['trust_deposit_form']
        self.assertIn('scan', form.fields)
        self.assertNotIn('late_proof', form.fields)
        for phrase in (
            'Additional proof', 'Separate supporting proof',
            'Required explanation for a late receipt/deposit',
            'Dates are ordered', 'historical methods remain readable',
            'deposit-payer-suggestions', 'A single buyer is prefilled',
        ):
            self.assertNotContains(page, phrase, msg_prefix='deposit')
        self.assertContains(page, 'Cheque photo or PDF')

        page = self.client.get(f'/files/{self.file.pk}/?tab=trust&balance=add')
        form = page.context['trust_balance_form']
        self.assertIn('scan', form.fields)
        self.assertNotIn('late_proof', form.fields)
        for phrase in (
            'Additional proof', 'separate proof available here',
            'Same date order as Add a Deposit', 'balance-payer-suggestions',
        ):
            self.assertNotContains(page, phrase, msg_prefix='balance')
        self.assertContains(page, 'Cheque photo or PDF')

    def test_payer_and_received_from_start_blank_as_plain_text(self):
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust&deposit=add')
        form = page.context['trust_deposit_form']
        self.assertIsNone(form.initial.get('payer'))
        self.assertNotIn('list', form.fields['payer'].widget.attrs)
        self.assertEqual(form.fields['payer'].widget.attrs.get('placeholder'), 'Enter payer name')
        self.assertNotContains(page, 'datalist')

        page = self.client.get(f'/files/{self.file.pk}/?tab=trust&balance=add')
        form = page.context['trust_balance_form']
        self.assertIsNone(form.initial.get('received_from'))
        self.assertNotIn('list', form.fields['received_from'].widget.attrs)
        self.assertEqual(
            form.fields['received_from'].widget.attrs.get('placeholder'),
            'Enter payer or issuer name',
        )
        self.assertNotContains(page, 'datalist')

    def test_saved_late_proof_row_is_preserved_when_editing_without_the_field(self):
        deposit = TrustDeposit.objects.create(
            file=self.file, amount_cents=to_cents('100'), date_received=self.today,
            payer='Old Payer', method='e_transfer', reference='OLD-1',
            late_proof=SimpleUploadedFile('proof.pdf', b'%PDF-1.4 proof'),
            created_by=self.admin,
        )
        self.addCleanup(self._cleanup_scan, deposit, 'late_proof')
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust&deposit={deposit.pk}')
        self.assertIsNotNone(page.context['trust_deposit_form'])
        self.assertNotContains(page, 'Additional proof')
        response = self._deposit(
            deposit=deposit.pk, amount='200', payer='New Payer', notes='Edited',
            date_received='', date_deposited='', reference='OLD-1',
        )
        self.assertEqual(response.status_code, 302)
        deposit.refresh_from_db()
        self.assertEqual(deposit.payer, 'New Payer')
        self.assertTrue(deposit.late_proof)
        self.assertNotContains(self.client.get(f'/files/{self.file.pk}/?tab=trust'), 'Additional proof')


class TrustFormErrorTests(TrustFormBase):
    def test_balance_cheque_accepts_blank_reference_and_reason_even_when_late(self):
        response = self._balance(
            method='cheque', reference='', notes='',
            date_received=(self.today - timedelta(days=10)).isoformat(),
        )
        self.assertEqual(response.status_code, 302)
        payment = self.file.trust_balance_payments.get()
        self.assertTrue(payment.is_posted)
        self.assertEqual(payment.reference, '')
        self.assertEqual(payment.notes, '')

    def test_only_missing_payer_is_invalid_on_balance_cheque(self):
        response = self._balance(method='cheque', reference='', received_from='')
        form = response.context['trust_balance_form']
        self.assertEqual(list(form.errors), ['received_from'])
        self.assertIn('aria-invalid="true"', str(form['received_from']))
        self.assertNotIn('aria-invalid', str(form['amount']))

    def test_negative_adjustment_still_needs_a_reason(self):
        response = self._balance(method='cheque', amount='-1', reference='')
        self.assertEqual(list(response.context['trust_balance_form'].errors), ['notes'])

    def test_file_up_to_10_mb_is_saved(self):
        size = 10 * 1024 * 1024
        payload = b'%PDF-1.4\n' + b'0' * (size - 9)
        scan = SimpleUploadedFile('cheque.pdf', payload, content_type='application/pdf')
        response = self._deposit(method='cheque', reference='', scan=scan)
        self.assertEqual(response.status_code, 302)
        deposit = TrustDeposit.objects.get(file=self.file)
        self.addCleanup(self._cleanup_scan, deposit, 'scan')
        self.assertEqual(deposit.scan.size, size)

    def test_over_10_mb_shows_only_the_specific_size_error(self):
        scan = SimpleUploadedFile(
            'big.pdf', b'x' * (10 * 1024 * 1024 + 1), content_type='application/pdf',
        )
        response = self._deposit(scan=scan)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'The file is too large. Maximum size is 10 MB.')
        self.assertNotContains(response, 'Please correct the deposit errors below.')
        self.assertNotContains(response, 'Trust scans must be')
        self.assertContains(response, 'value="Depositor"')
        self.assertFalse(TrustDeposit.objects.filter(file=self.file).exists())

    def test_invalid_cheque_copy_only_marks_the_upload(self):
        response = self._deposit(method='cheque', reference='',
                                 scan=SimpleUploadedFile('notes.txt', b'hello'))
        self.assertEqual(list(response.context['trust_deposit_form'].errors), ['scan'])
        response = self._deposit(method='cheque', reference='',
                                 scan=SimpleUploadedFile('copy.pdf', b'%PDF-1.4'))
        self.assertEqual(response.status_code, 302)
        self.addCleanup(self._cleanup_scan, self.file.trust_deposits.get(), 'scan')

    def test_wrong_file_type_shows_specific_error(self):
        scan = SimpleUploadedFile('notes.txt', b'hello', content_type='text/plain')
        response = self._deposit(scan=scan)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Upload a PDF, JPG or PNG file.')
        self.assertNotContains(response, 'Please correct the deposit errors below.')
        self.assertFalse(TrustDeposit.objects.filter(file=self.file).exists())

    def test_future_date_shows_only_the_specific_field_error(self):
        tomorrow = (self.today + timedelta(days=1)).isoformat()
        response = self._deposit(date_deposited=tomorrow)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Deposit date cannot be in the future.')
        self.assertNotContains(response, 'Please correct the deposit errors below.')
        self.assertFalse(TrustDeposit.objects.filter(file=self.file).exists())

        response = self._deposit(date_received=tomorrow, date_deposited='')
        self.assertContains(response, 'Date received cannot be in the future.')
        self.assertNotContains(response, 'Please correct the deposit errors below.')

    def test_missing_amount_and_payer_show_specific_errors(self):
        response = self._deposit(amount='')
        self.assertContains(response, 'Enter the amount.')
        self.assertNotContains(response, 'Please correct the deposit errors below.')
        response = self._deposit(payer='')
        self.assertContains(response, 'Enter the payer for the trust deposit.')
        self.assertNotContains(response, 'Please correct the deposit errors below.')
        self.assertFalse(TrustDeposit.objects.filter(file=self.file).exists())

    def test_balance_future_date_and_missing_payer_show_specific_errors(self):
        tomorrow = (self.today + timedelta(days=1)).isoformat()
        response = self._balance(date_deposited=tomorrow)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Deposit date cannot be in the future.')
        self.assertNotContains(response, 'Please correct the balance payment errors below.')
        response = self._balance(received_from='')
        self.assertContains(response, 'Enter the payer / issuer who sent the money.')
        self.assertNotContains(response, 'Please correct the balance payment errors below.')
        self.assertFalse(TrustBalancePayment.objects.filter(file=self.file).exists())


class PostedDepositEditTests(TrustFormBase):
    def setUp(self):
        super().setUp()
        self._deposit(reference='')
        self.deposit = TrustDeposit.objects.get(file=self.file)
        self.url = f'/files/{self.file.pk}/trust/deposit/{self.deposit.pk}/correct/'

    def test_correction_preserves_history_and_deposit_confirmation(self):
        from transactions.services import trust_current_balance_cents
        from transactions.models import TrustPayout

        self.assertEqual(self.client.post(self.url, {'amount': '915.12'}).status_code, 302)
        self.client.post(self.url, {'amount': '915.12'})
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.amount_cents, 100000)
        self.assertEqual(self.deposit.status_label, 'Corrected')
        self.assertEqual(TrustPayout.objects.get(file=self.file).reversal_kind, 'correction')
        replacement = TrustDeposit.objects.exclude(pk=self.deposit.pk).get(file=self.file)
        self.assertEqual(replacement.date_cleared, self.today)
        self.assertEqual(trust_current_balance_cents(self.file), 91512)
        from transactions.trust_workflow import cleared_available_cents, receipts_journal
        self.assertEqual(cleared_available_cents(self.file), 91512)
        statuses = {row['entry'].pk: row['status'] for row in receipts_journal()['rows']}
        self.assertEqual(statuses[self.deposit.pk], 'Corrected')
        self.assertEqual(statuses[replacement.pk], 'Cleared')

    def test_buyer_edit_link_and_repeat_correction_preserve_proof(self):
        self.file.representation = 'buyer'
        self.file.save(update_fields=['representation'])
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust')
        self.assertContains(page, f'correct_deposit={self.deposit.pk}')
        modal = self.client.get(f'/files/{self.file.pk}/?tab=trust&correct_deposit={self.deposit.pk}')
        self.assertContains(modal, self.url)
        response = self.client.post(self.url, {
            'amount': '1100', 'scan': SimpleUploadedFile('copy.jpg', b'image'),
        }, HTTP_X_TRUST_UPLOAD='1')
        self.assertEqual(response.status_code, 200)
        self.assertIn('redirect', response.json())
        corrected = self.file.trust_deposits.latest('pk')
        self.addCleanup(self._cleanup_scan, corrected, 'scan')
        self.assertTrue(corrected.scan)
        path = f'/files/{self.file.pk}/trust/deposit/{corrected.pk}/correct/'
        self.assertEqual(self.client.post(path, {'amount': '1150'}).status_code, 302)
        self.assertEqual(self.file.trust_deposits.latest('pk').scan.name, corrected.scan.name)

    def test_attach_missing_copy_without_changing_clearance(self):
        data = {'amount': '1000', 'scan': SimpleUploadedFile('receipt.pdf', b'%PDF-1.4')}
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.deposit.refresh_from_db()
        self.addCleanup(self._cleanup_scan, self.deposit, 'scan')
        self.assertTrue(self.deposit.scan)
        self.assertEqual(self.deposit.date_cleared, self.today)
        self.assertFalse(self.deposit.has_reversal)

    def test_agent_and_hold_cannot_correct_amount(self):
        from transactions.models import TrustFileProfile
        self.client.force_login(self.agent.user)
        self.client.post(self.url, {'amount': '800'})
        self.client.force_login(self.admin)
        TrustFileProfile.objects.filter(file=self.file).update(status='on_hold')
        self.assertContains(self.client.post(self.url, {'amount': '800'}), 'on hold')
        self.assertFalse(self.deposit.has_reversal)

    def test_dated_receipts_need_no_extra_confirmation(self):
        from transactions.trust_workflow import cleared_available_cents
        self._balance()
        self._deposit(amount='30', date_deposited='')
        self.assertEqual(self.deposit.date_cleared, self.today)
        self.assertEqual(self.file.trust_balance_payments.get().date_cleared, self.today)
        self.assertIsNone(self.file.trust_deposits.latest('pk').date_cleared)
        self.assertEqual(cleared_available_cents(self.file), 150000)
        self.assertNotContains(self.client.get(f'/files/{self.file.pk}/?tab=trust'), 'Mark cleared')

    def test_amount_locked_after_payout(self):
        from transactions.models import TrustPayout
        TrustPayout.objects.create(file=self.file, amount_cents=500, payment_type='deposit_refund',
                                   paid_to='Depositor', date_paid=self.today, created_by=self.admin)
        self.assertContains(self.client.post(self.url, {'amount': '800'}), 'amount is locked')
        self.assertFalse(self.deposit.has_reversal)

    def test_bad_upload_does_not_post_correction(self):
        response = self.client.post(self.url, {
            'amount': '800', 'scan': SimpleUploadedFile('receipt.txt', b'bad'),
        }, HTTP_X_TRUST_UPLOAD='1')
        self.assertEqual(response.status_code, 422)
        self.assertEqual(list(response.json()['errors']), ['scan'])
        self.assertFalse(self.deposit.has_reversal)

    def test_edit_all_fields_and_move_deposit_to_earlier_day(self):
        from transactions.trust_workflow import cleared_available_cents
        day = self.today - timedelta(days=1)
        page = self.client.get(f'/files/{self.file.pk}/?tab=trust&correct_deposit={self.deposit.pk}')
        form = page.context['trust_deposit_form']
        self.assertEqual(form['payer'].value(), 'Depositor')
        self.assertEqual(form['date_deposited'].value(), self.today)
        data = {
            'amount': '1100', 'payer': 'Updated payer', 'method': 'cheque',
            'date_received': day, 'date_deposited': day, 'cheque_date': day,
            'reference': '1234', 'notes': 'Updated notes',
        }
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        latest = self.file.trust_deposits.latest('pk')
        for name in set(data) - {'amount'}:
            self.assertEqual(getattr(latest, name), data[name])
        self.assertEqual(latest.date_cleared, day)
        self.assertEqual(latest.deadline_source_date, day)
        self.assertEqual(cleared_available_cents(self.file, as_of=day), 110000)
        self.assertEqual(cleared_available_cents(self.file), 110000)
        self.deposit.refresh_from_db()
        self.assertEqual(self.deposit.date_deposited, self.today)
        self.assertEqual(self.deposit.payer, 'Depositor')
        data.update(method='e_transfer', date_deposited=self.today)
        del data['reference'], data['cheque_date']
        url = f'/files/{self.file.pk}/trust/deposit/{latest.pk}/correct/'
        self.assertEqual(self.client.post(url, data).status_code, 302)
        updated = self.file.trust_deposits.latest('pk')
        self.assertFalse(updated.reference)
        self.assertIsNone(updated.cheque_date)
        self.assertEqual(cleared_available_cents(self.file, as_of=day), 0)

    def test_negative_correction_only_flags_amount(self):
        response = self.client.post(self.url, {'amount': '-10'})
        self.assertEqual(list(response.context['trust_deposit_form'].errors), ['amount'])
        self.assertFalse(self.deposit.has_reversal)

    def test_invalid_date_does_not_reverse_deposit(self):
        response = self.client.post(self.url, {
            'amount': '1000', 'date_deposited': self.today - timedelta(days=1),
        })
        self.assertEqual(list(response.context['trust_deposit_form'].errors), ['date_deposited'])
        self.assertFalse(self.deposit.has_reversal)

    def test_replace_and_remove_copy_preserves_original_proof(self):
        url = self.url
        for name in ('original.pdf', 'new.jpg'):
            data = {'amount': '1000', 'scan': SimpleUploadedFile(name, b'proof')}
            self.assertEqual(self.client.post(url, data).status_code, 302)
            current = self.file.trust_deposits.latest('pk')
            self.addCleanup(self._cleanup_scan, current, 'scan')
            self.assertTrue(current.scan.name.endswith(name))
            url = f'/files/{self.file.pk}/trust/deposit/{current.pk}/correct/'
        self.assertEqual(self.client.post(url, {'amount': '1000', 'remove_scan': 'on'}).status_code, 302)
        self.assertFalse(self.file.trust_deposits.latest('pk').scan)
        self.deposit.refresh_from_db()
        self.assertTrue(self.deposit.scan.name.endswith('original.pdf'))

    def test_clearing_deposit_date_returns_receipt_to_pending(self):
        from transactions.services import trust_current_balance_cents
        self.assertEqual(self.client.post(self.url, {
            'amount': '1000', 'date_deposited': '',
        }).status_code, 302)
        self.assertFalse(self.file.trust_deposits.latest('pk').is_posted)
        self.assertEqual(trust_current_balance_cents(self.file), 0)
