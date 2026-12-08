from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from django.conf import settings
from django.utils import timezone
from reportlab.graphics.barcode.code128 import Code128
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import KeepInFrame, Paragraph


FONT_DIR = Path(__file__).with_name("label_fonts")
for weight in ("Regular", "Bold"):
    pdfmetrics.registerFont(TTFont(weight, str(FONT_DIR / f"LiberationSans-{weight}.ttf")))


def pickup_label_pdf(order):
    """Render the current order on one portrait 100 × 150 mm thermal label."""
    buffer = BytesIO()
    pdf = Canvas(buffer, pagesize=(100 * mm, 150 * mm))
    pdf.setTitle(f"iBands · Вземане от магазин · {order.order_id}")
    pdf.setAuthor("iBands")
    left = 6 * mm
    width = 88 * mm

    def text(top, value, size, font="Regular", right=False):
        size = min(size, size * width / (pdfmetrics.stringWidth(value, font, size) or 1))
        pdf.setFont(font, size)
        if right:
            pdf.drawRightString(left + width, (150 - top) * mm, value)
        else:
            pdf.drawString(left, (150 - top) * mm, value)

    pdf.drawImage(str(settings.BASE_DIR / "static/assets/img/logo-white.png"),
                  left, 134.3 * mm, 39 * mm, 39 * mm * 90 / 372, mask="auto")
    pdf.setLineWidth(0.3 * mm)
    for top in (20, 80, 110, 137):
        pdf.line(left, (150 - top) * mm, left + width, (150 - top) * mm)
    text(31, "Вземане от магазин", 20, "Bold")
    text(42, "ПОРЪЧКА №", 8, "Bold")
    number = str(order.order_id)
    text(59, number, 49, "Bold")
    if number.isascii() and number.isprintable():
        barcode = Code128(number, barWidth=0.5 * mm, barHeight=11.5 * mm,
                          lquiet=5.5 * mm, rquiet=5.5 * mm)
        pdf.saveState()
        pdf.translate(left, 76 * mm)
        pdf.scale(min(1, width / barcode.width), 1)
        barcode.drawOn(pdf, 0, 0)
        pdf.restoreState()

    text(87, "ПОЛУЧАТЕЛ", 8, "Bold")
    name = Paragraph(
        escape(order.address.name or "—"),
        ParagraphStyle("recipient", fontName="Bold", fontSize=21, leading=23),
    )
    box = KeepInFrame(width, 12 * mm, [name])
    _, height = box.wrapOn(pdf, width, 12 * mm)
    box.drawOn(pdf, left, 60.5 * mm - height)
    digits = "".join(char for char in (order.address.phone or "") if char.isdecimal())
    text(105, "Телефон, последни 4 цифри", 9.5)
    text(105, digits[-4:] or "—", 12, "Bold", right=True)

    if order.payment_status == "paid":
        text(118, "ПЛАЩАНЕ", 8, "Bold")
        text(131, "Платено", 32, "Bold")
    elif order.order_status == "completed":
        text(118, "СТАТУС", 8, "Bold")
        text(131, "Взета поръчка", 28, "Bold")
    else:
        text(118, "ЗА ПЛАЩАНЕ ПРИ ВЗЕМАНЕ", 8, "Bold")
        text(131, f"{order.total:.2f} €".replace(".", ","), 32, "Bold")
    text(143.5, f"Дата на поръчката  {timezone.localdate(order.date):%d.%m.%Y}", 8)
    pdf.showPage()
    pdf.save()
    return buffer.getvalue()
