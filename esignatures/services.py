import base64
import binascii
import io
import ipaddress
from datetime import date

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from .consent import TEST_CONSENT_VERSION
from .models import SignatureField, Signer, SigningEvent, SigningRequest

MAX_IMAGE_DATA_LENGTH = 1_500_000


def validate_drawn_image(value):
    """Return decoded PNG/JPEG bytes, or raise ValueError for unsafe input."""
    if not value or len(value) > MAX_IMAGE_DATA_LENGTH:
        raise ValueError('Draw the signature or initials on this device.')
    header, separator, encoded = value.partition(',')
    if not separator or header not in ('data:image/png;base64', 'data:image/jpeg;base64'):
        raise ValueError('Only a drawn PNG or JPEG image is accepted.')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError('The drawn image could not be read.') from exc
    if not raw.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff')):
        raise ValueError('The drawn image format is invalid.')
    return raw


def field_is_complete(field, signer):
    if field.kind in (SignatureField.Kind.SIGNATURE, SignatureField.Kind.INITIALS):
        return bool(field.text_value)
    if field.kind == SignatureField.Kind.CHECKBOX:
        return field.checkbox_value
    return bool(field.text_value.strip())


def incomplete_fields(signer):
    return [field for field in signer.fields.all() if field.required and not field_is_complete(field, signer)]


def serialise_field(field):
    return {
        'id': str(field.id),
        'signer_id': str(field.signer_id),
        'kind': field.kind,
        'page': field.page,
        'x': field.x,
        'y': field.y,
        'width': field.width,
        'height': field.height,
        'required': field.required,
        'text_value': field.text_value,
        'checkbox_value': field.checkbox_value,
    }


def save_layout(signing_request, rows):
    """Validate and atomically replace the admin-authored draft layout."""
    if signing_request.status != SigningRequest.Status.DRAFT:
        raise ValueError('Fields can only be changed while the request is a draft.')
    if not isinstance(rows, list) or len(rows) > 1000:
        raise ValueError('The field layout is invalid.')
    signers = {str(signer.id): signer for signer in signing_request.signers.all()}
    cleaned = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Each field must be an object.')
        signer = signers.get(str(row.get('signer_id', '')))
        if not signer:
            raise ValueError('A field refers to a signer outside this request.')
        kind = row.get('kind')
        if kind not in SignatureField.Kind.values:
            raise ValueError('A field type is invalid.')
        try:
            page = int(row.get('page'))
            x, y = float(row.get('x')), float(row.get('y'))
            width, height = float(row.get('width')), float(row.get('height'))
        except (TypeError, ValueError) as exc:
            raise ValueError('Field positions must be numeric.') from exc
        if not 1 <= page <= signing_request.page_count:
            raise ValueError('A field is on a page outside this document.')
        if not (0 <= x <= 1 and 0 <= y <= 1 and 0.01 <= width <= 1 and 0.01 <= height <= 1):
            raise ValueError('Field positions or sizes are outside the page.')
        if x + width > 1.001 or y + height > 1.001:
            raise ValueError('A field extends beyond the page boundary.')
        cleaned.append({
            'signer': signer, 'kind': kind, 'page': page,
            'x': x, 'y': y, 'width': width, 'height': height,
            'required': bool(row.get('required', True)),
        })
    with transaction.atomic():
        signing_request.signers.prefetch_related('fields').all()
        SignatureField.objects.filter(signer__request=signing_request).delete()
        fields = [SignatureField(**row) for row in cleaned]
        SignatureField.objects.bulk_create(fields)
    return list(SignatureField.objects.filter(signer__request=signing_request).select_related('signer'))


def validate_ready_to_send(signing_request):
    signers = list(signing_request.signers.prefetch_related('fields'))
    if not signers:
        return 'Add at least one signer before sending.'
    if signing_request.status != SigningRequest.Status.DRAFT:
        return 'Only a draft request can be sent.'
    for signer in signers:
        if not signer.fields.all():
            return f'Place at least one field for {signer.name} ({signer.role}).'
    return None


def mark_sent(signing_request):
    error = validate_ready_to_send(signing_request)
    if error:
        raise ValueError(error)
    now = timezone.now()
    signing_request.status = SigningRequest.Status.SENT
    signing_request.sent_at = now
    signing_request.save(update_fields=['status', 'sent_at'])
    SigningEvent.objects.create(request=signing_request, kind=SigningEvent.Kind.SENT)


