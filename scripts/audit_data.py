"""One-off end-to-end audit script — reads live Sheet + sync code and reports.

Run: python scripts/audit_data.py   (from ghl-reporting-sync/)
Report-only: makes no writes anywhere.
"""

import json
import re
from collections import Counter
from datetime import datetime, timezone

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.field_mapping import CUSTOM_FIELD_IDS, PIPELINE, USERS  # noqa: E402
from app.join import COLUMNS  # noqa: E402
from app.sheets_client import SheetsClient  # noqa: E402

# ── The 55-column spec order (Architecture V2) ──────────────────────────
SPEC_COLUMNS = [
    "contact_id", "opportunity_id", "client_name", "pipeline_stage", "case_status",
    "opportunity_owner", "mortgage_case_type", "lead_source", "negotiator",
    "admin_handover", "is_estate_agent_lead", "admin_call_status",
    "admin_call_attempt_count", "advisor_call_attempt_count",
    "advisor_recommendation_attempt_count", "docs_chase_attempt_count",
    "client_readiness_status", "docs_status", "advisor_recommendation_status",
    "property_status", "solicitor_status", "application_submission_status",
    "lender_docs_status", "valuation_result", "valuation_impact_status",
    "offer_status", "exchange_status", "exchange_date", "review_permission_status",
    "review_status", "solicitor_offer_confirmation", "protection_status",
    "protection_type", "protection_provider", "protection_policy_number",
    "protection_premium", "protection_cover_amount", "protection_start_date",
    "erc_date", "mortgage_product_roll_off_date", "completion_date",
    "completion_status", "first_contact_time", "docs_received_time",
    "application_time", "offer_time", "completion_time", "avg_days_to_completion",
    "has_protection", "client_relationship_status", "remortgage_campaign_status",
    "remortgage_engagement_status", "pause_automations", "created_date", "last_synced",
]

STAGES = set(PIPELINE["stages"].values())
GROWMYSME = ["Abdul", "Ben P.", "Grow mysme", "Hammad", "M Talha Zafar", "MIZ"]
COUNTER_COLS = [
    "admin_call_attempt_count", "advisor_call_attempt_count",
    "advisor_recommendation_attempt_count", "docs_chase_attempt_count",
]
DATE_COLS = [
    "exchange_date", "protection_start_date", "erc_date",
    "mortgage_product_roll_off_date", "completion_date", "first_contact_time",
    "docs_received_time", "application_time", "offer_time", "completion_time",
    "created_date",
]

out = {}

# ═══ 1.1 FIELD MAPPING INTEGRITY ═══
out["field_mapping"] = {
    "custom_field_count": len(CUSTOM_FIELD_IDS),
    "stage_count": len(PIPELINE["stages"]),
    "pipeline_id": PIPELINE["id"],
    "user_count": len(USERS),
    "growmysme_in_users": [n for n in USERS.values() if any(g.lower() in n.lower() for g in GROWMYSME)],
}

# ═══ 1.2 COLUMN ORDER DIFF ═══
mismatches = [
    {"pos": i + 1, "spec": s, "actual": a}
    for i, (s, a) in enumerate(zip(SPEC_COLUMNS, COLUMNS))
    if s != a
]
out["column_diff"] = {
    "spec_count": len(SPEC_COLUMNS),
    "actual_count": len(COLUMNS),
    "mismatches": mismatches,
}

# ═══ Read the live sheet ═══
sc = SheetsClient()
leads_ws = sc.sheet.worksheet("Leads")
values = leads_ws.get_all_values()
header, data = values[0], values[1:]
rows = [dict(zip(header, r + [""] * (len(header) - len(r)))) for r in data]

log_ws = sc.sheet.worksheet("Sync_Log")
log_values = log_ws.get_all_values()
log_rows = log_values[1:]

# ═══ 2.1 STRUCTURE ═══
out["structure"] = {
    "header_matches_spec": header == SPEC_COLUMNS,
    "header_diff": [
        {"pos": i + 1, "spec": s, "actual": a}
        for i, (s, a) in enumerate(zip(SPEC_COLUMNS, header))
        if s != a
    ],
    "row_count": len(rows),
}

# ═══ 2.2 KEY INTEGRITY ═══
contact_ids = [r["contact_id"] for r in rows]
opp_ids = [r["opportunity_id"] for r in rows]
dup_contacts = {k: v for k, v in Counter(contact_ids).items() if v > 1 and k}
dup_detail = []
for cid, n in dup_contacts.items():
    dups = [r for r in rows if r["contact_id"] == cid]
    dup_detail.append({
        "contact_id": cid,
        "rows": n,
        "clients": list({r["client_name"] for r in dups}),
        "statuses": [r["case_status"] for r in dups],
        "any_open": any(r["case_status"] == "open" for r in dups),
    })
