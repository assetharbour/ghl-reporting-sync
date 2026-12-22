"""The overall introducer report calls the money figure what it is: fees typed on new leads (Anita, Dec 2026)."""

from app import report_pdf


def test_label_names_the_period():
    assert report_pdf.expected_fees_label("weekly") == "Expected fees recorded on this week's new leads"
    assert report_pdf.expected_fees_label("monthly") == "Expected fees recorded on this month's new leads"


def test_highlights_say_expected_fees_and_never_revenue():
    data = {"top_introducer": "Acme", "top_introducer_leads": 2, "total_leads": 3, "stats": [],
            "total_revenue": 1250.0, "total_revenue_recorded": 1}
    text = " ".join(report_pdf.build_highlights(data, "Week of 14 December to 20 December 2026"))
    assert "Expected fees recorded on this period's new leads: " in text
    assert "across 1 of 3 cases." in text and "revenue" not in text.lower()
