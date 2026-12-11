import base64
import io
import json
import logging
import tempfile

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas

from esignatures.log_filters import RedactSigningTokenFilter
from esignatures.models import SignatureField, Signer, SigningEvent, SigningRequest
from esignatures.services import request_client_metadata
from esignatures.storage import private_document_storage
from .helpers import create_admin, create_agent, create_file


def sample_pdf(pages=2):
    output = io.BytesIO()
    pdf = canvas.Canvas(output)
    for page in range(1, pages + 1):
        pdf.drawString(72, 750, f'CB Elite test document — page {page}')
        pdf.drawString(72, 720, 'Fictional demonstration data only.')
        pdf.showPage()
    pdf.save()
    return output.getvalue()


def drawn_image():
    output = io.BytesIO()
    image = Image.new('RGBA', (180, 70), (255, 255, 255, 0))
    draw = ImageDraw.Draw(image)
    draw.line((5, 50, 60, 12, 110, 52, 175, 18), fill=(16, 42, 67, 255), width=3)
    image.save(output, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode()


class ESignatureTestCase(TestCase):
    def setUp(self):
        self.admin = create_admin()
        self.agent = create_agent('agent@example.test')
        self.transaction_file = create_file(self.agent)
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_location = private_document_storage.location
        private_document_storage.location = self.tempdir.name
        self.addCleanup(self._restore_storage)
        self.source_bytes = sample_pdf()

    def _restore_storage(self):
        private_document_storage.location = self.old_location
        self.tempdir.cleanup()

    def make_request(self, status=SigningRequest.Status.SENT):
        signing_request = SigningRequest.objects.create(
            title='Demo purchase agreement', created_by=self.admin,
            transaction_file=self.transaction_file, status=status,
            sent_at=timezone.now() if status != SigningRequest.Status.DRAFT else None,
            page_count=2,
        )
        signing_request.original_pdf.save('test.pdf', ContentFile(self.source_bytes), save=True)
        self.signer_a = Signer.objects.create(request=signing_request, name='Alex Buyer', email='alex@example.test', role='Buyer')
        self.signer_b = Signer.objects.create(request=signing_request, name='Sam Seller', email='sam@example.test', role='Seller')
        return signing_request

    def add_field(self, signer, kind='signature', page=1, required=True, **coordinates):
        values = dict(x=0.1, y=0.15, width=0.25, height=0.07)
        values.update(coordinates)
        return SignatureField.objects.create(signer=signer, kind=kind, page=page, required=required, **values)

    def sign_url(self, signer):
        return reverse('esignature_sign', args=[signer.access_token])

    def finish(self, signer, signature=None, initials=None, consent=True, metadata=None):
        fields = list(signer.fields.all())
        payload = {}
        for field in fields:
            if field.kind == 'checkbox':
                value = True
            elif field.kind == 'date_signed':
                value = '2026-12-08'
            elif field.kind == 'full_name':
                value = signer.name
            elif field.kind == 'text':
                value = f'Test note from {signer.name}'
            else:
                value = ''
            payload[str(field.id)] = {'value': value}
        data = {'payload': json.dumps(payload), 'signature_data': signature or drawn_image(), 'initials_data': initials or drawn_image()}
        if consent:
            data['consent'] = 'yes'
        return self.client.post(self.sign_url(signer), data, **(metadata or {}))


@override_settings(PORTAL_SHOW_ESIGNATURES=True)
class ESignatureAccessAndDashboardTests(ESignatureTestCase):
    def test_dashboard_is_admin_only_and_sidebar_is_scoped(self):
        signing_request = self.make_request()
        self.client.force_login(self.agent.user)
        self.assertRedirects(self.client.get('/e-signatures/'), '/', fetch_redirect_response=False)
        self.assertNotContains(self.client.get('/my-files/'), 'E-Signatures')
        self.client.force_login(self.admin)
        response = self.client.get('/e-signatures/')
        self.assertContains(response, 'E-Signatures')
        self.assertContains(response, 'Demo / Test Mode')
        self.assertContains(response, signing_request.title)
        self.assertContains(response, 'Alex Buyer')

    def test_dashboard_searches_signers_and_filters_status(self):
        visible = self.make_request(SigningRequest.Status.PARTIALLY_SIGNED)
        other = SigningRequest.objects.create(title='Another document', status=SigningRequest.Status.DRAFT)
        self.client.force_login(self.admin)
        response = self.client.get('/e-signatures/?q=Alex')
        self.assertContains(response, visible.title)
        self.assertNotContains(response, other.title)
        response = self.client.get('/e-signatures/?status=draft')
        self.assertNotContains(response, visible.title)
        self.assertContains(response, other.title)

    def test_create_accepts_multiple_roles_for_same_email_and_linked_file(self):
        self.client.force_login(self.admin)
        response = self.client.post('/e-signatures/new/', {
            'title': 'Two-role demo', 'original_pdf': SimpleUploadedFile('demo.pdf', self.source_bytes, content_type='application/pdf'),
            'transaction_file': self.transaction_file.pk,
            'signers-TOTAL_FORMS': '2', 'signers-INITIAL_FORMS': '0', 'signers-MIN_NUM_FORMS': '1', 'signers-MAX_NUM_FORMS': '1000',
            'signers-0-name': 'Dual Person', 'signers-0-email': 'DUAL@EXAMPLE.TEST', 'signers-0-role': 'Buyer',
            'signers-1-name': 'Dual Person', 'signers-1-email': 'dual@example.test', 'signers-1-role': 'Witness',
        })
        signing_request = SigningRequest.objects.get(title='Two-role demo')
        self.assertRedirects(response, reverse('esignature_prepare', args=[signing_request.pk]))
        self.assertEqual(signing_request.page_count, 2)
        self.assertEqual(signing_request.transaction_file, self.transaction_file)
        self.assertEqual(signing_request.signers.count(), 2)
        self.assertEqual(set(signing_request.signers.values_list('role', flat=True)), {'Buyer', 'Witness'})
        self.assertNotEqual(self.signer_token(signing_request, 'Buyer'), self.signer_token(signing_request, 'Witness'))

    @staticmethod
    def signer_token(signing_request, role):
        return signing_request.signers.get(role=role).access_token

    def test_invalid_pdf_is_rejected_with_form_error(self):
        self.client.force_login(self.admin)
        response = self.client.post('/e-signatures/new/', {
            'title': 'Not a PDF', 'original_pdf': SimpleUploadedFile('fake.pdf', b'not a pdf'),
            'signers-TOTAL_FORMS': '1', 'signers-INITIAL_FORMS': '0', 'signers-MIN_NUM_FORMS': '1', 'signers-MAX_NUM_FORMS': '1000',
            'signers-0-name': 'Test', 'signers-0-email': 'test@example.test', 'signers-0-role': 'Buyer',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'could not be read as a valid PDF')
        self.assertFalse(SigningRequest.objects.exists())

    def test_access_log_filter_redacts_signing_tokens(self):
        token = 'secret-token-value_123'
        record = logging.LogRecord(
            'django.server', logging.INFO, '', 0,
            '"GET /sign/' + token + '/document/ HTTP/1.1" 200', (), None,
        )
        self.assertTrue(RedactSigningTokenFilter().filter(record))
        self.assertEqual(record.getMessage(), '"GET /sign/[redacted]/document/ HTTP/1.1" 200')
        self.assertNotIn(token, record.getMessage())

    def test_forwarded_ip_is_ignored_unless_proxy_is_explicitly_trusted(self):
        request = RequestFactory().get(
            '/', REMOTE_ADDR='198.51.100.20', HTTP_X_FORWARDED_FOR='203.0.113.99',
            HTTP_USER_AGENT='Demo device',
        )
        self.assertEqual(request_client_metadata(request), ('198.51.100.20', 'Demo device'))
        with override_settings(TRUST_X_FORWARDED_FOR=True):
            self.assertEqual(request_client_metadata(request), ('203.0.113.99', 'Demo device'))

    def test_private_documents_and_mutations_require_admin(self):
        signing_request = self.make_request(SigningRequest.Status.DRAFT)
        self.client.force_login(self.agent.user)
        self.assertRedirects(self.client.get(reverse('esignature_original', args=[signing_request.pk])), '/', fetch_redirect_response=False)
        response = self.client.post(reverse('esignature_send', args=[signing_request.pk]))
        self.assertRedirects(response, '/', fetch_redirect_response=False)
        signing_request.refresh_from_db()
        self.assertEqual(signing_request.status, SigningRequest.Status.DRAFT)
        response = self.client.get('/static/../private_media/' + signing_request.original_pdf.name)
        self.assertEqual(response.status_code, 404)


@override_settings(PORTAL_SHOW_ESIGNATURES=True)
class ESignaturePreparationTests(ESignatureTestCase):
    def setUp(self):
        super().setUp()
        self.signing_request = self.make_request(SigningRequest.Status.DRAFT)
        self.client.force_login(self.admin)

    def test_prepare_renders_pdf_tools_and_private_pdf_url(self):
        response = self.client.get(reverse('esignature_prepare', args=[self.signing_request.pk]))
        self.assertContains(response, 'Signature')
        self.assertContains(response, 'Initials')
        self.assertContains(response, 'Checkbox')
        self.assertContains(response, 'Demo / Test Mode')
        self.assertContains(response, reverse('esignature_original', args=[self.signing_request.pk]) + '?inline=1')
        pdf = self.client.get(reverse('esignature_original', args=[self.signing_request.pk]) + '?inline=1')
        self.assertEqual(pdf['Content-Type'], 'application/pdf')
        self.assertIn('inline', pdf['Content-Disposition'])
        self.assertEqual(pdf['Cache-Control'], 'private, no-store')

    def test_layout_saves_multiple_fields_with_exact_normalized_positions(self):
        rows = [
            {'signer_id': str(self.signer_a.id), 'kind': 'signature', 'page': 1, 'x': 0.12, 'y': 0.22, 'width': 0.3, 'height': 0.08, 'required': True},
            {'signer_id': str(self.signer_a.id), 'kind': 'initials', 'page': 2, 'x': 0.55, 'y': 0.65, 'width': 0.14, 'height': 0.06, 'required': True},
            {'signer_id': str(self.signer_b.id), 'kind': 'checkbox', 'page': 1, 'x': 0.7, 'y': 0.3, 'width': 0.04, 'height': 0.04, 'required': False},
        ]
        response = self.client.post(
            reverse('esignature_fields_save', args=[self.signing_request.pk]),
            data=json.dumps({'fields': rows}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        saved = list(SignatureField.objects.filter(signer__request=self.signing_request))
        self.assertEqual(len(saved), 3)
        initials = next(field for field in saved if field.kind == 'initials')
        self.assertEqual((initials.page, initials.x, initials.y, initials.width, initials.height), (2, 0.55, 0.65, 0.14, 0.06))
        self.assertTrue(response.json()['fields'][0]['id'])

    def test_layout_rejects_cross_request_signers_and_out_of_bounds_fields(self):
        other = self.make_request(SigningRequest.Status.DRAFT)
        base = {'kind': 'signature', 'page': 1, 'x': 0.9, 'y': 0.2, 'width': 0.3, 'height': 0.08}
        for signer_id in (str(other.signers.first().id), str(self.signer_a.id)):
            response = self.client.post(
                reverse('esignature_fields_save', args=[self.signing_request.pk]),
                data=json.dumps({'fields': [{**base, 'signer_id': signer_id}]}), content_type='application/json',
            )
            self.assertEqual(response.status_code, 400)
        self.assertFalse(SignatureField.objects.filter(signer__request=self.signing_request).exists())

    def test_send_requires_fields_then_locks_layout(self):
        response = self.client.post(reverse('esignature_send', args=[self.signing_request.pk]), follow=True)
        self.assertContains(response, 'Place at least one field')
        self.add_field(self.signer_a)
        self.add_field(self.signer_b)
        response = self.client.post(reverse('esignature_send', args=[self.signing_request.pk]))
        self.assertRedirects(response, reverse('esignature_detail', args=[self.signing_request.pk]))
        self.signing_request.refresh_from_db()
        self.assertEqual(self.signing_request.status, SigningRequest.Status.SENT)
        self.assertIsNotNone(self.signing_request.sent_at)
        self.assertTrue(self.signing_request.events.filter(kind=SigningEvent.Kind.SENT).exists())
        response = self.client.post(
            reverse('esignature_fields_save', args=[self.signing_request.pk]),
            data=json.dumps({'fields': []}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)


@override_settings(PORTAL_SHOW_ESIGNATURES=True)
class ESignatureWorkflowTests(ESignatureTestCase):
    def setUp(self):
        super().setUp()
        self.signing_request = self.make_request()
        for signer in (self.signer_a, self.signer_b):
            self.add_field(signer, 'signature', page=1)
            self.add_field(signer, 'initials', page=2, width=0.14, height=0.06)
            self.add_field(signer, 'signature', page=2, y=0.25)
            self.add_field(signer, 'initials', page=1, y=0.25, width=0.14, height=0.06)
            self.add_field(signer, 'full_name', page=1, y=0.45, height=0.04)
            self.add_field(signer, 'date_signed', page=1, y=0.55, height=0.04)
        self.add_field(self.signer_a, 'text', page=2, y=0.35)
        self.add_field(self.signer_b, 'checkbox', page=2, y=0.4, width=0.04, height=0.04)

    def test_signing_page_uses_secure_token_and_shows_only_own_fields(self):
        response = self.client.get(self.sign_url(self.signer_a))
        self.assertContains(response, 'Alex Buyer')
        self.assertContains(response, 'placeholder electronic-record and signature consent wording')
        self.assertContains(response, 'DEMO / TEST MODE')
        self.signer_a.refresh_from_db()
        self.assertIsNotNone(self.signer_a.viewed_at)
        self.assertGreaterEqual(len(self.signer_a.access_token), 60)
        self.assertEqual(response.wsgi_request.path, '/sign/[redacted]/')
        self.assertNotIn(self.signer_a.access_token, response.wsgi_request.path)
        self.assertEqual(SignatureField.objects.filter(signer=self.signer_a).count(), 7)
        self.assertEqual(len(json.loads(response.context['fields_json'] if isinstance(response.context['fields_json'], str) else json.dumps(response.context['fields_json']))), 7)
        document = self.client.get(reverse('esignature_signing_document', args=[self.signer_a.access_token]))
        self.assertEqual(document.status_code, 200)
        self.assertEqual(self.client.get('/sign/not-a-real-token/').status_code, 404)

    def test_two_signers_complete_pdf_and_certificate_with_real_events(self):
        first_view = self.client.get(self.sign_url(self.signer_a))
        self.assertEqual(first_view.status_code, 200)
        response = self.finish(self.signer_a, metadata={
            'REMOTE_ADDR': '203.0.113.42', 'HTTP_USER_AGENT': 'CB Elite Demo Mobile Browser',
        })
        self.assertRedirects(response, self.sign_url(self.signer_a))
        self.signing_request.refresh_from_db()
        self.assertEqual(self.signing_request.status, SigningRequest.Status.PARTIALLY_SIGNED)
        self.assertFalse(self.signing_request.completed_pdf)
        self.assertFalse(self.signing_request.certificate_pdf)
        self.assertFalse(SigningEvent.objects.filter(request=self.signing_request, kind='completed').exists())
        review = self.client.get(self.sign_url(self.signer_a))
        self.assertContains(review, 'Document and your assigned fields')
        self.assertContains(review, 'esignature_readonly.js')
        self.assertNotContains(review, 'id="finish-form"')

        response = self.finish(self.signer_b)
        self.assertRedirects(response, self.sign_url(self.signer_b))
        self.signing_request.refresh_from_db()
        self.signer_a.refresh_from_db(); self.signer_b.refresh_from_db()
        self.assertEqual(self.signing_request.status, SigningRequest.Status.COMPLETED)
        self.assertIsNotNone(self.signing_request.completed_at)
        self.assertTrue(self.signing_request.completed_pdf)
        self.assertTrue(self.signing_request.certificate_pdf)
        self.assertEqual(self.signer_a.ip_address, '203.0.113.42')
        self.assertEqual(self.signer_a.user_agent, 'CB Elite Demo Mobile Browser')
        self.assertIsNotNone(self.signer_a.consent_accepted_at)
        self.assertEqual(self.signer_a.consent_version, 'demo-ersd-2026-12-08-v1')
        self.assertEqual(self.signing_request.events.filter(kind='consent').count(), 2)
        for event in self.signing_request.events.all():
            self.assertNotIn(self.signer_a.access_token, event.detail)
            self.assertNotIn(self.signer_b.access_token, event.detail)
            self.assertNotIn('data:image', event.detail)
        with self.signing_request.original_pdf.open('rb') as source:
            self.assertEqual(source.read(), self.source_bytes)

        with self.signing_request.completed_pdf.open('rb') as completed:
            reader = PdfReader(completed)
            self.assertEqual(len(reader.pages), 2)
            text = '\n'.join(page.extract_text() for page in reader.pages)
            self.assertIn('Alex Buyer', text)
            self.assertIn('Sam Seller', text)
            self.assertIn('Test note from Alex Buyer', text)
            self.assertIn('2026-12-08', text)
            self.assertGreater(len(reader.pages[0].images), 0)
            self.assertGreater(len(reader.pages[1].images), 0)

        self.client.force_login(self.admin)
        detail = self.client.get(reverse('esignature_detail', args=[self.signing_request.pk]))
        self.assertContains(detail, 'Completed')
        self.assertContains(detail, 'Download completed PDF')
        download = self.client.get(reverse('esignature_completed', args=[self.signing_request.pk]))
        self.assertEqual(download.status_code, 200)
        self.assertIn('attachment', download['Content-Disposition'])
        certificate = self.client.get(reverse('esignature_certificate', args=[self.signing_request.pk]))
        certificate_bytes = b''.join(certificate.streaming_content)
        certificate_reader = PdfReader(io.BytesIO(certificate_bytes))
        certificate_text = '\n'.join(page.extract_text() for page in certificate_reader.pages)
        for expected in (
            'DEMO / TEST MODE', str(self.signing_request.pk), 'Alex Buyer', 'alex@example.test',
            'Buyer', 'Sam Seller', 'Seller', 'drawn on device', 'Document pages', '2',
            'Signatures: 4', 'Initials: 4', 'America/Winnipeg', '203.0.113.42',
            'CB Elite Demo Mobile Browser', 'demo-ersd-2026-12-08-v1',
            'Electronic Record and Signature Disclosure', 'Certificate pages',
        ):
            self.assertIn(expected, certificate_text)
        self.assertNotIn('Identity verified', certificate_text)
        self.assertNotIn('Security Checked', certificate_text)
        self.assertNotIn('DocuSign', certificate_text)
        self.assertGreater(sum(len(page.images) for page in certificate_reader.pages), 0)
        with self.signing_request.certificate_pdf.open('rb') as stored_certificate:
            self.assertEqual(stored_certificate.read(), certificate_bytes)

    def test_required_fields_and_consent_are_enforced(self):
        response = self.finish(self.signer_a, consent=False)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Tick the test consent checkbox')
        self.signer_a.refresh_from_db()
        self.assertEqual(self.signer_a.status, Signer.Status.PENDING)
        fields = self.signer_a.fields.all()
        payload = {str(field.id): {'value': False if field.kind == 'checkbox' else ''} for field in fields}
        response = self.client.post(self.sign_url(self.signer_a), {
            'payload': json.dumps(payload), 'signature_data': drawn_image(), 'initials_data': drawn_image(), 'consent': 'yes',
        })
        self.assertContains(response, 'Complete all required fields')
        self.signing_request.refresh_from_db()
        self.assertEqual(self.signing_request.status, SigningRequest.Status.SENT)

    def test_signer_cannot_submit_another_signers_field(self):
        own = self.signer_a.fields.first()
        other = self.signer_b.fields.first()
        response = self.client.post(self.sign_url(self.signer_a), {
            'payload': json.dumps({str(own.id): {'value': ''}, str(other.id): {'value': 'Attack'}}),
            'signature_data': drawn_image(), 'initials_data': drawn_image(), 'consent': 'yes',
        })
        self.assertContains(response, 'does not belong to this signer')
        other.refresh_from_db()
        self.assertEqual(other.text_value, '')

    def test_decline_sets_request_status_and_prevents_other_signers_finishing(self):
        response = self.client.post(self.sign_url(self.signer_a), {'action': 'decline'})
        self.assertRedirects(response, self.sign_url(self.signer_a))
        self.signing_request.refresh_from_db(); self.signer_a.refresh_from_db()
        self.assertEqual(self.signing_request.status, SigningRequest.Status.DECLINED)
        self.assertEqual(self.signer_a.status, Signer.Status.DECLINED)
        self.assertIsNotNone(self.signing_request.declined_at)
        response = self.finish(self.signer_b)
        self.assertContains(response, 'not open for signing')
        self.signing_request.refresh_from_db()
        self.assertFalse(self.signing_request.completed_pdf)
        self.assertFalse(self.signing_request.certificate_pdf)

    def test_completed_and_certificate_downloads_remain_admin_only(self):
        self.finish(self.signer_a); self.finish(self.signer_b)
        self.signing_request.refresh_from_db()
        self.client.force_login(self.agent.user)
        self.assertRedirects(self.client.get(reverse('esignature_completed', args=[self.signing_request.pk])), '/', fetch_redirect_response=False)
        self.assertRedirects(self.client.get(reverse('esignature_certificate', args=[self.signing_request.pk])), '/', fetch_redirect_response=False)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('esignature_completed', args=[self.signing_request.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('esignature_certificate', args=[self.signing_request.pk])).status_code, 200)
