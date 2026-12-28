"""Office corrections of direct chequing receipts never alter trust history."""
from datetime import time, timedelta

from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import AuditLog
from tests.helpers import ensure_broker_payout_approval
from tests.test_video2_buyer_workflow import Video2Base
from transactions.models import AgentPayout, NonTrustReceipt, TransactionFile
from transactions.operations import payout_push_preview
from transactions.services import (
    buyer_commission_collection_summary, commission_received_status, trust_transactions,
)
from transactions.trust_workflow import (
    correct_chequing_receipt, file_trust_summary, record_non_trust_receipt,
)


class ChequingCorrectionsTests(Video2Base):
    def setUp(self):
        super().setUp()
        self.file = self._buyer_resale()
        self.yesterday = self.today - timedelta(days=1)
        self.current = record_non_trust_receipt(
            self.file, amount_cents=1050000, received_on=self.yesterday,
            cheque_date=self.yesterday, deposited_on=self.yesterday, received_time=time(9),
            payer='Other office', reference='CHK-1', actor=self.admin,
            method='cheque', notes='Keep notes', scan='trust/non-trust-receipts/example.pdf',
        )
        self.billing = f'/files/{self.file.pk}/?tab=billing'
        self.add = reverse('trust_non_trust_receipt_save', args=[self.file.pk])
        self.change = reverse('chequing_receipt_change', args=[self.file.pk, self.current.pk])
        self.dialog = f'/files/{self.file.pk}/?tab=trust&commission=1&receipt={self.current.pk}&from=billing'
        self.data = {
            'amount': '6500.25', 'received_on': self.yesterday, 'received_time': '10:45',
            'cheque_date': self.yesterday, 'deposited_on': self.today, 'from': 'billing',
        }

    def test_edit_recalculates_collection_and_keeps_proof_and_original(self):
        page = self.client.get(self.billing)
        self.assertContains(page, 'data-row-href="' + self.dialog.removeprefix(self.file.get_absolute_url()).replace('&', '&amp;') + '"')
        self.assertContains(page, 'Record buyer commission')
        dialog = self.client.get(self.dialog)
        self.assertContains(dialog, 'Edit chequing receipt')
        self.assertContains(dialog, 'value="10500.00"')
        self.assertContains(dialog, 'value="09:00"')
        self.assertContains(dialog, 'Delete receipt?')
        ensure_broker_payout_approval(self.file, self.broker)
        self.client.force_login(self.broker)
        response = self.client.post(self.change, dict(self.data, payer='Tamper', source='other'))
        self.assertRedirects(response, self.billing)
        replacement = self.file.non_trust_receipts.get()
        self.assertEqual(replacement.amount_cents, 650025)
        self.assertEqual(replacement.received_time, time(10, 45))
        self.assertEqual(replacement.deposited_on, self.today)
        self.assertEqual(replacement.payer, 'Other office')
        self.assertEqual(replacement.source, 'buyer_commission')
        self.assertEqual(replacement.notes, 'Keep notes')
        self.assertEqual(replacement.scan.name, self.current.scan.name)
        self.assertEqual(replacement.created_by, self.broker)
        archived = NonTrustReceipt.history.get(pk=self.current.pk)
        self.assertIsNotNone(archived.removed_at)
        self.assertEqual(archived.amount_cents, 1050000)
        archived.amount_cents = 123
        with self.assertRaises(ValidationError):
            archived.save()
        self.assertFalse(commission_received_status(self.file)['received'])
        summary = buyer_commission_collection_summary(self.file)
        self.assertEqual(summary['outstanding_cents'], 399975)
        self.assertFalse(payout_push_preview(self.file)['can_push'])
        self.assertEqual(file_trust_summary(self.file)['non_trust_receipts'], [replacement])
        self.assertEqual(trust_transactions(self.file), [])
        self.assertTrue(AuditLog.objects.filter(action='Chequing receipt edited',
                                                object_id=str(self.current.pk)).exists())
        self.assertEqual(self.client.post(self.change, self.data).status_code, 404)
        self.assertEqual(self.client.post(self.change, {'action': 'delete'}).status_code, 404)
        self.assertEqual(self.file.non_trust_receipts.get(), replacement)

    def test_delete_then_add_and_retain_other_entry(self):
        extra = dict(source='other', amount='10.00', payer='Other office', reference='E2',
                     payment_method='e_transfer', received_on=self.yesterday,
                     received_time='15:06', **{'from': 'billing'})
        self.assertRedirects(self.client.post(self.add, extra), self.billing)
        other = self.file.non_trust_receipts.get(source='other')
        self.assertEqual(other.received_time, time(15, 6))
        self.assertContains(self.client.get(self.billing), '3:06 p.m.')
        self.assertEqual(self.client.get(self.change).status_code, 405)
        self.assertRedirects(self.client.post(self.change, {'action': 'delete', 'from': 'billing'}),
                             self.billing)
        self.assertEqual(self.file.non_trust_receipts.get(), other)
        summary = buyer_commission_collection_summary(self.file)
        self.assertEqual(summary['outstanding_cents'], 1050000)
        self.assertEqual(summary['other_receipts_cents'], 1000)
        self.assertTrue(AuditLog.objects.filter(action='Chequing receipt deleted').exists())
        self.assertEqual(trust_transactions(self.file), [])
        extra.update(source='buyer_commission', amount='10500', reference='CHK-1')
        self.assertRedirects(self.client.post(self.add, extra), self.billing)
        self.assertTrue(commission_received_status(self.file)['received'])
        self.assertEqual(self.file.commission_notifications.count(), 1)

    def test_duplicate_or_invalid_edit_rolls_back(self):
        record_non_trust_receipt(
            self.file, actor=self.admin, reference='CHK-1', amount_cents=650025,
            received_on=self.yesterday, method='cheque',
        )
        for changes, field in [
            ({}, '__all__'), ({'amount': '-0.10'}, 'amount'),
            ({'received_on': self.today + timedelta(days=1)}, 'received_on'),
            ({'deposited_on': self.yesterday - timedelta(days=1)}, 'deposited_on'),
            ({'received_time': '32:04'}, 'received_time'),
        ]:
            result = self.client.post(self.change, dict(self.data, **changes), HTTP_X_TRUST_UPLOAD='1')
            self.assertEqual(result.status_code, 422)
            self.assertIn(field, result.json()['errors'])
        invalid = self.client.post(self.change, dict(self.data, amount='-0.10'))
        self.assertContains(invalid, 'Edit chequing receipt')
        self.assertContains(invalid, 'value="10:45"')
        self.assertContains(invalid, self.change)
        self.assertEqual(self.file.non_trust_receipts.count(), 2)
        self.assertEqual(NonTrustReceipt.history.filter(removed_at__isnull=False).count(), 0)
        self.assertFalse(AuditLog.objects.filter(action='Chequing receipt edited').exists())

    def test_agent_and_cross_file_and_closed_or_paid_receipts_are_protected(self):
        agent = Client()
        agent.force_login(self.agent.user)
        self.assertNotContains(agent.get(f'/my-files/{self.file.pk}/?tab=billing'), 'CHK-1')
        for data in (self.data, {'action': 'delete'}):
            self.assertEqual(agent.post(self.change, data).status_code, 302)
        with self.assertRaises(PermissionError):
            correct_chequing_receipt(self.file, self.current.pk, actor=self.agent.user)
        other = self._buyer_resale('Unrelated file')
        bad = reverse('chequing_receipt_change', args=[other.pk, self.current.pk])
        self.assertEqual(self.client.post(bad, self.data).status_code, 404)
        self.assertEqual(self.client.post(bad, {'action': 'delete'}).status_code, 404)
        self.assertEqual(self.client.get(self.dialog.replace(f'/{self.file.pk}/', f'/{other.pk}/')).status_code, 404)
        for state in [{'status': 'cancelled'}, {'status': 'void'},
                      {'status': 'sold', 'completed_at': timezone.now()},
                      {'status': 'active', 'completed_at': None}]:
            TransactionFile.objects.filter(pk=self.file.pk).update(**state)
            if state['status'] == 'active':
                AgentPayout.objects.create(file=self.file, agent=self.agent,
                                           idempotency_key='paid-lock', payout_date=self.today)
            for data in (self.data, {'action': 'delete'}):
                self.assertEqual(self.client.post(self.change, data).status_code, 302)
            with self.assertRaises(ValueError):
                correct_chequing_receipt(self.file, self.current.pk, actor=self.admin)
            self.assertEqual(self.file.non_trust_receipts.get(), self.current)
