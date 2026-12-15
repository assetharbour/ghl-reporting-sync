"""Introducer report generation: weekly and monthly PDFs.

PDFs are not persisted to disk or object storage -- Vercel's Python
functions have no filesystem that survives between invocations. Instead
each PDF path is dated (e.g. /api/reports/weekly/2026-08-03.pdf) and the
GET handler deterministically regenerates that exact period's report on
every request, reading the same Leads tab the dashboard reads. Two
requests for the same dated path produce byte-identical output (barring
the Leads tab itself changing), so the URL is stable enough for GHL's
email link even though nothing is cached.
"""

import hmac
import logging
from datetime import date, datetime, timedelta, timezone

from html import escape as html_escape

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Response
from fastapi.responses import HTMLResponse

from app import config, ghl_client, progress_report, referrer_report, report_data, report_pdf, sheets_client

logger = logging.getLogger(__name__)

app = FastAPI()


def _month_end(start: date) -> date:
    next_month = start.replace(day=28) + timedelta(days=4)
    return next_month.replace(day=1) - timedelta(days=1)


def _weekly_period_label(start: date, end: date) -> str:
    return f"Week of {start.strftime('%d %B').lstrip('0')} to {end.strftime('%d %B %Y').lstrip('0')}"


def _monthly_period_label(start: date) -> str:
    return start.strftime("%B %Y")


def _render_weekly_pdf(period_start: date) -> bytes:
    period_end = period_start + timedelta(days=6)
    rows = sheets_client.SheetsClient().get_all_leads()
    data = report_data.introducer_report_data(rows, period_start, period_end)
    return report_pdf.generate_introducer_report_pdf(
        data, "weekly", _weekly_period_label(period_start, period_end)
    )


def _render_monthly_pdf(period_start: date) -> bytes:
    period_end = _month_end(period_start)
    rows = sheets_client.SheetsClient().get_all_leads()
    data = report_data.introducer_report_data(rows, period_start, period_end)
    return report_pdf.generate_introducer_report_pdf(
        data, "monthly", _monthly_period_label(period_start)
    )


@app.get("/api/reports/weekly/{period_start}.pdf")
async def get_weekly_pdf(period_start: str):
    try:
        start = datetime.strptime(period_start, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="period_start must be YYYY-MM-DD")
    pdf_bytes = _render_weekly_pdf(start)
    return Response(content=pdf_bytes, media_type="application/pdf")


@app.get("/api/reports/monthly/{period_start}.pdf")
async def get_monthly_pdf(period_start: str):
    try:
        start = datetime.strptime(period_start, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="period_start must be YYYY-MM-DD")
    pdf_bytes = _render_monthly_pdf(start)
    return Response(content=pdf_bytes, media_type="application/pdf")


@app.get("/api/reports/weekly/individual/{slug}/{period_start}.pdf")
async def get_weekly_individual_pdf(slug: str, period_start: str):
    try:
        start = datetime.strptime(period_start, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="period_start must be YYYY-MM-DD")
    end = start + timedelta(days=6)

    rows = sheets_client.SheetsClient().get_all_leads()
    data = report_data.introducer_report_data(rows, start, end)
    match = next(
        (s for s in data["stats"] if report_data.slugify_introducer(s["source"]) == slug), None
    )
    if not match:
        raise HTTPException(status_code=404, detail="No leads found for this introducer in this period")

    leads = data["by_source"].get(match["source"], [])
    pdf_bytes = report_pdf.generate_individual_introducer_report_pdf(
        match, leads, match["source"], _weekly_period_label(start, end)
    )
    return Response(content=pdf_bytes, media_type="application/pdf")


INTRODUCER_LIST_VALUE = "weekly_introducer_reports_list"
INTRODUCER_PAGE_VALUE = "weekly_introducer_reports_page_url"


def _individual_url(source: str, start: date) -> str:
    slug = report_data.slugify_introducer(source)
    return f"{config.PUBLIC_BASE_URL}/api/reports/weekly/individual/{slug}/{start.isoformat()}.pdf"


def introducer_links(data: dict, start: date) -> list:
    """Every introducer with at least one lead in the week, busiest first,
    with the link to that week's report. This replaces the links that were
    typed into the Monday email one by one (8 Dec: five introducers with leads
    were missing and four links opened old reports)."""
    return [
        {"source": s["source"], "count": s["count"], "url": _individual_url(s["source"], start)}
        for s in data["stats"]
    ]


def introducer_links_html(links: list) -> str:
    """The list merged into the Monday email through one GHL custom value."""
    if not links:
        return "<p>No introducer leads were logged last week.</p>"
    items = "".join(
        f'<li><strong>{html_escape(x["source"])}</strong> ({x["count"]} lead{"" if x["count"] == 1 else "s"}): '
        f'<a href="{html_escape(x["url"])}">{html_escape(x["url"])}</a></li>'
        for x in links
    )
    return f"<ul>{items}</ul>"


