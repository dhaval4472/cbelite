"""Targeted tests for Batch 3: circular hover actions and quick status popup."""
from datetime import date

from django.test import Client, TestCase
from django.utils import timezone

from agents.models import AgentCommissionRecord
from billing.models import BillingSide
from billing.services import ensure_billing_sides
from core.models import AuditLog
from core.money import to_cents
from tests.helpers import create_admin, create_agent, create_file
from transactions.history import file_history_events
from transactions.models import TransactionFile, TrustDeposit, TrustPayout


class QuickStatusListingTests(TestCase):
    def setUp(self):
        self.broker = create_admin(
            'broker.quick@cbelite.ca', first='Jay', last='Gajjar', designation='broker',
        )
        self.admin = create_admin('office.quick@cbelite.ca', first='Office', last='User')
        self.agent = create_agent('agent.quick@cbelite.ca', first='Quick', last='Agent')
        self.pending = create_file(
            self.agent, '101 Quick Status Road', status='pending',
            review_status='approved', representation='seller',
        )
        self.other = create_file(
            self.agent, '102 Other Status Road', status='active',
            review_status='approved', representation='seller',
        )
        self.completed = create_file(
            self.agent, '103 Locked Status Road', status='active',
            review_status='approved', completed_at=timezone.now(),
        )
        self.broker_client = Client(); self.broker_client.force_login(self.broker)
        self.admin_client = Client(); self.admin_client.force_login(self.admin)
        self.agent_client = Client(); self.agent_client.force_login(self.agent.user)

    def _post_status(self, client, file, status, **headers):
        headers.setdefault('HTTP_X_REQUESTED_WITH', 'XMLHttpRequest')
        headers.setdefault('HTTP_ACCEPT', 'application/json')
        return client.post(
            f'/files/{file.pk}/status/', {'status': status}, **headers,
        )

    def test_listing_markup_roles_dialog_and_preserved_actions(self):
        page = self.broker_client.get('/files/')
        html = page.content.decode()
        self.assertNotIn('>Actions</th>', html)
        self.assertNotIn('class="text-right">Actions', html)
        self.assertGreaterEqual(html.count('row-actions-trigger'), 4)
        self.assertGreaterEqual(html.count('more_horiz'), 4)
        self.assertNotIn('expand_more', html)
        self.assertIn('file-address-cell', html)
        self.assertIn('file-address-actions', html)
        self.assertIn('data-file-row', html)
        self.assertIn('data-file-pk="%s"' % self.pending.pk, html)
        self.assertIn('data-file-status-badge', html)
        self.assertIn('id="quick-status-dialog"', html)
        self.assertIn('Change Status', html)
        self.assertIn(f'data-status-url="/files/{self.pending.pk}/status/"', html)
        self.assertIn('data-current-status="pending"', html)
        self.assertEqual(
            list(page.context['quick_status_form'].fields['status'].choices),
            [('active', 'Finalized'), ('pending', 'Pending'), ('sold', 'Sold')],
        )
        for label in ('Open file', 'Edit file', 'Change status', 'Assign agent',
                      'Contacts', 'Trust', 'Void file'):
            self.assertIn(label, html)
        # Completed files never offer Change status; the endpoint also rejects them.
        self.assertNotIn(
            f'data-status-url="/files/{self.completed.pk}/status/"', html,
        )
        filtered = self.broker_client.get('/files/?status=pending')
        self.assertContains(filtered, 'data-listing-empty')
        self.assertNotContains(self.broker_client.get('/files/'), 'data-listing-empty')

        agent_page = self.agent_client.get('/my-files/')
        agent_html = agent_page.content.decode()
        self.assertNotIn('>Actions</th>', agent_html)
        self.assertIn('row-actions-trigger', agent_html)
        self.assertIn('more_horiz', agent_html)
        self.assertNotIn('expand_more', agent_html)
        self.assertNotIn('data-quick-status-trigger', agent_html)
        self.assertNotIn('quick-status-dialog', agent_html)
        self.assertNotIn('Change status', agent_html)
        self.assertNotIn('Edit file', agent_html)

        voided_page = self.broker_client.get('/files/?show_voided=1')
        self.assertNotIn('id="quick-status-dialog"', voided_page.content.decode())

    def test_quick_status_success_updates_once_preserves_finances_and_history(self):
        ensure_billing_sides(self.pending)
        TrustDeposit.objects.create(
            file=self.pending, amount_cents=to_cents('5000'),
            date_received=date(2026, 12, 1), date_deposited=date(2026, 12, 2),
            is_opening=True,
        )
        AgentCommissionRecord.objects.create(
            agent=self.agent, transaction=self.pending,
            commission_cents=to_cents('1000'), office_split_cents=0,
            final_pay_cents=to_cents('1000'), plan='split',
        )
        side_values = list(
            BillingSide.objects.filter(file=self.pending)
            .order_by('side').values_list('side', 'commission_amount_cents', 'gst_cents', 'total_cents')
        )
        counts_before = {
            'deposits': TrustDeposit.objects.filter(file=self.pending).count(),
            'payouts': TrustPayout.objects.filter(file=self.pending).count(),
            'commissions': AgentCommissionRecord.objects.filter(transaction=self.pending).count(),
            'sides': BillingSide.objects.filter(file=self.pending).count(),
        }

        response = self._post_status(self.broker_client, self.pending, 'active')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertTrue(data['changed'])
        self.assertEqual(data['file_id'], self.pending.pk)
        self.assertEqual(data['status'], 'active')
        self.assertEqual(data['status_label'], 'Finalized')
        self.assertIn('Finalized', data['status_badge_html'])
        self.assertIn('badge-active', data['status_badge_html'])
        self.assertFalse(data['can_finalize'])
        self.assertIn('changed to Finalized', data['message'])

        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, 'active')
        self.assertEqual(self.pending.status_changed_by, self.broker)
        self.assertIsNotNone(self.pending.status_changed_at)
        audits = AuditLog.objects.filter(
            action='File status changed', object_type='TransactionFile',
            object_id=str(self.pending.pk),
        )
        self.assertEqual(audits.count(), 1)
        self.assertIn('Previous status: Pending → Finalized', audits.get().summary)
        self.assertEqual(audits.get().actor, self.broker)

        events = file_history_events(self.pending)
        status_events = [item for item in events if item['action'] == 'File status changed']
        self.assertEqual(len(status_events), 1)
        self.assertEqual(status_events[0]['title'], 'Pending → Finalized')
        self.assertEqual(status_events[0]['actor'], 'Jay Gajjar')
        self.assertEqual(status_events[0]['previous_status'], 'Pending')
        self.assertEqual(status_events[0]['new_status'], 'Finalized')

        # Re-submitting the same status is a no-op and records no duplicate out of history.
        repeat = self._post_status(self.broker_client, self.pending, 'active')
        self.assertEqual(repeat.status_code, 200)
        self.assertTrue(repeat.json()['ok'])
        self.assertFalse(repeat.json()['changed'])
        self.assertEqual(audits.count(), 1)
        self.assertEqual(
            AuditLog.objects.filter(
                action='File status changed', object_id=str(self.pending.pk),
            ).count(), 1,
        )

        # Ordinary Administrators may also use the quick popup.
        sold = self._post_status(self.admin_client, self.pending, 'sold')
        self.assertEqual(sold.status_code, 200)
        self.assertEqual(sold.json()['status'], 'sold')
        pending_again = self._post_status(self.admin_client, self.pending, 'pending')
        self.assertEqual(pending_again.status_code, 200)
        self.assertEqual(pending_again.json()['status'], 'pending')
        self.assertTrue(pending_again.json()['can_finalize'])
        self.assertEqual(audits.count(), 3)
        titles = [e['title'] for e in file_history_events(self.pending)]
        self.assertIn('Pending → Finalized', titles)
        self.assertIn('Finalized → Sold', titles)
        self.assertIn('Sold → Pending', titles)

        # No financial records were created, removed or changed by status changes.
        self.pending.refresh_from_db()
        self.assertEqual(TrustDeposit.objects.filter(file=self.pending).count(), counts_before['deposits'])
        self.assertEqual(TrustPayout.objects.filter(file=self.pending).count(), counts_before['payouts'])
        self.assertEqual(AgentCommissionRecord.objects.filter(transaction=self.pending).count(), counts_before['commissions'])
        self.assertEqual(BillingSide.objects.filter(file=self.pending).count(), counts_before['sides'])
        self.assertEqual(
            list(BillingSide.objects.filter(file=self.pending)
                 .order_by('side').values_list('side', 'commission_amount_cents', 'gst_cents', 'total_cents')),
            side_values,
        )
        self.assertFalse(AuditLog.objects.filter(
            action__in=['File finalized for billing', 'File voided', 'File cancelled',
                        'File updated'],
            object_id=str(self.pending.pk),
        ).exists())

    def test_quick_status_rejects_unauthorized_invalid_and_locked_changes(self):
        # Agent JSON request is denied; non-JSON follows the existing login redirect.
        agent_response = self._post_status(self.agent_client, self.pending, 'active')
        self.assertEqual(agent_response.status_code, 403)
        self.assertFalse(agent_response.json()['ok'])
        self.assertIn('Broker or Administrator', agent_response.json()['error'])
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, 'pending')
        self.assertFalse(AuditLog.objects.filter(
            action='File status changed', object_id=str(self.pending.pk),
        ).exists())
        plain_agent = self.agent_client.post(
            f'/files/{self.pending.pk}/status/', {'status': 'active'},
        )
        self.assertRedirects(
            plain_agent, '/admin-login/', fetch_redirect_response=False,
        )
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, 'pending')

        anon = Client().post(
            f'/files/{self.pending.pk}/status/', {'status': 'active'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(anon.status_code, 401)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, 'pending')

        for invalid in ('void', 'cancelled', 'bogus', ''):
            response = self._post_status(self.broker_client, self.pending, invalid)
            self.assertEqual(response.status_code, 400, invalid)
            self.assertFalse(response.json()['ok'])
            self.pending.refresh_from_db()
            self.assertEqual(self.pending.status, 'pending')
        self.assertFalse(AuditLog.objects.filter(
            action='File status changed', object_id=str(self.pending.pk),
        ).exists())

        # Completed files are locked.
        completed = self._post_status(self.broker_client, self.completed, 'sold')
        self.assertEqual(completed.status_code, 400)
        self.assertIn('Completed / 100% files are locked', completed.json()['error'])
        self.completed.refresh_from_db()
        self.assertEqual(self.completed.status, 'active')

        # Unapproved review files cannot bypass the review workflow.
        under_review = create_file(
            self.agent, '104 Review Road', status='pending',
            review_status='under_review', created_by=self.agent.user,
        )
        review_response = self._post_status(self.broker_client, under_review, 'active')
        self.assertEqual(review_response.status_code, 400)
        self.assertIn('Only approved files', review_response.json()['error'])
        under_review.refresh_from_db()
        self.assertEqual(under_review.status, 'pending')

        # Cancelled and Void files must use the dedicated Reactivate workflow.
        cancelled_file = create_file(self.agent, '105 Cancelled Road', status='active')
        cancel_response = self.broker_client.post(
            f'/files/{cancelled_file.pk}/cancel/', {'reason': 'Deal fell through'},
        )
        self.assertEqual(cancel_response.status_code, 302)
        cancelled_quick = self._post_status(self.broker_client, cancelled_file, 'pending')
        self.assertEqual(cancelled_quick.status_code, 400)
        self.assertIn('Reactivate File workflow', cancelled_quick.json()['error'])
        cancelled_file.refresh_from_db()
        self.assertEqual(cancelled_file.status, 'cancelled')
        self.assertFalse(AuditLog.objects.filter(
            action='File status changed', object_id=str(cancelled_file.pk),
        ).exists())

        void_file = create_file(self.agent, '106 Void Road', status='active')
        self.broker_client.post(
            f'/files/{void_file.pk}/void/', {'reason': 'Duplicate mistake'},
        )
        void_quick = self._post_status(self.broker_client, void_file, 'pending')
        self.assertEqual(void_quick.status_code, 400)
        self.assertIn('Reactivate File workflow', void_quick.json()['error'])
        void_file.refresh_from_db()
        self.assertEqual(void_file.status, 'void')

        # GET and missing file handling.
        self.assertEqual(
            self.broker_client.get(f'/files/{self.pending.pk}/status/').status_code, 405,
        )
        missing = self._post_status(self.broker_client, self.pending, 'active')
        self.assertEqual(missing.status_code, 200)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, 'active')
        # Remove only this isolated test row to verify JSON 404 behavior.
        pk_before = self.pending.pk
        TransactionFile.objects.filter(pk=pk_before).delete()
        not_found = self.broker_client.post(
            f'/files/{pk_before}/status/', {'status': 'sold'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(not_found.status_code, 404)
        self.assertFalse(not_found.json()['ok'])

    def test_quick_status_post_requires_csrf_token(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        page = csrf_client.get('/files/')
        self.assertEqual(page.status_code, 200)
        self.assertIn('quick-file-status-select', page.content.decode())
        url = f'/files/{self.pending.pk}/status/'
        rejected = csrf_client.post(
            url, {'status': 'active'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(rejected.status_code, 403)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, 'pending')
        token = csrf_client.cookies['csrftoken'].value
        accepted = csrf_client.post(
            url, {'status': 'active'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(accepted.status_code, 200)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, 'active')

    def test_finalize_workflow_and_existing_edit_status_audit_stay_intact(self):
        # The quick popup does not replace the dedicated finalize workflow.
        response = self.broker_client.post(f'/files/{self.pending.pk}/finalize/')
        self.assertRedirects(
            response, f'/files/{self.pending.pk}/?tab=details',
            fetch_redirect_response=False,
        )
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, 'active')
        self.assertTrue(AuditLog.objects.filter(
            action='File finalized for billing', object_id=str(self.pending.pk),
        ).exists())
        self.assertFalse(AuditLog.objects.filter(
            action='File status changed', object_id=str(self.pending.pk),
        ).exists())
        # Cancel still requires a reason and retains its dedicated audit action.
        cancel_missing = self.broker_client.post(
            f'/files/{self.pending.pk}/cancel/', {'reason': '   '},
        )
        self.assertEqual(cancel_missing.status_code, 200)
        self.pending.refresh_from_db()
        self.assertEqual(self.pending.status, 'active')
        self.assertFalse(AuditLog.objects.filter(
            action='File cancelled', object_id=str(self.pending.pk),
        ).exists())