def request_client_metadata(request):
    candidate = request.META.get('REMOTE_ADDR', '')
    if settings.TRUST_X_FORWARDED_FOR and request.META.get('HTTP_X_FORWARDED_FOR'):
        candidate = request.META['HTTP_X_FORWARDED_FOR'].split(',')[0].strip()
    try:
        address = str(ipaddress.ip_address(candidate)) if candidate else None
    except ValueError:
        address = None
    return address, request.META.get('HTTP_USER_AGENT', '')[:512]


def finish_signer(signer, values, signature_data, initials_data, *, ip_address_value=None, user_agent=''):
    """Persist one signer's values and generate the final PDF when all finish."""
    signing_request = signer.request
    if signing_request.status in (SigningRequest.Status.DRAFT, SigningRequest.Status.COMPLETED, SigningRequest.Status.DECLINED):
        raise ValueError('This request is not open for signing.')
    if signer.status != Signer.Status.PENDING:
        raise ValueError('This signing role has already been completed or declined.')
    if not isinstance(values, dict):
        raise ValueError('The submitted field data is invalid.')
    fields = list(signer.fields.all())
    by_id = {str(field.id): field for field in fields}
    if set(values) - set(by_id):
        raise ValueError('A submitted field does not belong to this signer.')

    if any(field.kind == SignatureField.Kind.SIGNATURE and field.required for field in fields) or signature_data:
        validate_drawn_image(signature_data)
    if any(field.kind == SignatureField.Kind.INITIALS and field.required for field in fields) or initials_data:
        validate_drawn_image(initials_data)

    today = timezone.localdate().isoformat()
    for field in fields:
        value = values.get(str(field.id), {})
        if not isinstance(value, dict):
            raise ValueError('A submitted field value is invalid.')
        if field.kind in (SignatureField.Kind.SIGNATURE, SignatureField.Kind.INITIALS):
            field.text_value = signature_data if field.kind == SignatureField.Kind.SIGNATURE else initials_data
        elif field.kind == SignatureField.Kind.CHECKBOX:
            field.checkbox_value = value.get('value') is True
        elif field.kind == SignatureField.Kind.FULL_NAME:
            field.text_value = str(value.get('value', signer.name)).strip()[:4000]
        elif field.kind == SignatureField.Kind.DATE_SIGNED:
            raw_date = str(value.get('value', today)).strip()
            if not raw_date:
                field.text_value = ''
            else:
                try:
                    field.text_value = date.fromisoformat(raw_date).isoformat()
                except ValueError as exc:
                    raise ValueError('Enter a valid date in the Date signed field.') from exc
        else:
            field.text_value = str(value.get('value', '')).strip()[:4000]

    missing = [field.get_kind_display() for field in fields if field.required and not field_is_complete(field, signer)]
    if missing:
        raise ValueError('Complete all required fields: ' + ', '.join(missing) + '.')

    now = timezone.now()
    with transaction.atomic():
        SignatureField.objects.bulk_update(fields, ['text_value', 'checkbox_value', 'updated_at'])
        signer.signature_data = signature_data
        signer.initials_data = initials_data
        signer.status = Signer.Status.SIGNED
        signer.signed_at = now
        signer.consent_accepted_at = now
        signer.consent_version = TEST_CONSENT_VERSION
        signer.ip_address = ip_address_value
        signer.user_agent = user_agent[:512]
        signer.save(update_fields=[
            'signature_data', 'initials_data', 'status', 'signed_at',
            'consent_accepted_at', 'consent_version', 'ip_address', 'user_agent',
        ])
        SigningEvent.objects.create(
            request=signing_request, signer=signer, kind=SigningEvent.Kind.CONSENT,
            detail=f'Placeholder test notice {TEST_CONSENT_VERSION}',
        )
        SigningEvent.objects.create(request=signing_request, signer=signer, kind=SigningEvent.Kind.SIGNED)
        refresh_status(signing_request)
    return signing_request


