from unittest.mock import patch

from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from core.models import AuditLog
from tests.helpers import create_admin, create_agent, create_file
from transactions.models import FileReviewComment
from transactions.operations import sync_file_assignments


class FileMessageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.office = create_admin('office@example.test', first='Alex')
        cls.broker = create_admin('broker@example.test', designation='broker')
        cls.agent = create_agent('lee@example.test', first='Lee')
        cls.other = create_agent('other@example.test', first='Other')
        cls.file = create_file(cls.agent, '100 Example Road', created_by=cls.office,
                               comments='Office history', commission_note='Private figures')
        cls.send = reverse('file_review_comment', args=[cls.file.pk])
        cls.reply = reverse('file_review_reply', args=[cls.file.pk])
        cls.read = reverse('file_messages_read', args=[cls.file.pk])
        cls.updates = reverse('file_message_updates')
        cls.chat = reverse('agent_file_detail', args=[cls.file.pk]) + '?tab=details#review-conversation'
        cls.ajax = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}

    def setUp(self):
        self.client.force_login(self.office)
        self.agent_client = Client()
        self.agent_client.force_login(self.agent.user)

    def test_only_author_can_withdraw_chat_including_unread_previews(self):
        self.client.post(self.send, {'comment': 'Posted in error'})
        item = self.file.review_comments.get()
        url = reverse('file_message_delete', args=[self.file.pk, 'chat', item.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertContains(self.client.get(self.file.get_absolute_url()), url)
        self.assertContains(self.agent_client.get(self.chat), 'Agent chat')
        self.assertNotContains(self.agent_client.get(self.chat), url)
        self.assertEqual(self.agent_client.post(url).status_code, 404)
        self.assertTrue(item.unread_by.exists())
        self.assertTrue(self.client.post(url, **self.ajax).json()['ok'])
        self.assertFalse(self.file.review_comments.exists())
        self.assertFalse(item.unread_by.exists())
        self.assertNotContains(self.agent_client.get(self.chat), 'Posted in error')
        self.assertNotIn('Posted in error', self.agent_client.get(self.updates).json()['alerts'])
        self.assertTrue(FileReviewComment.all_messages.get(pk=item.pk).deleted_at)
        self.assertFalse(AuditLog.objects.filter(summary__contains='Posted in error').exists())
        self.agent_client.post(self.reply, {'comment': 'Replacement'})
        replacement = self.file.review_comments.get()
        poll = self.client.get(self.updates, {'file': self.file.pk, 'messages': 1, 'addressed': 0,
                                              'last_message': item.pk}).json()
        self.assertIn('Replacement', poll['messages'])
        remove = reverse('file_message_delete', args=[self.file.pk, 'chat', replacement.pk])
        self.assertEqual(self.client.post(remove).status_code, 404)
        self.assertEqual(self.agent_client.post(remove).status_code, 302)
        self.assertFalse(self.file.review_comments.exists())

    def test_cancelled_chat_is_read_only(self):
        self.agent_client.post(self.reply, {'comment': 'Earlier reply'})
        item = self.file.review_comments.get()
        self.file.status = 'cancelled'
        self.file.save(update_fields=['status'])
        url = reverse('file_message_delete', args=[self.file.pk, 'chat', item.pk])
        self.assertEqual(self.agent_client.post(url).status_code, 404)
        self.assertTrue(self.file.review_comments.exists())

    def test_internal_note_deletion_is_scoped_and_removed_from_print(self):
        post = reverse('file_internal_comment_post', args=[self.file.pk])
        self.client.post(post, {'body': 'Private typo'})
        note = self.file.internal_comments.get()
        url = reverse('file_message_delete', args=[self.file.pk, 'internal', note.pk])
        other_file = create_file(self.agent, 'Separate file')
        wrong = reverse('file_message_delete', args=[other_file.pk, 'internal', note.pk])
        self.assertEqual(self.client.post(wrong).status_code, 404)
        self.assertEqual(self.agent_client.post(url).status_code, 404)
        self.client.force_login(self.broker)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.client.force_login(self.office)
        poll = self.client.get(self.updates, {'file': self.file.pk, 'notes': 0}).json()
        self.assertIn(url, poll['notes'])
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertNotContains(self.client.get(reverse('file_internal_comments_print', args=[self.file.pk])),
                               'Private typo')
        self.assertFalse(self.file.internal_comments.exists())
        self.assertFalse(AuditLog.objects.filter(summary__contains='Private typo').exists())

    def test_open_correction_cannot_be_withdrawn_to_bypass_review(self):
        correction = self.file.review_comments.create(author=self.office, body='Missing proof',
                                                      is_correction_request=True)
        url = reverse('file_message_delete', args=[self.file.pk, 'chat', correction.pk])
        self.assertNotContains(self.client.get(self.file.get_absolute_url()), url)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertTrue(self.file.review_comments.filter(is_resolved=False).exists())

    def test_office_created_file_chat_bell_email_and_read(self):
        self.assertContains(self.client.get(self.file.get_absolute_url()), self.send)
        self.assertContains(self.agent_client.get(self.chat), self.reply)
        body = 'Missing FINTRAC <script>private()</script>'
        with self.captureOnCommitCallbacks(execute=True):
            sent = self.client.post(self.send, {'comment': body}, **self.ajax)
            self.assertEqual(mail.outbox, [])
        self.assertIn('Mark addressed', sent.json()['messages'])
        self.assertNotIn('<script>', sent.json()['messages'])
        message = self.file.review_comments.get()
        self.assertEqual(list(message.unread_by.all()), [self.agent.user])
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, [self.agent.user.email])
        link = reverse('agent_login') + f'?conversation={self.file.pk}'
        self.assertIn('http://testserver' + link, email.body)
        for private in (self.file.address, 'FINTRAC', self.file.comments, self.file.commission_note):
            self.assertNotIn(private, email.body)
        self.assertRedirects(self.agent_client.get(link), self.chat, fetch_redirect_response=False)
        page = self.agent_client.get('/my-files/')
        self.assertContains(page, self.chat)
        self.assertContains(page, 'Missing FINTRAC &lt;script&gt;')
        self.assertEqual(page.context['sidebar_notification_count'], 1)
        change = self.agent_client.get(self.updates, {'file': self.file.pk, 'messages': 0, 'notes': 0})
        self.assertIn('no-store', change['Cache-Control'])
        data = change.json()
        self.assertIn(self.file.address, data['alerts'])
        self.assertIn('Alex', data['alerts'])
        self.assertIn('Missing FINTRAC &lt;script&gt;', data['messages'])
        self.assertNotIn('Mark addressed', data['messages'])
        self.assertNotIn('notes', data)
        self.assertNotIn(self.file.comments, change.content.decode())
        self.assertNotIn(self.file.commission_note, change.content.decode())
        self.assertFalse(AuditLog.objects.filter(summary__contains='FINTRAC').exists())
        read = self.agent_client.post(self.read, {'through': message.pk}, **self.ajax)
        self.assertEqual(read.json()['read'], [message.pk])
        self.assertEqual(self.agent_client.get('/my-files/').context['sidebar_notification_count'], 0)
        message.refresh_from_db()
        self.assertFalse(message.is_resolved)
        self.assertEqual(message.body, body)

    def test_agent_reply_alerts_active_office_accounts_independently(self):
        create_admin('disabled@example.test', is_active=False)
        with self.captureOnCommitCallbacks(execute=True):
            result = self.agent_client.post(self.reply, {'comment': 'FINTRAC uploaded'}, **self.ajax)
        self.assertIn('FINTRAC uploaded', result.json()['messages'])
        self.assertEqual(mail.outbox, [])
        reply = self.file.review_comments.get()
        self.assertCountEqual(reply.unread_by.all(), [self.office, self.broker])
        page = self.client.get('/overview/')
        self.assertEqual(page.context['sidebar_notification_count'], 1)
        self.assertEqual(page.context['pending_agent_review_count'], 0)
        self.assertContains(page, self.file.get_absolute_url() + '?tab=details#review-conversation')
        self.assertContains(page, 'Agent reply')
        self.assertContains(page, 'FINTRAC uploaded')
        self.client.post(self.read, {'through': reply.pk})
        self.assertEqual(list(reply.unread_by.all()), [self.broker])
        self.assertNotIn('FINTRAC uploaded', self.client.get(self.updates).json()['alerts'])
        self.client.force_login(self.broker)
        self.assertIn('FINTRAC uploaded', self.client.get(self.updates).json()['alerts'])

    def test_assigned_recipients_are_distinct_active_and_still_authorized(self):
        unverified = create_agent('pending@example.test', email_verified=False)
        held = create_agent('held@example.test', status='on_hold')
        sync_file_assignments(self.file, [self.agent, self.other, unverified, held], [])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.send, {'comment': 'Missing signature'})
        message = self.file.review_comments.get()
        self.assertCountEqual(message.unread_by.all(), [self.agent.user, self.other.user, unverified.user])
        self.assertCountEqual([m.to for m in mail.outbox], [[self.agent.user.email], [self.other.user.email]])
        sync_file_assignments(self.file, [self.agent], [])
        self.client.force_login(self.other.user)
        self.assertNotContains(self.client.get('/my-files/'), 'Missing signature')
        self.assertNotIn('Missing signature', self.client.get(self.updates).json()['alerts'])
        self.assertEqual(self.client.get(self.updates, {'file': self.file.pk, 'messages': 0}).status_code, 404)
        self.assertEqual(self.client.post(self.read, {'through': message.pk}).status_code, 404)
        self.assertEqual(self.client.post(self.reply, {'comment': 'Bypass'}).status_code, 404)

    def test_acknowledgement_cannot_clear_newer_messages_other_files_or_another_recipient(self):
        sync_file_assignments(self.file, [self.agent, self.other], [])
        self.client.post(self.send, {'comment': 'First'})
        first = self.file.review_comments.get()
        another = create_file(self.agent, 'Another address')
        self.client.post(reverse('file_review_comment', args=[another.pk]), {'comment': 'Separate'})
        self.client.post(self.send, {'comment': 'Second'})
        self.assertEqual(self.agent_client.post(self.read, {'through': another.review_comments.get().pk}).status_code, 404)
        self.agent_client.post(self.read, {'through': first.pk})
        self.agent_client.post(self.read, {'through': first.pk})
        self.assertCountEqual(self.agent.user.unread_file_messages.values_list('body', flat=True), ['Second', 'Separate'])
        self.assertEqual(self.other.user.unread_file_messages.count(), 2)

    def test_private_notes_have_timestamps_history_and_print_but_no_notifications(self):
        post = reverse('file_internal_comment_post', args=[self.file.pk])
        with self.captureOnCommitCallbacks(execute=True):
            for note in ('Missing Fintrac', 'Fintrac completed'):
                self.client.post(post, {'body': note}, **self.ajax)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(self.file.review_comments.exists())
        request = {'file': self.file.pk, 'messages': 0, 'addressed': 0, 'notes': 0}
        private = self.client.get(self.updates, request).json()
        self.assertEqual(private['alerts'].strip(), '')
        self.assertNotIn('messages', private)
        self.assertLess(private['notes'].index('Missing Fintrac'), private['notes'].index('Fintrac completed'))
        self.assertEqual(private['notes'].count('<time '), 2)
        self.assertNotIn('opacity-0', private['notes'])
        self.assertNotIn('notes', self.client.get(self.updates, {**request, 'notes': 2}).json())
        printed = self.client.get(reverse('file_internal_comments_print', args=[self.file.pk]))
        self.assertContains(printed, 'Missing Fintrac')
        self.assertContains(printed, 'Fintrac completed')
        self.assertNotIn('notes', self.agent_client.get(self.updates, request).json())
        self.assertNotContains(self.agent_client.get(self.chat), 'Missing Fintrac')

    def test_corrections_and_resolution_remain_separate_from_message_reads(self):
        self.file.created_by = self.agent.user
        self.file.review_status = 'under_review'
        self.file.status = 'pending'
        self.file.save()
        self.client.post(self.send, {'comment': 'Fix the date', 'request_corrections': '1'})
        comment = self.file.review_comments.get()
        self.agent_client.post(self.read, {'through': comment.pk})
        self.file.refresh_from_db()
        self.assertEqual(self.file.review_status, 'corrections_requested')
        self.assertFalse(self.file.review_comments.get().is_resolved)
        self.client.post(reverse('file_review_comment_resolve', args=[self.file.pk, comment.pk]))
        result = self.agent_client.get(self.updates, {'file': self.file.pk, 'messages': 1, 'addressed': 0})
        self.assertIn('Addressed', result.json()['messages'])
        self.assertIn('Fix the date', result.json()['messages'])

    def test_existing_request_corrections_action_alerts_the_agent_once(self):
        self.file.created_by = self.agent.user
        self.file.review_status = 'under_review'
        self.file.status = 'pending'
        self.file.save()
        path = reverse('file_request_corrections', args=[self.file.pk])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(path, {'comment': 'Please correct the offer date'})
            self.client.post(path, {'comment': 'Stale retry'})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.agent.user.unread_file_messages.count(), 1)
        self.assertIn('Corrections requested', self.agent_client.get(self.updates).json()['alerts'])

    def test_payout_issue_has_one_existing_notice_and_reading_does_not_release_it(self):
        self.file.representation = 'seller'
        self.file.save()
        self.client.post(reverse('flag_payout_issue', args=[self.file.pk]), {'comment': 'Check signature'})
        issue = self.file.review_comments.get()
        self.assertFalse(issue.unread_by.exists())
        page = self.agent_client.get('/my-files/')
        self.assertContains(page, 'Check Docket')
        self.assertEqual(page.context['sidebar_notification_count'], 1)
        self.agent_client.post(self.read, {'through': issue.pk})
        self.assertFalse(self.file.review_comments.get().is_resolved)
        self.assertContains(self.agent_client.get('/my-files/'), 'Check Docket')

    def test_email_sign_in_only_returns_to_assigned_file(self):
        from secrets import token_hex
        password = token_hex(5)
        user = self.agent.user
        user.set_password(password)
        user.save(update_fields=['password'])
        client = Client()
        link = reverse('agent_login') + f'?conversation={self.file.pk}'
        result = client.post(link, {'username': user.username, 'password': password})
        self.assertRedirects(result, self.chat, fetch_redirect_response=False)
        client.force_login(self.other.user)
        for target in (link, '/agent-login/?conversation=//example.test'):
            self.assertRedirects(client.get(target), reverse('agent_home'), fetch_redirect_response=False)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
                       EMAIL_HOST='smtp.gmail.com', EMAIL_HOST_USER='', EMAIL_HOST_PASSWORD='')
    def test_unconfigured_smtp_does_not_delay_chat(self):
        with patch('accounts.emails.send_message') as send, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.send, {'comment': 'Missing document'}, **self.ajax)
        send.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.agent.user.unread_file_messages.get().body, 'Missing document')

    def test_delivery_failure_does_not_lose_the_message(self):
        with patch('accounts.emails.send_message', side_effect=OSError('mail unavailable')), \
                self.assertLogs('transactions.services', level='WARNING'), \
                self.captureOnCommitCallbacks(execute=True):
            sent = self.client.post(self.send, {'comment': 'Missing document'}, **self.ajax)
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(self.agent.user.unread_file_messages.get().body, 'Missing document')

    def test_no_retroactive_alerts_and_invalid_or_unauthorized_requests(self):
        prior = FileReviewComment.objects.create(file=self.file, author=self.office, body='Earlier note')
        self.assertEqual(self.agent_client.get(self.updates).json()['alerts'].strip(), '')
        self.assertEqual(Client().get(self.updates).status_code, 403)
        self.assertEqual(self.agent_client.get(self.updates, {'viewer': self.office.pk}).status_code, 403)
        self.assertEqual(self.agent_client.get(self.read).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.agent.user)
        self.assertEqual(csrf.post(self.read, {'through': prior.pk}).status_code, 403)
        self.client.post(self.send, {'comment': '  '})
        self.client.post(self.send, {'comment': 'Return', 'request_corrections': '1'})
        self.assertEqual(self.file.review_comments.count(), 1)
        self.client.post(self.send, {'comment': 'Open question'})
        for status in ['cancelled', 'void']:
            self.file.status = status
            self.file.save()
            self.assertEqual(self.agent_client.get(self.updates).json()['alerts'].strip(), '')
            self.client.post(self.send, {'comment': 'Closed'})
            self.agent_client.post(self.reply, {'comment': 'Closed'})
            self.assertEqual(self.file.review_comments.count(), 2)
