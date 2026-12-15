from datetime import date

import pytest
from fastapi.testclient import TestClient

from api import reports
from app import progress_report, sheets_client

START, END = date(2026, 11, 1), date(2026, 11, 30)
PATH = "/api/reports/monthly/progress/jags_co/2026-11-01.pdf"


def _row(name, created, stage, status="open", changed="", source="Jags & Co."):
    return {
        "client_name": name, "created_date": created, "pipeline_stage": stage, "case_status": status,
        "last_stage_change_at": changed, "lead_source": source, "last_synced": "2026-12-15T14:47:36+00:00",
    }


def _rows():
    return [
        _row("Old Mover", "2026-07-02", "Docs Requested", changed="2026-11-12T10:00:00Z"),
        _row("New Only", "2026-11-03", "Lead Received", changed="2026-11-03T09:00:00Z"),
        _row("New Mover", "2026-11-04", "Appointment Booked", changed="2026-11-09T09:00:00Z"),
        _row("Moved Later", "2026-08-01", "Offer Issued", "won", "2026-12-02T09:00:00Z"),
        _row("Done", "2026-06-10", "Post Completion", "won", "2026-10-01T09:00:00Z"),
        _row("Gone", "2026-06-11", "Docs Requested", "lost", "2026-09-01T09:00:00Z"),
        _row("After", "2026-12-05", "Lead Received", changed="2026-12-05T09:00:00Z"),
        _row("Other <b> — & co", "2026-11-05", "", "", "", source="Website"),
        _row("No source", "2026-11-05", "Lead Received", source="  "),
    ]


def test_every_client_ever_referred_is_listed_with_its_position_now():
    jags, website = progress_report.progress_report_data(_rows(), START, END)

    assert (jags["source"], jags["slug"], jags["as_at"]) == ("Jags & Co.", "jags_co", date(2026, 12, 15))
    counts = {k: jags[k] for k in ("total", "new", "in_progress", "completed", "moved")}
    assert counts == {"total": 7, "new": 2, "in_progress": 5, "completed": 1, "moved": 2}

    by_name = {c["client"]: c for c in jags["clients"]}
    assert by_name["Old Mover"]["updates"] == ["Moved in November"]
    assert by_name["New Only"]["updates"] == ["New in November"]  # GHL's creation stamp is not a move
    assert by_name["New Mover"]["updates"] == ["New in November", "Moved in November"]
    assert by_name["Moved Later"]["updates"] == ["Moved since November"]
    assert by_name["After"]["updates"] == ["New since November"]
    assert by_name["Moved Later"]["section"] == "In progress"  # Won is not completion
    assert by_name["Done"]["section"] == "Completed"
    assert by_name["Gone"]["section"] == "Lost or abandoned"

    order = [progress_report.STAGE_ORDER[c["stage"]] for c in jags["clients"]]
    assert order == sorted(order)
    assert website["clients"][0]["stage"] == "Not recorded"
    assert "—" not in website["clients"][0]["client"]


def test_pdf_builds_for_every_introducer():
    for report in progress_report.progress_report_data(_rows(), START, END):
        assert progress_report.generate_progress_report_pdf(report).startswith(b"%PDF")


class FakeSheets:
    archived = []

    def get_all_leads(self):
        return _rows()

    def append_report_archives(self, entries):
        FakeSheets.archived += entries


class FakeGHL:
    values = {}

    async def list_custom_values(self):
        return []

    async def upsert_custom_value_by_name(self, name, value, existing=None):
        if name.endswith("_website") and FakeGHL.fail_website:
            raise RuntimeError("GHL down")
        FakeGHL.values[name] = value


@pytest.fixture
def client(monkeypatch):
    FakeSheets.archived, FakeGHL.values, FakeGHL.fail_website = [], {}, False
    monkeypatch.setattr(reports.sheets_client, "SheetsClient", FakeSheets)
    monkeypatch.setattr(reports.ghl_client, "GHLClient", FakeGHL)
    monkeypatch.setattr(reports.report_data, "most_recent_completed_month", lambda: (START, END))
    return TestClient(reports.app)


def test_link_needs_the_signature_for_that_introducer_and_month(client):
    key = progress_report.progress_key
    assert client.get(PATH).status_code == 404
    assert client.get(PATH, params={"k": key("website", START)}).status_code == 404
    assert client.get(PATH, params={"k": key("jags_co", date(2026, 10, 1))}).status_code == 404
    assert client.get(PATH.replace("2026-11-01", "nope")).status_code == 400
    unknown = client.get(PATH.replace("jags_co", "nobody"), params={"k": key("nobody", START)})
    assert unknown.status_code == 404

    ok = client.get(PATH, params={"k": key("jags_co", START)})
    assert ok.status_code == 200
    assert ok.headers["content-type"] == "application/pdf"
    assert ok.content.startswith(b"%PDF")


def test_publish_needs_the_cron_secret(client):
    assert client.post("/api/reports/monthly/progress").status_code == 401
    assert FakeGHL.values == {}


def test_publish_writes_archive_rows_links_and_the_email_list(client):
    resp = client.post("/api/reports/monthly/progress", headers={"x-cron-secret": "dummy"})
    assert resp.json() == {"status": "accepted", "period_start": "2026-11-01", "period_end": "2026-11-30"}

    assert [(a["report_type"], a["top_introducer"], a["total_leads"]) for a in FakeSheets.archived] == [
        ("monthly_progress", "Jags & Co.", 7), ("monthly_progress", "Website", 1),
    ]
    url = FakeGHL.values["monthly_progress_report_url_jags_co"]
    assert client.get(url.replace(reports.config.PUBLIC_BASE_URL, "")).status_code == 200
    html = FakeGHL.values[reports.PROGRESS_LIST_VALUE]
    assert "Jags &amp; Co.</strong> (7 clients)" in html and "Website</strong> (1 client)" in html
    assert url in html


def test_one_failed_introducer_does_not_stop_the_rest(client):
    FakeGHL.fail_website = True
    client.post("/api/reports/monthly/progress", headers={"x-cron-secret": "dummy"})
    assert [a["top_introducer"] for a in FakeSheets.archived] == ["Jags & Co."]
    assert "Website" not in FakeGHL.values[reports.PROGRESS_LIST_VALUE]


def test_monthly_trigger_also_publishes_progress_reports(client, monkeypatch):
    called = []

    async def fake_overall(*args):
        called.append("overall")

    async def fake_progress(start, end):
        called.append((start, end))

    monkeypatch.setattr(reports, "_generate_and_publish", fake_overall)
    monkeypatch.setattr(reports, "_publish_progress_reports", fake_progress)
    assert client.post("/api/reports/monthly", headers={"x-cron-secret": "dummy"}).status_code == 200
    assert called == ["overall", (START, END)]


def test_archive_rows_go_in_one_write():
    writes = []

    class Cell:
        value = "report_type"

    class Ws:
        def acell(self, _):
            return Cell

        def append_rows(self, rows, value_input_option):
            writes.append(rows)

    sheets = object.__new__(sheets_client.SheetsClient)
    sheets._get_or_create_ws = lambda *a: Ws()
    sheets.append_report_archives([{"report_type": "a"}, {"report_type": "b"}])
    sheets.append_report_archive({"report_type": "c"})
    assert [[r[0] for r in w] for w in writes] == [["a", "b"], ["c"]]
