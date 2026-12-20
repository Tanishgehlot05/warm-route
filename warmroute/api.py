"""HTTP API: routing, authentication, role checks and JSON in/out.

Everything under /api. Browsers authenticate with an HttpOnly session cookie.
State-changing requests must carry the header `X-Requested-With: WarmRoute`
(a cross-site form cannot set it), which blocks cross-site request forgery.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from . import __version__, accounts, auth, awsx, demo, speech, util
from . import views as V
from .errors import ApiError
from .workflow import _req

COOKIE = "wr_session"


@dataclass
class Ctx:
    method: str
    path: str
    query: dict
    headers: dict
    body: bytes
    ip: str
    base_url: str
    token: str | None = None
    user: object = None
    set_cookies: list = field(default_factory=list)

    def json(self) -> dict:
        if not self.body:
            return {}
        try:
            v = json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "bad_json", "The request body is not valid JSON.")
        if not isinstance(v, dict):
            raise ApiError(400, "bad_json", "Expected a JSON object.")
        return v


@dataclass
class Raw:
    status: int
    body: bytes
    content_type: str
    headers: dict = field(default_factory=dict)


ROUTES: list = []


def route(method: str, pattern: str, role: str | None = "any"):
    """role: None = public, 'any' = signed in, or 'volunteer' (= helper account) / 'operator' / 'admin'."""
    rx = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[A-Za-z0-9_\-]+)", pattern) + "$")

    def deco(fn):
        ROUTES.append((method, rx, fn, role))
        return fn
    return deco


def dispatch(app, ctx: Ctx):
    match_path = False
    for method, rx, fn, role in ROUTES:
        m = rx.match(ctx.path)
        if not m:
            continue
        match_path = True
        if method != ctx.method:
            continue
        if ctx.method not in ("GET", "HEAD") and ctx.headers.get("x-requested-with") != "WarmRoute":
            raise ApiError(403, "csrf", "Missing X-Requested-With header.")
        if role is not None:
            if ctx.user is None:
                raise ApiError(401, "signed_out", "Please sign in.")
            if role != "any" and ctx.user["role"] != role:
                raise ApiError(403, "forbidden", "Your account cannot do this.")
        return fn(app, ctx, **m.groupdict())
    if match_path:
        raise ApiError(405, "method_not_allowed", "Method not allowed.")
    raise ApiError(404, "not_found", "No such API endpoint.")


def load_user(app, ctx: Ctx) -> None:
    with app.db.read() as tx:
        ctx.user = auth.session_user(tx, ctx.token)


def _me(app, ctx):
    with app.db.read() as tx:
        u = tx.one("SELECT * FROM users WHERE id = ?", (ctx.user["id"],))
        out = accounts.user_view(u)
        if u["shelter_id"]:
            s = tx.one("SELECT id, name FROM shelters WHERE id = ?", (u["shelter_id"],))
            out["shelter"] = {"id": s["id"], "name": s["name"]}
        out["unread"] = tx.one("SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND read_at IS NULL",
                               (u["id"],))["n"]
    return out


def _session_cookie(app, token: str | None) -> str:
    secure = "; Secure" if app.s.cookie_secure else ""
    if token is None:
        return f"{COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0{secure}"
    return f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={app.s.session_days * 86400}{secure}"


# ---------------------------------------------------------------- public
@route("GET", "/api/config", None)
def config(app, ctx):
    from .routing import LABELS
    return 200, {"version": __version__, "routing": {"provider": app.router.name, "available": app.router.available,
                                                    "label": LABELS.get(app.router.name, app.router.name),
                                                    "providers": [p.name for p in getattr(app.router, "providers", [])],
                                                    "reason": getattr(app.router, "reason", None)},
                 "aws": {"enabled": awsx.enabled(), "spokenAlerts": app.speech.available(), "texts": app.texts.available()},
                 "transportRadiusKm": app.s.transport_radius_km, "operatorTimeoutS": app.s.operator_timeout_s,
                 "photoMaxBytes": app.s.photo_max_bytes, "sourceUrl": app.s.dusib_url,
                 "tiles": {"url": app.s.tile_url, "attribution": app.s.tile_attribution},
                 "demoMode": app.s.demo_mode, "demoUrl": _demo_url(app),
                 "demo": demo.state(app) if app.s.demo_mode else None}


def _demo_url(app) -> str | None:
    """Where "Try the demo" links point: DEMO_URL if set, else this server's /demo in demo mode, else nowhere."""
    url = app.s.demo_url
    if url and (url.startswith("/") and not url.startswith("//") or url.startswith(("https://", "http://"))):
        return url
    return "/demo" if app.s.demo_mode else None


