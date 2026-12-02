import io
from decimal import Decimal
from pathlib import Path

from reportlab.graphics.barcode import qr
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.core.config import get_settings

styles = getSampleStyleSheet()
TITLE = ParagraphStyle("Title2", parent=styles["Title"], fontSize=16, spaceAfter=4)
SUB = ParagraphStyle("Sub", parent=styles["Normal"], fontSize=9, textColor=colors.grey)
BODY = styles["Normal"]
HEADER_BG = colors.HexColor("#1f3a5f")


def money(value: Decimal | float | int | None) -> str:
    return f"GHS {Decimal(value or 0):,.2f}"


def _school_name(profile) -> str:
    return profile.name if profile else "School"


def _school_header(profile) -> list:
    items = [Paragraph(_school_name(profile), TITLE)]
    details = []
    if profile:
        if profile.motto:
            details.append(profile.motto)
        if profile.location:
            details.append(profile.location)
        if profile.phone:
            details.append(profile.phone)
    if details:
        items.append(Paragraph(" | ".join(details), SUB))
    items.append(Spacer(1, 8))
    return items


def _table(data: list[list], col_widths=None, header: bool = True, font_size: int = 8) -> Table:
    table = Table(data, colWidths=col_widths, repeatRows=1 if header else 0)
    style = [
        ("FONTSIZE", (0, 0), (-1, -1), font_size),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f6f8")]),
    ]
    if header:
        style += [
            ("BACKGROUND", (0, 0), (-1, 0), HEADER_BG),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ]
    table.setStyle(TableStyle(style))
    return table


def _build(story: list, pagesize=A4, margin: int = 15) -> bytes:
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=pagesize,
        leftMargin=margin * mm,
        rightMargin=margin * mm,
        topMargin=margin * mm,
        bottomMargin=margin * mm,
    )
    doc.build(story)
    return buffer.getvalue()


def table_pdf(
    title: str, headers: list[str], rows: list[list], subtitle: str | None = None
) -> bytes:
    story = [Paragraph(title, TITLE)]
    if subtitle:
        story.append(Paragraph(subtitle, SUB))
    story.append(Spacer(1, 8))
    data = [headers] + [["" if v is None else str(v) for v in row] for row in rows]
    story.append(_table(data, font_size=7 if len(headers) > 8 else 8))
    return _build(story, pagesize=landscape(A4) if len(headers) > 6 else A4, margin=10)


def invoice_pdf(invoice, student, term, profile, previous_balance: Decimal) -> bytes:
    story = _school_header(profile)
    story.append(Paragraph(f"Bill / Invoice {invoice.number}", styles["Heading2"]))
    story.append(
        Paragraph(
            f"Student: <b>{student.full_name}</b> ({student.index_number})<br/>"
            f"Class: {student.section.full_name if student.section else '-'}<br/>"
            f"Term: {term.name} | Issued: {invoice.issue_date:%d %b %Y} | "
            f"Due: {invoice.due_date:%d %b %Y}",
            BODY,
        )
    )
    story.append(Spacer(1, 10))
    rows = [["Description", "Qty", "Unit", "Amount"]]
    for line in invoice.lines:
        rows.append(
            [line.description, f"{line.quantity:g}", money(line.unit_amount), money(line.amount)]
        )
    rows.append(["", "", "Subtotal", money(invoice.subtotal)])
    if invoice.discount:
        rows.append(["", "", "Discount", f"- {money(invoice.discount)}"])
    rows.append(["", "", "Total", money(invoice.total)])
    rows.append(["", "", "Paid", money(invoice.amount_paid)])
    rows.append(["", "", "Balance", money(invoice.balance)])
    story.append(_table(rows, col_widths=[85 * mm, 20 * mm, 35 * mm, 35 * mm], font_size=9))
    if previous_balance > 0:
        story.append(Spacer(1, 8))
        story.append(
            Paragraph(f"Outstanding from earlier terms: <b>{money(previous_balance)}</b>", BODY)
        )
    return _build(story)