@app.get("/api/reports/weekly/introducers/latest", response_class=HTMLResponse)
async def get_latest_introducer_links():
    """Always the most recently completed week, so a link in any Monday email
    opens the latest reports. Lists introducer names and lead counts only."""
    start, end = report_data.most_recent_completed_week()
    rows = sheets_client.SheetsClient().get_all_leads()
    data = report_data.introducer_report_data(rows, start, end)
    overall = f"{config.PUBLIC_BASE_URL}/api/reports/weekly/{start.isoformat()}.pdf"
    page = (
        "<!DOCTYPE html><html lang=\"en-GB\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Asset Harbour | Weekly introducer reports</title>"
        "<style>body{font-family:Arial,sans-serif;color:#1b2a41;max-width:760px;margin:32px auto;padding:0 16px}"
        "h1{font-size:22px}li{margin:6px 0}a{color:#0b5cad}</style></head><body>"
        f"<h1>Weekly introducer reports</h1><p>{html_escape(_weekly_period_label(start, end))}</p>"
        f"{introducer_links_html(introducer_links(data, start))}"
        f"<h2 style=\"font-size:18px\">Weekly overall report</h2><p><a href=\"{overall}\">{overall}</a></p>"
        "</body></html>"
    )
    return HTMLResponse(page)


async def _referrer_data(rows: list, start: date, end: date) -> dict:
    ids = list({r["contact_id"] for r in referrer_report.period_rows(rows, start, end) if r.get("contact_id")})
    contacts = await ghl_client.GHLClient().get_all_contacts(ids)
    return referrer_report.referrer_report_data(rows, contacts, start, end)


@app.get("/api/reports/weekly/referrers/{period_start}.pdf")
async def get_weekly_referrer_pdf(period_start: str, k: str = ""):
    try:
        start = datetime.strptime(period_start, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="period_start must be YYYY-MM-DD")
    if not hmac.compare_digest(k.encode(), referrer_report.referrer_key(start).encode()):
        raise HTTPException(status_code=404, detail="Not found")
    end = start + timedelta(days=6)

    rows = sheets_client.SheetsClient().get_all_leads()
    data = await _referrer_data(rows, start, end)
    pdf_bytes = referrer_report.generate_referrer_report_pdf(data, _weekly_period_label(start, end))
    return Response(content=pdf_bytes, media_type="application/pdf")


async def _publish_referrer_report(start: date, end: date):
    """Internal 'who passed the lead in' report. Same never-raise contract as
    the other publish tasks."""
    try:
        sheets = sheets_client.SheetsClient()
        data = await _referrer_data(sheets.get_all_leads(), start, end)
        referrer_report.generate_referrer_report_pdf(data, _weekly_period_label(start, end))
        pdf_url = (
            f"{config.PUBLIC_BASE_URL}/api/reports/weekly/referrers/{start.isoformat()}.pdf"
            f"?k={referrer_report.referrer_key(start)}"
        )
        sheets.append_report_archive(
            {
                "report_type": "weekly_referrer",
                "period_start": start.isoformat(),
                "period_end": end.isoformat(),
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "pdf_url": pdf_url,
                "total_leads": data["total_leads"],
                "total_introducers": data["named_referrers"],
                "top_introducer": data["top_referrer"],
                "top_introducer_leads": data["top_referrer_leads"],
            }
        )
        await ghl_client.GHLClient().upsert_custom_value_by_name("weekly_referrer_report_url", pdf_url)
        logger.info("Referrer report published for %s to %s", start, end)
    except Exception:
        logger.exception("Referrer report generation failed for period starting %s", start)


