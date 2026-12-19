"""The rescue workflow: one request from the street to a confirmed bed.

A request carries three independent parts of state, validated here:

  phase            OPEN -> IN_TRANSIT -> ARRIVED -> COMPLETED   (or CANCELLED)
  shelter_state    SEARCHING -> PENDING -> ACCEPTED             (or EXHAUSTED)
  transport_state  UNDECIDED -> SELF | REQUIRED -> ASSIGNED

The headline `status` shown to people (REQUEST_CREATED, OPERATOR_PENDING, ...) is
derived from those three by `derive_status`, so it can never disagree with them.

A shelter's "no" never ends a request. It excludes that shelter for this request
and starts a new search from where the person is now: the driver's latest GPS
position once moving, the pickup point before. A request is resolved only when
the shelter operator confirms the handover.
"""
from __future__ import annotations

import logging
import threading
from datetime import timedelta

from . import alerts, metrics, util
from . import availability as av
from .db import dumps, loads
from .eligibility import Party
from .errors import ApiError
from .notify import admins, notify, operator_of, request_changed
from .routing import RoutingUnavailable

log = logging.getLogger("warmroute.workflow")

# phase
OPEN, IN_TRANSIT, ARRIVED, COMPLETED, CANCELLED = "OPEN", "IN_TRANSIT", "ARRIVED", "COMPLETED", "CANCELLED"
# shelter_state
SEARCHING, PENDING, ACCEPTED, EXHAUSTED = "SEARCHING", "PENDING", "ACCEPTED", "EXHAUSTED"
# transport_state
UNDECIDED, SELF, REQUIRED, ASSIGNED = "UNDECIDED", "SELF", "REQUIRED", "ASSIGNED"

REJECT_REASONS = {
    "no_beds": "No available beds",
    "temporarily_unavailable": "Shelter temporarily unavailable",
    "other": "Other operational reason",
}
CANCEL_REASONS = {
    "person_declined": "The person did not want to go",
    "person_left": "The person left before pickup",
    "duplicate": "Duplicate request",
    "other": "Other reason",
}
ACTIVE_PHASES = (OPEN, IN_TRANSIT)


def derive_status(phase: str, shelter: str, transport: str, rerouting: bool) -> str:
    if phase in (CANCELLED, COMPLETED, ARRIVED):
        return phase
    if shelter == EXHAUSTED:
        return "ESCALATED"
    if phase == IN_TRANSIT:
        if shelter == ACCEPTED:
            return "IN_TRANSIT"
        return "REROUTING" if rerouting else "IN_TRANSIT"
    if rerouting and shelter in (SEARCHING, PENDING):
        return "REROUTING"
    if shelter == SEARCHING:
        return "REQUEST_CREATED"
    if transport == REQUIRED:
        return "TRANSPORT_REQUIRED"
    if shelter == PENDING:
        return "SHELTER_PENDING" if transport in (SELF, ASSIGNED) else "OPERATOR_PENDING"
    if transport == ASSIGNED:
        return "TRANSPORT_ASSIGNED"
    return "SHELTER_ACCEPTED"


def _req(row) -> dict:
    r = dict(row)
    for k, d in (("party", {}), ("pickup", {}), ("excluded", []), ("tracker", None), ("route", None)):
        r[k] = loads(r[k], d)
    return r


def _fmt_dist(m) -> str:
    if m is None:
        return "distance unknown"
    return f"{m / 1000:.1f} km" if m >= 1000 else f"{int(m)} m"


def _fmt_dur(s) -> str:
    if s is None:
        return ""
    return f"{max(1, round(s / 60))} min"


