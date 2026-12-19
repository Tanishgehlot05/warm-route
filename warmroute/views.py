"""What each person may see of a request, and which actions they may take.

full     the volunteer who created it, the assigned driver, the operator of the
         shelter currently asked (or that admitted them), administrators
offer    an opted-in helper who was notified: group size, a rough area, distance;
         no photo, no exact point, no names, no notes
past     an operator whose shelter was asked before: only their own decision
"""
from __future__ import annotations

from datetime import timedelta

from . import availability as av
from . import util
from .db import loads
from .eligibility import Party
from .notify import operator_of
from .workflow import (ACCEPTED, ACTIVE_PHASES, ARRIVED, ASSIGNED, CANCEL_REASONS, COMPLETED, EXHAUSTED, IN_TRANSIT,
                       OPEN, PENDING, REJECT_REASONS, REQUIRED, SELF, UNDECIDED, _req)


def access(tx, user, r: dict) -> str | None:
    if user["role"] == "admin" or user["id"] in (r["created_by"], r.get("transport_user_id")):
        return "full"
    if user["role"] == "operator" and user["shelter_id"]:
        if user["shelter_id"] == r.get("current_shelter_id"):
            return "full"
        if tx.one("SELECT 1 FROM attempts WHERE request_id = ? AND shelter_id = ?", (r["id"], user["shelter_id"])):
            return "past"
        return None
    if tx.one("SELECT 1 FROM transport_offers WHERE request_id = ? AND user_id = ?", (r["id"], user["id"])):
        return "offer"
    return None


def can_see_photo(tx, user, r: dict) -> bool:
    return bool(r.get("photo_id")) and access(tx, user, r) == "full"


def _user_brief(tx, uid, with_phone: bool):
    if not uid:
        return None
    u = tx.one("SELECT id, name, phone, vehicle, role FROM users WHERE id = ?", (uid,))
    if not u:
        return None
    out = {"id": u["id"], "name": u["name"]}
    if u["vehicle"]:
        out["vehicle"] = u["vehicle"]
    if with_phone:
        out["phone"] = u["phone"]
    return out


def shelter_view(s, availability: dict | None = None, has_operator: bool | None = None) -> dict:
    out = {"id": s["id"], "name": s["name"], "capacity": s["capacity"], "type": s["type"], "purpose": s["purpose"],
           "groups": loads(s["groups"], None), "district": s["district"], "agency": s["agency"],
           "lat": s["lat"], "lng": s["lng"], "active": bool(s["active"]), "inLatestReport": bool(s["in_latest_report"]),
           "sourceUrl": s["source_url"]}
    if availability is not None:
        out["availability"] = availability
    if has_operator is not None:
        out["hasOperator"] = has_operator
    return out


def availability_for(tx, settings, shelter_ids: list | None = None, night: str | None = None) -> tuple[dict, dict]:
    src = av.source_state(tx, settings)
    reports = av.reports_for(tx, src["latestNight"])
    commits = av.commitments(tx, night or util.night_key())
    rows = tx.all("SELECT * FROM shelters") if shelter_ids is None else [
        tx.one("SELECT * FROM shelters WHERE id = ?", (i,)) for i in shelter_ids]
    return src, {s["id"]: av.shelter_availability(s, reports.get(s["id"]), commits.get(s["id"]), src) for s in rows if s}


def actions(tx, user, r: dict, level: str, offer=None) -> dict:
    a = {}
    active = r["phase"] in ACTIVE_PHASES
    driver = r["created_by"] if r["transport_state"] == SELF else (
        r["transport_user_id"] if r["transport_state"] == ASSIGNED else None)
    is_creator = user["id"] == r["created_by"]
    is_op = user["role"] == "operator" and user["shelter_id"] == r.get("current_shelter_id")
    if level == "offer":
        a["claim"] = bool(offer and offer["outcome"] == "open" and r["transport_state"] == REQUIRED and r["phase"] == OPEN)
        return a
    if level != "full":
        return a
    a["decide"] = is_op and r["shelter_state"] == PENDING and active
    a["withdraw"] = is_op and r["shelter_state"] == ACCEPTED and active
    a["complete"] = (is_op or user["role"] == "admin") and r["phase"] == ARRIVED
    a["transportSelf"] = (is_creator or user["role"] == "admin") and r["phase"] == OPEN and r["transport_state"] in (UNDECIDED, REQUIRED)
    a["transportHelp"] = (is_creator or user["role"] == "admin") and r["phase"] == OPEN and r["transport_state"] in (UNDECIDED, SELF)
    a["rebroadcast"] = (is_creator or user["role"] == "admin") and r["phase"] == OPEN and r["transport_state"] == REQUIRED
    a["release"] = user["id"] == r.get("transport_user_id") and r["transport_state"] == ASSIGNED and r["phase"] == OPEN
    a["start"] = driver == user["id"] and r["phase"] == OPEN and r["shelter_state"] != EXHAUSTED
    a["arrive"] = driver == user["id"] and r["phase"] == IN_TRANSIT and r["shelter_state"] == ACCEPTED
    a["shareLocation"] = driver == user["id"] and active
    a["directions"] = driver == user["id"] and r["phase"] in (OPEN, IN_TRANSIT)
    a["reroute"] = driver == user["id"] and active and bool(r.get("current_shelter_id"))
    a["cancel"] = (is_creator or user["role"] == "admin") and active
    a["retry"] = user["role"] == "admin" and r["shelter_state"] == EXHAUSTED and active
    return a