# ---------------------------------------------------------------- demo mode only
def _demo_only(app):
    if not app.s.demo_mode:
        raise ApiError(404, "not_found", "No such API endpoint.")


@route("POST", "/api/demo/session", None)
def demo_session(app, ctx):
    _demo_only(app)
    return 200, demo.session(app, str(ctx.json().get("who") or ""))


@route("POST", "/api/demo/reset", None)
def demo_reset(app, ctx):
    _demo_only(app)
    demo.reset(app)
    from .notify import broadcast
    broadcast({"type": "demo_reset"})
    return 200, {"ok": True}


@route("GET", "/api/demo/cast", None)
def demo_cast(app, ctx):
    _demo_only(app)
    out = demo.cast(app)
    out["aws"] = {"enabled": awsx.enabled(), "features": _aws_features(app)}
    return 200, out


def _aws_features(app) -> list[str]:
    """What this server really does on AWS, in plain words, for the demo intro."""
    if not awsx.enabled():
        return []
    s, out = app.s, []
    if "aws-location" in [p.name for p in getattr(app.router, "providers", [])]:
        out.append("road routes and drive times (Amazon Location Service)")
    if app.speech.available():
        out.append("Hindi spoken alerts (Amazon Polly)")
    if s.sns_demo_topic_arn or s.demo_sms_sink or s.sns_alert_topic_arn:
        out.append("text and email alerts (Amazon SNS)")
    if s.photo_store == "s3" and s.photo_bucket:
        out.append("private photo storage (Amazon S3)")
    if s.rekognition_enabled:
        out.append("photo checks (Amazon Rekognition)")
    if s.emf_metrics:
        out.append("metrics (Amazon CloudWatch)")
    return out


@route("GET", "/api/demo/aws-activity", None)
def demo_aws_activity(app, ctx):
    """The demo page's "AWS activity" strip: service, operation, time and outcome. No ids, numbers or bodies."""
    _demo_only(app)
    st = awsx.status()
    rows = [{"time": e["time"], "service": e["service"], "operation": e["operation"], "ms": e["ms"], "ok": e["ok"],
             "error": e.get("error"), "note": e.get("note")} for e in awsx.activity(8)]
    return 200, {"enabled": st["enabled"], "reason": st["reason"], "region": st.get("region"),
                 "fake": bool(st.get("fake")), "calls": rows}


@route("GET", "/api/demo/state", None)
def demo_state(app, ctx):
    _demo_only(app)
    return 200, demo.state(app)


@route("GET", "/api/health", None)
def health(app, ctx):
    with app.db.read() as tx:
        tx.one("SELECT 1")
    return 200, {"ok": True, "version": __version__, "startedAt": app.started_at}