class Service:
    def __init__(self, db, settings, router, photos):
        self.db, self.s, self.router, self.photos = db, settings, router, photos
        self._route_locks: dict = {}
        self._locks_guard = threading.Lock()

    # ------------------------------------------------------------------ helpers
    def _load(self, tx, rid: str) -> dict:
        row = tx.one("SELECT * FROM requests WHERE id = ?", (rid,))
        if row is None:
            raise ApiError(404, "not_found", "No such request.")
        return _req(row)

    def _event(self, tx, rid, actor, type_: str, message: str, data=None) -> None:
        tx.q("INSERT INTO events(request_id, at, actor_id, actor_role, type, message, data) VALUES (?,?,?,?,?,?,?)",
             (rid, util.iso(), actor["id"] if actor else None, actor["role"] if actor else "system", type_, message,
              dumps(data) if data is not None else None))

    def _save(self, tx, r: dict, **changes) -> dict:
        """Write changes with a version check; recompute the headline status."""
        r = {**r, **changes}
        r["status"] = derive_status(r["phase"], r["shelter_state"], r["transport_state"], bool(r["excluded"]))
        cols = [k for k in changes] + ["status"]
        sets = ", ".join(f"{k} = ?" for k in cols)
        vals = [dumps(r[k]) if k in ("party", "pickup", "excluded", "tracker", "route") and r[k] is not None else r[k]
                for k in cols]
        cur = tx.q(f"UPDATE requests SET {sets}, version = version + 1, updated_at = ? WHERE id = ? AND version = ?",
                   (*vals, util.iso(), r["id"], r["version"]))
        if cur.rowcount != 1:
            raise ApiError(409, "changed_meanwhile", "This request changed while you were acting on it. Please look again.")
        r["version"] += 1
        request_changed(tx, self._watchers(tx, r), r["id"], r["version"])
        return r

    def _watchers(self, tx, r: dict) -> list:
        ids = [r["created_by"], r.get("transport_user_id"), operator_of(tx, r.get("current_shelter_id"))]
        return ids + admins(tx)

    def _driver(self, r: dict) -> str | None:
        if r["transport_state"] == SELF:
            return r["created_by"]
        if r["transport_state"] == ASSIGNED:
            return r["transport_user_id"]
        return None

    def _attempt(self, tx, r: dict):
        if not r.get("current_attempt_id"):
            return None
        return tx.one("SELECT * FROM attempts WHERE id = ?", (r["current_attempt_id"],))

    def _shelter(self, tx, sid: str | None):
        return tx.one("SELECT * FROM shelters WHERE id = ?", (sid,)) if sid else None

    @staticmethod
    def _need(cond: bool, message: str, code: str = "invalid_transition", status: int = 409) -> None:
        if not cond:
            raise ApiError(status, code, message)

    def _release_hold(self, tx, r: dict, attempt, accepted: bool) -> None:
        if not attempt or not attempt["held"]:
            return
        col = "admitted" if accepted else "pending"
        tx.q(f"UPDATE shelter_nights SET {col} = MAX(0, {col} - ?) WHERE shelter_id = ? AND night = ?",
             (attempt["held"], attempt["shelter_id"], r["night"]))

    # ------------------------------------------------------------------ create
    def create_request(self, user, body: dict) -> str:
        pickup = self._parse_point(body.get("pickup"), allow_source=True)
        party = Party.parse(body.get("party"))
        notes = (body.get("notes") or "").strip()
        if len(notes) > 500:
            raise ApiError(400, "notes_too_long", "Keep notes under 500 characters.")
        transport = body.get("transport")
        if transport not in (None, "self", "help"):
            raise ApiError(400, "bad_transport", "transport must be 'self', 'help' or left out.")
        photo_id = body.get("photoId") or None
        rid = util.new_id("rq")
        now = util.iso()
        with self.db.tx() as tx:
            if photo_id:
                ph = tx.one("SELECT * FROM photos WHERE id = ?", (photo_id,))
                self._need(ph is not None and ph["owner_id"] == user["id"] and ph["request_id"] is None
                           and ph["deleted_at"] is None, "That photo upload was not found.", "bad_photo", 400)
                self._need(body.get("photoConsent") is True,
                           "Confirm the person agreed to the photo, or remove it.", "photo_consent_required", 400)
            tx.q("""INSERT INTO requests(id, created_by, created_at, updated_at, version, status, phase, shelter_state,
                    transport_state, night, party, notes, pickup, photo_id, photo_consent, excluded)
                    VALUES (?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,'[]')""",
                 (rid, user["id"], now, now, "REQUEST_CREATED", OPEN, SEARCHING, UNDECIDED, util.night_key(),
                  dumps(party.to_dict()), notes or None, dumps(pickup), photo_id, 1 if photo_id else 0))
            if photo_id:
                tx.q("UPDATE photos SET request_id = ? WHERE id = ?", (rid, photo_id))
            self._event(tx, rid, user, "created",
                        f"Request created for {party.describe()}"
                        f" (location by {pickup['source']}, accuracy {round(pickup['accuracy'] or 0)} m"
                        f"{', with photo' if photo_id else ''})")
        metrics.emit("RescuesCreated")
        self.route_next(rid)
        if transport:
            try:
                self.set_transport(user, rid, transport)
            except ApiError:
                pass
        return rid

    def _parse_point(self, p, allow_source=False) -> dict:
        if not isinstance(p, dict) or not util.valid_latlng(p.get("lat"), p.get("lng")):
            raise ApiError(400, "bad_location", "A valid location (lat, lng) is required.")
        lat, lng = round(float(p["lat"]), 6), round(float(p["lng"]), 6)
        if not util.in_delhi_region(lat, lng):
            raise ApiError(400, "outside_delhi", "That location is outside Delhi. WarmRoute covers DUSIB shelters in Delhi.")
        acc = p.get("accuracy")
        try:
            acc = None if acc in (None, "") else max(0.0, float(acc))
        except (TypeError, ValueError):
            raise ApiError(400, "bad_location", "accuracy must be a number of metres.")
        at = p.get("at") or util.iso()
        if util.parse_iso(at) is None:
            raise ApiError(400, "bad_location", "at must be an ISO time.")
        out = {"lat": lat, "lng": lng, "accuracy": acc, "at": at}
        if allow_source:
            src = p.get("source") or "manual"
            if src not in ("gps", "gps-adjusted", "manual"):
                raise ApiError(400, "bad_location", "source must be gps, gps-adjusted or manual.")
            out["source"] = src
        return out

    # ------------------------------------------------------------------ shelter search
    def _origin(self, r: dict) -> tuple[tuple, str, str | None]:
        t = r.get("tracker")
        if r["phase"] == IN_TRANSIT and t:
            return (t["lat"], t["lng"]), "driver", t.get("at")
        p = r["pickup"]
        return (p["lat"], p["lng"]), "pickup", p.get("at")

    def rank(self, r: dict, origin: tuple, widen: bool = False, only: str | None = None) -> tuple[list, str | None]:
        """Candidates for the next ask, best first, plus a routing note when road routing failed."""
        party = Party(**r["party"])
        excluded = set(r["excluded"])
        with self.db.read() as tx:
            src = av.source_state(tx, self.s)
            reports = av.reports_for(tx, src["latestNight"])
            commits = av.commitments(tx, r["night"])
            rows = tx.all("""SELECT s.*, u.id AS operator_id FROM shelters s
                             JOIN users u ON u.shelter_id = s.id AND u.role = 'operator' AND u.status = 'active'
                             WHERE s.active = 1 AND s.lat IS NOT NULL AND s.lng IS NOT NULL""")
        radius = (self.s.search_radius_wide_km if widen else self.s.search_radius_km) * 1000
        tiers: dict[int, list] = {}
        for s in rows:
            if s["id"] in excluded:
                continue
            if only and s["id"] != only:
                continue
            fit, why = party.fits(loads(s["groups"]))
            a = av.shelter_availability(s, reports.get(s["id"]), commits.get(s["id"]), src)
            if not only:
                if fit is False:
                    continue
                if a["status"] == "full":
                    continue
                if a["status"] == "available" and a["estimatedFree"] < party.size:
                    continue
            d = util.haversine_m(origin[0], origin[1], s["lat"], s["lng"])
            if d > radius and not only:
                continue
            tier = (0 if a["status"] == "available" else 2) + (0 if fit else 1)
            tiers.setdefault(tier, []).append({
                "shelterId": s["id"], "name": s["name"], "lat": s["lat"], "lng": s["lng"],
                "fit": fit, "fitReason": why, "availability": a, "straightM": d,
            })
        if not tiers:
            return [], None
        best = sorted(tiers[min(tiers)], key=lambda c: c["straightM"])[: self.s.route_candidates]
        try:
            res = self.router.matrix(origin, [(c["lat"], c["lng"]) for c in best])
            routed = []
            for c, m in zip(best, res):
                if m is None:
                    continue
                routed.append({**c, "distanceM": m["distanceM"], "durationS": m["durationS"], "routing": m.get("provider", self.router.name)})
            routed.sort(key=lambda c: (c["durationS"] if c["durationS"] is not None else 10 ** 9, c["distanceM"]))
            if routed:
                return routed, None
            note = "No driving route found to the nearest shelters"
        except RoutingUnavailable as e:
            note = str(e)
            log.warning("routing unavailable: %s", note)
        metrics.emit("RoutingFallbacks")
        return [{**c, "distanceM": int(c["straightM"]), "durationS": None, "routing": "straight-line"}
                for c in best], "Distances are straight-line estimates because road routing is unavailable right now"

    def route_next(self, rid: str, actor=None, widen=False, only=None, _depth=0) -> None:
        """Ask the best remaining shelter, or escalate when none is left."""
        with self._locks_guard:
            lock = self._route_locks.setdefault(rid, threading.RLock())
        with lock:
            with self.db.read() as tx:
                r = self._load(tx, rid)
            if r["shelter_state"] != SEARCHING or r["phase"] not in ACTIVE_PHASES:
                return
            origin, origin_kind, origin_at = self._origin(r)
            ranked, note = self.rank(r, origin, widen=widen, only=only)
            party = Party(**r["party"])
            chosen = None
            with self.db.tx() as tx:
                r = self._load(tx, rid)
                if r["shelter_state"] != SEARCHING or r["phase"] not in ACTIVE_PHASES:
                    return
                for c in ranked:
                    if c["shelterId"] in r["excluded"]:
                        continue
                    if not operator_of(tx, c["shelterId"]):
                        continue
                    tx.q("INSERT OR IGNORE INTO shelter_nights(shelter_id, night) VALUES (?, ?)", (c["shelterId"], r["night"]))
                    a = c["availability"]
                    if a["status"] == "available" and a["reportedFree"] is not None:
                        cur = tx.q("""UPDATE shelter_nights SET pending = pending + ? WHERE shelter_id = ? AND night = ?
                                      AND pending + admitted + ? <= ?""",
                                   (party.size, c["shelterId"], r["night"], party.size, a["reportedFree"]))
                        if cur.rowcount != 1:
                            self._event(tx, rid, None, "hold_lost",
                                        f"{c['name']} filled up while searching; trying the next shelter")
                            continue
                    else:
                        tx.q("UPDATE shelter_nights SET pending = pending + ? WHERE shelter_id = ? AND night = ?",
                             (party.size, c["shelterId"], r["night"]))
                    chosen = c
                    break
                if chosen is None and ranked and _depth < 2:
                    pass  # every ranked shelter lost its space meanwhile: search again below
                elif chosen is None:
                    self._exhaust(tx, r, note)
                    return
                if chosen is not None:
                    self._ask(tx, r, chosen, origin, origin_kind, origin_at, note, actor)
            if chosen is None:
                self.route_next(rid, actor, widen, only, _depth + 1)
                return
        self.refresh_route(rid)

    def _ask(self, tx, r, c, origin, origin_kind, origin_at, note, actor) -> None:
        seq = r["attempt_count"] + 1
        expires = util.iso(util.now() + timedelta(seconds=self.s.operator_timeout_s))
        party = Party(**r["party"])
        cur = tx.q("""INSERT INTO attempts(request_id, shelter_id, seq, asked_at, origin, origin_kind, distance_m, duration_s,
                      routing, availability, reported_free, held) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (r["id"], c["shelterId"], seq, util.iso(),
                    dumps({"lat": origin[0], "lng": origin[1], "at": origin_at}), origin_kind,
                    c["distanceM"], c["durationS"], c["routing"], c["availability"]["status"],
                    c["availability"]["reportedFree"], party.size))
        r = self._save(tx, r, shelter_state=PENDING, current_shelter_id=c["shelterId"], current_attempt_id=cur.lastrowid,
                       offer_expires_at=expires, attempt_count=seq, routing_note=note, route=None)
        how = f"{_fmt_dist(c['distanceM'])}" + (f", {_fmt_dur(c['durationS'])} by road" if c["durationS"] else
                                               " as the crow flies")
        avail = c["availability"]
        avail_txt = avail["reason"] or avail["status"]
        nth = "nearest" if seq == 1 else f"next nearest (ask {seq})"
        self._event(tx, r["id"], actor, "shelter_asked",
                    f"Asked {c['name']} (NS {c['shelterId']}), the {nth} suitable shelter: {how} from the "
                    f"{'driver' if origin_kind == 'driver' else 'pickup point'}. DUSIB: {avail_txt}. "
                    f"Waiting up to {self.s.operator_timeout_s // 60} min for the operator.",
                    {"shelterId": c["shelterId"], "distanceM": c["distanceM"], "durationS": c["durationS"],
                     "routing": c["routing"], "originKind": origin_kind})
        op = operator_of(tx, c["shelterId"])
        notify(tx, [op], r["id"], "operator_request", "New rescue request",
               f"{party.describe()}, {how} away. Accept or decline in WarmRoute.")
        if seq > 1:
            tx.after(lambda: metrics.emit("Reroutes"))
            notify(tx, [r["created_by"], r.get("transport_user_id")], r["id"], "rerouting",
                   "Asking another shelter", f"Now asking {c['name']} ({how}).")

    def _exhaust(self, tx, r, note) -> None:
        tried = len(r["excluded"])
        r = self._save(tx, r, shelter_state=EXHAUSTED, current_shelter_id=None, current_attempt_id=None,
                       offer_expires_at=None, routing_note=note, route=None)
        msg = ("No suitable shelter with an operator on WarmRoute is left within reach"
               + (f" after {tried} shelter(s) declined or did not answer" if tried else "")
               + ". Escalated to the DUSIB administrators.")
        self._event(tx, r["id"], None, "escalated", msg)
        tried_codes = list(r["excluded"])
        tx.after(lambda: metrics.emit("Escalations"))
        tx.after(lambda: alerts.escalated(tried_codes))
        notify(tx, admins(tx), r["id"], "escalated", "Rescue needs an administrator",
               f"No shelter confirmed admission for {Party(**r['party']).describe()}. Open WarmRoute to act.")
        notify(tx, [r["created_by"], r.get("transport_user_id")], r["id"], "escalated",
               "No shelter has confirmed yet",
               "DUSIB administrators have been alerted. Keep the person warm; in an emergency call 112.")

    # ------------------------------------------------------------------ routes
    def refresh_route(self, rid: str) -> None:
        """Compute the road route to the current destination from where the person is now."""
        with self.db.read() as tx:
            r = self._load(tx, rid)
            sh = self._shelter(tx, r["current_shelter_id"])
        if not sh or r["phase"] not in ACTIVE_PHASES:
            return
        origin, kind, at = self._origin(r)
        route, note = None, None
        try:
            got = self.router.route(origin, (sh["lat"], sh["lng"]))
            route = {"provider": self.router.name, **got, "origin": {"lat": origin[0], "lng": origin[1], "at": at},
                     "originKind": kind, "shelterId": sh["id"], "computedAt": util.iso()}
        except RoutingUnavailable as e:
            note = "No road route line right now; distances are straight-line estimates"
        with self.db.tx() as tx:
            r2 = self._load(tx, rid)
            if r2["current_shelter_id"] != sh["id"] or r2["phase"] not in ACTIVE_PHASES:
                return
            self._save(tx, r2, route=route, routing_note=note if route is None else r2["routing_note"])

    # ------------------------------------------------------------------ operator
    def _operator_for(self, tx, user, r) -> None:
        if user["role"] == "admin":
            return
        self._need(user["role"] == "operator" and user["shelter_id"] and user["shelter_id"] == r["current_shelter_id"],
                   "Only the operator of the shelter being asked can do this.", "forbidden", 403)

    def decide(self, user, rid: str, decision: str, reason: str | None = None, note: str | None = None) -> None:
        note = (note or "").strip()[:300] or None
        self._need(decision in ("accept", "reject"), "decision must be accept or reject.", "bad_decision", 400)
        if decision == "reject":
            self._need(reason in REJECT_REASONS, "Choose a reason for declining.", "reason_required", 400)
            self._need(reason != "other" or bool(note), "Add a short note for 'Other reason'.", "note_required", 400)
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(user["role"] == "operator", "Only shelter operators decide on admission.", "forbidden", 403)
            self._need(r["current_shelter_id"] == user["shelter_id"] and r["shelter_state"] == PENDING
                       and r["phase"] in ACTIVE_PHASES,
                       "This request is no longer waiting for your shelter.", "not_pending")
            att = self._attempt(tx, r)
            sh = self._shelter(tx, r["current_shelter_id"])
            if decision == "accept":
                tx.q("UPDATE attempts SET decision = 'accepted', decided_by = ?, decided_at = ?, note = ? WHERE id = ?",
                     (user["id"], util.iso(), note, att["id"]))
                tx.q("""UPDATE shelter_nights SET pending = MAX(0, pending - ?), admitted = admitted + ?
                        WHERE shelter_id = ? AND night = ?""", (att["held"], att["held"], sh["id"], r["night"]))
                r = self._save(tx, r, shelter_state=ACCEPTED, offer_expires_at=None)
                waited = max(0, int(util.age_s(r["created_at"])))
                tx.after(lambda: (metrics.emit("OperatorAccepted"), metrics.emit("SecondsToShelterAccept", waited)))
                self._event(tx, rid, user, "shelter_accepted",
                            f"{sh['name']} (NS {sh['id']}) confirmed admission" + (f": {note}" if note else ""))
                notify(tx, [r["created_by"], r.get("transport_user_id")], rid, "shelter_accepted",
                       "Shelter confirmed", f"{sh['name']} will take them. Destination confirmed.")
            else:
                tx.q("""UPDATE attempts SET decision = 'rejected', reason = ?, note = ?, decided_by = ?, decided_at = ?
                        WHERE id = ?""", (reason, note, user["id"], util.iso(), att["id"]))
                self._release_hold(tx, r, att, accepted=False)
                r = self._save(tx, r, shelter_state=SEARCHING, excluded=r["excluded"] + [sh["id"]],
                               current_shelter_id=None, current_attempt_id=None, offer_expires_at=None, route=None)
                moving = r["phase"] == IN_TRANSIT
                tx.after(lambda: metrics.emit("OperatorDeclined"))
                self._event(tx, rid, user, "shelter_rejected",
                            f"{sh['name']} declined: {REJECT_REASONS[reason]}" + (f" ({note})" if note else "")
                            + (". Rerouting from the driver's current position." if moving else ". Finding the next shelter."),
                            {"shelterId": sh["id"], "reason": reason})
                notify(tx, [r["created_by"], r.get("transport_user_id")], rid, "shelter_rejected",
                       f"{sh['name']} cannot take them",
                       f"Reason: {REJECT_REASONS[reason]}. WarmRoute is asking the next nearest shelter"
                       + (" from your current position." if moving else "."))
        if decision == "accept":
            self.refresh_route(rid)  # recomputed from the driver's latest position when already moving
        else:
            self.route_next(rid, user)

    def withdraw(self, user, rid: str, reason: str, note: str | None = None) -> None:
        """An operator who accepted can no longer take the person (for example, the last bed went to a walk-in)."""
        note = (note or "").strip()[:300] or None
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(user["role"] == "operator", "Only shelter operators can do this.", "forbidden", 403)
            self._need(r["current_shelter_id"] == user["shelter_id"] and r["shelter_state"] == ACCEPTED
                       and r["phase"] in ACTIVE_PHASES, "There is no accepted, unfinished request to withdraw.",
                       "not_accepted")
            self._need(reason in REJECT_REASONS, "Choose a reason.", "reason_required", 400)
            self._need(reason != "other" or bool(note), "Add a short note for 'Other reason'.", "note_required", 400)
            att = self._attempt(tx, r)
            sh = self._shelter(tx, r["current_shelter_id"])
            tx.q("""UPDATE attempts SET decision = 'withdrawn', reason = ?, note = ?, decided_by = ?, decided_at = ?
                    WHERE id = ?""", (reason, note, user["id"], util.iso(), att["id"]))
            self._release_hold(tx, r, att, accepted=True)
            r = self._save(tx, r, shelter_state=SEARCHING, excluded=r["excluded"] + [sh["id"]],
                           current_shelter_id=None, current_attempt_id=None, offer_expires_at=None, route=None)
            moving = r["phase"] == IN_TRANSIT
            tx.after(lambda: metrics.emit("OperatorDeclined"))
            self._event(tx, rid, user, "shelter_withdrawn",
                        f"{sh['name']} withdrew its acceptance: {REJECT_REASONS[reason]}" + (f" ({note})" if note else "")
                        + (". Rerouting from the driver's current position." if moving else "."),
                        {"shelterId": sh["id"], "reason": reason})
            notify(tx, [r["created_by"], r.get("transport_user_id")], rid, "shelter_rejected",
                   f"{sh['name']} can no longer take them",
                   f"Reason: {REJECT_REASONS[reason]}. Finding another shelter"
                   + (" from your current position." if moving else "."))
        self.route_next(rid, user)

    def expire_offers(self) -> int:
        """Operators who did not answer in time: move on to the next shelter."""
        now = util.iso()
        with self.db.read() as tx:
            ids = [row["id"] for row in tx.all(
                "SELECT id FROM requests WHERE shelter_state = 'PENDING' AND offer_expires_at < ?", (now,))]
        for rid in ids:
            with self.db.tx() as tx:
                r = self._load(tx, rid)
                if r["shelter_state"] != PENDING or not r["offer_expires_at"] or r["offer_expires_at"] >= util.iso():
                    continue
                att = self._attempt(tx, r)
                sh = self._shelter(tx, r["current_shelter_id"])
                op = operator_of(tx, sh["id"])
                tx.q("UPDATE attempts SET decision = 'timeout', decided_at = ? WHERE id = ?", (util.iso(), att["id"]))
                self._release_hold(tx, r, att, accepted=False)
                r = self._save(tx, r, shelter_state=SEARCHING, excluded=r["excluded"] + [sh["id"]],
                               current_shelter_id=None, current_attempt_id=None, offer_expires_at=None, route=None)
                tx.after(lambda: metrics.emit("OperatorTimeout"))
                self._event(tx, rid, None, "shelter_timeout",
                            f"No answer from {sh['name']} within {self.s.operator_timeout_s // 60} min; asking the next shelter",
                            {"shelterId": sh["id"]})
                notify(tx, [op], rid, "offer_expired", "Request moved on",
                       "You did not answer in time, so the request went to another shelter.")
            self.route_next(rid)
        return len(ids)

    def complete(self, user, rid: str, note: str | None = None) -> None:
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._operator_for(tx, user, r)
            self._need(r["phase"] == ARRIVED, "The driver has not marked arrival yet.", "not_arrived")
            sh = self._shelter(tx, r["current_shelter_id"])
            r = self._save(tx, r, phase=COMPLETED, closed_at=util.iso(), close_reason="handover_confirmed")
            self._event(tx, rid, user, "completed", f"Handover confirmed at {sh['name']}" + (f": {note}" if note else ""))
            notify(tx, [r["created_by"], r.get("transport_user_id")], rid, "completed", "Handover confirmed",
                   f"{sh['name']} confirmed the person is in. Thank you.")

    # ------------------------------------------------------------------ transport
    def set_transport(self, user, rid: str, mode: str) -> None:
        notify_helpers = False
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(user["id"] == r["created_by"] or user["role"] == "admin",
                       "Only the helper who reported this can change it.", "forbidden", 403)
            self._need(r["phase"] == OPEN, "Transport cannot change once the trip has started or ended.")
            if mode == "self":
                self._need(r["transport_state"] in (UNDECIDED, REQUIRED), "Transport is already arranged.")
                was_required = r["transport_state"] == REQUIRED
                r = self._save(tx, r, transport_state=SELF)
                self._event(tx, rid, user, "transport_self", "The helper who reported this will take them to the shelter")
                if was_required:
                    self._close_offers(tx, r, "withdrawn", "No longer needed",
                                       "The helper who reported this is taking them; no driver is needed now.")
            elif mode == "help":
                self._need(r["transport_state"] in (UNDECIDED, SELF), "A driver is already being looked for or assigned.")
                r = self._save(tx, r, transport_state=REQUIRED, transport_radius_km=self.s.transport_radius_km)
                self._event(tx, rid, user, "transport_required", "The helper cannot transport them; asking nearby helpers who offered rides")
                notify_helpers = True
            else:
                raise ApiError(400, "bad_transport", "mode must be self or help.")
            if notify_helpers:
                self._broadcast(tx, r, user, r["transport_radius_km"])

    def _helper_location(self, u) -> tuple | None:
        if u["live_lat"] is not None and u["live_at"] and util.age_s(u["live_at"]) <= self.s.helper_location_max_age_min * 60:
            return (u["live_lat"], u["live_lng"])
        if u["base_lat"] is not None:
            return (u["base_lat"], u["base_lng"])
        return None

    def nearest_shelter_name(self, tx, r) -> str | None:
        """The closest shelter to the pickup, if within 2.5 km: an approximate area, never the exact spot."""
        p = r["pickup"]
        best = None
        for s in tx.all("SELECT name, lat, lng FROM shelters WHERE lat IS NOT NULL"):
            d = util.haversine_m(p["lat"], p["lng"], s["lat"], s["lng"])
            if best is None or d < best[0]:
                best = (d, s["name"])
        return best[1] if best and best[0] < 2500 else None

    def _approx_area(self, tx, r) -> str:
        name = self.nearest_shelter_name(tx, r)
        return f"near the {name} shelter" if name else "in your area"

    def _broadcast(self, tx, r, actor, radius_km: float) -> int:
        """Tell opted-in helpers inside the circle; no photo, no exact location, no names."""
        p = r["pickup"]
        sent = 0
        area = self._approx_area(tx, r)
        size = Party(**r["party"]).size
        # role 'volunteer' = helper account; only helpers who offered rides, never the reporter.
        for u in tx.all("""SELECT * FROM users WHERE role = 'volunteer' AND status = 'active' AND transport_opt_in = 1
                           AND id != ?""", (r["created_by"],)):
            loc = self._helper_location(u)
            if not loc:
                continue
            d = util.haversine_m(p["lat"], p["lng"], loc[0], loc[1])
            if d > radius_km * 1000:
                continue
            prev = tx.one("SELECT outcome FROM transport_offers WHERE request_id = ? AND user_id = ?", (r["id"], u["id"]))
            if prev is None:
                tx.q("INSERT INTO transport_offers(request_id, user_id, distance_m, notified_at) VALUES (?,?,?,?)",
                     (r["id"], u["id"], int(d), util.iso()))
            elif prev["outcome"] in ("fulfilled", "withdrawn"):
                # Their offer was closed because someone else took the ride or the helper changed their mind.
                # The ride is open again, so they hear about it again. A driver who dropped out ('released') does not.
                tx.q("UPDATE transport_offers SET outcome = 'open', distance_m = ?, notified_at = ? WHERE request_id = ? AND user_id = ?",
                     (int(d), util.iso(), r["id"], u["id"]))
            else:
                continue
            notify(tx, [u["id"]], r["id"], "transport_offer", f"Driver needed {_fmt_dist(d)} from you",
                   f"A helper needs help taking {size} {'person' if size == 1 else 'people'} to a night shelter, "
                   f"{area}. Open WarmRoute to accept.")
            sent += 1
        total = tx.one("SELECT COUNT(*) AS n FROM transport_offers WHERE request_id = ? AND outcome = 'open'", (r["id"],))["n"]
        self._event(tx, r["id"], actor, "transport_broadcast",
                    f"Notified {sent} opted-in helper(s) within {radius_km:g} km" +
                    ("" if sent else "; nobody new is in range right now") + f" ({total} open offer(s))",
                    {"sent": sent, "radiusKm": radius_km})
        if not total:
            notify(tx, [r["created_by"]], r["id"], "transport_none", "No helpers nearby yet",
                   f"No opted-in helper is within {radius_km:g} km. You can widen the circle or take them yourself.")
        return sent

    def rebroadcast(self, user, rid: str, radius_km) -> int:
        try:
            radius_km = float(radius_km)
        except (TypeError, ValueError):
            raise ApiError(400, "bad_radius", "radiusKm must be a number.")
        self._need(0.5 <= radius_km <= 15, "Choose a radius between 0.5 and 15 km.", "bad_radius", 400)
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(user["id"] == r["created_by"] or user["role"] == "admin", "Not your request.", "forbidden", 403)
            self._need(r["transport_state"] == REQUIRED and r["phase"] == OPEN, "No driver is being looked for.")
            r = self._save(tx, r, transport_radius_km=radius_km)
            return self._broadcast(tx, r, user, radius_km)

    def _close_offers(self, tx, r, outcome, title, body, except_user=None) -> None:
        rows = tx.all("SELECT user_id FROM transport_offers WHERE request_id = ? AND outcome = 'open'", (r["id"],))
        others = [x["user_id"] for x in rows if x["user_id"] != except_user]
        tx.q("UPDATE transport_offers SET outcome = ? WHERE request_id = ? AND outcome = 'open' AND user_id != ?",
             (outcome, r["id"], except_user or ""))
        notify(tx, others, r["id"], "transport_closed", title, body)
        request_changed(tx, others, r["id"], r["version"])

    def claim(self, user, rid: str) -> None:
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(user["role"] == "volunteer", "Only helpers can drive.", "forbidden", 403)
            self._need(user["id"] != r["created_by"], "Use 'I will take them' on your own request.", "own_request", 400)
            offer = tx.one("SELECT * FROM transport_offers WHERE request_id = ? AND user_id = ?", (rid, user["id"]))
            self._need(offer is not None, "This transport request was not offered to you.", "not_offered", 403)
            if r["transport_state"] == ASSIGNED:
                raise ApiError(409, "already_assigned",
                               "Another helper accepted first. Thank you; no action is needed.")
            self._need(r["transport_state"] == REQUIRED and r["phase"] == OPEN and offer["outcome"] == "open",
                       "This transport request is no longer open.", "not_open")
            r = self._save(tx, r, transport_state=ASSIGNED, transport_user_id=user["id"],
                           transport_assigned_at=util.iso())
            tx.q("UPDATE transport_offers SET outcome = 'accepted' WHERE request_id = ? AND user_id = ?", (rid, user["id"]))
            self._close_offers(tx, r, "fulfilled", "Transport arranged",
                               "Another helper is driving. Thank you; no action is needed.", except_user=user["id"])
            vehicle = f" ({user['vehicle']})" if user["vehicle"] else ""
            self._event(tx, rid, user, "transport_assigned", f"{user['name']}{vehicle} accepted and will drive")
            notify(tx, [r["created_by"], operator_of(tx, r["current_shelter_id"])], rid, "transport_assigned",
                   "Driver found", f"{user['name']}{vehicle} will transport them.")

    def release(self, user, rid: str) -> None:
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(r["transport_user_id"] == user["id"] and r["transport_state"] == ASSIGNED,
                       "You are not the driver for this request.", "forbidden", 403)
            self._need(r["phase"] == OPEN, "The trip has already started; call the helper who reported it instead.")
            tx.q("UPDATE transport_offers SET outcome = 'released' WHERE request_id = ? AND user_id = ?", (rid, user["id"]))
            r = self._save(tx, r, transport_state=REQUIRED, transport_user_id=None, transport_assigned_at=None, tracker=None)
            self._event(tx, rid, user, "transport_released", f"{user['name']} can no longer drive; asking helpers again")
            notify(tx, [r["created_by"]], rid, "transport_released", "Driver dropped out",
                   f"{user['name']} can no longer drive. Asking nearby helpers again.")
            self._broadcast(tx, r, user, r["transport_radius_km"] or self.s.transport_radius_km)

    # ------------------------------------------------------------------ trip
    def start(self, user, rid: str) -> None:
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(self._driver(r) == user["id"], "Only the driver can start the trip.", "forbidden", 403)
            self._need(r["phase"] == OPEN, "The trip has already started or ended.")
            self._need(r["shelter_state"] != EXHAUSTED,
                       "No shelter has confirmed. Wait for an administrator before moving the person.", "no_destination")
            r = self._save(tx, r, phase=IN_TRANSIT)
            sh = self._shelter(tx, r["current_shelter_id"])
            confirmed = r["shelter_state"] == ACCEPTED
            self._event(tx, rid, user, "trip_started",
                        "Trip started" + (f" to {sh['name']} (confirmed)" if confirmed and sh else
                                          f" towards {sh['name']} (not yet confirmed)" if sh else ""))
            notify(tx, [r["created_by"] if r["created_by"] != user["id"] else None,
                        operator_of(tx, r["current_shelter_id"])], rid, "trip_started",
                   "On the way", "The person is on the way" + (f" to {sh['name']}" if sh else "") + ".")

    def update_location(self, user, rid: str, point: dict) -> dict:
        pt = self._parse_point(point)
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(self._driver(r) == user["id"], "Only the driver shares location for this request.", "forbidden", 403)
            if r["phase"] not in ACTIVE_PHASES:
                raise ApiError(409, "tracking_stopped", "Tracking has stopped for this request.")
            prev = r.get("tracker") or {}
            if prev.get("at") and pt["at"] < prev["at"]:
                return {"tracking": True}
            tracker = {**pt, "userId": user["id"]}
            tx.q("UPDATE requests SET tracker = ?, updated_at = ? WHERE id = ?", (dumps(tracker), util.iso(), rid))
            request_changed(tx, self._watchers(tx, r), rid, r["version"])
        return {"tracking": True}

    def reroute_from_here(self, user, rid: str) -> None:
        with self.db.read() as tx:
            r = self._load(tx, rid)
        self._need(self._driver(r) == user["id"] or user["role"] == "admin", "Only the driver can do this.", "forbidden", 403)
        self._need(r["phase"] in ACTIVE_PHASES and r["current_shelter_id"] is not None, "There is no destination to route to.")
        self.refresh_route(rid)

    def arrive(self, user, rid: str) -> None:
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(self._driver(r) == user["id"], "Only the driver can mark arrival.", "forbidden", 403)
            self._need(r["phase"] == IN_TRANSIT, "Start the trip first.")
            self._need(r["shelter_state"] == ACCEPTED,
                       "This shelter has not confirmed admission. Wait for a confirmed destination.", "not_confirmed")
            sh = self._shelter(tx, r["current_shelter_id"])
            t = r.get("tracker")
            gap = int(util.haversine_m(t["lat"], t["lng"], sh["lat"], sh["lng"])) if t else None
            r = self._save(tx, r, phase=ARRIVED)
            self._event(tx, rid, user, "arrived",
                        f"Arrived at {sh['name']}" + (f" (last GPS {gap} m from the shelter's map pin)" if gap is not None else "")
                        + ". Location sharing stopped. Waiting for the operator to confirm the handover.")
            notify(tx, [operator_of(tx, sh["id"])], rid, "arrived", "Arrived at your shelter",
                   "Please confirm the handover in WarmRoute.")
            notify(tx, [r["created_by"] if r["created_by"] != user["id"] else None], rid, "arrived",
                   "Arrived", f"Arrived at {sh['name']}.")

    def cancel(self, user, rid: str, reason: str, note: str | None = None) -> None:
        note = (note or "").strip()[:300] or None
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(user["id"] == r["created_by"] or user["role"] == "admin",
                       "Only the helper who reported it or an administrator can cancel.", "forbidden", 403)
            self._need(r["phase"] in ACTIVE_PHASES, "This request is already finished.")
            self._need(reason in CANCEL_REASONS, "Choose a reason.", "reason_required", 400)
            att = self._attempt(tx, r)
            op = operator_of(tx, r["current_shelter_id"])
            if att is not None:
                if r["shelter_state"] == PENDING:
                    tx.q("UPDATE attempts SET decision = 'cancelled', decided_at = ? WHERE id = ?", (util.iso(), att["id"]))
                self._release_hold(tx, r, att, accepted=(r["shelter_state"] == ACCEPTED))
            if r["transport_state"] == REQUIRED:
                self._close_offers(tx, r, "withdrawn", "No longer needed", "The rescue request was cancelled.")
            r = self._save(tx, r, phase=CANCELLED, closed_at=util.iso(), close_reason=reason, offer_expires_at=None)
            self._event(tx, rid, user, "cancelled", f"Cancelled: {CANCEL_REASONS[reason]}" + (f" ({note})" if note else ""))
            notify(tx, [op, r.get("transport_user_id") if r.get("transport_user_id") != user["id"] else None], rid,
                   "cancelled", "Request cancelled", f"Reason: {CANCEL_REASONS[reason]}.")

    def admin_retry(self, user, rid: str, shelter_id: str | None = None) -> None:
        with self.db.tx() as tx:
            r = self._load(tx, rid)
            self._need(user["role"] == "admin", "Administrators only.", "forbidden", 403)
            self._need(r["shelter_state"] == EXHAUSTED and r["phase"] in ACTIVE_PHASES,
                       "Only an escalated request can be retried.")
            if shelter_id:
                self._need(shelter_id not in r["excluded"],
                           "That shelter already declined this request; choose another.", "already_declined", 400)
                sh = self._shelter(tx, shelter_id)
                self._need(sh is not None and sh["lat"] is not None, "That shelter has no map location.", "bad_shelter", 400)
                self._need(operator_of(tx, shelter_id) is not None,
                           "That shelter has no operator on WarmRoute yet.", "no_operator", 400)
            r = self._save(tx, r, shelter_state=SEARCHING)
            self._event(tx, rid, user, "retry",
                        f"Administrator asked {self._shelter(tx, shelter_id)['name']} directly" if shelter_id
                        else "Administrator started a wider search")
        self.route_next(rid, user, widen=True, only=shelter_id)
