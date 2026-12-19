"""Demo mode: one machine plays every role, for judges and for recording a video.

Switched on with DEMO_MODE=true. What is real and what is simulated:

* Real: the shelters, their map locations and DUSIB's own occupancy count. The demo
  replays a saved copy of the official report (``demo_data/dusib_snapshot.html``, read
  from delhishelterboard.in) instead of reading it live, so bed numbers do not
  disappear when the newest count is a day old. Every screen says which night it is.
* Simulated: the people, their phones' locations and the drive. Helper 1 stands at a
  fixed pickup point; Helper 2, who offered rides, waits about a kilometre away, and
  Helper 2's frame can "drive" along the route to the shelter.

The demo signs each browser frame in with a token kept in that frame's memory (sent
as a header), so Helper 1, Helper 2 and the Shelter operator can share one browser
window. None of this exists when DEMO_MODE is off.
"""
from __future__ import annotations

import os

from . import auth, util
from .errors import ApiError

SNAPSHOT = os.path.join(os.path.dirname(__file__), "demo_data", "dusib_snapshot.html")

# Where the story happens: Kashmere Gate ISBT, with 54 DUSIB shelters within 3 km.
PICKUP = {"lat": 28.6676, "lng": 77.2283, "name": "Kashmere Gate ISBT, outside gate 2"}
HELPER_2_BASE = {"lat": 28.6585, "lng": 77.2240, "name": "near Tis Hazari"}
OPERATOR_RADIUS_M = 4000          # every shelter this close to the pickup gets a demo operator

# Two helper accounts (role 'volunteer' = helper account). Helper 1 reports; Helper 2 offered rides.
# The phone numbers are unchanged from earlier demo databases, so setup() updates those rows in place.
HELPER_1 = {"phone": "9000000101", "name": "Asha", "password": "demo-helper-1", "optIn": 0, "vehicle": None, "base": None}
HELPER_2 = {"phone": "9000000102", "name": "Rahul", "password": "demo-helper-2", "optIn": 1, "vehicle": "E-rickshaw",
            "base": HELPER_2_BASE}
OPERATOR_PASSWORD = "demo-operator"
OPERATOR_PHONE_BASE = 9000001000  # operator phones: 9000001000 + index


def snapshot_fetch(url, start, end, timeout=60) -> str:
    with open(SNAPSHOT, encoding="utf-8") as f:
        return f.read()


REPLAY = {"source": "bundled", "key": None}


def make_fetch(settings):
    """The demo's DUSIB "fetch": an archived report from S3 when DEMO_ARCHIVE_NIGHT is set
    (YYYY-MM-DD, or "latest"), otherwise the copy bundled with the code. Falls back to the
    bundled copy whenever the archive cannot be read."""
    def fetch(url, start, end, timeout=60) -> str:
        want = (getattr(settings, "demo_archive_night", "") or "").strip()
        if want:
            from . import dusib
            got = dusib.newest_archive(settings, None if want == "latest" else want)
            if got:
                REPLAY.update(source="archive", key=got[0])
                return got[1]
        REPLAY.update(source="bundled", key=None)
        return snapshot_fetch(url, start, end, timeout)
    return fetch


def _user(tx, phone):
    return tx.one("SELECT * FROM users WHERE phone = ?", (phone,))


