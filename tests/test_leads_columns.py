"""The Leads sheet gained fact-find columns on 22 Oct 2026. Columns may only ever
be appended, and the header row must follow automatically."""

from app import join
from app.field_mapping import CUSTOM_FIELD_IDS
from app.sheets_client import SheetsClient

OLD_LAST_COLUMN = "total_revenue"
NEW_COLUMNS = ["fact_find_outcome", "fact_find_date", "docs_requested"]


def test_new_columns_are_appended_after_the_old_last_column():
    cols = join.COLUMNS
    assert cols.index(OLD_LAST_COLUMN) == 61                       # the 62 original columns did not move
    assert cols[62:65] == NEW_COLUMNS                              # and the 22 Oct ones did not move either
    assert cols[65] == "last_stage_change_at"
    assert cols[66:] == ["offer_expiry_date", "contact_source"] and len(cols) == 68
    assert len(set(cols)) == len(cols)


def test_last_stage_change_is_read_from_the_opportunity():
    contact = {"id": "c1", "customFields": []}
    row = join.build_row({"id": "o1", "contactId": "c1", "lastStageChangeAt": "2026-11-18T14:05:33.120Z"}, contact)
    assert row["last_stage_change_at"] == "2026-11-18T14:05:33Z"
    assert join.build_row({"id": "o2", "contactId": "c1"}, contact)["last_stage_change_at"] == ""


def test_row_reads_the_fact_find_fields_from_the_contact():
    contact = {"id": "c1", "firstName": "A", "lastName": "B", "customFields": [
        {"id": CUSTOM_FIELD_IDS["fact_find_outcome"], "value": "Full Fact Find Took Place - YES"},
        {"id": CUSTOM_FIELD_IDS["fact_find_date"], "value": "2026-10-20T00:00:00.000Z"},
        {"id": CUSTOM_FIELD_IDS["docs_requested"], "value": "Yes"},
    ]}
    row = join.build_row({"id": "o1", "contactId": "c1", "createdAt": "2026-10-01T00:00:00Z"}, contact)
    assert row["fact_find_outcome"] == "Full Fact Find Took Place - YES" and row["docs_requested"] == "Yes"
    assert row["fact_find_date"].startswith("2026-10-20")
    blank = join.build_row({"id": "o2", "contactId": "c2"}, {"id": "c2", "customFields": []})
    assert (blank["fact_find_outcome"], blank["fact_find_date"], blank["docs_requested"]) == ("", "", "")


class RecordingWorksheet:
    def __init__(self, rows):
        self.rows, self.updates, self.batches, self.appended = rows, [], [], []

    def get_all_values(self):
        return self.rows

    def update(self, **kwargs):
        self.updates.append(kwargs)

    def batch_update(self, updates):
        self.batches.append(updates)

    def append_rows(self, rows, **kwargs):
        self.appended.append(rows)


def client_with(ws):
    client = object.__new__(SheetsClient)
    client._get_or_create_ws = lambda title, cols: ws
    return client


def old_sheet():
    header = join.COLUMNS[:62]
    row = ["c1", "o1"] + [""] * 60
    return header, row


def test_the_header_row_is_extended_when_columns_were_appended():
    header, row = old_sheet()
    ws = RecordingWorksheet([header, row])
    new_row = {c: "" for c in join.COLUMNS}
    new_row.update(contact_id="c1", opportunity_id="o1", fact_find_outcome="Review - YES")
    client_with(ws).upsert_leads([new_row])
    assert ws.updates == [{"values": [join.COLUMNS], "range_name": "A1"}]              # header extended, nothing moved
    update = ws.batches[0][0]
    assert update["range"] == "A2:BP2" and update["values"][0][join.COLUMNS.index("fact_find_outcome")] == "Review - YES"


def test_todays_65_column_sheet_gains_last_stage_change_at_without_moving_data():
    """The live Leads tab had 65 columns (up to docs_requested) when last_stage_change_at was appended on 23 Nov 2026."""
    ws = RecordingWorksheet([join.COLUMNS[:65], ["c1", "o1"] + [""] * 63])
    new_row = {c: "" for c in join.COLUMNS}
    new_row.update(contact_id="c1", opportunity_id="o1", docs_requested="Yes", last_stage_change_at="2026-11-18T14:05:33Z")
    client_with(ws).upsert_leads([new_row])
    assert ws.updates == [{"values": [join.COLUMNS], "range_name": "A1"}]
    values = ws.batches[0][0]["values"][0]
    assert values[64] == "Yes" and values[65] == "2026-11-18T14:05:33Z"     # docs_requested stays in column 65