def receipt_pdf(
    payment, student, allocations: list[tuple[str, Decimal]], profile, balance
) -> bytes:
    story = _school_header(profile)
    story.append(Paragraph(f"Official Receipt {payment.receipt_number}", styles["Heading2"]))
    paid_at = payment.paid_at.strftime("%d %b %Y %H:%M") if payment.paid_at else "-"
    story.append(
        Paragraph(
            f"Received from: <b>{payment.payer_name or 'Parent/Guardian'}</b><br/>"
            f"Student: <b>{student.full_name}</b> ({student.index_number})<br/>"
            f"Date: {paid_at} | Method: {payment.method.value.replace('_', ' ').title()}<br/>"
            f"Reference: {payment.reference}",
            BODY,
        )
    )
    story.append(Spacer(1, 10))
    rows = [["Applied to invoice", "Amount"]]
    for number, amount in allocations:
        rows.append([number, money(amount)])
    if payment.unallocated_amount and payment.unallocated_amount > 0:
        rows.append(["Credit on account", money(payment.unallocated_amount)])
    rows.append(["Total received", money(payment.amount)])
    story.append(_table(rows, col_widths=[110 * mm, 55 * mm], font_size=9))
    story.append(Spacer(1, 8))
    story.append(
        Paragraph(f"Outstanding balance after this payment: <b>{money(balance)}</b>", BODY)
    )
    return _build(story)


def report_card_pdf(card: dict, profile) -> bytes:
    story = _school_header(profile)
    story.append(Paragraph("Terminal Report", styles["Heading2"]))
    student = card["student"]
    story.append(
        Paragraph(
            f"Name: <b>{student['name']}</b> | Index: {student['index_number']}<br/>"
            f"Class: {card['section']} | Term: {card['term']} ({card['academic_year']})<br/>"
            f"Position: <b>{card['position']}</b> of {card['class_size']} | "
            f"Average: {card['average_score']} | "
            f"Attendance: {card['days_present']}/{card['days_total']}",
            BODY,
        )
    )
    story.append(Spacer(1, 8))
    rows = [["Subject", "Class score", "Exam score", "Total", "Grade", "Position", "Remark"]]
    for subject in card["subjects"]:
        rows.append(
            [
                subject["subject"],
                subject["class_score"] if subject["class_score"] is not None else "-",
                subject["exam_score"] if subject["exam_score"] is not None else "-",
                subject["total"],
                subject["grade"] or "-",
                subject["position"],
                subject["remark"] or "",
            ]
        )
    story.append(_table(rows, font_size=9))
    story.append(Spacer(1, 10))
    story.append(
        Paragraph(f"Class teacher's remark: {card.get('class_teacher_remark') or '-'}", BODY)
    )
    story.append(Paragraph(f"Headmaster's remark: {card.get('headmaster_remark') or '-'}", BODY))
    if card.get("next_term_begins"):
        story.append(Paragraph(f"Next term begins: {card['next_term_begins']}", BODY))
    return _build(story)


def transcript_pdf(transcript: dict, profile) -> bytes:
    story = _school_header(profile)
    student = transcript["student"]
    story.append(Paragraph("Academic Transcript", styles["Heading2"]))
    story.append(
        Paragraph(
            f"Name: <b>{student['name']}</b> | Index: {student['index_number']} | "
            f"Admitted: {student['admission_date']}",
            BODY,
        )
    )
    for term in transcript["terms"]:
        story.append(Spacer(1, 8))
        story.append(
            Paragraph(
                f"<b>{term['academic_year']} - {term['term']}</b> | {term['section']} | "
                f"Average {term['average_score']} | "
                f"Position {term['position']}/{term['class_size']}",
                BODY,
            )
        )
        rows = [["Subject", "Class", "Exam", "Total", "Grade"]]
        for subject in term["subjects"]:
            rows.append(
                [
                    subject["subject"],
                    subject["class_score"] if subject["class_score"] is not None else "-",
                    subject["exam_score"] if subject["exam_score"] is not None else "-",
                    subject["total"],
                    subject["grade"] or "-",
                ]
            )
        story.append(_table(rows, font_size=8))
    return _build(story)


