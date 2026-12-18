"""Server-generated trust report exports with CSV, XLSX and PDF support.

Uses existing reportlab dependency for PDF and a small standards-compliant
SpreadsheetML zip writer for XLSX so no additional runtime dependency is needed.
"""
import csv
import io
import zipfile
from decimal import Decimal
from xml.sax.saxutils import escape

from django.http import HttpResponse, JsonResponse
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def _csv_safe(value):
    if value is None:
        return ''
    if isinstance(value, (int, float, Decimal)):
        return value
    text = str(value)
    if text and text[0] in {'=', '+', '-', '@', '\t', '\r'}:
        return "'" + text
    return text


def build_csv_bytes(headers, rows):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([_csv_safe(value) for value in headers])
    for row in rows:
        writer.writerow([_csv_safe(value) for value in row])
    return buffer.getvalue().encode('utf-8-sig')


def csv_response(filename, headers, rows):
    response = HttpResponse(
        build_csv_bytes(headers, rows), content_type='text/csv; charset=utf-8',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


def _xlsx_escape(value):
    text = '' if value is None else str(value)
    if text and text[0] in {'=', '+', '-', '@', '\t', '\r'}:
        text = "'" + text
    return escape(text)


def _column_letter(index):
    result = ''
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def build_xlsx_bytes(sheet_name, headers, rows):
    sheet_title = (sheet_name or 'Trust Report')[:31]
    xml_rows = []
    all_rows = [headers] + list(rows)
    for row_index, row in enumerate(all_rows, start=1):
        cells = []
        for col_index, value in enumerate(row, start=1):
            ref = f'{_column_letter(col_index)}{row_index}'
            if isinstance(value, bool):
                value = 'Yes' if value else 'No'
            if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            else:
                cells.append(
                    f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
                    f'{_xlsx_escape(value)}</t></is></c>'
                )
        xml_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>' + ''.join(xml_rows) + '</sheetData></worksheet>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{escape(sheet_title)}" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', content_types)
        archive.writestr('_rels/.rels', rels)
        archive.writestr('xl/workbook.xml', workbook)
        archive.writestr('xl/_rels/workbook.xml.rels', workbook_rels)
        archive.writestr('xl/worksheets/sheet1.xml', sheet_xml)
    return buffer.getvalue()


def xlsx_response(filename, sheet_name, headers, rows):
    response = HttpResponse(
        build_xlsx_bytes(sheet_name, headers, rows),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


def _pdf_safe(value):
    text = '' if value is None else str(value)
    return escape(text).replace('\n', '<br/>')


def build_pdf_bytes(title, headers, rows, subtitle='', landscape_mode=True):
    buffer = io.BytesIO()
    page_size = landscape(letter) if landscape_mode else letter
    document = SimpleDocTemplate(
        buffer, pagesize=page_size,
        leftMargin=0.35 * inch, rightMargin=0.35 * inch,
        topMargin=0.45 * inch, bottomMargin=0.45 * inch,
        title=title,
    )
    styles = getSampleStyleSheet()
    story = [Paragraph(_pdf_safe(title), styles['Title'])]
    if subtitle:
        story.append(Paragraph(_pdf_safe(subtitle), styles['Normal']))
    story.append(Spacer(1, 8))
    table_data = [[Paragraph(f'<b>{_pdf_safe(h)}</b>', styles['Normal']) for h in headers]]
    for row in rows:
        table_data.append([
            Paragraph(_pdf_safe(value), styles['Normal']) for value in row
        ])
    if len(table_data) == 1:
        table_data.append([Paragraph('No data', styles['Normal'])] + [''] * (len(headers) - 1))
    table = Table(table_data, repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#eef2f7')),
        ('GRID', (0, 0), (-1, -1), 0.25, colors.HexColor('#cbd5e1')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('FONTSIZE', (0, 0), (-1, -1), 7.5),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
    ]))
    story.append(table)
    document.build(story)
    return buffer.getvalue()


def pdf_response(filename, title, headers, rows, subtitle='', landscape_mode=True):
    response = HttpResponse(
        build_pdf_bytes(title, headers, rows, subtitle=subtitle,
                        landscape_mode=landscape_mode),
        content_type='application/pdf',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response
