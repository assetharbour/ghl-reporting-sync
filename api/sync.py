import logging
import time
from datetime import datetime, timezone

from dateutil.parser import parse as parse_date
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException

from app import audit_runner, config, ghl_client, incremental, join, sheets_client, writeback
from app.users import current_users

logger = logging.getLogger(__name__)

# httpx logs one INFO line per request (~640 per sync), which buries everything else
# in Vercel's per-request log and costs CPU. Warnings and errors still come through.
logging.getLogger("httpx").setLevel(logging.WARNING)

app = FastAPI()

LOCK_STALE_MINUTES = 10


def _lock_is_held(sheets: sheets_client.SheetsClient) -> bool:
    """A sync is considered in-flight if the last Sync_Log row is 'running'
    and younger than LOCK_STALE_MINUTES. Older 'running' rows are treated
    as crashed and the lock is not honoured."""
    last = sheets.get_last_log_entry()
    if not last or last.get("status") != "running":
        return False
    try:
        ts = datetime.fromisoformat(last["timestamp"])
    except (KeyError, ValueError):
        return False
    age_minutes = (datetime.now(timezone.utc) - ts).total_seconds() / 60
    return age_minutes < LOCK_STALE_MINUTES


async def _full_cycle(ghl, sheets, opportunities=None):
    """The original full sync: every opportunity, every contact, every row.
    `opportunities` lets a fallback from the incremental path reuse a list it
    already fetched. Returns (result dict, rows written)."""
    if opportunities is None:
        opportunities = await ghl.get_all_opportunities()

    contact_ids = list({o["contactId"] for o in opportunities if o.get("contactId")})
    contact_map = await ghl.get_all_contacts(contact_ids)

    users = await current_users(ghl)           # live GHL users, so new staff (Ava, Hugo ...) are named as case admins
    rows = join.build_all_rows(opportunities, contact_map, users)

    # Shadow mode: log what an incremental run would have missed. Never raises.
    snapshot = None
    if incremental.mode() == "shadow":
        snapshot = await incremental.shadow_check(ghl, sheets, opportunities, rows)
    if snapshot is None:
        snapshot = sheets.read_leads_values()   # read the Leads tab once: the upsert and the stale-row cleanup share it

    result = sheets.upsert_leads(rows, existing=snapshot)

    # Drop rows for opportunities deleted in GHL or moved to another
    # pipeline. Only safe on a complete fetch: a partial page list would
    # make live rows look stale.
    rows_removed = 0
    if ghl.last_fetch_complete:
        try:
            # The pre-upsert snapshot is safe here: updates never move rows and appends go below it,
            # so every stale row's position in it is still its position in the tab.
            rows_removed = sheets.remove_stale_rows({o["id"] for o in opportunities}, values=snapshot)["removed"]
        except Exception:
            logger.exception("Stale-row cleanup failed (sync itself succeeded)")
    else:
        logger.warning("Skipping stale-row cleanup: opportunity fetch was incomplete")

    return {
        "status": "success",
        "mode": "full",
        "opportunities_fetched": len(opportunities),
        "contacts_fetched": len(contact_map),
        "rows_inserted": result["inserted"],
        "rows_updated": result["updated"],
        "rows_removed": rows_removed,
    }, result["total"]