def setup(app) -> dict:
    """Create the cast, or bring an existing one up to date. Safe to call on every start."""
    s = app.s
    now = util.iso()
    made = 0
    with app.db.tx() as tx:
        for person in (HELPER_1, HELPER_2):
            base = person["base"] or {"lat": None, "lng": None}
            row = _user(tx, person["phone"])
            if row is None:
                tx.q("""INSERT INTO users(id, name, phone, password_hash, role, status, transport_opt_in, vehicle,
                        base_lat, base_lng, created_at, updated_at) VALUES (?,?,?,?, 'volunteer', 'active', ?,?,?,?,?,?)""",
                     (util.new_id("u"), person["name"], person["phone"],
                      auth.hash_password(person["password"], s.pbkdf2_iterations), person["optIn"], person["vehicle"],
                      base["lat"], base["lng"], now, now))
                made += 1
                continue
            # An older demo database (the "Helper" and "Volunteer" cast): same phones, new names and passwords.
            pw = row["password_hash"]
            if not auth.verify_password(person["password"], pw):
                pw = auth.hash_password(person["password"], s.pbkdf2_iterations)
            want = (person["name"], pw, "volunteer", "active", person["optIn"], person["vehicle"], base["lat"], base["lng"])
            have = (row["name"], row["password_hash"], row["role"], row["status"], row["transport_opt_in"], row["vehicle"],
                    row["base_lat"], row["base_lng"])
            if want != have:
                tx.q("""UPDATE users SET name = ?, password_hash = ?, role = ?, status = ?, transport_opt_in = ?, vehicle = ?,
                        base_lat = ?, base_lng = ?, updated_at = ? WHERE id = ?""", (*want, now, row["id"]))
        op_hash = None
        near = []
        for sh in tx.all("SELECT * FROM shelters WHERE lat IS NOT NULL AND active = 1"):
            d = util.haversine_m(PICKUP["lat"], PICKUP["lng"], sh["lat"], sh["lng"])
            if d <= OPERATOR_RADIUS_M:
                near.append((d, sh))
        near.sort(key=lambda x: x[0])
        for i, (_, sh) in enumerate(near):
            if tx.one("SELECT 1 FROM users WHERE shelter_id = ?", (sh["id"],)):
                continue
            phone = str(OPERATOR_PHONE_BASE + int(sh["id"]) if sh["id"].isdigit() else OPERATOR_PHONE_BASE + 900 + i)
            if _user(tx, phone):
                continue
            op_hash = op_hash or auth.hash_password(OPERATOR_PASSWORD, s.pbkdf2_iterations)
            tx.q("""INSERT INTO users(id, name, phone, password_hash, role, status, shelter_id, assigned_at, created_at, updated_at)
                    VALUES (?,?,?,?, 'operator', 'active', ?,?,?,?)""",
                 (util.new_id("u"), "Demo operator", phone, op_hash, sh["id"], now, now, now))
            made += 1
        # Name every demo operator, nearest shelter first. Older databases used "Operator, NS ..." or
        # first names that repeated every 12 operators; this renames them in place and is a no-op once done.
        for i, row in enumerate(_demo_operators(tx)):
            name = operator_name(i)
            if row["name"] != name:
                tx.q("UPDATE users SET name = ?, updated_at = ? WHERE id = ?", (name, now, row["id"]))
        # Demo operators and Helper 2 are opted in to texts so the demo shows SNS. In demo mode a
        # text never goes to an account's phone: only to DEMO_SMS_SINK numbers or the demo topic.
        tx.q("UPDATE users SET sms_opt_in = 1 WHERE COALESCE(sms_opt_in, 0) = 0 AND (phone = ? OR (role = 'operator' AND phone LIKE '900000%'))",
             (HELPER_2["phone"],))
    return {"created": made}


# Made-up names for the demo's shelter operators. First name i % 12 with a surname that shifts each
# round, so the first 12 * 16 names are all different; past that a number keeps them unique.
OPERATOR_FIRST = ("Meena", "Imran", "Kavita", "Suresh", "Farida", "Ravi", "Anjali", "Harpreet", "Joseph", "Lata",
                  "Naveen", "Shabnam")
OPERATOR_SURNAMES = ("Sharma", "Qureshi", "Rawat", "Yadav", "Ansari", "Kumar", "Gupta", "Kaur", "Thomas", "Devi",
                     "Chauhan", "Khan", "Verma", "Bhatia", "Negi", "Siddiqui")


def operator_name(i: int) -> str:
    rnd, first = divmod(i, len(OPERATOR_FIRST))
    name = f"{OPERATOR_FIRST[first]} {OPERATOR_SURNAMES[(first + rnd) % len(OPERATOR_SURNAMES)]}"
    extra = rnd // len(OPERATOR_SURNAMES)
    return f"{name} {extra + 1}" if extra else name


def _demo_operators(tx) -> list:
    """Demo operator accounts (made by setup), nearest shelter to the pickup first."""
    rows = tx.all("""SELECT u.id, u.name, u.phone, s.id AS shelter_id, s.name AS shelter_name, s.lat, s.lng
                     FROM users u JOIN shelters s ON s.id = u.shelter_id
                     WHERE u.role = 'operator' AND u.status = 'active' AND u.phone LIKE '900000%'""")
    out = []
    for r in rows:
        d = util.haversine_m(PICKUP["lat"], PICKUP["lng"], r["lat"], r["lng"]) if r["lat"] is not None else float("inf")
        out.append({**dict(r), "distanceM": d})
    out.sort(key=lambda r: (r["distanceM"], r["phone"]))
    return out


def reset(app) -> None:
    """Forget every rescue, notification and photo; keep the cast and the shelter data."""
    from . import awsx
    awsx.clear_activity()   # the demo page's AWS strip starts empty again
    # Forget cached routes and spoken clips too, so the next run shows its AWS calls instead of cache hits.
    for part in (getattr(app, "router", None), getattr(app, "speech", None)):
        if hasattr(part, "clear_cache"):
            part.clear_cache()
    with app.db.tx() as tx:
        photo_ids = [r["id"] for r in tx.all("SELECT id FROM photos")]
        for t in ("transport_offers", "attempts", "notifications", "shelter_nights", "cleared_requests"):
            tx.q(f"DELETE FROM {t}")
        tx.q("DELETE FROM events WHERE request_id IS NOT NULL")
        tx.q("UPDATE requests SET photo_id = NULL")
        tx.q("DELETE FROM requests")
        tx.q("DELETE FROM photos")
        # Helper 2 back at his base and offering rides; Helper 1 reports only.
        tx.q("""UPDATE users SET live_lat = NULL, live_lng = NULL, live_accuracy = NULL, live_at = NULL,
                base_lat = ?, base_lng = ?, transport_opt_in = 1 WHERE phone = ?""",
             (HELPER_2_BASE["lat"], HELPER_2_BASE["lng"], HELPER_2["phone"]))
        tx.q("""UPDATE users SET transport_opt_in = 0, live_lat = NULL, live_lng = NULL, live_accuracy = NULL, live_at = NULL,
                base_lat = NULL, base_lng = NULL WHERE phone = ?""", (HELPER_1["phone"],))
    for pid in photo_ids:
        app.photos.delete_file(pid)
    app.demo_epoch = getattr(app, "demo_epoch", 0) + 1  # every demo frame sees this and starts again


