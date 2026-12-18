"""The HTTP API, independent of where it runs.

Lambda (handlers/api.py) and the local server (local/devserver.py) both call
`route(method, path, body)` and give it a Store and an Orchestrator.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date

from rainbasera import states as st
from rainbasera.ranking import Party, shortlist

DEFAULT_TIMEOUT = int(os.environ.get("OFFER_TIMEOUT_SECONDS", "90"))

# Places a volunteer can pick instead of sharing GPS (the demo runs from anywhere).
LANDMARKS = {
    "Delhi Gate": (28.6400, 77.2405),
    "Jama Masjid": (28.6507, 77.2334),
    "Kashmere Gate ISBT": (28.6676, 77.2280),
    "Old Delhi Railway Station": (28.6611, 77.2276),
    "Nizamuddin Railway Station": (28.5893, 77.2507),
    "AIIMS": (28.5672, 77.2100),
    "Hanuman Mandir, Yamuna Bazar": (28.6569, 77.2397),
}


SEED_FILE = os.path.join(os.path.dirname(__file__), "..", "seed", "shelters.json")
DEMO_FILE = os.path.join(os.path.dirname(__file__), "..", "seed", "demo.json")


class Deps:
    store = None               # rainbasera.store.Store (AWS) or memory_store.MemoryStore (local)
    orchestrator = None        # .start(request_id, timeout) ; .reply(token, decision)
    # Replay mode: the app behaves as on this date, so the demo always shows a real night.
    today = date.fromisoformat(os.environ["REPLAY_DATE"]) if os.environ.get("REPLAY_DATE") else None


deps = Deps()


class HttpError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status, self.msg = status, msg


def _party(body) -> Party:
    p = body.get("party") or {}
    try:
        party = Party(men=int(p.get("men", 0)), women=int(p.get("women", 0)),
                      children=int(p.get("children", 0)), special=p.get("special") or None)
    except (TypeError, ValueError):
        raise HttpError(400, "party counts must be numbers")
    if party.size < 1 or party.size > 20:
        raise HttpError(400, "party size must be between 1 and 20")
    return party


def _where(body):
    if body.get("landmark") in LANDMARKS:
        lat, lng = LANDMARKS[body["landmark"]]
        return lat, lng, body["landmark"]
    try:
        return float(body["lat"]), float(body["lng"]), None
    except (KeyError, TypeError, ValueError):
        raise HttpError(400, "give a landmark or lat and lng")


def _today():
    return deps.today or date.today()


def route(method: str, path: str, body: dict | None):
    body = body or {}
    s = deps.store
    m = lambda pat: re.fullmatch(pat, path)  # noqa: E731

    if method == "GET" and path == "/api/meta":
        return 200, {"landmarks": LANDMARKS, "today": _today().isoformat(),
                     "defaultTimeoutSeconds": DEFAULT_TIMEOUT}

    if method == "GET" and path == "/api/shelters":
        return 200, {"shelters": s.list_shelters()}

    if method == "POST" and path == "/api/shortlist":
        lat, lng, lm = _where(body)
        shelters = s.list_shelters()
        cands, excl = shortlist(shelters, lat, lng, _party(body), today=_today())
        unlocated = sum(1 for x in shelters if x.get("lat") is None)
        return 200, {"candidates": cands, "excluded": excl, "lat": lat, "lng": lng, "unlocated": unlocated}

    if method == "POST" and path == "/api/requests":
        lat, lng, lm = _where(body)
        party = _party(body)
        cands, excl = shortlist(s.list_shelters(), lat, lng, party, today=_today())
        timeout = max(15, min(int(body.get("timeoutSeconds") or DEFAULT_TIMEOUT), 900))
        req = s.create_request(lat=lat, lng=lng, landmark=lm,
                               party={"men": party.men, "women": party.women,
                                      "children": party.children, "special": party.special},
                               candidates=cands, excluded=excl,
                               volunteer=(body.get("volunteer") or "Volunteer")[:40],
                               demo=bool(body.get("demo", True)), timeout_seconds=timeout)
        deps.orchestrator.start(req["id"], timeout)
        return 201, _public(s.get_request(req["id"]))

    if method == "GET" and path == "/api/requests":
        return 200, {"requests": [_public(r) for r in s.list_requests()]}

    if r := m(r"/api/requests/([A-Z0-9]+)"):
        if method == "GET":
            req = s.get_request(r.group(1))
            if not req:
                raise HttpError(404, "no such request")
            return 200, _public(req)

    if (r := m(r"/api/requests/([A-Z0-9]+)/arrived")) and method == "POST":
        ok = s.mark_arrived(r.group(1), (body.get("by") or "volunteer")[:40])
        if not ok:
            raise HttpError(409, "only a confirmed request can be marked arrived")
        return 200, _public(s.get_request(r.group(1)))

    if (r := m(r"/api/requests/([A-Z0-9]+)/respond")) and method == "POST":
        return _respond(r.group(1), body)

    if (r := m(r"/api/shelters/([0-9A-Za-z]+)/spaces")) and method == "POST":
        try:
            n = int(body["spaces"])
        except (KeyError, TypeError, ValueError):
            raise HttpError(400, "spaces must be a number")
        if not 0 <= n <= 500:
            raise HttpError(400, "spaces must be between 0 and 500")
        return 200, s.set_open_spaces(r.group(1), n, (body.get("by") or "operator")[:40],
                                      demo=bool(body.get("demo", True)))

    if (r := m(r"/api/operator/([0-9A-Za-z]+)")) and method == "GET":
        sid = r.group(1)
        pending = [_public(q) for q in s.list_requests()
                   if q.get("currentShelter") == sid and q["status"] == st.AWAITING]
        return 200, {"shelterId": sid, "pending": pending}

    if method == "POST" and path == "/api/demo/reset":
        return 200, demo_reset()

    raise HttpError(404, f"no route for {method} {path}")


def load_seed(s) -> int:
    """Load the bundled DUSIB snapshot (seed/shelters.json) into the table."""
    data = json.load(open(SEED_FILE, encoding="utf-8"))
    for sh in data["shelters"]:
        rep = sh.pop("latestReport", None)
        s.put_shelter(sh)
        if rep:
            s.put_report(sh["id"], rep["date"], rep["occupancy"], rep["capacity"], rep.get("sourceKey"))
    return len(data["shelters"])


def demo_reset() -> dict:
    """Clear requests and set tonight's operator-declared spaces for the pilot shelters.
    These spaces are demo values, played by the team, and are marked as such."""
    s = deps.store
    loaded = 0
    if not s.list_shelters():
        loaded = load_seed(s)
    removed = s.delete_requests()
    demo = json.load(open(DEMO_FILE, encoding="utf-8"))
    for sid, n in demo["openSpaces"].items():
        s.set_open_spaces(sid, n, "demo operator", demo=True)
    return {"loadedShelters": loaded, "removedRequests": removed, "demoSpaces": demo["openSpaces"]}


def _respond(rid: str, body: dict):
    s = deps.store
    sid, decision = body.get("shelterId"), body.get("decision")
    by = (body.get("by") or "operator")[:40]
    if decision not in ("accept", "full", "decline", "call"):
        raise HttpError(400, "decision must be accept, full, decline or call")
    if decision == "call":
        if not s.request_call(rid, sid, by):
            raise HttpError(409, "this request is no longer waiting on your shelter")
        return 200, _public(s.get_request(rid))
    if decision == "accept":
        before = s.accept(rid, sid, by)
        reply = "accept"
    else:
        before = s.decline(rid, sid, by, full=(decision == "full"))
        reply = "declined"
    if before is None:
        raise HttpError(409, "this request is no longer waiting on your shelter (it may have timed out)")
    if before.get("taskToken"):
        deps.orchestrator.reply(before["taskToken"], reply)
    return 200, _public(s.get_request(rid))


def _public(req: dict) -> dict:
    req = dict(req)
    for k in ("pk", "sk", "gsi1pk", "gsi1sk", "taskToken", "kind"):
        req.pop(k, None)
    return req


def http(method: str, path: str, raw_body: str | None):
    """-> (status, json string)"""
    try:
        body = json.loads(raw_body) if raw_body else {}
        status, out = route(method, path, body)
    except HttpError as e:
        status, out = e.status, {"error": e.msg}
    except json.JSONDecodeError:
        status, out = 400, {"error": "body must be JSON"}
    return status, json.dumps(out, default=str)
