"""Monthly introducer progress report: every client an introducer has ever
referred and the stage each one is at now (Anita, 15 Dec 2026), so introducers
can follow a referral from Lead Received onwards.

GHL keeps no stage history, only the current stage and the date of the last
change. So the list is always the position when the PDF is rendered, and a
client who moved in the month and again after it shows as moved since."""

import hashlib
import hmac
import io
from datetime import date, datetime, timezone
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle

from app import config, referrer_report, report_pdf
from app.field_mapping import PIPELINE
from app.report_data import COMPLETED_STAGES, parse_date, slugify_introducer

NOT_RECORDED = "Not recorded"
STAGE_ORDER = {name: i for i, name in enumerate(PIPELINE["stages"].values())}
SECTIONS = ("In progress", "Completed", "Lost or abandoned")


def progress_key(slug: str, month_start: date) -> str:
    """The PDF names every client the introducer ever referred, and the path
    alone is guessable from this public repository, so the link is signed."""
    message = f"progress:{slug}:{month_start.isoformat()}".encode()
    return hmac.new(config.CRON_SECRET.encode(), message, hashlib.sha256).hexdigest()[:32]


def _text(value) -> str:
    """House style for introducer-facing reports: no em or en dashes, also not from typed names."""
    s = str(value or "").replace("—", "-").replace("–", "-").strip()
    return s or NOT_RECORDED


def _section(stage: str, status: str) -> str:
    if stage in COMPLETED_STAGES:
        return "Completed"
    if stage == "Lost" or status in ("lost", "abandoned"):
        return "Lost or abandoned"
    return "In progress"          # includes status Won before Completion


def _updates(created: date, changed: date, start: date, end: date) -> list:
    month = start.strftime("%B")
    updates = []
    if created and start <= created <= end:
        updates.append(f"New in {month}")
    elif created and created > end:
        updates.append(f"New since {month}")
    # GHL also stamps the last stage change when a case is created, so a change
    # on the referral date is part of the new referral, not a move.
    if changed and not (created and changed <= created):
        if start <= changed <= end:
            updates.append(f"Moved in {month}")
        elif changed > end:
            updates.append(f"Moved since {month}")
    return updates


def _as_at(rows: list) -> date:
    """UK date of the newest sync in the sheet, which is how fresh the stages are."""
    newest = None
    for r in rows:
        try:
            d = datetime.fromisoformat(str(r.get("last_synced") or "").strip().replace("Z", "+00:00"))
        except ValueError:
            continue
        d = d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        newest = d if newest is None or d > newest else newest
    return (newest or datetime.now(timezone.utc)).astimezone(ZoneInfo("Europe/London")).date()


def progress_report_data(rows: list, start: date, end: date) -> list:
    """One entry per introducer (lead_source, blanks skipped), largest first.
    A client with two cases has two rows and counts twice, as in the other
    introducer reports."""
    as_at = _as_at(rows)
    grouped = {}
    for r in rows:
        slug = slugify_introducer(str(r.get("lead_source") or ""))
        if slug:
            grouped.setdefault(slug, []).append(r)

    month = start.strftime("%B")
    reports = []
    for slug, items in grouped.items():
        clients = []
        for r in items:
            stage = str(r.get("pipeline_stage") or "").strip()
            status = str(r.get("case_status") or "").strip().lower()
            created = parse_date(r.get("created_date"))
            changed = parse_date(str(r.get("last_stage_change_at") or "")[:10])
            clients.append(
                {
                    "client": _text(r.get("client_name")),
                    "created": created,
                    "stage": _text(stage),
                    "status": _text(status.capitalize()),
                    "changed": changed,
                    "section": _section(stage, status),
                    "updates": _updates(created, changed, start, end),
                }
            )
        clients.sort(
            key=lambda c: (STAGE_ORDER.get(c["stage"], len(STAGE_ORDER)), c["created"] or date.min, c["client"].lower())
        )
        reports.append(
            {
                "source": _text(items[0].get("lead_source")),
                "slug": slug,
                "start": start,
                "end": end,
                "as_at": as_at,
                "clients": clients,
                "total": len(clients),
                "new": sum(f"New in {month}" in c["updates"] for c in clients),
                "in_progress": sum(c["section"] == "In progress" for c in clients),
                "completed": sum(c["section"] == "Completed" for c in clients),
                "moved": sum(f"Moved in {month}" in c["updates"] for c in clients),
            }
        )
    reports.sort(key=lambda x: (-x["total"], x["source"].lower()))
    return reports


