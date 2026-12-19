"""Demo mode: one machine plays every role, for judges and for recording a video.

Switched on with DEMO_MODE=true. What is real and what is simulated:

* Real: the shelters, their map locations and DUSIB's own occupancy count. The demo
  replays a saved copy of the official report (``demo_data/dusib_snapshot.html``, read
  from delhishelterboard.in) instead of reading it live, so bed numbers do not
  disappear when the newest count is a day old. Every screen says which night it is.
* Simulated: the people, their phones' locations and the drive. A helper stands at a
  fixed pickup point, the volunteer waits about a kilometre away, and the volunteer's
  frame can "drive" along a straight line to the shelter.

The demo signs each browser frame in with a token kept in that frame's memory (sent
as a header), so the Helper, Volunteer and Shelter operator can share one browser
window. None of this exists when DEMO_MODE is off.
"""
from __future__ import annotations

import os

from . import auth, util
from .errors import ApiError

SNAPSHOT = os.path.join(os.path.dirname(__file__), "demo_data", "dusib_snapshot.html")

# Where the story happens: Kashmere Gate ISBT, with 54 DUSIB shelters within 3 km.
PICKUP = {"lat": 28.6676, "lng": 77.2283, "name": "Kashmere Gate ISBT, outside gate 2"}
VOLUNTEER_BASE = {"lat": 28.6585, "lng": 77.2240, "name": "near Tis Hazari"}
OPERATOR_RADIUS_M = 4000          # every shelter this close to the pickup gets a demo operator

HELPER = {"phone": "9000000101", "name": "Asha", "password": "demo-helper"}
VOLUNTEER = {"phone": "9000000102", "name": "Rahul", "password": "demo-volunteer", "vehicle": "E-rickshaw"}
OPERATOR_PASSWORD = "demo-operator"
OPERATOR_PHONE_BASE = 9000001000  # operator phones: 9000001000 + index


def snapshot_fetch(url, start, end, timeout=60) -> str:
    with open(SNAPSHOT, encoding="utf-8") as f:
        return f.read()


def _user(tx, phone):
    return tx.one("SELECT * FROM users WHERE phone = ?", (phone,))


def setup(app) -> dict:
    """Create the cast once. Safe to call on every start."""
    s = app.s
    now = util.iso()
    made = 0
    with app.db.tx() as tx:
        for person, opt_in in ((HELPER, 0), (VOLUNTEER, 1)):
            if _user(tx, person["phone"]) is None:
                tx.q("""INSERT INTO users(id, name, phone, password_hash, role, status, transport_opt_in, vehicle,
                        base_lat, base_lng, created_at, updated_at) VALUES (?,?,?,?, 'volunteer', 'active', ?,?,?,?,?,?)""",
                     (util.new_id("u"), person["name"], person["phone"],
                      auth.hash_password(person["password"], s.pbkdf2_iterations), opt_in, person.get("vehicle"),
                      VOLUNTEER_BASE["lat"] if opt_in else None, VOLUNTEER_BASE["lng"] if opt_in else None, now, now))
                made += 1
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
                 (util.new_id("u"), OPERATOR_NAMES[i % len(OPERATOR_NAMES)], phone, op_hash, sh["id"], now, now, now))
            made += 1
        # Older demo databases named operators after their shelter code, which the header already shows.
        for i, row in enumerate(tx.all("SELECT id FROM users WHERE role = 'operator' AND name LIKE 'Operator, NS %' ORDER BY phone")):
            tx.q("UPDATE users SET name = ?, updated_at = ? WHERE id = ?", (OPERATOR_NAMES[i % len(OPERATOR_NAMES)], now, row["id"]))
    return {"created": made}


# Made-up first names for the demo's shelter operators.
OPERATOR_NAMES = ("Meena", "Imran", "Kavita", "Suresh", "Farida", "Ravi", "Anjali", "Harpreet", "Joseph", "Lata", "Naveen", "Shabnam")


def reset(app) -> None:
    """Forget every rescue, notification and photo; keep the cast and the shelter data."""
    with app.db.tx() as tx:
        photo_ids = [r["id"] for r in tx.all("SELECT id FROM photos")]
        for t in ("transport_offers", "attempts", "notifications", "shelter_nights", "cleared_requests"):
            tx.q(f"DELETE FROM {t}")
        tx.q("DELETE FROM events WHERE request_id IS NOT NULL")
        tx.q("UPDATE requests SET photo_id = NULL")
        tx.q("DELETE FROM requests")
        tx.q("DELETE FROM photos")
        tx.q("""UPDATE users SET live_lat = NULL, live_lng = NULL, live_accuracy = NULL, live_at = NULL,
                base_lat = ?, base_lng = ?, transport_opt_in = 1 WHERE phone = ?""",
             (VOLUNTEER_BASE["lat"], VOLUNTEER_BASE["lng"], VOLUNTEER["phone"]))
        tx.q("UPDATE users SET transport_opt_in = 0 WHERE phone = ?", (HELPER["phone"],))
    for pid in photo_ids:
        app.photos.delete_file(pid)
    app.demo_epoch = getattr(app, "demo_epoch", 0) + 1  # every demo frame sees this and starts again


def session(app, who: str) -> dict:
    """Sign a demo frame in. who: helper | volunteer | operator | operator:<NS code>."""
    with app.db.tx() as tx:
        if who == "helper":
            u = _user(tx, HELPER["phone"])
        elif who == "volunteer":
            u = _user(tx, VOLUNTEER["phone"])
        elif who == "operator" or who.startswith("operator:"):
            sid = who.split(":", 1)[1] if ":" in who else (current_shelter(tx) or nearest_operator_shelter(tx))
            u = tx.one("SELECT * FROM users WHERE role = 'operator' AND status = 'active' AND shelter_id = ?", (sid,))
        else:
            raise ApiError(400, "bad_role", "who must be helper, volunteer or operator.")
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
    with app.db.read() as tx:
        sid = current_shelter(tx)
        sh = tx.one("SELECT id, name FROM shelters WHERE id = ?", (sid,)) if sid else None
        night = tx.one("SELECT latest_night FROM source_status WHERE id = 'dusib'")
        ops = tx.one("SELECT COUNT(*) AS n FROM users WHERE role = 'operator' AND phone LIKE '900000%'")["n"]
    return {"epoch": getattr(app, "demo_epoch", 0), "currentShelter": dict(sh) if sh else None, "pickup": PICKUP, "volunteerBase": VOLUNTEER_BASE,
            "replayNight": night["latest_night"] if night else None, "operators": ops,
            "accounts": {"helper": {"phone": HELPER["phone"], "password": HELPER["password"]},
                         "volunteer": {"phone": VOLUNTEER["phone"], "password": VOLUNTEER["password"]},
                         "operator": {"password": OPERATOR_PASSWORD}}}