out["keys"] = {
    "contact_id_blanks": sum(1 for c in contact_ids if not c.strip()),
    "contact_id_duplicates": dup_detail,
    "opportunity_id_blanks": sum(1 for o in opp_ids if not o.strip()),
    "opportunity_id_duplicates": {k: v for k, v in Counter(opp_ids).items() if v > 1 and k},
}

# ═══ 2.3 VALUE SANITY ═══
unknown_stages = Counter(r["pipeline_stage"] for r in rows if r["pipeline_stage"] not in STAGES)
bad_status = Counter(r["case_status"] for r in rows if r["case_status"] not in ("open", "won", "lost"))
owners = Counter(r["opportunity_owner"] for r in rows)
raw_id_owners = {o: c for o, c in owners.items() if re.fullmatch(r"[A-Za-z0-9]{18,24}", o or "")}
case_types = Counter(r["mortgage_case_type"] or "(blank)" for r in rows)

bad_numeric = {}
for col in COUNTER_COLS:
    bad = [r[col] for r in rows if r[col].strip() and not re.fullmatch(r"-?\d+(\.\d+)?", r[col].strip())]
    if bad:
        bad_numeric[col] = bad

bad_dates = {}
for col in DATE_COLS:
    bad = []
    for r in rows:
        v = r[col].strip()
        if not v:
            continue
        try:
            datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            bad.append(v)
    if bad:
        bad_dates[col] = bad[:5]

last_synced_vals = [r["last_synced"] for r in rows if r["last_synced"].strip()]
newest = max((datetime.fromisoformat(v) for v in last_synced_vals), default=None)
age_min = (datetime.now(timezone.utc) - newest).total_seconds() / 60 if newest else None

out["values"] = {
    "unknown_stages": dict(unknown_stages),
    "bad_case_status": dict(bad_status),
    "owner_blank_count": owners.get("", 0),
    "owner_raw_ids": raw_id_owners,
    "case_type_distribution": dict(case_types.most_common()),
    "non_numeric_counters": bad_numeric,
    "unparseable_dates": bad_dates,
    "newest_last_synced": newest.isoformat() if newest else None,
    "last_synced_age_minutes": round(age_min, 1) if age_min is not None else None,
}

# ═══ 2.4 FIELD POPULATION ═══
pop = []
for col in header:
    filled = sum(1 for r in rows if str(r[col]).strip() not in ("", "—"))
    pop.append({"column": col, "pct": round(100 * filled / len(rows), 1) if rows else 0, "filled": filled})
pop.sort(key=lambda x: x["pct"])
out["population"] = pop

# ═══ 3.2 INDEPENDENT KPI RECOMPUTATION ═══
total = len(rows)
active = sum(1 for r in rows if r["case_status"] == "open")
won = sum(1 for r in rows if r["case_status"] == "won")
purchase = sum(1 for r in rows if "purchase" in r["mortgage_case_type"].lower())
remortgage = sum(1 for r in rows if "remortgage" in r["mortgage_case_type"].lower())
sources = Counter(r["lead_source"] for r in rows if r["lead_source"].strip())
top_src = sources.most_common(1)[0] if sources else ("—", 0)
answered = sum(1 for r in rows if r["admin_call_status"].strip().lower() == "answered")

def attempts(r):
    def n(v):
        try:
            return float(v)
        except ValueError:
            return 0
    return n(r["admin_call_attempt_count"] or 0) + n(r["advisor_call_attempt_count"] or 0)

attempted = sum(1 for r in rows if attempts(r) > 0 or r["admin_call_status"].strip())
out["recompute"] = {
    "total_leads": total,
    "active_cases": active,
    "won": won,
    "conversion_rate_pct": round(100 * won / total, 1) if total else None,
    "purchase": purchase,
    "remortgage": remortgage,
    "top_introducer": {"name": top_src[0], "leads": top_src[1]},
    "answered": answered,
    "contact_rate_pct": round(100 * answered / attempted, 1) if attempted else None,
}

# ═══ 1.5 SYNC_LOG HEALTH ═══
statuses = Counter(r[2] for r in log_rows if len(r) > 2)
ts = [datetime.fromisoformat(r[0]) for r in log_rows if r and r[0]]
gaps = [
    round((ts[i] - ts[i - 1]).total_seconds() / 60, 1)
    for i in range(max(1, len(ts) - 10), len(ts))
]
out["sync_log"] = {
    "total_runs": len(log_rows),
    "by_status": dict(statuses),
    "last_5": [r[:4] for r in log_rows[-5:]],
    "gaps_between_last_10_runs_min": gaps,
    "avg_gap_min": round(sum(gaps) / len(gaps), 1) if gaps else None,
    "records_processed_distinct": dict(Counter(r[1] for r in log_rows if len(r) > 1)),
}

print(json.dumps(out, indent=2, default=str))
