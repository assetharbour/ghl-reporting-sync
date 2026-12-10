"""Internal weekly report of who passed each lead in.

The referrer is GHL's built-in Contact Source field, shown exactly as typed.
It is not a Leads column, so the contacts for the week are read from GHL when
the report is rendered."""

import hashlib
import hmac
import io
from datetime import date
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle

from app import config, report_pdf
from app.report_data import parse_date

NOT_RECORDED = "Not recorded"
NOT_LOADED = "Could not load"
EXISTING_CLIENT = "Existing client"


def _is_existing_client(row: dict, contact: dict) -> bool:
    """Sara (8 Dec): the referrer is often not filled in for existing clients,
    so these show as "Existing client" rather than "Not recorded"."""
    if str(row.get("lead_source") or "").strip().lower() in ("existing client", "existing clients"):
        return True
    tags = contact.get("tags") or [] if contact else []
    return any("existing client" in str(t).lower() for t in tags)


def referrer_key(period_start: date) -> str:
    """The report is internal, so its link carries a signature: the dated path
    alone is guessable from this public repository."""
    message = f"referrers:{period_start.isoformat()}".encode()
    return hmac.new(config.CRON_SECRET.encode(), message, hashlib.sha256).hexdigest()[:32]


def period_rows(rows: list, start: date, end: date) -> list:
    return [r for r in rows if (d := parse_date(r.get("created_date"))) and start <= d <= end]


def referrer_report_data(rows: list, contacts: dict, start: date, end: date) -> dict:
    leads = []
    for r in period_rows(rows, start, end):
        contact = contacts.get(r.get("contact_id"))
        if contact is None:
            referrer = NOT_LOADED
        else:
            referrer = str(contact.get("source") or "").strip()
            if not referrer:
                referrer = EXISTING_CLIENT if _is_existing_client(r, contact) else NOT_RECORDED
        leads.append(
            {
                "referrer": referrer,
                "introducer": str(r.get("lead_source") or "").strip(),
                "negotiator": str(r.get("negotiator") or "").strip(),
                "client": str(r.get("client_name") or "").strip(),
                "created": str(r.get("created_date") or ""),
                "stage": str(r.get("pipeline_stage") or "").strip(),
            }
        )

    unnamed = (EXISTING_CLIENT, NOT_RECORDED, NOT_LOADED)
    leads.sort(key=lambda x: (unnamed.index(x["referrer"]) + 1 if x["referrer"] in unnamed else 0, x["referrer"].lower(), x["created"]))

    grouped = {}
    for lead in leads:
        grouped.setdefault(lead["referrer"], []).append(lead)
    referrers = [
        {
            "referrer": name,
            "count": len(items),
            "introducers": sorted({i["introducer"] for i in items if i["introducer"]}),
        }
        for name, items in grouped.items()
    ]
    referrers.sort(
        key=lambda x: (unnamed.index(x["referrer"]) + 1 if x["referrer"] in unnamed else 0, -x["count"], x["referrer"].lower())
    )

    named = [x for x in referrers if x["referrer"] not in unnamed]
    existing = sum(x["count"] for x in referrers if x["referrer"] == EXISTING_CLIENT)
    return {
        "leads": leads,
        "referrers": referrers,
        "total_leads": len(leads),
        "named_leads": sum(x["count"] for x in named),
        "existing_client_leads": existing,
        "named_referrers": len(named),
        "top_referrer": named[0]["referrer"] if named else "",
        "top_referrer_leads": named[0]["count"] if named else 0,
    }


def _table(headers: list, body: list, widths: list):
    cell = report_pdf.STYLES["table_cell"]
    data = [[Paragraph(h, report_pdf.STYLES["table_header"]) for h in headers]]
    data += [[Paragraph(escape(str(v)) or "-", cell) for v in row] for row in body]
    table = Table(data, colWidths=widths, repeatRows=1)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), report_pdf.BRAND_NAVY),
        ("BOX", (0, 0), (-1, -1), 0.75, report_pdf.LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, report_pdf.LINE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]
    for i in range(1, len(data)):
        shade = colors.HexColor("#FAFBFC") if i % 2 == 0 else report_pdf.CARD_BG
        style.append(("BACKGROUND", (0, i), (-1, i), shade))
    table.setStyle(TableStyle(style))
    return table


def generate_referrer_report_pdf(data: dict, period_label: str) -> bytes:
    buf = io.BytesIO()
    width = report_pdf.PAGE_W - 2 * report_pdf.MARGIN
    frame = Frame(
        report_pdf.MARGIN,
        report_pdf.FOOTER_H,
        width,
        report_pdf.PAGE_H - report_pdf.HEADER_H - report_pdf.FOOTER_H - 6 * mm,
        id="body",
        topPadding=8 * mm,
    )

    def on_page(canvas, doc):
        report_pdf._header_footer(canvas, doc, "Lead Referrers (internal)", period_label)

    doc = BaseDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=report_pdf.MARGIN,
        rightMargin=report_pdf.MARGIN,
        topMargin=report_pdf.HEADER_H,
        bottomMargin=report_pdf.FOOTER_H,
    )
    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=on_page)])

    missing = data["total_leads"] - data["named_leads"] - data.get("existing_client_leads", 0)
    cards = Table(
        [[
            report_pdf._stat_block("Leads", str(data["total_leads"])),
            report_pdf._stat_block("With a referrer", str(data["named_leads"])),
            report_pdf._stat_block("Existing clients", str(data.get("existing_client_leads", 0))),
            report_pdf._stat_block("Not recorded", str(missing), alert=missing > 0),
        ]],
        colWidths=[width / 4] * 4,
    )
    cards.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))

    body = report_pdf.STYLES["body"]
    section = report_pdf.STYLES["section"]
    story = [
        cards,
        Spacer(1, 5 * mm),
        Paragraph(
            "Referrer is the Contact Source field in GHL, shown as typed. Some values, such as "
            "ai_studio, are system labels rather than a person. Where it is blank and the lead is an "
            "existing client, the lead shows as Existing client. For internal use only.",
            body,
        ),
        Spacer(1, 5 * mm),
    ]
    if not data["leads"]:
        story.append(Paragraph("No leads were logged for this period.", body))
    else:
        story += [
            Paragraph("Leads by referrer", section),
            _table(
                ["Referrer", "Leads", "Introducer"],
                [[x["referrer"], x["count"], ", ".join(x["introducers"])] for x in data["referrers"]],
                [width * 0.42, width * 0.10, width * 0.48],
            ),
            Spacer(1, 6 * mm),
            Paragraph("Every lead this week", section),
            _table(
                ["Referrer", "Introducer", "Negotiator", "Client", "Created", "Stage"],
                [
                    [x["referrer"], x["introducer"], x["negotiator"], x["client"], x["created"], x["stage"]]
                    for x in data["leads"]
                ],
                [width * w for w in (0.19, 0.18, 0.17, 0.18, 0.13, 0.15)],
            ),
        ]

    doc.build(story)
    return buf.getvalue()