def request_view(tx, settings, user, row, level: str | None = None) -> dict | None:
    r = _req(row) if not isinstance(row, dict) else row
    level = level or access(tx, user, r)
    if level is None:
        return None
    party = Party(**r["party"])
    base = {"id": r["id"], "status": r["status"], "phase": r["phase"], "shelterState": r["shelter_state"],
            "transportState": r["transport_state"], "version": r["version"], "createdAt": r["created_at"],
            "updatedAt": r["updated_at"], "partySize": party.size}
    if level == "offer":
        offer = tx.one("SELECT * FROM transport_offers WHERE request_id = ? AND user_id = ?", (r["id"], user["id"]))
        p = r["pickup"]
        base.update({
            "access": "offer", "partyText": party.describe(),
            "area": {"lat": round(p["lat"], 2), "lng": round(p["lng"], 2), "radiusM": 1200},
            "distanceM": offer["distance_m"], "offer": {"outcome": offer["outcome"], "notifiedAt": offer["notified_at"]},
            "destinationConfirmed": r["shelter_state"] == ACCEPTED,
            "allowed": actions(tx, user, r, "offer", offer),
        })
        return base
    if level == "past":
        att = tx.one("SELECT * FROM attempts WHERE request_id = ? AND shelter_id = ? ORDER BY seq DESC LIMIT 1",
                     (r["id"], user["shelter_id"]))
        base = {"id": r["id"], "access": "past", "createdAt": r["created_at"], "partySize": party.size,
                "partyText": party.describe(),
                "yourDecision": {"decision": att["decision"], "reason": att["reason"],
                                 "reasonText": REJECT_REASONS.get(att["reason"]), "askedAt": att["asked_at"],
                                 "decidedAt": att["decided_at"]}}
        return base

    viewer_is_staff = user["role"] in ("operator", "admin") or user["id"] == r.get("transport_user_id")
    out = dict(base)
    out.update({
        "access": "full", "night": r["night"], "party": r["party"], "partyText": party.describe(),
        "notes": r["notes"], "pickup": r["pickup"],
        "photo": {"url": f"/api/requests/{r['id']}/photo"} if r.get("photo_id") else None,
        "createdBy": _user_brief(tx, r["created_by"], with_phone=viewer_is_staff or user["id"] == r["created_by"]),
        "transport": {
            "state": r["transport_state"],
            "driver": _user_brief(tx, r.get("transport_user_id"), with_phone=True),
            "radiusKm": r.get("transport_radius_km"),
            "assignedAt": r.get("transport_assigned_at"),
        },
        "routingNote": r.get("routing_note"),
        "route": r.get("route"),
        "closedAt": r.get("closed_at"), "closeReason": r.get("close_reason"),
        "closeReasonText": CANCEL_REASONS.get(r.get("close_reason")),
        "offerExpiresAt": r.get("offer_expires_at"),
        "excludedCount": len(r["excluded"]),
    })
    if user["role"] == "admin" or user["id"] == r["created_by"]:
        counts = tx.one("""SELECT SUM(outcome = 'open') AS open, COUNT(*) AS total FROM transport_offers
                           WHERE request_id = ?""", (r["id"],))
        out["transport"]["offers"] = {"open": counts["open"] or 0, "total": counts["total"] or 0}
    t = r.get("tracker")
    if t and r["phase"] in ACTIVE_PHASES + (ARRIVED,):
        out["tracker"] = {**{k: t.get(k) for k in ("lat", "lng", "accuracy", "at")}, "ageS": util.age_s(t.get("at"))}
    sid = r.get("current_shelter_id")
    if sid:
        s = tx.one("SELECT * FROM shelters WHERE id = ?", (sid,))
        src, avs = availability_for(tx, settings, [sid], r["night"])
        att = tx.one("SELECT * FROM attempts WHERE id = ?", (r["current_attempt_id"],)) if r.get("current_attempt_id") else None
        out["destination"] = {
            "shelter": shelter_view(s), "state": r["shelter_state"], "confirmed": r["shelter_state"] == ACCEPTED,
            "availability": avs.get(sid), "source": {k: src[k] for k in ("stale", "staleReason", "latestNight", "lastSuccessAt")},
            "attempt": {"seq": att["seq"], "askedAt": att["asked_at"], "distanceM": att["distance_m"],
                        "durationS": att["duration_s"], "routing": att["routing"], "originKind": att["origin_kind"],
                        "availabilityAtAsk": att["availability"], "reportedFreeAtAsk": att["reported_free"]} if att else None,
            "operator": _user_brief(tx, operator_of(tx, sid), with_phone=True),
        }
    out["attempts"] = [{
        "seq": a["seq"], "shelterId": a["shelter_id"], "name": a["name"], "askedAt": a["asked_at"],
        "decision": a["decision"], "reason": a["reason"], "reasonText": REJECT_REASONS.get(a["reason"]),
        "note": a["note"], "decidedAt": a["decided_at"], "distanceM": a["distance_m"], "durationS": a["duration_s"],
        "routing": a["routing"], "originKind": a["origin_kind"], "availability": a["availability"],
    } for a in tx.all("""SELECT a.*, s.name FROM attempts a JOIN shelters s ON s.id = a.shelter_id
                         WHERE a.request_id = ? ORDER BY a.seq""", (r["id"],))]
    out["events"] = [{"at": e["at"], "type": e["type"], "message": e["message"], "actorRole": e["actor_role"],
                      "actor": e["actor_name"]}
                     for e in tx.all("""SELECT e.*, u.name AS actor_name FROM events e LEFT JOIN users u ON u.id = e.actor_id
                                        WHERE e.request_id = ? ORDER BY e.id""", (r["id"],))]
    out["allowed"] = actions(tx, user, r, "full")
    return out


