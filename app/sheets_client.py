"""Google Sheets writer — upserts Leads rows and appends Sync_Log entries."""

import json
import logging
from datetime import datetime, timezone

import gspread
from gspread.utils import rowcol_to_a1

from app import config
from app.join import COLUMNS

logger = logging.getLogger(__name__)

LEADS_TAB = "Leads"
LOG_TAB = "Sync_Log"
LOG_HEADERS = ["timestamp", "records_processed", "status", "error_message"]
LOG_KEEP_ROWS = 6000      # about a month of Sync_Log at ~190 rows a day
LOG_TRIM_AT = 8000        # trim only once it has grown well past that, so it runs about every 10 days

SHADOW_TAB = "Sync_Shadow"
SHADOW_HEADERS = [
    "timestamp", "since_utc", "contacts_changed", "planned", "true_changes", "missed", "missed_detail",
]

REPORT_ARCHIVE_TAB = "Report_Archive"
REPORT_ARCHIVE_HEADERS = [
    "report_type",
    "period_start",
    "period_end",
    "generated_at",
    "pdf_url",
    "total_leads",
    "total_introducers",
    "top_introducer",
    "top_introducer_leads",
]


class SheetsClient:
    def __init__(self, sheet_id: str = None):
        creds_json = json.loads(config.GOOGLE_SERVICE_ACCOUNT_JSON)
        self.gc = gspread.service_account_from_dict(creds_json)
        self.sheet = self.gc.open_by_key(sheet_id or config.GOOGLE_SHEET_ID)

    def _get_or_create_ws(self, title: str, cols: int):
        try:
            return self.sheet.worksheet(title)
        except gspread.WorksheetNotFound:
            return self.sheet.add_worksheet(title=title, rows=1000, cols=cols)

    def read_leads_values(self) -> list:
        """The whole Leads tab as raw values (header row first)."""
        return self._get_or_create_ws(LEADS_TAB, len(COLUMNS)).get_all_values()

    def upsert_leads(self, rows: list, existing: list = None) -> dict:
        """Upsert rows into the Leads tab keyed on opportunity_id.

        Values are always written positionally in COLUMNS order — the header
        row is COLUMNS, and every data row is built from the same list.

        `existing` lets a caller that has already read the tab (read_leads_values)
        reuse that snapshot instead of paying for a second read.
        """
        # Defensive: never let two rows in the same batch share an
        # opportunity_id (e.g. a pagination overlap upstream) — that would
        # append both as new rows if neither exists in the sheet yet, since
        # the index below is built once from `existing` and can't catch a
        # collision within `rows` itself. Last occurrence wins.
        rows = list({row["opportunity_id"]: row for row in rows}.values())

        ws = self._get_or_create_ws(LEADS_TAB, len(COLUMNS))
        if existing is None:
            existing = ws.get_all_values()

        if not existing or not any(existing[0]):
            ws.update(values=[COLUMNS], range_name="A1")
            existing = [COLUMNS]
        elif existing[0] != COLUMNS:
            header = list(existing[0])
            if len(header) < len(COLUMNS) and COLUMNS[: len(header)] == header:
                # New columns were appended to COLUMNS: extend the header row (append only; the
                # existing columns keep their positions and no existing data moves).
                ws.update(values=[COLUMNS], range_name="A1")
                existing = [COLUMNS] + existing[1:]
                logger.info("Leads header extended from %d to %d columns", len(header), len(COLUMNS))
            else:
                logger.warning("Leads header differs from COLUMNS and is not a prefix of it; leaving it as is")

        # opportunity_id (column B) is the true unique key — a GHL contact
        # can have multiple opportunities (verified live: 10 contacts
        # currently do). Keying on contact_id (column A) instead, as this
        # used to, collapses every opportunity under one contact into a
        # single lookup slot: when a sync batch contains 2+ opportunities
        # for the same contact, they all resolve to the same existing
        # row_num, so batch_update silently applies them in sequence and
        # only the last one survives — the others vanish from the sheet
        # with no error. Confirmed in production: Isabel Cristina De
        # Oliveira Campos has 2 opportunities (one 'abandoned', one
        # 'open') sharing one contact_id; the abandoned one was being
        # silently dropped every sync, leaving only the open one visible.
        index = {
            r[1]: row_num
            for row_num, r in enumerate(existing[1:], start=2)
            if r and len(r) > 1 and r[1]
        }

        def to_values(row: dict) -> list:
            values = []
            for col in COLUMNS:
                v = row.get(col, "")
                if v is None:
                    v = ""
                elif isinstance(v, bool):
                    v = str(v).upper()
                elif isinstance(v, list):
                    # multi-select GHL fields arrive as lists
                    v = ", ".join(str(item) for item in v)
                values.append(v)
            return values

        last_col = rowcol_to_a1(1, len(COLUMNS)).rstrip("1")
        updates = []
        appends = []
        updated = inserted = 0

        for row in rows:
            values = to_values(row)
            row_num = index.get(row["opportunity_id"])
            if row_num:
                updates.append({
                    "range": f"A{row_num}:{last_col}{row_num}",
                    "values": [values],
                })
                updated += 1
            else:
                appends.append(values)
                inserted += 1

        if updates:
            ws.batch_update(updates)
        if appends:
            ws.append_rows(appends, value_input_option="RAW")

        logger.info("Sheet upsert: %d updated, %d inserted", updated, inserted)
        return {"updated": updated, "inserted": inserted, "total": updated + inserted}

    def remove_stale_rows(
        self, live_opportunity_ids: set, max_fraction: float = 0.10, dry_run: bool = False,
        values: list = None,
    ) -> dict:
        """Delete Leads rows whose opportunity no longer exists in the tracked
        GHL pipeline (deleted, or moved to another pipeline). upsert_leads only
        ever adds/updates, so without this those rows sit at their last stage
        forever and are counted in every report.

        Refuses to delete when the live set is empty or when more than
        max_fraction of rows would go, so a bad/partial GHL response can't
        wipe the sheet."""
        ws = self._get_or_create_ws(LEADS_TAB, len(COLUMNS))
        if values is None:
            values = ws.get_all_values()
        data_rows = values[1:]
        stale = [
            (row_num, r)
            for row_num, r in enumerate(data_rows, start=2)
            if len(r) > 1 and r[1] and r[1] not in live_opportunity_ids
        ]
        result = {"removed": 0, "stale": len(stale), "rows": [r for _, r in stale], "skipped": ""}

        if not stale:
            return result
        if not live_opportunity_ids:
            result["skipped"] = "live opportunity set is empty"
        elif len(stale) > max_fraction * len(data_rows):
            result["skipped"] = f"{len(stale)} of {len(data_rows)} rows is over the {max_fraction:.0%} safety limit"
        if result["skipped"]:
            logger.warning("Stale-row cleanup skipped: %s", result["skipped"])
            return result
        if dry_run:
            return result

        # Highest row first so earlier deletions don't shift later indexes.
        requests = [
            {
                "deleteDimension": {
                    "range": {"sheetId": ws.id, "dimension": "ROWS", "startIndex": row_num - 1, "endIndex": row_num}
                }
            }
            for row_num, _ in sorted(stale, reverse=True)
        ]
        self.sheet.batch_update({"requests": requests})
        result["removed"] = len(stale)
        logger.info("Removed %d stale Leads rows", len(stale))
        return result

    def log_sync(self, status: str, records: int, error: str = ""):
        ws = self._get_or_create_ws(LOG_TAB, len(LOG_HEADERS))
        if not ws.acell("A1").value:
            ws.update(values=[LOG_HEADERS], range_name="A1")
        ws.append_row(
            [datetime.now(timezone.utc).isoformat(), records, status, error],
            value_input_option="RAW",
        )
        if status == "success":
            self._trim_log(ws)

    def _trim_log(self, ws) -> None:
        """Keep Sync_Log bounded: once it passes LOG_TRIM_AT rows, delete the oldest so LOG_KEEP_ROWS
        remain (about a month at ~190 rows a day). Runs after a success row, under the sync lock, so
        the newest rows are never touched. Never raises: a failed trim must not fail a good sync."""
        try:
            rows = ws.row_count
            if rows <= LOG_TRIM_AT:
                return
            drop = rows - 1 - LOG_KEEP_ROWS                       # data rows above the newest LOG_KEEP_ROWS
            self.sheet.batch_update({"requests": [{"deleteDimension": {
                "range": {"sheetId": ws.id, "dimension": "ROWS", "startIndex": 1, "endIndex": 1 + drop},
            }}]})
            logger.info("Sync_Log trimmed: %d old rows removed", drop)
        except Exception:
            logger.exception("Sync_Log trim failed (the sync itself succeeded)")

    def get_last_log_entry(self):
        """Most recent Sync_Log row as a dict, or None if the tab has no data rows yet.
        Reads only the last 50 rows of the grid (the tab grows ~190 rows a day and every
        row is appended at the bottom); falls back to a full read if that tail is empty."""
        ws = self._get_or_create_ws(LOG_TAB, len(LOG_HEADERS))
        last_row = ws.row_count
        tail = ws.get(f"A{max(2, last_row - 49)}:D{last_row}") if last_row >= 2 else []
        tail = [r for r in tail if any(r)]
        if not tail:
            values = ws.get_all_values()
            tail = [r for r in values[1:] if any(r)]
        if not tail:
            return None
        last = tail[-1]
        last = last + [""] * (len(LOG_HEADERS) - len(last))
        return dict(zip(LOG_HEADERS, last, strict=False))

    def get_last_success_time(self):
        """Timestamp (UTC datetime) of the most recent 'success' Sync_Log row, or
        None. Reads only the tail of the tab: the log grows ~190 rows a day and a
        success is written every cycle, so it is always near the bottom. Falls
        back to a full read if the tail holds none."""
        ws = self._get_or_create_ws(LOG_TAB, len(LOG_HEADERS))
        last_row = ws.row_count
        tail = ws.get(f"A{max(2, last_row - 399)}:C{last_row}") if last_row >= 2 else []
        found = self._latest_success(tail)
        if found is None:
            found = self._latest_success(ws.get_all_values()[1:])
        return found

    @staticmethod
    def _latest_success(rows: list):
        for row in reversed(rows):
            if len(row) >= 3 and row[2] == "success":
                try:
                    ts = datetime.fromisoformat(row[0])
                except ValueError:
                    continue
                return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        return None

    def get_all_leads(self) -> list:
        """Every Leads row as a dict keyed by COLUMNS (the same header row
        upsert_leads writes), for report generation to read."""
        ws = self._get_or_create_ws(LEADS_TAB, len(COLUMNS))
        values = ws.get_all_values()
        if len(values) <= 1:
            return []
        header = values[0]
        rows = []
        for r in values[1:]:
            r = r + [""] * (len(header) - len(r))
            rows.append(dict(zip(header, r, strict=False)))
        return rows

    def log_shadow(self, entry: dict):
        """One row per shadow-mode comparison (see app/incremental.py). Holds only
        counts, opportunity ids and column names, never client data."""
        ws = self._get_or_create_ws(SHADOW_TAB, len(SHADOW_HEADERS))
        if not ws.acell("A1").value:
            ws.update(values=[SHADOW_HEADERS], range_name="A1")
        ws.append_row(
            [datetime.now(timezone.utc).isoformat()] + [entry.get(col, "") for col in SHADOW_HEADERS[1:]],
            value_input_option="RAW",
        )

    def append_report_archive(self, entry: dict):
        """Appends one row to Report_Archive — never overwrites, this tab
        only ever grows so past reports stay visible after the GHL custom
        value has since been overwritten with a newer one."""
        self.append_report_archives([entry])

    def append_report_archives(self, entries: list):
        """Same, many rows in one write (one report per introducer would
        otherwise use up most of the per-minute Sheets quota)."""
        ws = self._get_or_create_ws(REPORT_ARCHIVE_TAB, len(REPORT_ARCHIVE_HEADERS))
        if not ws.acell("A1").value:
            ws.update(values=[REPORT_ARCHIVE_HEADERS], range_name="A1")
        ws.append_rows(
            [[entry.get(col, "") for col in REPORT_ARCHIVE_HEADERS] for entry in entries],
            value_input_option="RAW",
        )