@route("GET", "/api/status", None)
def status(app, ctx):
    """For the outside health check: no secrets, no personal data."""
    from .availability import source_state
    with app.db.read() as tx:
        tx.one("SELECT 1")
        src = source_state(tx, app.s)
    age = util.age_s(src["lastSuccessAt"])
    return 200, {"ok": True, "version": __version__, "routing": app.router.name,
                 "dusibAgeMinutes": None if age is None else int(age // 60), "stale": bool(src["stale"]),
                 "environment": "demo" if app.s.demo_mode else "real"}


@route("GET", "/api/public/summary", None)
def public_summary(app, ctx):
    with app.db.read() as tx:
        src, avs = V.availability_for(tx, app.s)
        shelters = tx.one("SELECT COUNT(*) AS n, SUM(lat IS NOT NULL) AS located FROM shelters WHERE active = 1")
        ops = tx.one("SELECT COUNT(*) AS n FROM users WHERE role = 'operator' AND status = 'active'")["n"]
        done = tx.one("SELECT COUNT(*) AS n FROM requests WHERE phase = 'COMPLETED'")["n"]
        tonight = tx.one("SELECT COUNT(*) AS n FROM requests WHERE night = ?", (util.night_key(),))["n"]
        night = src.get("latestNight")
        counted = tx.one("""SELECT COUNT(*) AS shelters, SUM(capacity) AS beds, SUM(night_count) AS people,
                                   SUM(MAX(0, capacity - night_count)) AS empty, SUM(night_count > capacity) AS over
                            FROM shelter_reports WHERE night = ? AND night_count IS NOT NULL AND capacity IS NOT NULL""",
                         (night,)) if night else None
    last_night = None
    if counted and counted["shelters"]:
        last_night = {"night": night, "shelters": counted["shelters"], "beds": counted["beds"],
                      "people": counted["people"], "emptyBeds": counted["empty"], "overCapacity": counted["over"]}
    vals = list(avs.values())
    reported = [a for a in vals if a["reportedFree"] is not None]
    return 200, {
        "source": src, "shelters": shelters["n"], "located": shelters["located"] or 0, "sheltersWithOperator": ops,
        "reportedFreeBeds": sum(max(0, a["reportedFree"]) for a in reported) if reported else None,
        "sheltersWithFreeBeds": sum(1 for a in vals if a["status"] == "available"),
        "sheltersFull": sum(1 for a in vals if a["status"] == "full"),
        "sheltersUnknown": sum(1 for a in vals if a["status"] == "unknown"),
        "rescuesCompleted": done, "requestsTonight": tonight,
        # What DUSIB reported for its newest counted night. Aggregates only; withheld while the data is stale.
        "lastNight": None if src["stale"] else last_night,
    }


@route("GET", "/api/shelters", None)
def shelters(app, ctx):
    with app.db.read() as tx:
        src, avs = V.availability_for(tx, app.s)
        ops = {r["shelter_id"] for r in tx.all("SELECT shelter_id FROM users WHERE role = 'operator' AND status = 'active'")}
        rows = tx.all("SELECT * FROM shelters WHERE active = 1 ORDER BY id")
        return 200, {"source": src, "shelters": [V.shelter_view(s, avs.get(s["id"]), s["id"] in ops) for s in rows]}


# ---------------------------------------------------------------- auth
@route("POST", "/api/auth/register", None)
def register(app, ctx):
    body = ctx.json()
    with app.db.tx() as tx:
        u = accounts.register_helper(tx, app.s, body)
        ctx.token = auth.create_session(tx, u["id"], app.s.session_days)
    ctx.set_cookies.append(_session_cookie(app, ctx.token))
    ctx.user = u
    return 201, _me(app, ctx)


@route("POST", "/api/auth/login", None)
def login(app, ctx):
    body = ctx.json()
    phone = auth.normalize_phone(body.get("phone"))
    keys = (f"p:{phone}", f"ip:{ctx.ip}")
    app.limiter.check(*keys)
    with app.db.tx() as tx:
        u = tx.one("SELECT * FROM users WHERE phone = ?", (phone,))
        if u is None:
            a = accounts.pending_application_for_login(tx, phone, body.get("password") or "")
            if a is not None:
                sh = tx.one("SELECT name FROM shelters WHERE id = ?", (a["shelter_id"],))
                where = f"{sh['name'] if sh else 'your shelter'} (NS {a['shelter_id']})"
                if a["status"] == "pending":
                    raise ApiError(403, "operator_pending",
                                   f"Your request to operate {where} is waiting for a DUSIB administrator. "
                                   "You can sign in here as soon as it is approved.")
                raise ApiError(403, "operator_rejected",
                               f"An administrator did not approve your request to operate {where}"
                               + (f": {a['decision_note']}" if a["decision_note"] else ".")
                               + " Call DUSIB on 14461 if you think this is a mistake.")
        if u is None or not auth.verify_password(body.get("password") or "", u["password_hash"]):
            app.limiter.fail(*keys)
            raise ApiError(401, "bad_credentials", "Wrong phone number or password.")
        if u["status"] != "active":
            raise ApiError(403, "suspended" if u["status"] == "suspended" else "not_set_up",
                           "This account is suspended." if u["status"] == "suspended"
                           else "Finish setting up this account with the invite link first.")
        ctx.token = auth.create_session(tx, u["id"], app.s.session_days)
    app.limiter.clear(f"p:{phone}")
    ctx.set_cookies.append(_session_cookie(app, ctx.token))
    ctx.user = u
    return 200, _me(app, ctx)


@route("POST", "/api/auth/operator-apply", None)
def operator_apply(app, ctx):
    body = ctx.json()
    key = f"apply:{ctx.ip}"
    app.limiter.check(key)
    app.limiter.fail(key)  # every request counts: at most 8 per address in 15 minutes
    with app.db.tx() as tx:
        return 201, {"application": accounts.apply_operator(tx, app.s, body)}


@route("POST", "/api/auth/logout", "any")
def logout(app, ctx):
    with app.db.tx() as tx:
        auth.end_session(tx, ctx.token)
    ctx.set_cookies.append(_session_cookie(app, None))
    return 200, {"ok": True}


@route("GET", "/api/setup/{token}", None)
def setup_info(app, ctx, token):
    with app.db.read() as tx:
        inv = auth.find_invite(tx, token)
        if inv["purpose"] == "bootstrap":
            return 200, {"purpose": "bootstrap"}
        u = tx.one("SELECT * FROM users WHERE id = ?", (inv["user_id"],))
        s = tx.one("SELECT id, name FROM shelters WHERE id = ?", (u["shelter_id"],)) if u["shelter_id"] else None
        return 200, {"purpose": inv["purpose"], "name": u["name"], "role": u["role"],
                     "phone": u["phone"][-4:].rjust(10, "•"), "shelter": dict(s) if s else None}


@route("POST", "/api/setup/{token}", None)
def setup_complete(app, ctx, token):
    body = ctx.json()
    with app.db.tx() as tx:
        u = accounts.complete_setup(tx, app.s, token, body)
        ctx.token = auth.create_session(tx, u["id"], app.s.session_days)
    ctx.set_cookies.append(_session_cookie(app, ctx.token))
    ctx.user = u
    return 200, _me(app, ctx)


@route("GET", "/api/me", "any")
def me(app, ctx):
    return 200, _me(app, ctx)


@route("PATCH", "/api/me", "any")
def me_update(app, ctx):
    body = ctx.json()
    with app.db.tx() as tx:
        accounts.update_profile(tx, ctx.user, body)
    load_user(app, ctx)
    return 200, _me(app, ctx)


@route("POST", "/api/me/password", "any")
def me_password(app, ctx):
    body = ctx.json()
    if not auth.verify_password(body.get("current") or "", ctx.user["password_hash"]):
        raise ApiError(400, "bad_password", "Your current password is not correct.")
    auth.check_password_strength(body.get("new"))
    with app.db.tx() as tx:
        tx.q("UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
             (auth.hash_password(body["new"], app.s.pbkdf2_iterations), util.iso(), ctx.user["id"]))
        auth.end_all_sessions(tx, ctx.user["id"])
        ctx.token = auth.create_session(tx, ctx.user["id"], app.s.session_days)
    ctx.set_cookies.append(_session_cookie(app, ctx.token))
    return 200, {"ok": True}


@route("POST", "/api/me/location", "volunteer")
def me_location(app, ctx):
    with app.db.tx() as tx:
        return 200, accounts.set_live_location(tx, ctx.user, ctx.json())


# ---------------------------------------------------------------- notifications
@route("GET", "/api/notifications", "any")
def notifications(app, ctx):
    after = int(ctx.query.get("after", ["0"])[0] or 0)
    with app.db.read() as tx:
        rows = tx.all("""SELECT * FROM notifications WHERE user_id = ? AND id > ? ORDER BY id DESC LIMIT 50""",
                      (ctx.user["id"], after))
    return 200, {"notifications": [{"id": r["id"], "requestId": r["request_id"], "kind": r["kind"], "title": r["title"],
                                    "body": r["body"], "createdAt": r["created_at"], "readAt": r["read_at"]} for r in rows]}


@route("POST", "/api/notifications/read", "any")
def notifications_read(app, ctx):
    with app.db.tx() as tx:
        tx.q("UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL", (util.iso(), ctx.user["id"]))
    return 200, {"ok": True}


@route("POST", "/api/notifications/clear", "any")
def notifications_clear(app, ctx):
    """Delete every notification of the signed-in person. Nobody else's are touched."""
    with app.db.tx() as tx:
        n = tx.one("SELECT COUNT(*) AS n FROM notifications WHERE user_id = ?", (ctx.user["id"],))["n"]
        tx.q("DELETE FROM notifications WHERE user_id = ?", (ctx.user["id"],))
    return 200, {"cleared": n}


@route("POST", "/api/me/clear-history", "any")
def clear_history(app, ctx):
    """Hide finished rescues (handed over or cancelled) from the signed-in person's own lists.

    Rescues still in progress are never hidden. Nothing is deleted: the helper, driver, operator and
    the DUSIB administrator each keep their own view, and the audit log keeps every event."""
    u = ctx.user
    with app.db.tx() as tx:
        if u["role"] == "operator" and u["shelter_id"]:
            rows = tx.all("""SELECT DISTINCT r.id FROM requests r LEFT JOIN attempts a ON a.request_id = r.id
                             WHERE (r.current_shelter_id = ? OR a.shelter_id = ?)
                               AND (r.phase IN ('COMPLETED','CANCELLED')
                                    OR (r.current_shelter_id IS NOT ? AND a.shelter_id = ?))""",
                          (u["shelter_id"], u["shelter_id"], u["shelter_id"], u["shelter_id"]))
        else:
            rows = tx.all("""SELECT id FROM requests WHERE (created_by = ? OR transport_user_id = ?)
                             AND phase IN ('COMPLETED','CANCELLED')""", (u["id"], u["id"]))
        now = util.iso()
        before = tx.one("SELECT COUNT(*) AS n FROM cleared_requests WHERE user_id = ?", (u["id"],))["n"]
        for r in rows:
            tx.q("INSERT OR IGNORE INTO cleared_requests(user_id, request_id, cleared_at) VALUES (?,?,?)", (u["id"], r["id"], now))
        after = tx.one("SELECT COUNT(*) AS n FROM cleared_requests WHERE user_id = ?", (u["id"],))["n"]
    return 200, {"cleared": after - before}


# ---------------------------------------------------------------- requests
@route("POST", "/api/uploads", "volunteer")
def upload(app, ctx):
    stored = app.photos.store(ctx.body, ctx.headers.get("content-type"))   # S3 and Rekognition run outside the lock
    with app.db.tx() as tx:
        return 201, app.photos.record(tx, ctx.user["id"], stored)


@route("POST", "/api/requests", "volunteer")
def create_request(app, ctx):
    rid = app.service.create_request(ctx.user, ctx.json())
    return 201, _request(app, ctx, rid)


def _request(app, ctx, rid):
    with app.db.read() as tx:
        row = tx.one("SELECT * FROM requests WHERE id = ?", (rid,))
        if row is None:
            raise ApiError(404, "not_found", "No such request.")
        v = V.request_view(tx, app.s, ctx.user, row)
    if v is None:
        raise ApiError(403, "forbidden", "You are not involved in this request.")
    return v


@route("GET", "/api/requests", "any")
def list_requests(app, ctx):
    scope = ctx.query.get("scope", ["mine"])[0]
    with app.db.read() as tx:
        return 200, {"requests": V.list_for(tx, app.s, ctx.user, scope)}


@route("GET", "/api/requests/{rid}", "any")
def get_request(app, ctx, rid):
    return 200, _request(app, ctx, rid)


@route("GET", "/api/requests/{rid}/directions", "any")
def directions(app, ctx, rid):
    """Turn-by-turn directions for whoever is taking the person: to the pickup first, then to the shelter."""
    mode = ctx.query.get("mode", ["car"])[0]
    if mode not in ("bike", "car", "bus", "walk"):
        raise ApiError(400, "bad_mode", "mode must be bike, car, bus or walk.")
    with app.db.read() as tx:
        row = tx.one("SELECT * FROM requests WHERE id = ?", (rid,))
        if row is None:
            raise ApiError(404, "not_found", "No such request.")
        r = _req(row)
        if app.service._driver(r) != ctx.user["id"]:
            raise ApiError(403, "forbidden", "Only the person taking them to the shelter gets directions.")
        sh = tx.one("SELECT id, name, lat, lng FROM shelters WHERE id = ?", (r["current_shelter_id"],)) \
            if r.get("current_shelter_id") else None
        me = tx.one("SELECT live_lat, live_lng, base_lat, base_lng FROM users WHERE id = ?", (ctx.user["id"],))
    if r["phase"] not in ("OPEN", "IN_TRANSIT"):
        raise ApiError(409, "trip_over", "This trip has ended.")
    pickup = (r["pickup"]["lat"], r["pickup"]["lng"])
    driver_is_helper = r["transport_state"] == "SELF"
    to = ctx.query.get("to", [None])[0]
    if to not in ("pickup", "shelter"):
        to = "pickup" if (r["phase"] == "OPEN" and not driver_is_helper) else "shelter"
    if to == "shelter":
        if not sh or sh["lat"] is None:
            raise ApiError(409, "no_destination", "No shelter with a map location has confirmed yet.")
        dest, dest_name = (sh["lat"], sh["lng"]), sh["name"]
    else:
        dest, dest_name = pickup, "the pickup point"
    origin = None
    try:
        lat, lng = float(ctx.query["lat"][0]), float(ctx.query["lng"][0])
        if util.in_delhi_region(lat, lng):
            origin = (lat, lng)
    except (KeyError, ValueError, IndexError):
        pass
    if origin is None:
        t = r.get("tracker") or {}
        if r["phase"] == "IN_TRANSIT" and t.get("lat") is not None:
            origin = (t["lat"], t["lng"])
        elif to == "shelter":
            origin = pickup
        elif me["live_lat"] is not None:
            origin = (me["live_lat"], me["live_lng"])
        elif me["base_lat"] is not None:
            origin = (me["base_lat"], me["base_lng"])
        else:
            origin = pickup
    out = dict(app.directions.get(origin, dest, mode))
    out.update({"to": to, "toName": dest_name, "from": list(origin)})
    return 200, out


@route("GET", "/api/requests/{rid}/alert-audio", "any")
def alert_audio(app, ctx, rid):
    """A short spoken alert (Amazon Polly) for an operator's pending request or a helper's open ride offer."""
    lang = ctx.query.get("lang", ["hi"])[0]
    if lang not in ("hi", "en"):
        raise ApiError(400, "bad_lang", "lang must be hi or en.")
    u = ctx.user
    with app.db.read() as tx:
        row = tx.one("SELECT * FROM requests WHERE id = ?", (rid,))
        if row is None:
            raise ApiError(404, "not_found", "No such request.")
        r = _req(row)
        if V.request_view(tx, app.s, u, row) is None:
            raise ApiError(403, "forbidden", "You are not involved in this request.")
        from .eligibility import Party
        people = Party(**r["party"]).size
        kind = dist = None
        if u["role"] == "operator" and u["shelter_id"] and r["current_shelter_id"] == u["shelter_id"] \
                and r["shelter_state"] == "PENDING" and r["phase"] in ("OPEN", "IN_TRANSIT"):
            att = tx.one("SELECT distance_m FROM attempts WHERE id = ?", (r["current_attempt_id"],))
            kind, dist = "operator_request", att["distance_m"] if att else None
        elif u["role"] == "volunteer" and r["transport_state"] == "REQUIRED" and r["phase"] == "OPEN":
            off = tx.one("SELECT distance_m FROM transport_offers WHERE request_id = ? AND user_id = ? AND outcome = 'open'",
                         (rid, u["id"]))
            if off:
                kind, dist = "transport_offer", off["distance_m"]
        if kind is None:
            raise ApiError(403, "forbidden", "There is no alert for you to hear on this request.")
        near = app.service.nearest_shelter_name(tx, r)
    text = speech.template(kind, lang, people, dist, near)
    try:
        data = app.speech.audio(text, lang)
    except awsx.AwsUnavailable as e:
        raise ApiError(503, "audio_unavailable", f"Spoken alert unavailable ({e.code}).")
    return Raw(200, data, "audio/mpeg", {"Cache-Control": "private, no-store"})


@route("GET", "/api/requests/{rid}/photo", "any")
def get_photo(app, ctx, rid):
    with app.db.read() as tx:
        row = tx.one("SELECT * FROM requests WHERE id = ?", (rid,))
        if row is None:
            raise ApiError(404, "not_found", "No such request.")
        r = _req(row)
        if V.access(tx, ctx.user, r) != "full":
            raise ApiError(403, "forbidden", "Only people handling this request can see its photo.")
        if not r.get("photo_id"):
            raise ApiError(404, "no_photo", "This request has no photo.")
        if not V.can_see_photo(tx, ctx.user, r):
            raise ApiError(403, "forbidden", "Only people handling this request can see its photo.")
        ph = tx.one("SELECT * FROM photos WHERE id = ? AND deleted_at IS NULL", (r["photo_id"],))
    if ph is None:
        raise ApiError(410, "photo_gone", "The photo was deleted under the retention policy.")
    try:
        data = app.photos.read(ph["id"])
    except FileNotFoundError:
        raise ApiError(410, "photo_gone", "The photo was deleted under the retention policy.")
    return Raw(200, data, ph["content_type"],
               {"Cache-Control": "private, no-store", "Content-Disposition": "inline"})


def _act(app, ctx, rid, fn, *args):
    fn(ctx.user, rid, *args)
    return 200, _request(app, ctx, rid)


@route("POST", "/api/requests/{rid}/decision", "operator")
def decision(app, ctx, rid):
    b = ctx.json()
    return _act(app, ctx, rid, app.service.decide, b.get("decision"), b.get("reason"), b.get("note"))


@route("POST", "/api/requests/{rid}/withdraw", "operator")
def withdraw(app, ctx, rid):
    b = ctx.json()
    return _act(app, ctx, rid, app.service.withdraw, b.get("reason"), b.get("note"))


@route("POST", "/api/requests/{rid}/complete", "any")
def complete(app, ctx, rid):
    return _act(app, ctx, rid, app.service.complete, ctx.json().get("note"))


@route("POST", "/api/requests/{rid}/transport", "any")
def transport(app, ctx, rid):
    return _act(app, ctx, rid, app.service.set_transport, ctx.json().get("mode"))


@route("POST", "/api/requests/{rid}/transport/claim", "volunteer")
def claim(app, ctx, rid):
    return _act(app, ctx, rid, app.service.claim)


@route("POST", "/api/requests/{rid}/transport/release", "volunteer")
def release(app, ctx, rid):
    return _act(app, ctx, rid, app.service.release)


@route("POST", "/api/requests/{rid}/transport/rebroadcast", "any")
def rebroadcast(app, ctx, rid):
    n = app.service.rebroadcast(ctx.user, rid, ctx.json().get("radiusKm"))
    return 200, {"notified": n, "request": _request(app, ctx, rid)}


@route("POST", "/api/requests/{rid}/start", "volunteer")
def start(app, ctx, rid):
    return _act(app, ctx, rid, app.service.start)


@route("POST", "/api/requests/{rid}/location", "volunteer")
def location(app, ctx, rid):
    return 200, app.service.update_location(ctx.user, rid, ctx.json())


@route("POST", "/api/requests/{rid}/reroute", "any")
def reroute(app, ctx, rid):
    return _act(app, ctx, rid, app.service.reroute_from_here)


@route("POST", "/api/requests/{rid}/arrived", "volunteer")
def arrived(app, ctx, rid):
    return _act(app, ctx, rid, app.service.arrive)


@route("POST", "/api/requests/{rid}/cancel", "any")
def cancel(app, ctx, rid):
    b = ctx.json()
    return _act(app, ctx, rid, app.service.cancel, b.get("reason"), b.get("note"))


@route("POST", "/api/requests/{rid}/retry", "admin")
def retry(app, ctx, rid):
    return _act(app, ctx, rid, app.service.admin_retry, ctx.json().get("shelterId"))


# ---------------------------------------------------------------- operator
@route("GET", "/api/operator/shelter", "operator")
def operator_shelter(app, ctx):
    sid = ctx.user["shelter_id"]
    with app.db.read() as tx:
        s = tx.one("SELECT * FROM shelters WHERE id = ?", (sid,))
        src, avs = V.availability_for(tx, app.s, [sid])
        history = tx.all("SELECT night, night_count, day_count, capacity FROM shelter_reports WHERE shelter_id = ? "
                         "ORDER BY night DESC LIMIT 7", (sid,))
    return 200, {"shelter": V.shelter_view(s, avs.get(sid), True), "source": src,
                 "recentNights": [dict(h) for h in history]}


# ---------------------------------------------------------------- admin
@route("GET", "/api/admin/users", "admin")
def admin_users(app, ctx):
    role = ctx.query.get("role", [None])[0]
    with app.db.read() as tx:
        rows = tx.all("SELECT * FROM users" + (" WHERE role = ?" if role else "") + " ORDER BY role, name",
                      (role,) if role else ())
        names = {r["id"]: r["name"] for r in tx.all("SELECT id, name FROM shelters")}
    out = []
    for u in rows:
        v = accounts.user_view(u)
        if u["shelter_id"]:
            v["shelterName"] = names.get(u["shelter_id"])
        out.append(v)
    return 200, {"users": out}


@route("POST", "/api/admin/operators", "admin")
def admin_create_operator(app, ctx):
    with app.db.tx() as tx:
        return 201, accounts.create_operator(tx, app.s, ctx.user, ctx.json(), ctx.base_url)


@route("GET", "/api/admin/operator-applications", "admin")
def admin_applications(app, ctx):
    status = ctx.query.get("status", ["pending"])[0]
    with app.db.read() as tx:
        names = {r["id"]: r["name"] for r in tx.all("SELECT id, name FROM shelters")}
        taken = {r["shelter_id"] for r in tx.all("SELECT shelter_id FROM users WHERE shelter_id IS NOT NULL")}
        rows = tx.all("SELECT * FROM operator_applications" + ("" if status == "all" else " WHERE status = ?")
                      + " ORDER BY created_at DESC LIMIT 200", () if status == "all" else (status,))
    out = []
    for a in rows:
        v = accounts.application_view(a, names.get(a["shelter_id"]))
        v["shelterHasOperator"] = a["shelter_id"] in taken
        out.append(v)
    return 200, {"applications": out}


@route("POST", "/api/admin/operator-applications/{aid}/approve", "admin")
def admin_application_approve(app, ctx, aid):
    with app.db.tx() as tx:
        return 200, {"application": accounts.decide_application(tx, ctx.user, aid, True, ctx.json().get("note"))}


@route("POST", "/api/admin/operator-applications/{aid}/reject", "admin")
def admin_application_reject(app, ctx, aid):
    with app.db.tx() as tx:
        return 200, {"application": accounts.decide_application(tx, ctx.user, aid, False, ctx.json().get("note"))}


@route("POST", "/api/admin/admins", "admin")
def admin_create_admin(app, ctx):
    with app.db.tx() as tx:
        return 201, accounts.create_admin(tx, app.s, ctx.user, ctx.json(), ctx.base_url)


@route("POST", "/api/admin/users/{uid}/reassign", "admin")
def admin_reassign(app, ctx, uid):
    with app.db.tx() as tx:
        accounts.reassign_operator(tx, ctx.user, uid, (ctx.json().get("shelterId") or "").strip())
    return 200, {"ok": True}


@route("POST", "/api/admin/users/{uid}/status", "admin")
def admin_status(app, ctx, uid):
    with app.db.tx() as tx:
        accounts.set_status(tx, ctx.user, uid, ctx.json().get("status"))
    return 200, {"ok": True}


@route("POST", "/api/admin/users/{uid}/invite", "admin")
def admin_invite(app, ctx, uid):
    with app.db.tx() as tx:
        return 200, accounts.reset_link(tx, app.s, ctx.user, uid, ctx.base_url)


@route("PATCH", "/api/admin/shelters/{sid}", "admin")
def admin_shelter(app, ctx, sid):
    b = ctx.json()
    with app.db.tx() as tx:
        s = tx.one("SELECT * FROM shelters WHERE id = ?", (sid,))
        if not s:
            raise ApiError(404, "not_found", "No such shelter.")
        if "lat" in b or "lng" in b:
            if not util.valid_latlng(b.get("lat"), b.get("lng")) or not util.in_delhi_region(float(b["lat"]), float(b["lng"])):
                raise ApiError(400, "bad_location", "Give a map location inside Delhi.")
            tx.q("UPDATE shelters SET lat = ?, lng = ?, location_source = 'admin', updated_at = ? WHERE id = ?",
                 (round(float(b["lat"]), 6), round(float(b["lng"]), 6), util.iso(), sid))
        if "active" in b:
            tx.q("UPDATE shelters SET active = ?, updated_at = ? WHERE id = ?", (1 if b["active"] else 0, util.iso(), sid))
        accounts._audit(tx, ctx.user, "shelter_updated", f"Shelter NS {sid} updated", {"shelterId": sid, **b})
    return 200, {"ok": True}


@route("GET", "/api/admin/source", "admin")
def admin_source(app, ctx):
    with app.db.read() as tx:
        from .availability import source_state
        log = tx.all("SELECT at, message FROM events WHERE request_id IS NULL AND type = 'source_refreshed' "
                     "ORDER BY id DESC LIMIT 10")
        return 200, {"source": source_state(tx, app.s), "recent": [dict(r) for r in log]}


@route("POST", "/api/admin/source/refresh", "admin")
def admin_refresh(app, ctx):
    return 200, app.refresh_source()


@route("GET", "/api/admin/audit", "admin")
def admin_audit(app, ctx):
    with app.db.read() as tx:
        rows = tx.all("""SELECT e.at, e.type, e.message, e.request_id, e.actor_role, u.name AS actor FROM events e
                         LEFT JOIN users u ON u.id = e.actor_id ORDER BY e.id DESC LIMIT 200""")
    return 200, {"events": [dict(r) for r in rows]}