async def do_full_sync(sheets: sheets_client.SheetsClient = None, force_full: bool = False) -> dict:
    """One sync cycle: fetch -> join -> upsert -> log. Full by default; with
    INCREMENTAL_SYNC=on it only processes what changed (see app/incremental.py),
    falling back to the full cycle whenever that can't be trusted.

    Must never raise unhandled — every outcome (success or failure) is
    recorded in Sync_Log, which is the source of truth for whether a
    cycle actually completed.
    """
    sheets = sheets or sheets_client.SheetsClient()
    started = time.monotonic()
    try:
        ghl = ghl_client.GHLClient()

        outcome, already_fetched = None, None
        if incremental.mode() == "on" and not force_full:
            try:
                outcome = await incremental.run(ghl, sheets)
            except incremental.FallbackToFull as fallback:
                incremental.logger.info("incremental -> full sync: %s", fallback.reason)
                already_fetched = fallback.opportunities
        if outcome is None:
            outcome = await _full_cycle(ghl, sheets, already_fetched)
        result, rows_written = outcome

        sheets.log_sync("success", rows_written)
        # Created By / Booked By locks, flags and the Appointments tab (no-op unless
        # FIELD_AUDIT=on; reads GHL, writes only the sheet, and can never raise).
        try:
            await audit_runner.run_safely(ghl)
        except Exception:                      # run_safely never raises; this keeps a future bug from failing a good sync
            logger.exception("Field audit crashed (the sync itself succeeded)")
        incremental.logger.info(
            "sync mode=%s opportunities=%s rows_written=%s rows_removed=%s ms=%d",
            result["mode"], result["opportunities_fetched"], rows_written,
            result["rows_removed"], (time.monotonic() - started) * 1000,
        )
        return result

    except Exception as e:
        logger.exception("Sync failed")
        try:
            sheets.log_sync("failed", 0, str(e))
        except Exception:
            logger.exception("Failed to write failure entry to Sync_Log")
        return {"status": "failed", "error": str(e)}


@app.post("/api/sync")
async def run_sync(
    background_tasks: BackgroundTasks,
    wait: bool = False,
    full: bool = False,
    x_cron_secret: str = Header(None),
):
    if not config.cron_secret_ok(x_cron_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")

    start = datetime.now(timezone.utc)
    sheets = sheets_client.SheetsClient()

    # Safety net for the Evonex call write-back (no-op while WRITEBACK_MODE is off;
    # never raises, so it cannot affect the sync).
    background_tasks.add_task(writeback.sweep_safely)

    if _lock_is_held(sheets):
        return {"status": "skipped", "reason": "previous sync still running"}

    # Claim the lock immediately so a rapid second request sees "running".
    sheets.log_sync("running", 0)

    if wait:
        result = await do_full_sync(sheets, full)
        result["duration_seconds"] = round((datetime.now(timezone.utc) - start).total_seconds(), 2)
        return result

    background_tasks.add_task(do_full_sync, sheets, full)
    return {
        "status": "accepted",
        "note": "sync running in background — check Sync_Log for result",
    }


@app.get("/api/sync/health")
async def health():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}


@app.get("/api/sync/status")
async def sync_status():
    """
    Reads the last Sync_Log row and returns healthy/unhealthy based on
    actual sync outcome, not endpoint responsiveness. This is what
    cron-job.org's second monitor job should poll — not /api/sync itself,
    which now always responds instantly regardless of sync outcome.
    """
    last_entry = sheets_client.SheetsClient().get_last_log_entry()

    if not last_entry:
        raise HTTPException(status_code=500, detail="No sync history found in Sync_Log")

    last_timestamp = parse_date(last_entry["timestamp"])
    age_minutes = (datetime.utcnow() - last_timestamp.replace(tzinfo=None)).total_seconds() / 60

    if last_entry["status"] == "failed":
        raise HTTPException(
            status_code=500,
            detail=f"Last sync failed at {last_entry['timestamp']}: "
                   f"{last_entry.get('error_message', 'no error message recorded')}"
        )

    if last_entry["status"] == "running" and age_minutes > 10:
        raise HTTPException(
            status_code=500,
            detail=f"Sync has been stuck in 'running' state for {age_minutes:.0f} minutes — likely crashed"
        )

    if age_minutes > 20:
        raise HTTPException(
            status_code=500,
            detail=f"Last successful sync was {age_minutes:.0f} minutes ago — "
                   f"cron may have stopped firing (expected every 15 min)"
        )

    return {
        "status": "healthy",
        "last_sync_status": last_entry["status"],
        "last_sync_timestamp": last_entry["timestamp"],
        "age_minutes": round(age_minutes, 1),
        "records_processed": last_entry.get("records_processed")
    }
