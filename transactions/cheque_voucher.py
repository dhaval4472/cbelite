"""Clearly marked sample cheque vouchers (P05/P06).

No cheque is issued and no payment record is created. Physical bank stock
dimensions and alignment still need client confirmation, so output is always
watermarked SAMPLE for plain-paper verification only.
"""
import io
from datetime import date

from core.money import format_cad_cents

from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas


ONES = [
    '', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight',
    'Nine', 'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen',
    'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen',
]
TENS = [
    '', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy',
    'Eighty', 'Ninety',
]


def _under_thousand(number):
    parts = []
    if number >= 100:
        parts.append(f'{ONES[number // 100]} Hundred')
        number %= 100
    if number >= 20:
        tens, ones = divmod(number, 10)
        parts.append(TENS[tens] + (f'-{ONES[ones]}' if ones else ''))
    elif number:
        parts.append(ONES[number])
    return ' '.join(parts)


def amount_in_words(cents):
    """Return Canadian-dollar amount in words with cents as /100."""
    cents = abs(int(cents or 0))
    dollars, remainder = divmod(cents, 100)
    chunks = []
    for divisor, label in ((10**12, 'Trillion'), (10**9, 'Billion'),
                           (10**6, 'Million'), (10**3, 'Thousand')):
        if dollars >= divisor:
            chunk, dollars = divmod(dollars, divisor)
            chunks.append(f'{_under_thousand(chunk)} {label}')
    if dollars:
        chunks.append(_under_thousand(dollars))
    words = ' '.join(part for part in chunks if part).strip() or 'Zero'
    return f'{words} dollars and {remainder:02d}/100'


def _year_to_date(file_obj, agent, year):
    from transactions.models import AgentPayout
    rows = AgentPayout.objects.filter(
        file=file_obj, agent=agent, payout_date__year=year,
    )
    gross = sum(
        row.gross_commission_cents or 0 for row in rows if row.kind == 'payout'
    )
    net = sum(row.net_payout_cents or 0 for row in rows)
    return {'gross_cents': gross, 'net_cents': net, 'year': year}


def voucher_from_payout(file_obj, payout):
    year = (payout.payout_date or date.today()).year
    ytd = _year_to_date(file_obj, payout.agent, year)
    return {
        'sample': True,
        'is_posted': True,
        'payout': payout,
        'payout_id': payout.pk,
        'payee': payout.agent.full_name,
        'date': payout.payout_date,
        'date_display': payout.payout_date.strftime('%B %d, %Y') if payout.payout_date else '—',
        'amount_cents': payout.net_payout_cents or 0,
        'amount_words': amount_in_words(payout.net_payout_cents or 0),
        'gross_cents': payout.gross_commission_cents or 0,
        'gst_cents': payout.gst_cents or 0,
        'total_cents': payout.total_commission_cents or 0,
        'office_fees_cents': payout.office_split_cents or 0,
        'deductions_cents': payout.other_deductions_cents or 0,
        'net_cents': payout.net_payout_cents or 0,
        'file_number': file_obj.display_file_number,
        'file_address': file_obj.address,
        'reference': payout.reference or '',
        'payment_method': payout.get_payment_method_display(),
        'ytd': ytd,
        'is_forecast_sample': False,
    }


def voucher_from_preview_row(file_obj, row):
    agent = row.get('agent')
    today = date.today()
    ytd = _year_to_date(file_obj, agent, today.year) if agent is not None else {
        'gross_cents': 0, 'net_cents': 0, 'year': today.year,
    }
    net = row.get('net_payout_cents') or 0
    return {
        'sample': True,
        'is_posted': False,
        'payout': None,
        'payout_id': None,
        'payee': getattr(agent, 'full_name', 'SAMPLE PAYEE'),
        'date': None,
        'date_display': 'SAMPLE — no payment recorded',
        'amount_cents': net,
        'amount_words': amount_in_words(net),
        'gross_cents': row.get('gross_before_gst_cents') or 0,
        'gst_cents': row.get('gst_cents') or 0,
        'total_cents': row.get('gross_including_gst_cents') or 0,
        'office_fees_cents': row.get('office_split_cents') or 0,
        'deductions_cents': row.get('other_deductions_cents') or 0,
        'net_cents': net,
        'file_number': file_obj.display_file_number,
        'file_address': file_obj.address,
        'reference': 'FORECAST SAMPLE — NOT POSTED',
        'payment_method': 'Sample only',
        'ytd': ytd,
        'is_forecast_sample': True,
    }


