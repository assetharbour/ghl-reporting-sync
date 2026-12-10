from datetime import date

from fastapi.testclient import TestClient

from api import reports
from app import report_data

START = date(2026, 11, 30)


def _data():
    rows = [
        {"created_date": "2026-11-30", "lead_source": "Jags & Co.", "pipeline_stage": "Lead Received"},
        {"created_date": "2026-12-01", "lead_source": "Jags & Co.", "pipeline_stage": "Lead Received"},
        {"created_date": "2026-12-02", "lead_source": "Google", "pipeline_stage": "Lead Received"},
        {"created_date": "2026-12-08", "lead_source": "Peter Evans", "pipeline_stage": "Lead Received"},
    ]
    return rows, report_data.introducer_report_data(rows, START, date(2026, 12, 6))


def test_every_introducer_with_leads_gets_this_weeks_link():
    _, data = _data()
    links = reports.introducer_links(data, START)
    assert [(x["source"], x["count"]) for x in links] == [("Jags & Co.", 2), ("Google", 1)]
    assert links[0]["url"].endswith("/api/reports/weekly/individual/jags_co/2026-11-30.pdf")

    html = reports.introducer_links_html(links)
    assert "Jags &amp; Co.</strong> (2 leads)" in html
    assert "Google</strong> (1 lead)" in html
    assert "Peter Evans" not in html


def test_empty_week_says_so():
    assert "No introducer leads" in reports.introducer_links_html([])


def test_latest_page_uses_the_last_completed_week(monkeypatch):
    rows, _ = _data()

    class FakeSheets:
        def get_all_leads(self):
            return rows

    monkeypatch.setattr(reports.sheets_client, "SheetsClient", FakeSheets)
    monkeypatch.setattr(report_data, "most_recent_completed_week", lambda: (START, date(2026, 12, 6)))
    resp = TestClient(reports.app).get("/api/reports/weekly/introducers/latest")
    assert resp.status_code == 200
    assert "jags_co/2026-11-30.pdf" in resp.text
    assert "/api/reports/weekly/2026-11-30.pdf" in resp.text