def payslip_pdf(payslip, run, profile) -> bytes:
    staff = payslip.staff
    story = _school_header(profile)
    story.append(Paragraph(f"Payslip - {run.month:02d}/{run.year}", styles["Heading2"]))
    story.append(
        Paragraph(
            f"Name: <b>{staff.user.full_name}</b> | Staff no: {staff.staff_number}<br/>"
            f"Position: {staff.position} | SSNIT: {staff.ssnit_number or '-'} | "
            f"TIN: {staff.tin or '-'}",
            BODY,
        )
    )
    story.append(Spacer(1, 8))
    rows = [
        ["Item", "Amount"],
        ["Basic salary", money(payslip.basic)],
        ["Allowances", money(payslip.allowances)],
        ["Gross pay", money(payslip.gross)],
        ["SSNIT (employee)", f"- {money(payslip.ssnit_employee)}"],
        ["PAYE tax", f"- {money(payslip.paye)}"],
        ["Other deductions", f"- {money(payslip.other_deductions)}"],
        ["Net pay", money(payslip.net)],
    ]
    story.append(_table(rows, col_widths=[110 * mm, 55 * mm], font_size=9))
    return _build(story)


def id_cards_pdf(students, profile) -> bytes:
    buffer = io.BytesIO()
    page_w, page_h = A4
    card_w, card_h = 85.6 * mm, 54 * mm
    cols, rows_per_page = 2, 5
    margin_x = (page_w - cols * card_w) / (cols + 1)
    margin_y = (page_h - rows_per_page * card_h) / (rows_per_page + 1)
    pdf = canvas.Canvas(buffer, pagesize=A4)
    school = _school_name(profile)
    root = get_settings().upload_dir
    for index, student in enumerate(students):
        slot = index % (cols * rows_per_page)
        if index and slot == 0:
            pdf.showPage()
        col, row = slot % cols, slot // cols
        x = margin_x + col * (card_w + margin_x)
        y = page_h - margin_y - (row + 1) * card_h - row * margin_y
        pdf.setStrokeColor(HEADER_BG)
        pdf.roundRect(x, y, card_w, card_h, 3 * mm)
        pdf.setFillColor(HEADER_BG)
        pdf.rect(x, y + card_h - 11 * mm, card_w, 11 * mm, fill=1, stroke=0)
        pdf.setFillColor(colors.white)
        pdf.setFont("Helvetica-Bold", 9)
        pdf.drawCentredString(x + card_w / 2, y + card_h - 7 * mm, school[:44])
        pdf.setFillColor(colors.black)
        photo_drawn = False
        if student.photo_path:
            photo = Path(root) / student.photo_path
            if photo.is_file():
                try:
                    pdf.drawImage(
                        str(photo),
                        x + 4 * mm,
                        y + 8 * mm,
                        24 * mm,
                        30 * mm,
                        preserveAspectRatio=True,
                    )
                    photo_drawn = True
                except Exception:
                    photo_drawn = False
        if not photo_drawn:
            pdf.setStrokeColor(colors.lightgrey)
            pdf.rect(x + 4 * mm, y + 8 * mm, 24 * mm, 30 * mm)
            pdf.setFont("Helvetica", 6)
            pdf.drawCentredString(x + 16 * mm, y + 22 * mm, "PHOTO")
        pdf.setFont("Helvetica-Bold", 9)
        pdf.drawString(x + 31 * mm, y + 33 * mm, f"{student.first_name} {student.last_name}"[:28])
        pdf.setFont("Helvetica", 8)
        pdf.drawString(x + 31 * mm, y + 27 * mm, f"ID: {student.index_number}")
        pdf.drawString(
            x + 31 * mm,
            y + 21 * mm,
            f"Class: {student.section.full_name if student.section else '-'}",
        )
        pdf.drawString(x + 31 * mm, y + 15 * mm, f"DOB: {student.date_of_birth:%d %b %Y}")
        code = qr.QrCodeWidget(student.index_number)
        bounds = code.getBounds()
        size = 14 * mm
        drawing = Drawing(
            size,
            size,
            transform=[size / (bounds[2] - bounds[0]), 0, 0, size / (bounds[3] - bounds[1]), 0, 0],
        )
        drawing.add(code)
        drawing.drawOn(pdf, x + card_w - size - 3 * mm, y + 3 * mm)
    pdf.save()
    return buffer.getvalue()