def _draw_watermark(c, page_width, page_height, font_size=44):
    c.saveState()
    c.setFillColorRGB(0.86, 0.20, 0.20, alpha=0.16)
    c.setFont('Helvetica-Bold', font_size)
    c.translate(page_width / 2, page_height / 2)
    c.rotate(28)
    text = 'SAMPLE — NOT A NEGOTIABLE CHEQUE'
    c.drawCentredString(0, 0, text)
    c.restoreState()


def _draw_line(c, x, y, label, value, width_label=95):
    c.setFont('Helvetica', 7.5)
    c.setFillColorRGB(0.35, 0.4, 0.46)
    c.drawString(x, y, label.upper())
    c.setFont('Helvetica-Bold', 9)
    c.setFillColorRGB(0.08, 0.1, 0.14)
    c.drawString(x + width_label, y, str(value or '—'))


def _draw_stub(c, voucher, top_y, label):
    left = 0.55 * inch
    right = 7.95 * inch
    c.setFont('Helvetica-Bold', 8.5)
    c.setFillColorRGB(0.14, 0.35, 0.93)
    c.drawString(left, top_y - 10, label)
    c.setStrokeColorRGB(0.75, 0.8, 0.86)
    c.setLineWidth(0.6)
    c.line(left, top_y - 16, right, top_y - 16)
    rows = [
        ('Payee', voucher['payee']),
        ('Date', voucher['date_display']),
        ('File / property', f"{voucher['file_number']} — {voucher['file_address']}"),
        ('Gross before GST', format_cad_cents(voucher['gross_cents'])),
        ('GST', format_cad_cents(voucher['gst_cents'])),
        ('Office fees / split', format_cad_cents(voucher['office_fees_cents'])),
        ('Deductions', format_cad_cents(voucher['deductions_cents'])),
        ('Net amount', format_cad_cents(voucher['net_cents'])),
        (f"YTD gross ({voucher['ytd']['year']})", format_cad_cents(voucher['ytd']['gross_cents'])),
        (f"YTD net paid ({voucher['ytd']['year']})", format_cad_cents(voucher['ytd']['net_cents'])),
    ]
    x1, x2 = left, left + 3.75 * inch
    y = top_y - 31
    for index, (label_text, value) in enumerate(rows):
        col_x = x1 if index % 2 == 0 else x2
        _draw_line(c, col_x, y, label_text, value, width_label=88)
        if index % 2 == 1:
            y -= 14
    c.setFont('Helvetica', 6.8)
    c.setFillColorRGB(0.45, 0.48, 0.55)
    c.drawString(left, top_y - 112, 'SAMPLE ONLY — layout verification on plain paper. Do not issue or deposit. Cheque stock alignment is pending client approval.')
    c.drawString(left, top_y - 122, 'Reference: ' + (voucher['reference'] or '—') + ' · Method: ' + voucher['payment_method'])


