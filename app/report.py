"""PDF of one answer, built when the customer asks for it: the answer, full tables, and where each number came from."""
import io
import re
from datetime import datetime
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import CondPageBreak, Paragraph, SimpleDocTemplate, Spacer, Table

from .data import ROOT
from .fmt import day, row_ranges, show

pdfmetrics.registerFont(TTFont("Body", ROOT / "assets" / "DejaVuSans.ttf"))          # has the ₹ sign
pdfmetrics.registerFont(TTFont("Bold", ROOT / "assets" / "DejaVuSans-Bold.ttf"))
pdfmetrics.registerFontFamily("Body", normal="Body", bold="Bold", italic="Body", boldItalic="Bold")

INK, SOFT, LINE, BAND = colors.HexColor("#1d2733"), colors.HexColor("#5b6775"), colors.HexColor("#d5dbe1"), colors.HexColor("#eef2f5")
S = {
    "h1": ParagraphStyle("h1", fontName="Bold", fontSize=15, leading=20, textColor=INK, spaceAfter=3 * mm),
    "h2": ParagraphStyle("h2", fontName="Bold", fontSize=10.5, leading=14, textColor=INK, spaceBefore=5 * mm, spaceAfter=2 * mm),
    "p": ParagraphStyle("p", fontName="Body", fontSize=9.5, leading=14.5, textColor=INK, spaceAfter=1.2 * mm),
    "s": ParagraphStyle("s", fontName="Body", fontSize=7.8, leading=11.5, textColor=SOFT, spaceAfter=1 * mm),
    "c": ParagraphStyle("c", fontName="Body", fontSize=7.6, leading=10, textColor=INK),
    "r": ParagraphStyle("r", fontName="Body", fontSize=7.6, leading=10, textColor=INK, alignment=2),
    "ch": ParagraphStyle("ch", fontName="Bold", fontSize=7.6, leading=10, textColor=INK),
    "rh": ParagraphStyle("rh", fontName="Bold", fontSize=7.6, leading=10, textColor=INK, alignment=2),
}


def rich(text):
    text = "".join(ch for ch in text if ord(ch) < 0x1F000)          # the PDF font has no emoji
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escape(text))


def build(question, text, results, as_of) -> bytes:
    wide = any(len(t.cols) > 7 for r in results for t in r.tables)
    size = landscape(A4) if wide else A4
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=size, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=15 * mm, bottomMargin=16 * mm,
                            title=question[:120], author="Namma Oota finance assistant")
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    flow = [Paragraph(rich(question), S["h1"]),
            Paragraph(f"Namma Oota Kitchens. Prepared {now:%d %b %Y, %I:%M %p} IST from data up to {day(as_of)}.", S["s"]), Spacer(1, 2 * mm)]
    flow += [Paragraph(rich(line), S["p"]) for line in text.split("\n") if line.strip()]
    done = set()
    for r in results:
        for t in r.tables:
            key = (r.title, t.title)
            if key in done or not t.rows:
                continue
            done.add(key)
            right = [k in ("inr", "int", "pct") for _, k in t.cols]
            data = [[Paragraph(escape(c), S["rh" if x else "ch"]) for (c, _), x in zip(t.cols, right)]]
            data += [[Paragraph(escape(show(v, k)), S["r" if x else "c"]) for v, (_, k), x in zip(row, t.cols, right)] for row in t.rows]
            # Figures and dates get the width they need on one line; text columns share what is left.
            need = [max([pdfmetrics.stringWidth(w, "Bold", 7.6) for w in c.split()]
                        + [pdfmetrics.stringWidth(show(row[i], k), "Body", 7.6) for row in t.rows]) + 14 for i, (c, k) in enumerate(t.cols)]
            fixed = [k != "text" for _, k in t.cols]
            left = doc.width - sum(n for n, f in zip(need, fixed) if f)
            texts = sum(n for n, f in zip(need, fixed) if not f)
            if left > 0 and texts:
                widths = [n if f else left * n / texts for n, f in zip(need, fixed)]
            else:
                widths = [doc.width * n / sum(need) for n in need]
            tab = Table(data, colWidths=widths, repeatRows=1)
            tab.setStyle([("BACKGROUND", (0, 0), (-1, 0), BAND), ("LINEBELOW", (0, 0), (-1, -1), 0.4, LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                          ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)])
            flow += [CondPageBreak(35 * mm), Paragraph(escape(f"{r.title}: {t.title}"), S["h2"]), tab]
    flow.append(Paragraph("Where the numbers came from", S["h2"]))
    for r in results:
        for s in r.sources:
            rows = f" Excel rows {row_ranges(s.rows)}." if s.rows else ""
            flow.append(Paragraph(f"<b>{escape(s.sheet)}</b>: {escape(s.how)}.{rows[:1500]}", S["s"]))
    notes = list(dict.fromkeys(n for r in results for n in r.notes))
    if notes:
        flow.append(Paragraph("Notes", S["h2"]))
        flow += [Paragraph(escape(n), S["s"]) for n in notes]

    def foot(c, d):
        c.setFont("Body", 7)
        c.setFillColor(SOFT)
        c.drawRightString(size[0] - 16 * mm, 9 * mm, f"Page {d.page}")
    doc.build(flow, onFirstPage=foot, onLaterPages=foot)
    return buf.getvalue()