def list_for(tx, settings, user, scope: str) -> list:
    if scope == "mine":
        rows = tx.all("""SELECT * FROM requests WHERE created_by = ? OR transport_user_id = ?
                         ORDER BY (closed_at IS NOT NULL), created_at DESC LIMIT 50""", (user["id"], user["id"]))
    elif scope == "trips":
        rows = tx.all("""SELECT * FROM requests WHERE transport_user_id = ?
                         ORDER BY (closed_at IS NOT NULL), created_at DESC LIMIT 50""", (user["id"],))
    elif scope == "reports":
        rows = tx.all("""SELECT * FROM requests WHERE created_by = ?
                         ORDER BY (closed_at IS NOT NULL), created_at DESC LIMIT 50""", (user["id"],))
    elif scope == "offers":
        rows = tx.all("""SELECT r.* FROM requests r JOIN transport_offers o ON o.request_id = r.id
                         WHERE o.user_id = ? AND o.outcome = 'open' AND r.transport_state = 'REQUIRED' AND r.phase = 'OPEN'
                         ORDER BY r.created_at DESC""", (user["id"],))
    elif scope == "shelter":
        if user["role"] != "operator" or not user["shelter_id"]:
            return []
        rows = tx.all("""SELECT * FROM requests WHERE current_shelter_id = ? AND (phase IN ('OPEN','IN_TRANSIT','ARRIVED')
                         OR closed_at > ?) ORDER BY created_at DESC""",
                      (user["shelter_id"], util.iso(util.now() - timedelta(hours=24))))
        past = tx.all("""SELECT DISTINCT r.* FROM requests r JOIN attempts a ON a.request_id = r.id
                         WHERE a.shelter_id = ? AND (r.current_shelter_id IS NULL OR r.current_shelter_id != ?)
                         ORDER BY r.created_at DESC LIMIT 30""", (user["shelter_id"], user["shelter_id"]))
        rows = list(rows) + list(past)
    elif scope == "all":
        if user["role"] != "admin":
            return []
        rows = tx.all("""SELECT * FROM requests ORDER BY (phase IN ('COMPLETED','CANCELLED')), created_at DESC LIMIT 200""")
    else:
        return []
    if scope in ("mine", "trips", "reports", "shelter"):
        hidden = {x["request_id"] for x in tx.all("SELECT request_id FROM cleared_requests WHERE user_id = ?", (user["id"],))}
        if hidden:
            rows = [x for x in rows if x["id"] not in hidden]
    out = []
    for row in rows:
        v = request_view(tx, settings, user, row)
        if v:
            if v.get("access") == "full":  # lists stay light
                v.pop("events", None)
            out.append(v)
    return out
