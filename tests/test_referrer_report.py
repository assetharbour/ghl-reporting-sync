from datetime import date

from fastapi.testclient import TestClient

from api import reports
from app import referrer_report

START, END = date(2026, 11, 30), date(2026, 12, 6)


def _row(cid, created, source="Website", name="Client"):
    return {"contact_id": cid, "created_date": created, "lead_source": source, "client_name": name}


def test_referrer_is_contact_source_and_blanks_are_listed_last():
    rows = [
        _row("a", "2026-11-30", "Client Referrals"),
        _row("b", "2026-12-01", "Existing Client"),
        _row("c", "2026-12-06", "Luff & Wilkin"),
        _row("d", "2026-12-02"),
        _row("e", "2026-12-07"),  # outside the week
    ]
    contacts = {"a": {"source": "Kevin King"}, "b": {"source": "  "}, "c": {"source": "Kevin King"}}

    data = referrer_report.referrer_report_data(rows, contacts, START, END)

    assert data["total_leads"] == 4
    assert data["named_leads"] == 2
    assert data["top_referrer"] == "Kevin King"
    assert [x["referrer"] for x in data["referrers"]] == [
        "Kevin King",
        referrer_report.EXISTING_CLIENT,
        referrer_report.NOT_LOADED,
    ]


def test_pdf_builds_with_markup_characters_and_with_no_leads():
    rows = [_row("a", "2026-11-30", "Luff & Wilkin", "A <B> & C")]
    data = referrer_report.referrer_report_data(rows, {"a": {"source": "Alastair - L&Co <x"}}, START, END)
    assert referrer_report.generate_referrer_report_pdf(data, "Week").startswith(b"%PDF")

    empty = referrer_report.referrer_report_data([], {}, START, END)
    assert referrer_report.generate_referrer_report_pdf(empty, "Week").startswith(b"%PDF")


def test_pdf_link_needs_the_signature():
    client = TestClient(reports.app)
    path = "/api/reports/weekly/referrers/2026-11-30.pdf"

    assert client.get(path).status_code == 404
    assert client.get(path, params={"k": "wrong"}).status_code == 404
    other_week = referrer_report.referrer_key(date(2026, 11, 23))
    assert client.get(path, params={"k": other_week}).status_code == 404


def test_blank_source_on_an_existing_client_shows_existing_client():
    rows = [
        _row("a", "2026-11-30", "Existing Client"),
        _row("b", "2026-12-01", "Website"),
        _row("c", "2026-12-02", "Website"),
        _row("d", "2026-12-03", "Existing Client"),
    ]
    contacts = {
        "a": {"source": ""},
        "b": {"source": None, "tags": ["Existing Client"]},
        "c": {"source": ""},
        "d": {"source": "Kevin King"},
    }
    data = referrer_report.referrer_report_data(rows, contacts, START, END)

    assert [x["referrer"] for x in data["referrers"]] == [
        "Kevin King",
        referrer_report.EXISTING_CLIENT,
        referrer_report.NOT_RECORDED,
    ]
    assert data["existing_client_leads"] == 2
    assert data["named_leads"] == 1
    assert referrer_report.generate_referrer_report_pdf(data, "Week").startswith(b"%PDF")
