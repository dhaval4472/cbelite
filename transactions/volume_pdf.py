"""PDF export of the agent volume report (server-generated with reportlab)."""
import io
from xml.sax.saxutils import escape

from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

NAVY = colors.HexColor('#102a43')
PALE = colors.HexColor('#f1f5f9')
INK = colors.HexColor('#243b53')
LINE = colors.HexColor('#d9e2ec')
MUTED = colors.HexColor('#627d98')

EMPTY = '—'


def _money(cents):
    if cents is None:
        return EMPTY
    return f'${cents / 100:,.2f}'


def _date(value):
    return value.strftime('%b %d, %Y') if value else EMPTY


def _p(value, style):
    return Paragraph(escape(str(value)), style)


def _table(header, rows, widths, style, total_row=None):
    data = [[_p(cell, style['head']) for cell in header]]
    data.extend([[_p(cell, style['cell']) for cell in row] for row in rows])
    if total_row is not None:
        data.append([_p(cell, style['total']) for cell in total_row])
    table = Table(data, colWidths=widths, repeatRows=1)
    commands = [
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('TEXTCOLOR', (0, 0), (-1, -1), INK),
        ('BACKGROUND', (0, 0), (-1, 0), PALE),
        ('LINEBELOW', (0, 0), (-1, 0), 0.6, NAVY),
        ('GRID', (0, 0), (-1, -1), 0.25, LINE),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, PALE]),
    ]
    if total_row is not None:
        commands.append(('LINEABOVE', (0, -1), (-1, -1), 0.6, NAVY))
    table.setStyle(TableStyle(commands))
    return table


def _empty_row(header, style):
    return Paragraph(
        'No records in this section for the selected period.',
        style['empty'],
    )


