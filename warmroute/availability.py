"""Bed availability: what DUSIB reported, kept apart from what this app has committed.

reportedFree  = capacity - people counted last night (from the official report)
committed     = people this app has sent or is asking about tonight (held + admitted)
estimatedFree = reportedFree - committed

A shelter is "available" only when the data is fresh and estimatedFree covers the
group. If the last refresh failed or the newest report is too old, every shelter
is "unknown": the app says so and never claims a free bed.
"""
from __future__ import annotations

from datetime import timedelta

from . import util


def source_state(tx, settings) -> dict:
    row = tx.one("SELECT * FROM source_status WHERE id = 'dusib'")
    st = dict(row) if row else {}
    last_ok, last_try = st.get("last_success_at"), st.get("last_attempt_at")
    latest = st.get("latest_night")
    reason = None
    replay = bool(getattr(settings, "demo_mode", False))
    if not last_ok:
        reason = "No successful refresh from DUSIB yet"
    elif (st.get("consecutive_failures") or 0) > 0:
        reason = f"The last refresh failed ({st.get('last_error') or 'unknown error'})"
    elif replay:
        pass  # the demo replays a saved official report on purpose; its night is shown everywhere
    elif util.age_s(last_ok) > settings.stale_after_hours * 3600:
        reason = f"No successful refresh for over {settings.stale_after_hours:g} hours"
    elif not latest or latest < (util.today_ist() - timedelta(days=1)).isoformat():
        reason = f"The newest DUSIB count is for the night of {latest or 'unknown'}"
    return {
        "source": "Delhi Urban Shelter Improvement Board occupancy report",
        "url": settings.dusib_url,
        "lastAttemptAt": last_try,
        "lastSuccessAt": last_ok,
        "lastError": st.get("last_error"),
        "consecutiveFailures": st.get("consecutive_failures") or 0,
        "latestNight": latest,
        "sourceUpdatedText": st.get("source_updated_text"),
        "sheltersInReport": st.get("shelters_seen"),
        "stale": reason is not None,
        "staleReason": reason,
        "refreshMinutes": settings.dusib_refresh_minutes,
        "replay": replay,
    }


def commitments(tx, night: str) -> dict:
    return {r["shelter_id"]: {"pending": r["pending"], "admitted": r["admitted"]}
            for r in tx.all("SELECT * FROM shelter_nights WHERE night = ?", (night,))}


def reports_for(tx, night: str | None) -> dict:
    if not night:
        return {}
    return {r["shelter_id"]: dict(r) for r in tx.all("SELECT * FROM shelter_reports WHERE night = ?", (night,))}


def shelter_availability(shelter, report: dict | None, commit: dict | None, src: dict) -> dict:
    cap = shelter["capacity"]
    c = commit or {"pending": 0, "admitted": 0}
    committed = c["pending"] + c["admitted"]
    out = {
        "night": src.get("latestNight"),
        "capacity": cap,
        "occupancy": None,
        "reportedFree": None,
        "committedTonight": committed,
        "heldTonight": c["pending"],
        "admittedTonight": c["admitted"],
        "estimatedFree": None,
        "status": "unknown",
        "reason": None,
        "reportFetchedAt": None,
    }
    if report:
        out["occupancy"] = report["night_count"]
        out["reportFetchedAt"] = report["fetched_at"]
    if src.get("stale"):
        out["reason"] = f"Availability unverified: {src['staleReason']}"
        return out
    if not report or report["night_count"] is None or cap is None:
        out["reason"] = "No count from DUSIB for last night"
        return out
    out["reportedFree"] = cap - report["night_count"]
    out["estimatedFree"] = out["reportedFree"] - committed
    if out["estimatedFree"] > 0:
        out["status"] = "available"
        out["reason"] = f"{out['estimatedFree']} reported free"
    else:
        out["status"] = "full"
        over = report["night_count"] - cap
        out["reason"] = (f"Over capacity last night ({report['night_count']}/{cap})" if over > 0
                         else f"Full last night ({report['night_count']}/{cap})")
        if committed and out["reportedFree"] > 0:
            out["reason"] = f"{out['reportedFree']} reported free, all already committed tonight"
    return out