def test_a_header_that_is_not_a_prefix_is_left_alone():
    header = ["something", "else"]
    ws = RecordingWorksheet([header, ["c1", "o1"]])
    new_row = {c: "" for c in join.COLUMNS}
    new_row.update(contact_id="c1", opportunity_id="o1")
    client_with(ws).upsert_leads([new_row])
    assert ws.updates == []


def test_an_up_to_date_header_is_not_rewritten():
    ws = RecordingWorksheet([list(join.COLUMNS), ["c1", "o1"] + [""] * 63])
    new_row = {c: "" for c in join.COLUMNS}
    new_row.update(contact_id="c1", opportunity_id="o1")
    client_with(ws).upsert_leads([new_row])
    assert ws.updates == []


def test_the_stage_names_match_the_live_ghl_pipeline():
    """Checked against the live pipelines API on 22 Oct 2026: the stage was renamed and a new stage was added."""
    from app.field_mapping import PIPELINE
    stages = PIPELINE["stages"]
    assert stages["68272d52-f2b8-47ce-b657-718b465c062a"] == "Client Contacted"
    assert stages["629e80ae-4f0f-4334-91ae-c677d3c11648"] == "Post Appointment"
    assert "Admin Contacted" not in stages.values()
    row = join.build_row({"id": "o1", "contactId": "c1", "pipelineStageId": "629e80ae-4f0f-4334-91ae-c677d3c11648", "createdAt": "2026-10-01T00:00:00Z"},
                         {"id": "c1", "customFields": []})
    assert row["pipeline_stage"] == "Post Appointment"            # it used to be blank


class _TailWorksheet:
    """Just enough of a gspread worksheet for get_last_log_entry."""

    def __init__(self, rows):
        self.rows = rows                     # header first
        self.row_count = len(rows)
        self.ranges = []
        self.full_reads = 0

    def get(self, rng):
        self.ranges.append(rng)
        start = int(rng.split(":")[0][1:])
        return [r for r in self.rows[start - 1:] ]

    def get_all_values(self):
        self.full_reads += 1
        return self.rows


def _client_with(ws):
    from app.sheets_client import SheetsClient
    client = SheetsClient.__new__(SheetsClient)
    client._get_or_create_ws = lambda title, cols: ws
    return client


def test_last_log_entry_reads_only_the_tail():
    rows = [["timestamp", "records_processed", "status", "error_message"]]
    rows += [[f"2026-12-08T00:{i % 60:02d}:00+00:00", str(i), "success", ""] for i in range(1, 500)]
    rows[-1] = ["2026-12-08T14:15:00+00:00", "0", "running", ""]
    ws = _TailWorksheet(rows)
    last = _client_with(ws).get_last_log_entry()
    assert last["status"] == "running" and last["error_message"] == ""
    assert ws.full_reads == 0 and ws.ranges == ["A451:D500"]


def test_last_log_entry_falls_back_when_the_tail_is_blank():
    rows = [["timestamp", "records_processed", "status", "error_message"], ["t1", "5", "success"]]
    rows += [[] for _ in range(100)]        # a grid with empty rows below the data
    ws = _TailWorksheet(rows)
    last = _client_with(ws).get_last_log_entry()
    assert last["timestamp"] == "t1" and last["error_message"] == "" and ws.full_reads == 1


def test_last_log_entry_is_none_for_an_empty_log():
    ws = _TailWorksheet([["timestamp", "records_processed", "status", "error_message"]])
    assert _client_with(ws).get_last_log_entry() is None


def test_cron_secret_check(monkeypatch):
    from app import config
    monkeypatch.setattr(config, "CRON_SECRET", "s3cret")
    assert config.cron_secret_ok("s3cret")
    assert not config.cron_secret_ok("s3cre") and not config.cron_secret_ok(None) and not config.cron_secret_ok("")


class _LogWorksheet:
    id = 7

    def __init__(self, row_count):
        self.row_count = row_count
        self.appended = []

    def acell(self, _):
        return type("C", (), {"value": "timestamp"})()

    def append_row(self, values, value_input_option=None):
        self.appended.append(values)