def session(app, who: str) -> dict:
    """Sign a demo frame in. who: helper1 | helper2 | operator | operator:<NS code>."""
    with app.db.tx() as tx:
        if who == "helper1":
            u = _user(tx, HELPER_1["phone"])
        elif who == "helper2":
            u = _user(tx, HELPER_2["phone"])
        elif who == "operator" or who.startswith("operator:"):
            sid = who.split(":", 1)[1] if ":" in who else (current_shelter(tx) or nearest_operator_shelter(tx))
            u = tx.one("SELECT * FROM users WHERE role = 'operator' AND status = 'active' AND shelter_id = ?", (sid,))
        else:
            raise ApiError(400, "bad_role", "who must be helper1, helper2 or operator.")
        if u is None:
            raise ApiError(404, "no_demo_user", "That demo account does not exist. Restart the server with DEMO_MODE=true.")
        token = auth.create_session(tx, u["id"], 1)
    return {"token": token, "userId": u["id"]}


def current_shelter(tx) -> str | None:
    r = tx.one("""SELECT current_shelter_id FROM requests WHERE phase IN ('OPEN','IN_TRANSIT','ARRIVED')
                  AND current_shelter_id IS NOT NULL ORDER BY updated_at DESC LIMIT 1""")
    if r:
        return r["current_shelter_id"]
    r = tx.one("SELECT current_shelter_id FROM requests WHERE current_shelter_id IS NOT NULL ORDER BY updated_at DESC LIMIT 1")
    return r["current_shelter_id"] if r else None


def nearest_operator_shelter(tx) -> str | None:
    best = None
    for sh in tx.all("""SELECT s.id, s.lat, s.lng FROM shelters s JOIN users u ON u.shelter_id = s.id
                        WHERE u.role = 'operator' AND u.status = 'active' AND s.lat IS NOT NULL"""):
        d = util.haversine_m(PICKUP["lat"], PICKUP["lng"], sh["lat"], sh["lng"])
        if best is None or d < best[0]:
            best = (d, sh["id"])
    return best[1] if best else None


def state(app) -> dict:
    """Small and polled every few seconds by the demo page and every frame."""
    with app.db.read() as tx:
        sid = current_shelter(tx)
        sh = tx.one("SELECT id, name FROM shelters WHERE id = ?", (sid,)) if sid else None
        night = tx.one("SELECT latest_night FROM source_status WHERE id = 'dusib'")
        ops = tx.one("SELECT COUNT(*) AS n FROM users WHERE role = 'operator' AND phone LIKE '900000%'")["n"]
    return {"epoch": getattr(app, "demo_epoch", 0), "currentShelter": dict(sh) if sh else None, "pickup": PICKUP,
            "helper2Base": HELPER_2_BASE, "replayNight": night["latest_night"] if night else None, "operators": ops,
            "replaySource": REPLAY["source"]}


def cast(app) -> dict:
    """Who is in tonight's demo, for the intro page. Names and places only: no phones, no passwords."""
    from . import views
    with app.db.read() as tx:
        night = tx.one("SELECT latest_night FROM source_status WHERE id = 'dusib'")
        ops = _demo_operators(tx)
        src, avs = views.availability_for(tx, app.s, [o["shelter_id"] for o in ops])
        h1, h2 = _user(tx, HELPER_1["phone"]), _user(tx, HELPER_2["phone"])
    operators = []
    for o in ops:
        a = avs.get(o["shelter_id"]) or {}
        free = a.get("reportedFree")
        status = "unverified" if src.get("stale") else ("known" if free is not None else "not_reported")
        operators.append({"name": o["name"], "shelterId": o["shelter_id"], "shelterName": o["shelter_name"],
                          "distanceM": round(o["distanceM"]) if o["distanceM"] != float("inf") else None,
                          "reportedFree": free if status == "known" else None, "freeStatus": status})
    return {
        "replayNight": night["latest_night"] if night else None,
        "transportRadiusKm": app.s.transport_radius_km,
        "helper1": {"name": h1["name"] if h1 else HELPER_1["name"], "place": PICKUP["name"],
                    "lat": PICKUP["lat"], "lng": PICKUP["lng"]},
        "helper2": {"name": h2["name"] if h2 else HELPER_2["name"], "vehicle": (h2["vehicle"] if h2 else None) or HELPER_2["vehicle"],
                    "place": HELPER_2_BASE["name"], "lat": HELPER_2_BASE["lat"], "lng": HELPER_2_BASE["lng"],
                    "distanceFromPickupM": round(util.haversine_m(PICKUP["lat"], PICKUP["lng"],
                                                                  HELPER_2_BASE["lat"], HELPER_2_BASE["lng"]))},
        "operators": operators,
    }