def _long_date(d: date) -> str:
    return f"{d.day} {d.strftime('%B %Y')}"


def _cell_date(d) -> str:
    return d.strftime("%d/%m/%Y") if d else NOT_RECORDED


def _cards(cards: list, width: float) -> Table:
    table = Table(
        [
            [Paragraph(label.upper(), report_pdf.STYLES["stat_label"]) for label, _ in cards],
            [Paragraph(str(value), report_pdf.STYLES["stat_value"]) for _, value in cards],
        ],
        colWidths=[width / len(cards)] * len(cards),
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), report_pdf.CARD_BG),
                ("BOX", (0, 0), (-1, -1), 0.75, report_pdf.LINE),
                ("LINEAFTER", (0, 0), (-2, -1), 0.75, report_pdf.LINE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, 0), 8),
                ("BOTTOMPADDING", (0, 1), (-1, 1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return table


def generate_progress_report_pdf(report: dict) -> bytes:
    start, month = report["start"], report["start"].strftime("%B")
    title = f"Client progress report, {start.strftime('%B %Y')}"
    subtitle = f"{report['source']}  |  Data as at {_long_date(report['as_at'])}"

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
    doc = BaseDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=report_pdf.MARGIN,
        rightMargin=report_pdf.MARGIN,
        topMargin=report_pdf.HEADER_H,
        bottomMargin=report_pdf.FOOTER_H,
        title=title,
        author="Asset Harbour Mortgages & Protection Ltd",
    )
    doc.addPageTemplates(
        [
            PageTemplate(
                id="main",
                frames=[frame],
                onPage=lambda canvas, d: report_pdf._header_footer(canvas, d, title, subtitle),
            )
        ]
    )

    story = [
        _cards(
            [
                ("Clients referred, all time", report["total"]),
                (f"New in {month}", report["new"]),
                ("Still in progress", report["in_progress"]),
                ("Reached completion", report["completed"]),
                (f"Moved stage in {month}", report["moved"]),
            ],
            width,
        ),
        Spacer(1, 7 * mm),
    ]
    for section in SECTIONS:
        clients = [c for c in report["clients"] if c["section"] == section]
        if not clients:
            continue
        story += [
            Paragraph(f"{section} ({len(clients)})", report_pdf.STYLES["section"]),
            referrer_report._table(
                ["Client", "Referred", "Current stage", "Status", "Stage last changed", "Update"],
                [
                    [c["client"], _cell_date(c["created"]), c["stage"], c["status"], _cell_date(c["changed"]),
                     ", ".join(c["updates"]) or "No change"]
                    for c in clients
                ],
                [width * w for w in (0.22, 0.13, 0.21, 0.12, 0.14, 0.18)],
            ),
            Spacer(1, 6 * mm),
        ]
    story.append(
        Paragraph(
            escape(
                "Stages are listed in pipeline order and show the position on the data date above. Earlier stages are "
                f"not stored, only the current stage and the date it last changed, so a client who moved in {month} and "
                f"again afterwards shows as moved since {month}. A stage set on the day of referral counts as new, not "
                "as a move. Completed means the case has reached Completion or Post Completion; status Won on its own "
                "does not. A client with more than one case is listed and counted once per case. Only the main mortgage "
                "pipeline is included."
            ),
            report_pdf.STYLES["footer"],
        )
    )
    doc.build(story)
    return buf.getvalue()
