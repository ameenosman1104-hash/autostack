import time, re, io
from ..tenant_db import get_setting


def _build_message(tid, low_stock_items):
    business = get_setting(tid, "business_name", "Your Business")
    date_str = time.strftime("%d %b %Y, %I:%M %p")
    out  = [i for i in low_stock_items if i["current_stock"] <= 0]
    low  = [i for i in low_stock_items if i["current_stock"] > 0]
    lines = [f"INVENTORY ALERT - {business}", f"Generated: {date_str}", ""]
    if out:
        lines.append("OUT OF STOCK:")
        for i in out[:15]:
            lines.append(f"  x {i['name']} [{i['code']}] - Stock: {i['current_stock']}")
    if low:
        lines.append("\nLOW STOCK:")
        for i in low[:15]:
            lines.append(f"  ! {i['name']} [{i['code']}] - Stock: {i['current_stock']}, Min: {i['reorder_level']}")
    lines.append("\nPlease generate a Purchase Order in Inventory Tracker.")
    return "\n".join(lines)


def _build_pdf(tid, low_stock_items):
    """Generate a quotation request PDF and return it as bytes."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, HRFlowable
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT

    business  = get_setting(tid, "business_name", "Your Business")
    date_str  = time.strftime("%d %B %Y")
    ref_num   = time.strftime("QR-%Y%m%d-%H%M")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=20*mm, rightMargin=20*mm,
                            topMargin=18*mm, bottomMargin=18*mm)

    styles = getSampleStyleSheet()
    navy   = colors.HexColor("#1E293B")
    gold   = colors.HexColor("#F59E0B")
    light  = colors.HexColor("#F1F5F9")
    red    = colors.HexColor("#991B1B")
    amber  = colors.HexColor("#92400E")
    white  = colors.white

    title_style = ParagraphStyle("title", fontSize=20, textColor=white,
                                  fontName="Helvetica-Bold", alignment=TA_CENTER, spaceAfter=2)
    sub_style   = ParagraphStyle("sub", fontSize=9, textColor=colors.HexColor("#CBD5E1"),
                                  fontName="Helvetica", alignment=TA_CENTER, spaceAfter=0)
    label_style = ParagraphStyle("label", fontSize=9, textColor=colors.HexColor("#64748B"),
                                  fontName="Helvetica-Bold")
    value_style = ParagraphStyle("value", fontSize=10, textColor=navy, fontName="Helvetica")
    note_style  = ParagraphStyle("note", fontSize=8, textColor=colors.HexColor("#64748B"),
                                  fontName="Helvetica-Oblique")
    heading_style = ParagraphStyle("heading", fontSize=11, textColor=navy,
                                    fontName="Helvetica-Bold", spaceBefore=6, spaceAfter=4)

    story = []

    # ── Header banner ──────────────────────────────────────────────
    hdr_data = [[Paragraph(business, title_style)],
                [Paragraph("QUOTATION REQUEST", sub_style)]]
    hdr_table = Table(hdr_data, colWidths=[170*mm])
    hdr_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), navy),
        ("TOPPADDING",    (0, 0), (-1, 0), 10),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 2),
        ("TOPPADDING",    (0, 1), (-1, 1), 2),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 10),
        ("LEFTPADDING",  (0, 0), (-1, -1), 12),
        ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("ROUNDEDCORNERS", [6, 6, 0, 0]),
    ]))
    story.append(hdr_table)

    # ── Gold accent bar ────────────────────────────────────────────
    story.append(Table([[""]], colWidths=[170*mm], rowHeights=[4*mm]))
    story[-1].setStyle(TableStyle([("BACKGROUND", (0,0), (-1,-1), gold)]))

    story.append(Spacer(1, 6*mm))

    # ── Ref / Date meta ────────────────────────────────────────────
    meta = Table([
        [Paragraph("Reference No.", label_style), Paragraph(ref_num, value_style),
         Paragraph("Date Issued", label_style),   Paragraph(date_str, value_style)],
        [Paragraph("Requested By",  label_style), Paragraph(business, value_style),
         Paragraph("Priority",      label_style), Paragraph("URGENT — Restock Required", ParagraphStyle("urg", fontSize=10, textColor=red, fontName="Helvetica-Bold"))],
    ], colWidths=[35*mm, 55*mm, 35*mm, 45*mm])
    meta.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), light),
        ("TOPPADDING",    (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING",   (0, 0), (-1, -1), 6),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 6),
        ("GRID",          (0, 0), (-1, -1), 0.3, colors.HexColor("#CBD5E1")),
        ("ROUNDEDCORNERS", [4, 4, 4, 4]),
    ]))
    story.append(meta)
    story.append(Spacer(1, 5*mm))

    # ── Section heading ────────────────────────────────────────────
    story.append(Paragraph("Items Requiring Quotation", heading_style))
    story.append(HRFlowable(width="100%", thickness=1, color=gold, spaceAfter=4))

    # ── Items table ────────────────────────────────────────────────
    col_heads = ["#", "Product Name", "Code", "Current Qty", "Min Level", "Qty to Order", "Status"]
    col_w     = [10*mm, 58*mm, 28*mm, 22*mm, 22*mm, 25*mm, 22*mm]

    head_row = [Paragraph(h, ParagraphStyle("th", fontSize=8, textColor=white,
                fontName="Helvetica-Bold", alignment=TA_CENTER)) for h in col_heads]
    rows = [head_row]

    all_items = sorted(low_stock_items, key=lambda i: i["current_stock"])
    for idx, item in enumerate(all_items, 1):
        is_out    = item["current_stock"] <= 0
        qty_order = max(0, (item.get("reorder_level", 0) or 0) * 2 - item["current_stock"])
        status    = "OUT OF STOCK" if is_out else "LOW STOCK"
        clr       = red if is_out else amber

        rows.append([
            Paragraph(str(idx), ParagraphStyle("c", fontSize=8, alignment=TA_CENTER)),
            Paragraph(item["name"], ParagraphStyle("n", fontSize=8, fontName="Helvetica-Bold")),
            Paragraph(item.get("code",""), ParagraphStyle("c2", fontSize=7, textColor=colors.HexColor("#64748B"))),
            Paragraph(str(item["current_stock"]), ParagraphStyle("num", fontSize=8, alignment=TA_CENTER)),
            Paragraph(str(item.get("reorder_level","—")), ParagraphStyle("num2", fontSize=8, alignment=TA_CENTER)),
            Paragraph("", ParagraphStyle("blank", fontSize=8)),  # supplier fills in
            Paragraph(status, ParagraphStyle("st", fontSize=7, textColor=clr,
                      fontName="Helvetica-Bold", alignment=TA_CENTER)),
        ])

    item_table = Table(rows, colWidths=col_w, repeatRows=1)
    row_count  = len(rows)
    item_table.setStyle(TableStyle([
        # header
        ("BACKGROUND",    (0, 0), (-1, 0), navy),
        ("TOPPADDING",    (0, 0), (-1, 0), 6),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
        # data rows
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [white, light]),
        ("TOPPADDING",    (0, 1), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 5),
        ("LEFTPADDING",   (0, 0), (-1, -1), 4),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 4),
        ("GRID",          (0, 0), (-1, -1), 0.3, colors.HexColor("#CBD5E1")),
        ("LINEBELOW",     (0, 0), (-1, 0), 1.5, gold),
        ("VALIGN",        (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(item_table)
    story.append(Spacer(1, 6*mm))

    # ── Supplier section ───────────────────────────────────────────
    story.append(Paragraph("Supplier Response", heading_style))
    story.append(HRFlowable(width="100%", thickness=1, color=gold, spaceAfter=6))

    # Use empty cells with a bottom border as write-in lines (cleaner than underscores)
    empty = ParagraphStyle("empty", fontSize=10)
    lbl   = label_style

    sig_data = [
        # Row headers
        [Paragraph("Supplier Name", lbl), Paragraph("", empty),
         Paragraph("Quote Valid Until", lbl), Paragraph("", empty)],
        # Row values (bottom-bordered cells act as write-in lines)
        [Paragraph("", empty), Paragraph("", empty),
         Paragraph("", empty), Paragraph("", empty)],

        [Paragraph("Contact Person", lbl), Paragraph("", empty),
         Paragraph("Total Amount (R)", lbl), Paragraph("", empty)],
        [Paragraph("", empty), Paragraph("", empty),
         Paragraph("", empty), Paragraph("", empty)],

        [Paragraph("Email / Phone", lbl), Paragraph("", empty),
         Paragraph("Signature", lbl), Paragraph("", empty)],
        [Paragraph("", empty), Paragraph("", empty),
         Paragraph("", empty), Paragraph("", empty)],
    ]
    sig_table = Table(sig_data, colWidths=[38*mm, 57*mm, 40*mm, 35*mm],
                      rowHeights=[7*mm, 10*mm, 7*mm, 10*mm, 7*mm, 10*mm])
    sig_table.setStyle(TableStyle([
        ("BACKGROUND",    (0, 0), (-1, -1), light),
        ("TOPPADDING",    (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ("LEFTPADDING",   (0, 0), (-1, -1), 5),
        ("RIGHTPADDING",  (0, 0), (-1, -1), 5),
        # Outer border
        ("BOX",           (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
        # Bottom border on write-in rows (rows 1, 3, 5) — acts as the line to write on
        ("LINEBELOW",     (0, 1), (1, 1), 1, navy),
        ("LINEBELOW",     (2, 1), (3, 1), 1, navy),
        ("LINEBELOW",     (0, 3), (1, 3), 1, navy),
        ("LINEBELOW",     (2, 3), (3, 3), 1, navy),
        ("LINEBELOW",     (0, 5), (1, 5), 1, navy),
        ("LINEBELOW",     (2, 5), (3, 5), 1, navy),
        # Light dividers between label rows
        ("LINEBELOW",     (0, 0), (-1, 0), 0.3, colors.HexColor("#E2E8F0")),
        ("LINEBELOW",     (0, 2), (-1, 2), 0.3, colors.HexColor("#E2E8F0")),
        ("LINEBELOW",     (0, 4), (-1, 4), 0.3, colors.HexColor("#E2E8F0")),
        # Vertical separator between left and right field groups
        ("LINEBEFORE",    (2, 0), (2, -1), 0.5, colors.HexColor("#CBD5E1")),
    ]))
    story.append(sig_table)

    # ── Footer note ────────────────────────────────────────────────
    story.append(Spacer(1, 5*mm))
    story.append(Paragraph(
        f"This quotation request was automatically generated by {business}'s Inventory Tracker system on {date_str}. "
        "Please respond with pricing and availability at your earliest convenience.",
        note_style))

    doc.build(story)
    buf.seek(0)
    return buf.read()


def email_problem(tid):
    """Why email alerts cannot be sent, or None when Settings has everything needed."""
    from app.services.delivery import email_sender_problem
    return email_sender_problem(tid) or (None if email_recipients(tid) else "No recipient email addresses configured.")


def email_recipients(tid):
    return [r.strip() for r in get_setting(tid, "email_recipients", "").split(",") if r.strip()]


def _via_email(tid, message, low_stock_items=None):
    business = get_setting(tid, "business_name", "Inventory Tracker")
    pdf_bytes = None
    if low_stock_items:
        try:
            pdf_bytes = _build_pdf(tid, low_stock_items)
        except Exception:
            pdf_bytes = None  # send without PDF rather than failing entirely
    ref = time.strftime("QR-%Y%m%d-%H%M")
    return send_email(tid, f"⚠ Quotation Request — Low Stock Alert — {business}", message, pdf_bytes,
                      f"Quotation_Request_{ref}.pdf")


def send_email(tid, subject, message, pdf_bytes=None, pdf_name=None, recipients=None):
    """Send to the shop's alert email addresses through the shared sender (Gmail when connected, otherwise SMTP)."""
    from app.services.delivery import send_email as deliver
    result = deliver(tid, email_recipients(tid) if recipients is None else recipients, subject, message,
                     pdf_bytes, pdf_name)
    return result["ok"], result["message"]


def whatsapp_problem(tid):
    from app.services.delivery import whatsapp_problem as problem
    return problem(tid)


def whatsapp_phone(tid):
    from app.services.delivery import whatsapp_phone as phone
    return phone(tid)


def send_whatsapp(tid, message):
    """Send to the shop's own WhatsApp number through the shared sender."""
    from app.services.delivery import send_business_whatsapp
    result = send_business_whatsapp(tid, message)
    return result["ok"], result["message"]