class _Sheet:
    def __init__(self):
        self.requests = []

    def batch_update(self, body):
        self.requests.append(body)


def _log_client(ws):
    from app.sheets_client import SheetsClient
    client = SheetsClient.__new__(SheetsClient)
    client._get_or_create_ws = lambda title, cols: ws
    client.sheet = _Sheet()
    return client


def test_sync_log_is_trimmed_to_the_newest_rows():
    from app.sheets_client import LOG_KEEP_ROWS, LOG_TRIM_AT
    ws = _LogWorksheet(LOG_TRIM_AT + 1)
    client = _log_client(ws)
    client.log_sync("success", 5)
    rng = client.sheet.requests[0]["requests"][0]["deleteDimension"]["range"]
    assert rng["startIndex"] == 1                                   # the header row stays
    assert (LOG_TRIM_AT + 1) - (rng["endIndex"] - rng["startIndex"]) == LOG_KEEP_ROWS + 1


def test_sync_log_is_not_trimmed_when_small_or_on_a_running_row():
    from app.sheets_client import LOG_TRIM_AT
    small = _log_client(_LogWorksheet(LOG_TRIM_AT))
    small.log_sync("success", 5)
    big = _log_client(_LogWorksheet(LOG_TRIM_AT + 500))
    big.log_sync("running", 0)
    assert small.sheet.requests == [] and big.sheet.requests == []


def test_a_failed_trim_never_fails_the_log_write():
    ws = _LogWorksheet(50_000)
    client = _log_client(ws)
    client.sheet.batch_update = lambda body: (_ for _ in ()).throw(RuntimeError("quota"))
    client.log_sync("success", 5)
    assert ws.appended


def test_offer_expiry_date_is_read_from_the_contact_as_a_date():
    contact = {"id": "c1", "customFields": [
        {"id": CUSTOM_FIELD_IDS["offer_expiry_date"], "value": "2027-03-31T00:00:00.000Z"},
    ]}
    assert join.build_row({"id": "o1", "contactId": "c1"}, contact)["offer_expiry_date"] == "2027-03-31"
    assert join.build_row({"id": "o2", "contactId": "c2"}, {"id": "c2", "customFields": []})["offer_expiry_date"] == ""


def test_todays_66_column_sheet_gains_offer_expiry_date_without_moving_data():
    """The live Leads tab had 66 columns (up to last_stage_change_at) when offer_expiry_date was appended on 18 Dec 2026."""
    ws = RecordingWorksheet([join.COLUMNS[:66], ["c1", "o1"] + [""] * 64])
    new_row = {c: "" for c in join.COLUMNS}
    new_row.update(contact_id="c1", opportunity_id="o1", last_stage_change_at="2026-11-18T14:05:33Z", offer_expiry_date="2027-03-31")
    client_with(ws).upsert_leads([new_row])
    assert ws.updates == [{"values": [join.COLUMNS], "range_name": "A1"}]
    values = ws.batches[0][0]["values"][0]
    assert values[65] == "2026-11-18T14:05:33Z" and values[66] == "2027-03-31"   # last_stage_change_at stays in column 66


def test_contact_source_is_the_built_in_contact_source_trimmed():
    contact = {"id": "c1", "source": "  Example Source ", "customFields": []}
    assert join.build_row({"id": "o1", "contactId": "c1"}, contact)["contact_source"] == "Example Source"
    assert join.build_row({"id": "o2", "contactId": "c2"}, {"id": "c2", "customFields": []})["contact_source"] == ""


def test_todays_67_column_sheet_gains_contact_source_without_moving_data():
    """The live Leads tab had 67 columns (up to offer_expiry_date) when contact_source was appended on 22 Dec 2026."""
    ws = RecordingWorksheet([join.COLUMNS[:67], ["c1", "o1"] + [""] * 65])
    new_row = {c: "" for c in join.COLUMNS}
    new_row.update(contact_id="c1", opportunity_id="o1", offer_expiry_date="2027-03-31", contact_source="Example Source")
    client_with(ws).upsert_leads([new_row])
    assert ws.updates == [{"values": [join.COLUMNS], "range_name": "A1"}]
    values = ws.batches[0][0]["values"][0]
    assert values[66] == "2027-03-31" and values[67] == "Example Source"     # offer_expiry_date stays in column 67