def build_voucher_pdf(vouchers):
    buffer = io.BytesIO()
    page_width, page_height = letter
    c = canvas.Canvas(buffer, pagesize=letter)
    c.setTitle('CB Elite sample cheque voucher')
    left = 0.55 * inch
    right = 7.95 * inch
    for voucher in vouchers:
        _draw_watermark(c, page_width, page_height)
        # Cheque face area (top).
        c.setFont('Helvetica-Bold', 12)
        c.setFillColorRGB(0.08, 0.1, 0.14)
        c.drawString(left, page_height - 0.55 * inch, 'CB ELITE REALTY — SAMPLE CHEQUE VOUCHER')
        c.setFont('Helvetica', 7.5)
        c.setFillColorRGB(0.86, 0.20, 0.20)
        c.drawString(left, page_height - 0.72 * inch, 'SAMPLE ONLY — NOT A NEGOTIABLE CHEQUE — FOR PLAIN-PAPER ALIGNMENT VERIFICATION')
        c.setFillColorRGB(0.35, 0.4, 0.46)
        c.setFont('Helvetica', 7)
        c.drawString(left, page_height - 0.85 * inch, 'Physical cheque stock dimensions and alignment are not yet approved. Print at actual size (100%) on plain paper.')

        cheque_top = page_height - 1.05 * inch
        c.setStrokeColorRGB(0.72, 0.77, 0.84)
        c.setLineWidth(0.8)
        c.rect(left, cheque_top - 2.15 * inch, right - left, 2.15 * inch)
        c.setFont('Helvetica-Bold', 9)
        c.setFillColorRGB(0.08, 0.1, 0.14)
        c.drawString(left + 12, cheque_top - 24, 'PAY TO THE ORDER OF')
        c.setFont('Helvetica-Bold', 11)
        c.drawString(left + 150, cheque_top - 24, voucher['payee'])
        c.setFont('Helvetica-Bold', 9)
        c.drawString(right - 175, cheque_top - 24, 'DATE')
        c.setFont('Helvetica-Bold', 10)
        c.drawString(right - 122, cheque_top - 24, voucher['date_display'][:28])
        c.setStrokeColorRGB(0.55, 0.6, 0.68)
        c.line(left + 12, cheque_top - 32, right - 12, cheque_top - 32)

        c.setFont('Helvetica-Bold', 9)
        c.setFillColorRGB(0.08, 0.1, 0.14)
        c.drawString(left + 12, cheque_top - 52, 'AMOUNT')
        c.setFont('Helvetica-Bold', 16)
        c.drawString(left + 75, cheque_top - 53, format_cad_cents(voucher['amount_cents']))
        c.setFont('Helvetica-Bold', 9)
        c.drawString(left + 12, cheque_top - 76, 'AMOUNT IN WORDS')
        c.setFont('Helvetica', 9)
        c.drawString(left + 115, cheque_top - 76, voucher['amount_words'])
        c.setStrokeColorRGB(0.55, 0.6, 0.68)
        c.line(left + 12, cheque_top - 86, right - 12, cheque_top - 86)

        _draw_line(c, left + 12, cheque_top - 104, 'File / property reference', f"{voucher['file_number']} — {voucher['file_address']}", width_label=115)
        _draw_line(c, left + 12, cheque_top - 122, 'Payment reference', voucher['reference'] or '—', width_label=115)
        _draw_line(c, left + 12, cheque_top - 140, 'Method', voucher['payment_method'], width_label=115)
        c.setFont('Helvetica', 6.8)
        c.setFillColorRGB(0.86, 0.20, 0.20)
        c.drawString(left + 12, cheque_top - 156, 'SAMPLE — Not issued. No trust debit, payout posting, or bank instruction is created by this preview.')

        # Two matching stubs beneath the cheque.
        _draw_stub(c, voucher, cheque_top - 2.45 * inch, 'STUB 1 — PAYEE COPY (SAMPLE)')
        _draw_stub(c, voucher, cheque_top - 4.35 * inch, 'STUB 2 — OFFICE COPY (SAMPLE)')
        c.showPage()
    c.save()
    return buffer.getvalue()


def trust_cheque_pdf(file, payment, purpose):
    """Plain-paper trust sample. Never add bank encoding or a signature here."""
    from reportlab.lib.utils import simpleSplit
    from reportlab.lib.textsplit import wordSplit

    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=letter)
    c.setTitle('CB Elite — Trust cheque sample')
    width, height = letter
    left, right = 40, width - 40
    _draw_watermark(c, width, height, font_size=30)

    def row(y, label, value, size=11):
        c.setFillColorRGB(.30, .36, .44)
        c.setFont('Helvetica-Bold', 8)
        c.drawString(left + 12, y, label.upper())
        c.setFillColorRGB(.07, .12, .20)
        c.setFont('Helvetica', size)
        available = right - left - 129
        for line in simpleSplit(value, 'Helvetica', size, available):
            for _, part in wordSplit(line, available, 'Helvetica', size):
                c.drawString(left + 115, y, part)
                y -= size + 2
        return y - 6

    amount = format_cad_cents(payment.amount_cents)
    for top, title in [(754, 'TRUST CHEQUE'), (492, 'PAYEE COPY'), (266, 'OFFICE COPY')]:
        c.setFillColorRGB(.07, .12, .20)
        c.setFont('Helvetica-Bold', 12)
        c.drawString(left, top, 'CB ELITE   /   ' + title)
        c.setFillColorRGB(.78, .12, .12)
        c.setFont('Helvetica-Bold', 10)
        c.drawRightString(right, top, 'SAMPLE — NOT A NEGOTIABLE CHEQUE')
        c.setStrokeColorRGB(.74, .79, .85)
        c.line(left, top - 10, right, top - 10)
        y = row(top - 30, 'Cheque date', payment.cheque_date.isoformat())
        y = row(y, 'Pay to', payment.paid_to)
        y = row(y, 'Amount (CAD)', amount, 13)
        if title == 'TRUST CHEQUE':
            y = row(y, 'In words', amount_in_words(payment.amount_cents), 10)
        y = row(y, 'File', file.display_file_number)
        y = row(y, 'Purpose', purpose)
        row(y, 'Cheque number', payment.reference, 10)
    c.setFont('Helvetica', 9)
    c.drawCentredString(width / 2, 32, 'Print on plain paper only. No payment has been issued or recorded.')
    c.save()
    return buffer.getvalue()
