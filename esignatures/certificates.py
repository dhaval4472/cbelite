import base64
import io
from xml.sax.saxutils import escape

from django.core.files.base import ContentFile
from django.utils import timezone
from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .consent import TEST_CONSENT_NOTICE, TEST_DISCLOSURE
from .models import SignatureField

NAVY = colors.HexColor('#102a43')
ACCENT = colors.HexColor('#2563eb')
PALE = colors.HexColor('#f1f5f9')
INK = colors.HexColor('#243b53')
LINE = colors.HexColor('#d9e2ec')


def _dt(value):
    if not value:
        return 'Not recorded'
    return timezone.localtime(value).strftime('%d %b %Y, %I:%M:%S %p %Z (UTC%z)')


def _p(value, style):
    return Paragraph(escape(str(value)), style)


def _rich(value, style):
    """Markup assembled only from fixed labels and explicitly escaped values."""
    return Paragraph(str(value), style)


def _drawing(data, style, label, width=1.65 * inch, height=0.58 * inch):
    if not data:
        return _p(f'{label}: not recorded', style)
    try:
        header, separator, encoded = data.partition(',')
        if not separator:
            raise ValueError
        raw = base64.b64decode(encoded, validate=True)
        return Image(io.BytesIO(raw), width=width, height=height, kind='proportional')
    except (ValueError, TypeError, base64.binascii.Error):
        return _p(f'{label}: recorded but preview unavailable', style)


def _table_style(label_column=False):
    commands = [
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('TEXTCOLOR', (0, 0), (-1, -1), INK),
        ('GRID', (0, 0), (-1, -1), 0.35, LINE),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]
    if label_column:
        commands.extend([
            ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
            ('BACKGROUND', (0, 0), (0, -1), PALE),
        ])
    return TableStyle(commands)