def build_volume_report_pdf(report) -> bytes:
    agent = report['agent']
    start, end = report['start'], report['end']
    output = io.BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=landscape(letter),
        rightMargin=0.5 * inch, leftMargin=0.5 * inch,
        topMargin=0.45 * inch, bottomMargin=0.55 * inch,
        title=f'Agent Volume Report — {agent.full_name}',
        author='CB Elite Brokerage Portal',
        subject='Active listings, pending and closed sides for one agent and period.',
    )

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name='CBKicker', parent=styles['Normal'], textColor=MUTED, fontSize=8, leading=10, fontName='Helvetica-Bold'))
    styles.add(ParagraphStyle(name='CBTitle', parent=styles['Title'], textColor=NAVY, fontSize=17, leading=20, spaceAfter=2))
    styles.add(ParagraphStyle(name='CBMeta', parent=styles['Normal'], textColor=INK, fontSize=8.5, leading=12))
    styles.add(ParagraphStyle(name='CBHeading', parent=styles['Heading2'], textColor=NAVY, fontSize=11, leading=14, spaceBefore=10, spaceAfter=4))
    styles.add(ParagraphStyle(name='CBNote', parent=styles['Normal'], textColor=MUTED, fontSize=7.5, leading=10))
    style = {
        'head': ParagraphStyle(name='CBHead', parent=styles['Normal'], textColor=NAVY, fontSize=7.5, leading=9, fontName='Helvetica-Bold'),
        'cell': ParagraphStyle(name='CBCell', parent=styles['Normal'], textColor=INK, fontSize=7.5, leading=9.5),
        'total': ParagraphStyle(name='CBTotal', parent=styles['Normal'], textColor=NAVY, fontSize=7.5, leading=9.5, fontName='Helvetica-Bold'),
        'empty': ParagraphStyle(name='CBEmpty', parent=styles['Normal'], textColor=MUTED, fontSize=8, leading=10, fontName='Helvetica-Oblique'),
    }

    generated = timezone.localtime()
    story = [
        Paragraph('CB ELITE BROKERAGE', styles['CBKicker']),
        Paragraph('Agent Volume Report', styles['CBTitle']),
        Paragraph(
            f'<b>Agent:</b> {escape(agent.full_name)} '
            f'&nbsp;&nbsp;<b>Period:</b> {start.strftime("%m/%d/%Y")} to {end.strftime("%m/%d/%Y")} '
            f'&nbsp;&nbsp;<b>Run Date:</b> {generated.strftime("%m/%d/%Y %I:%M %p %Z")}',
            styles['CBMeta'],
        ),
        Spacer(1, 6),
    ]

    # Active listings -----------------------------------------------------
    active_header = ['Listing #', 'Type', 'Address', 'Seller Name', 'List Date', 'List Price']
    active_rows = [
        [
            row['listing_no'], row['type_label'], row['address'], row['seller_name'],
            _date(row['list_date']), _money(row['list_price_cents']),
        ]
        for row in report['active_rows']
    ]
    story.append(Paragraph('Active Listings', styles['CBHeading']))
    if active_rows:
        story.append(_table(
            active_header, active_rows,
            [0.95 * inch, 0.95 * inch, 2.9 * inch, 2.0 * inch, 1.0 * inch, 1.3 * inch],
            style,
            total_row=['Listing Count:', str(report['active_count']), '', '', '', ''],
        ))
    else:
        story.append(_empty_row(active_header, style))

    # Pending -------------------------------------------------------------
    deal_header = ['Listing #', 'Type', 'Address', 'Date', 'Volume', 'Commission']
    pending_rows = [
        [
            row['listing_no'], row['type_label'], row['address'], _date(row['date']),
            _money(row['volume_cents']), _money(row['commission_cents']),
        ]
        for row in report['pending_rows']
    ]
    story.append(Paragraph('Pending Sides', styles['CBHeading']))
    if pending_rows:
        story.append(_table(
            deal_header, pending_rows,
            [0.95 * inch, 0.95 * inch, 3.4 * inch, 1.0 * inch, 1.3 * inch, 1.5 * inch],
            style,
            total_row=[
                'Total:', '', '',
                f'{len(pending_rows)} side(s)',
                _money(report['pending_volume_cents']),
                _money(report['pending_commission_cents']),
            ],
        ))
    else:
        story.append(_empty_row(deal_header, style))

    # Closed --------------------------------------------------------------
    closed_rows = [
        [
            row['listing_no'], row['type_label'], row['address'], _date(row['date']),
            _money(row['volume_cents']), _money(row['commission_cents']),
        ]
        for row in report['closed_rows']
    ]
    story.append(Paragraph('Closed Sides', styles['CBHeading']))
    if closed_rows:
        story.append(_table(
            deal_header, closed_rows,
            [0.95 * inch, 0.95 * inch, 3.4 * inch, 1.0 * inch, 1.3 * inch, 1.5 * inch],
            style,
            total_row=[
                'Total:', '', '',
                f'{len(closed_rows)} side(s)',
                _money(report['closed_volume_cents']),
                _money(report['closed_commission_cents']),
            ],
        ))
    else:
        story.append(_empty_row(deal_header, style))

    notes = [
        f'{EMPTY} marks a value that has not been recorded. Missing values are excluded from the totals.',
        'Volume is the recorded sale price. Commission is the agent\u2019s saved commission share '
        'before office split and monthly-due deductions.',
        'Active Listings is a snapshot as of the period end. Pending and Closed use the recorded '
        'Pending Date and Close Date.',
    ]
    if report['missing_close_count']:
        notes.append(
            f'{report["missing_close_count"]} sold file(s) have no Close Date and are not included in Closed Sides.'
        )
    story.append(Spacer(1, 8))
    for note in notes:
        story.append(Paragraph(escape(note), styles['CBNote']))

    def footer(canvas_obj, doc):
        canvas_obj.saveState()
        canvas_obj.setStrokeColor(LINE)
        canvas_obj.line(doc.leftMargin, 0.4 * inch, landscape(letter)[0] - doc.rightMargin, 0.4 * inch)
        canvas_obj.setFont('Helvetica', 7)
        canvas_obj.setFillColor(MUTED)
        canvas_obj.drawString(doc.leftMargin, 0.28 * inch, 'CB Elite Brokerage Portal — Agent Volume Report')
        canvas_obj.drawRightString(
            landscape(letter)[0] - doc.rightMargin, 0.28 * inch, f'Page {doc.page}',
        )
        canvas_obj.restoreState()

    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
