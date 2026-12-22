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