def build_certificate(signing_request, certificate_pages=None):
    signers = list(signing_request.signers.prefetch_related('fields'))
    signature_count = sum(
        field.kind == SignatureField.Kind.SIGNATURE and bool(field.text_value)
        for signer in signers for field in signer.fields.all()
    )
    initials_count = sum(
        field.kind == SignatureField.Kind.INITIALS and bool(field.text_value)
        for signer in signers for field in signer.fields.all()
    )
    output = io.BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=letter,
        rightMargin=0.48 * inch, leftMargin=0.48 * inch,
        topMargin=0.45 * inch, bottomMargin=0.62 * inch,
        title=f'Certificate of Completion — {signing_request.title} — Demo / Test Mode',
        author='CB Elite Brokerage Portal',
        subject='Demonstration only. No identity verification, digital certification, or witnessing is asserted.',
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name='CBTitle', parent=styles['Title'], textColor=NAVY, fontSize=20, leading=23))
    styles.add(ParagraphStyle(name='CBHeading', parent=styles['Heading2'], textColor=NAVY, fontSize=12, leading=15, spaceBefore=12, spaceAfter=5))
    styles.add(ParagraphStyle(name='CBBody', parent=styles['BodyText'], textColor=INK, fontSize=8, leading=11))
    styles.add(ParagraphStyle(name='CBSmall', parent=styles['BodyText'], textColor=INK, fontSize=7, leading=9))
    styles.add(ParagraphStyle(name='CBDemo', parent=styles['BodyText'], alignment=TA_CENTER, textColor=colors.HexColor('#92400e'), fontSize=9, leading=12, fontName='Helvetica-Bold'))

    story = [
        Paragraph('CB ELITE', styles['CBTitle']),
        Paragraph('Certificate of Completion', styles['Heading3']),
        Spacer(1, 6),
        Paragraph('DEMO / TEST MODE', styles['CBDemo']),
        Paragraph(
            'Test documents and test data only. This demo certificate does not certify identity, '
            'digital certification, witnessing, legal validity, or compliance.',
            styles['CBDemo'],
        ),
        Spacer(1, 10),
    ]
    summary = [
        ['Signing request ID', str(signing_request.pk), signing_request.get_status_display()],
        ['Document title', signing_request.title, ''],
        ['Document pages', str(signing_request.page_count), f'Signatures: {signature_count}   Initials: {initials_count}'],
        ['Certificate pages', str(certificate_pages) if certificate_pages else 'Calculating', f'Signer roles: {len(signers)}'],
        ['Time zone', timezone.get_current_timezone_name(), 'CB Elite configured time zone'],
        ['Linked transaction', signing_request.transaction_file.file_number if signing_request.transaction_file else 'None', ''],
    ]
    summary_table = Table(summary, colWidths=[1.25 * inch, 3.75 * inch, 2.5 * inch])
    summary_table.setStyle(_table_style(label_column=True))
    summary_table.setStyle(TableStyle([
        ('SPAN', (1, 1), (2, 1)),
        ('SPAN', (1, 5), (2, 5)),
        ('FONTNAME', (2, 0), (2, 0), 'Helvetica-Bold'),
    ]))
    story.extend([summary_table, Paragraph('Request record', styles['CBHeading'])])

    record_rows = [
        ['Event', 'Recorded status', 'Timestamp'],
        ['Request created', 'Recorded', _dt(signing_request.created_at)],
        ['Request sent for demo signing', 'Recorded' if signing_request.sent_at else 'Not recorded', _dt(signing_request.sent_at)],
        ['Request completed', signing_request.get_status_display(), _dt(signing_request.completed_at)],
    ]
    record_table = Table(record_rows, colWidths=[2.55 * inch, 1.65 * inch, 3.3 * inch], repeatRows=1)
    record_table.setStyle(_table_style())
    record_table.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), PALE), ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold')]))
    story.extend([record_table, Paragraph('Signer events', styles['CBHeading'])])

    header = Table(
        [['Signer and role', 'Recorded demo signature / initials', 'Event timestamps']],
        colWidths=[2.7 * inch, 2.15 * inch, 2.65 * inch],
    )
    header.setStyle(_table_style())
    header.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), PALE), ('FONTNAME', (0, 0), (-1, -1), 'Helvetica-Bold')]))
    story.append(header)

    for index, signer in enumerate(signers, start=1):
        signer_signatures = sum(field.kind == SignatureField.Kind.SIGNATURE and bool(field.text_value) for field in signer.fields.all())
        signer_initials = sum(field.kind == SignatureField.Kind.INITIALS and bool(field.text_value) for field in signer.fields.all())
        identity = [
            _rich(f'<b>{index}. {escape(signer.name)}</b>', styles['CBBody']),
            _p(signer.email, styles['CBBody']),
            _p(f'Role: {signer.role}', styles['CBBody']),
            _p(f'Status: {signer.get_status_display()}', styles['CBBody']),
            Spacer(1, 4),
            _p(f'Signatures: {signer_signatures}   Initials: {signer_initials}', styles['CBSmall']),
            _p(f'IP address: {signer.ip_address or "Not collected"}', styles['CBSmall']),
            _p(f'Device / user agent: {signer.user_agent or "Not collected"}', styles['CBSmall']),
        ]
        drawings = [
            _p('Drawn signature', styles['CBSmall']),
            _drawing(signer.signature_data, styles['CBSmall'], 'Signature'),
            _p('Drawn initials', styles['CBSmall']),
            _drawing(signer.initials_data, styles['CBSmall'], 'Initials', width=1.1 * inch, height=0.42 * inch),
            _p(
                'Signature method: drawn on device' if signer.signature_data or signer.initials_data
                else 'Signature method: form fields only; no drawn image',
                styles['CBSmall'],
            ),
        ]
        timestamps = [
            _rich(f'<b>Sent:</b> {_dt(signing_request.sent_at)}', styles['CBBody']),
            _rich(f'<b>Viewed:</b> {_dt(signer.viewed_at)}', styles['CBBody']),
            _rich(f'<b>Signed:</b> {_dt(signer.signed_at)}', styles['CBBody']),
            _rich(f'<b>Declined:</b> {_dt(signer.declined_at)}', styles['CBBody']),
            Spacer(1, 4),
            _rich(f'<b>Test consent accepted:</b> {_dt(signer.consent_accepted_at)}', styles['CBSmall']),
            _p(f'Notice version: {signer.consent_version or "Not recorded"}', styles['CBSmall']),
        ]
        signer_table = Table([[identity, drawings, timestamps]], colWidths=[2.7 * inch, 2.15 * inch, 2.65 * inch])
        signer_table.setStyle(_table_style())
        story.extend([signer_table, Spacer(1, 6)])

    story.extend([
        Paragraph('Electronic Record and Signature Disclosure — Demo Placeholder', styles['CBHeading']),
        _p(TEST_DISCLOSURE, styles['CBBody']),
        Spacer(1, 5),
        _rich(f'<b>Test notice shown to signers:</b> {escape(TEST_CONSENT_NOTICE)}', styles['CBBody']),
        Spacer(1, 7),
    ])
    acceptance_rows = [['Signer role', 'Accepted timestamp', 'Notice version']]
    for signer in signers:
        acceptance_rows.append([
            f'{signer.name} — {signer.role} <{signer.email}>',
            _dt(signer.consent_accepted_at), signer.consent_version or 'Not recorded',
        ])
    acceptance = Table(acceptance_rows, colWidths=[3.4 * inch, 2.6 * inch, 1.5 * inch], repeatRows=1)
    acceptance.setStyle(_table_style())
    acceptance.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), PALE), ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold')]))
    story.extend([
        acceptance,
        Spacer(1, 9),
        _p(
            'Only events and metadata recorded by this demo are shown. No email delivery, identity '
            'verification, digital signature certificate, trusted timestamp, witnessing, notarization, '
            'or independent security certification is asserted.',
            styles['CBBody'],
        ),
    ])

    def footer(canvas_obj, doc):
        canvas_obj.saveState()
        canvas_obj.setStrokeColor(ACCENT)
        canvas_obj.line(doc.leftMargin, 0.46 * inch, letter[0] - doc.rightMargin, 0.46 * inch)
        canvas_obj.setFont('Helvetica', 7)
        canvas_obj.setFillColor(INK)
        canvas_obj.drawString(doc.leftMargin, 0.3 * inch, 'CB Elite — Demo / Test Mode — Not for real transactions')
        canvas_obj.drawRightString(letter[0] - doc.rightMargin, 0.3 * inch, f'Certificate page {doc.page}')
        canvas_obj.restoreState()

    document.build(story, onFirstPage=footer, onLaterPages=footer)
    data = output.getvalue()
    if certificate_pages is None:
        pages = len(PdfReader(io.BytesIO(data)).pages)
        return build_certificate(signing_request, certificate_pages=pages)
    return data


def store_certificate(signing_request):
    data = build_certificate(signing_request)
    signing_request.certificate_pdf.save(
        f'{signing_request.pk}-completion-certificate.pdf', ContentFile(data), save=True,
    )
    return signing_request.certificate_pdf