@app.post("/api/reports/weekly/referrers")
async def run_weekly_referrer_report(
    background_tasks: BackgroundTasks, x_cron_secret: str = Header(None)
):
    if not config.cron_secret_ok(x_cron_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")

    start, end = report_data.most_recent_completed_week()
    background_tasks.add_task(_publish_referrer_report, start, end)
    return {"status": "accepted", "period_start": start.isoformat(), "period_end": end.isoformat()}


async def _generate_and_publish(report_type: str, start: date, end: date, pdf_url: str, value_id: str):
    """Background task: build the PDF once (to get real numbers for the
    archive row), archive it, then point the GHL custom value at the
    stable dated URL. Must never raise unhandled -- errors are logged so
    the deployment's function logs are the source of truth for a failed
    background run (mirrors do_full_sync's never-raise contract)."""
    try:
        sheets = sheets_client.SheetsClient()
        rows = sheets.get_all_leads()
        data = report_data.introducer_report_data(rows, start, end)

        # Render once now purely to validate it builds without error before
        # publishing the URL -- the GET endpoint above re-renders on each
        # actual fetch, this call's bytes are discarded.
        label = (
            _weekly_period_label(start, end) if report_type == "weekly" else _monthly_period_label(start)
        )
        report_pdf.generate_introducer_report_pdf(data, report_type, label)

        sheets.append_report_archive(
            {
                "report_type": report_type,
                "period_start": start.isoformat(),
                "period_end": end.isoformat(),
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "pdf_url": pdf_url,
                "total_leads": data["total_leads"],
                "total_introducers": data["total_introducers"],
                "top_introducer": data["top_introducer"] or "",
                "top_introducer_leads": data["top_introducer_leads"],
            }
        )

        ghl = ghl_client.GHLClient()
        value_name = (
            "weekly_introducer_report_url" if report_type == "weekly" else "monthly_introducer_report_url"
        )
        await ghl.update_custom_value(value_id, value_name, pdf_url)

        logger.info("%s report published for %s to %s: %s", report_type, start, end, pdf_url)
    except Exception:
        logger.exception("%s report generation failed for period starting %s", report_type, start)


@app.post("/api/reports/weekly")
async def run_weekly_report(background_tasks: BackgroundTasks, x_cron_secret: str = Header(None)):
    if not config.cron_secret_ok(x_cron_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")

    start, end = report_data.most_recent_completed_week()
    pdf_url = f"{config.PUBLIC_BASE_URL}/api/reports/weekly/{start.isoformat()}.pdf"

    background_tasks.add_task(
        _generate_and_publish, "weekly", start, end, pdf_url, config.WEEKLY_REPORT_VALUE_ID
    )
    # Published off the same weekly trigger, so no extra scheduler job is needed.
    background_tasks.add_task(_publish_referrer_report, start, end)
    return {"status": "accepted", "period_start": start.isoformat(), "period_end": end.isoformat()}


@app.post("/api/reports/monthly")
async def run_monthly_report(background_tasks: BackgroundTasks, x_cron_secret: str = Header(None)):
    if not config.cron_secret_ok(x_cron_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")

    start, end = report_data.most_recent_completed_month()
    pdf_url = f"{config.PUBLIC_BASE_URL}/api/reports/monthly/{start.isoformat()}.pdf"

    background_tasks.add_task(
        _generate_and_publish, "monthly", start, end, pdf_url, config.MONTHLY_REPORT_VALUE_ID
    )
    # Same monthly trigger, so no extra scheduler job is needed.
    background_tasks.add_task(_publish_progress_reports, start, end)
    return {"status": "accepted", "period_start": start.isoformat(), "period_end": end.isoformat()}


PROGRESS_LIST_VALUE = "monthly_progress_reports_list"


def _progress_url(slug: str, start: date) -> str:
    return (
        f"{config.PUBLIC_BASE_URL}/api/reports/monthly/progress/{slug}/{start.isoformat()}.pdf"
        f"?k={progress_report.progress_key(slug, start)}"
    )


def progress_links_html(reports: list) -> str:
    """Every introducer's progress report, merged into the monthly email through one GHL custom value."""
    if not reports:
        return "<p>No introducer clients are recorded.</p>"
    items = "".join(
        f'<li><strong>{html_escape(x["source"])}</strong> ({x["total"]} client{"" if x["total"] == 1 else "s"}): '
        f'<a href="{html_escape(_progress_url(x["slug"], x["start"]))}">View progress report</a></li>'
        for x in reports
    )
    return f"<ul>{items}</ul>"


@app.get("/api/reports/monthly/progress/{slug}/{period_start}.pdf")
async def get_monthly_progress_pdf(slug: str, period_start: str, k: str = ""):
    try:
        start = datetime.strptime(period_start, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="period_start must be YYYY-MM-DD")
    if not hmac.compare_digest(k.encode(), progress_report.progress_key(slug, start).encode()):
        raise HTTPException(status_code=404, detail="Not found")

    rows = sheets_client.SheetsClient().get_all_leads()
    reports = progress_report.progress_report_data(rows, start, _month_end(start))
    report = next((x for x in reports if x["slug"] == slug), None)
    if not report:
        raise HTTPException(status_code=404, detail="No clients found for this introducer")
    return Response(content=progress_report.generate_progress_report_pdf(report), media_type="application/pdf")


async def _publish_progress_reports(start: date, end: date):
    """One progress report per introducer: archive rows, one custom value each
    and one list for the monthly email. Same never-raise contract as the other
    publish tasks, and one introducer failing does not stop the rest."""
    try:
        sheets = sheets_client.SheetsClient()
        reports = progress_report.progress_report_data(sheets.get_all_leads(), start, end)
        ghl = ghl_client.GHLClient()
        existing_values = await ghl.list_custom_values()
    except Exception:
        logger.exception("Monthly progress reports: failed to load data, aborting")
        return

    published, archive = [], []
    for report in reports:
        try:
            # Rendered only to prove it builds; the GET endpoint renders again on each open.
            progress_report.generate_progress_report_pdf(report)
            pdf_url = _progress_url(report["slug"], start)
            await ghl.upsert_custom_value_by_name(
                f"monthly_progress_report_url_{report['slug']}", pdf_url, existing=existing_values
            )
            published.append(report)
            archive.append(
                {
                    "report_type": "monthly_progress",
                    "period_start": start.isoformat(),
                    "period_end": end.isoformat(),
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "pdf_url": pdf_url,
                    "total_leads": report["total"],
                    "total_introducers": 1,
                    "top_introducer": report["source"],
                    "top_introducer_leads": report["total"],
                }
            )
        except Exception:
            logger.exception("Monthly progress report failed for introducer %r", report["source"])

    try:
        if archive:
            sheets.append_report_archives(archive)
    except Exception:
        logger.exception("Monthly progress reports: Report_Archive rows failed")
    try:
        await ghl.upsert_custom_value_by_name(
            PROGRESS_LIST_VALUE, progress_links_html(published), existing=existing_values
        )
    except Exception:
        logger.exception("Monthly progress reports: link list for the monthly email failed")

    logger.info("Monthly progress reports for %s: %d of %d published", start, len(published), len(reports))


@app.post("/api/reports/monthly/progress")
async def run_monthly_progress_reports(
    background_tasks: BackgroundTasks, x_cron_secret: str = Header(None)
):
    if not config.cron_secret_ok(x_cron_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")

    start, end = report_data.most_recent_completed_month()
    background_tasks.add_task(_publish_progress_reports, start, end)
    return {"status": "accepted", "period_start": start.isoformat(), "period_end": end.isoformat()}


async def _generate_and_publish_individual_reports():
    """One PDF + one GHL custom value per introducer active in the most
    recently completed week. Unlike the weekly/monthly aggregate report,
    there's no fixed custom value id per introducer ahead of time -- the
    name is derived from the introducer's own lead_source text (e.g.
    weekly_introducer_report_url_veriform) and created on first run,
    updated on every run after. Each introducer is processed independently
    so one failure doesn't take down the rest of the batch."""
    start, end = report_data.most_recent_completed_week()
    try:
        sheets = sheets_client.SheetsClient()
        rows = sheets.get_all_leads()
        data = report_data.introducer_report_data(rows, start, end)
        period_label = _weekly_period_label(start, end)
        ghl = ghl_client.GHLClient()
        existing_values = await ghl.list_custom_values()
    except Exception:
        logger.exception("Individual weekly reports: failed to load data, aborting")
        return

    succeeded = failed = 0
    for stat in data["stats"]:
        source = stat["source"]
        try:
            slug = report_data.slugify_introducer(source)
            leads = data["by_source"].get(source, [])

            # Render once now purely to validate it builds without error --
            # the GET endpoint re-renders on each actual fetch.
            report_pdf.generate_individual_introducer_report_pdf(stat, leads, source, period_label)

            pdf_url = _individual_url(source, start)
            cv_name = f"weekly_introducer_report_url_{slug}"

            sheets.append_report_archive(
                {
                    "report_type": "weekly_individual",
                    "period_start": start.isoformat(),
                    "period_end": end.isoformat(),
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "pdf_url": pdf_url,
                    "total_leads": stat["count"],
                    "total_introducers": 1,
                    "top_introducer": source,
                    "top_introducer_leads": stat["count"],
                }
            )

            result = await ghl.upsert_custom_value_by_name(cv_name, pdf_url, existing=existing_values)
            if not any(cv.get("name") == cv_name for cv in existing_values):
                existing_values.append(result)

            succeeded += 1
        except Exception:
            logger.exception("Individual weekly report failed for introducer %r", source)
            failed += 1

    # One list of every introducer with leads, for the Monday email.
    try:
        await ghl.upsert_custom_value_by_name(
            INTRODUCER_LIST_VALUE, introducer_links_html(introducer_links(data, start)), existing=existing_values
        )
        await ghl.upsert_custom_value_by_name(
            INTRODUCER_PAGE_VALUE,
            f"{config.PUBLIC_BASE_URL}/api/reports/weekly/introducers/latest",
            existing=existing_values,
        )
    except Exception:
        logger.exception("Introducer link list for the Monday email failed")

    logger.info(
        "Individual weekly reports for %s to %s: %d succeeded, %d failed",
        start, end, succeeded, failed,
    )


@app.post("/api/reports/weekly/individual")
async def run_weekly_individual_reports(
    background_tasks: BackgroundTasks, x_cron_secret: str = Header(None)
):
    if not config.cron_secret_ok(x_cron_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")

    background_tasks.add_task(_generate_and_publish_individual_reports)
    return {"status": "accepted"}