def refresh_status(signing_request):
    signing_request.refresh_from_db()
    signers = list(signing_request.signers.all())
    if any(s.status == Signer.Status.DECLINED for s in signers):
        signing_request.status = SigningRequest.Status.DECLINED
        if not signing_request.declined_at:
            signing_request.declined_at = timezone.now()
        signing_request.save(update_fields=['status', 'declined_at'])
        return
    if signers and all(s.status == Signer.Status.SIGNED for s in signers):
        signing_request.status = SigningRequest.Status.COMPLETED
        signing_request.completed_at = timezone.now()
        signing_request.save(update_fields=['status', 'completed_at'])
        generate_completed_pdf(signing_request)
        SigningEvent.objects.create(request=signing_request, kind=SigningEvent.Kind.COMPLETED)
        from .certificates import store_certificate
        store_certificate(signing_request)
    elif any(s.status == Signer.Status.SIGNED for s in signers):
        signing_request.status = SigningRequest.Status.PARTIALLY_SIGNED
        signing_request.save(update_fields=['status'])
    else:
        signing_request.status = SigningRequest.Status.SENT
        signing_request.save(update_fields=['status'])


def decline_signer(signer):
    signing_request = signer.request
    if signing_request.status in (SigningRequest.Status.DRAFT, SigningRequest.Status.COMPLETED, SigningRequest.Status.DECLINED):
        raise ValueError('This request can no longer be declined.')
    if signer.status != Signer.Status.PENDING:
        raise ValueError('This signing role has already been completed or declined.')
    now = timezone.now()
    with transaction.atomic():
        signer.status = Signer.Status.DECLINED
        signer.declined_at = now
        signer.save(update_fields=['status', 'declined_at'])
        signing_request.status = SigningRequest.Status.DECLINED
        signing_request.declined_at = now
        signing_request.save(update_fields=['status', 'declined_at'])
        SigningEvent.objects.create(request=signing_request, signer=signer, kind=SigningEvent.Kind.DECLINED)


def _field_image(data):
    return ImageReader(io.BytesIO(validate_drawn_image(data)))


def generate_completed_pdf(signing_request):
    """Overlay submitted values without modifying the uploaded source PDF."""
    with signing_request.original_pdf.open('rb') as source_file:
        source_bytes = source_file.read()
    reader = PdfReader(io.BytesIO(source_bytes), strict=False)
    writer = PdfWriter()
    fields_by_page = {page: [] for page in range(1, len(reader.pages) + 1)}
    fields = SignatureField.objects.filter(signer__request=signing_request).select_related('signer')
    for field in fields:
        if field_is_complete(field, field.signer):
            fields_by_page[field.page].append(field)

    for number, original_page in enumerate(reader.pages, start=1):
        page_fields = fields_by_page.get(number, [])
        if page_fields:
            width = float(original_page.mediabox.width)
            height = float(original_page.mediabox.height)
            output = io.BytesIO()
            overlay = canvas.Canvas(output, pagesize=(width, height))
            overlay.setTitle(f'{signing_request.title} — Demo / Test Mode')
            for field in page_fields:
                x = field.x * width
                box_width = field.width * width
                box_height = field.height * height
                y = (1 - field.y - field.height) * height
                if field.kind in (SignatureField.Kind.SIGNATURE, SignatureField.Kind.INITIALS):
                    overlay.drawImage(
                        _field_image(field.text_value), x, y,
                        width=box_width, height=box_height,
                        preserveAspectRatio=True, mask='auto', anchor='c',
                    )
                elif field.kind == SignatureField.Kind.CHECKBOX:
                    overlay.setStrokeColorRGB(0.08, 0.18, 0.35)
                    overlay.setLineWidth(max(1, box_width * 0.06))
                    overlay.line(x, y, x + box_width, y + box_height)
                    overlay.line(x, y + box_height, x + box_width, y)
                else:
                    font_size = min(12, max(6, box_height * 0.55))
                    overlay.setFont('Helvetica', font_size)
                    overlay.setFillColorRGB(0.08, 0.18, 0.35)
                    value = field.text_value
                    while value and overlay.stringWidth(value, 'Helvetica', font_size) > box_width:
                        value = value[:-1]
                    overlay.drawString(x + 2, y + max(1, (box_height - font_size) / 2), value)
            overlay.save()
            output.seek(0)
            overlay_page = PdfReader(output).pages[0]
            original_page.merge_page(overlay_page)
        writer.add_page(original_page)
    writer.add_metadata({
        '/Title': f'{signing_request.title} — Demo / Test Mode',
        '/Subject': 'CB Elite demonstration only — not for real transactions',
    })
    result = io.BytesIO()
    writer.write(result)
    filename = f'{signing_request.pk}-completed.pdf'
    signing_request.completed_pdf.save(filename, ContentFile(result.getvalue()), save=True)
