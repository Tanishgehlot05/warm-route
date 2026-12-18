"""In-memory store for running Rain Basera on a laptop with nothing but Python.

Same methods and the same rules as store.Store (DynamoDB). Each operation that
DynamoDB does as a transaction runs here under one lock, so its condition is
checked and its writes applied together, or not at all. The tests run every
scenario against both stores to keep them in step.
"""
from __future__ import annotations

import copy
import threading
import time
import uuid

from rainbasera.states import ARRIVED, AWAITING, CONFIRMED, NEEDS_COORDINATOR, SEARCHING, now_iso


class MemoryStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._shelters: dict[str, dict] = {}   # META (+ latestReport)
        self._tonight: dict[str, dict] = {}    # TONIGHT
        self._requests: dict[str, dict] = {}

    # ---------- shelters and reports ----------
    def put_shelter(self, s: dict) -> None:
        with self._lock:
            self._shelters[s["id"]] = copy.deepcopy(s)

    def put_report(self, shelter_id, night, occupancy, capacity, source_key) -> bool:
        with self._lock:
            sh = self._shelters.get(shelter_id)
            if sh is None:
                return False
            cur = sh.get("latestReport")
            if cur and cur["date"] > night:
                return False
            sh["latestReport"] = {"date": night, "occupancy": occupancy,
                                  "capacity": capacity, "sourceKey": source_key}
            return True

    def set_open_spaces(self, shelter_id, spaces, by, demo=False) -> dict:
        with self._lock:
            t = self._tonight.setdefault(shelter_id, {"heldSpaces": 0, "confirmedSpaces": 0})
            t.update({"openSpaces": spaces, "updatedAt": now_iso(), "updatedBy": by, "demo": demo})
            return {"pk": f"SHELTER#{shelter_id}", "sk": "TONIGHT", **copy.deepcopy(t)}

    def list_shelters(self) -> list[dict]:
        with self._lock:
            out = []
            for sid, sh in self._shelters.items():
                s = {"id": sid, "openSpaces": None, "latestReport": None, **copy.deepcopy(sh)}
                t = self._tonight.get(sid)
                if t:
                    s.update({"openSpaces": t.get("openSpaces"), "heldSpaces": t.get("heldSpaces", 0),
                              "confirmedSpaces": t.get("confirmedSpaces", 0),
                              "tonightUpdatedAt": t.get("updatedAt"), "tonightDemo": t.get("demo", False)})
                out.append(s)
            return out

    # ---------- requests ----------
    def create_request(self, *, lat, lng, party, candidates, excluded, volunteer, landmark,
                       demo, timeout_seconds) -> dict:
        rid = uuid.uuid4().hex[:8].upper()
        t = now_iso()
        item = {
            "id": rid, "createdAt": t, "status": SEARCHING, "lat": lat, "lng": lng,
            "landmark": landmark, "party": party,
            "partySize": sum(int(party.get(k) or 0) for k in ("men", "women", "children")),
            "candidates": candidates, "excluded": excluded, "idx": 0, "volunteer": volunteer,
            "demo": demo, "timeoutSeconds": timeout_seconds,
            "history": [{"t": t, "event": f"Request created by {volunteer}"}],
        }
        with self._lock:
            self._requests[rid] = copy.deepcopy(item)
        return item

    def get_request(self, rid):
        with self._lock:
            r = self._requests.get(rid)
            return copy.deepcopy(r) if r else None

    def list_requests(self, limit=100):
        with self._lock:
            rs = sorted(self._requests.values(), key=lambda r: r["createdAt"], reverse=True)
            return copy.deepcopy(rs[:limit])

    def _event(self, req, text):
        req["history"].append({"t": now_iso(), "event": text})

    # ---------- the handoff ----------
    def try_hold(self, rid) -> dict:
        with self._lock:
            req = self._requests[rid]
            if req["status"] == AWAITING:
                return {"held": True, "exhausted": False, "shelterId": req["currentShelter"],
                        "shelterName": req.get("currentShelterName"), "partySize": req["partySize"]}
            if req["status"] != SEARCHING:
                return {"held": False, "exhausted": False, "status": req["status"]}
            n, cands, i = req["partySize"], req["candidates"], req["idx"]
            while i < len(cands):
                sid, name = cands[i]["shelterId"], cands[i]["name"]
                t = self._tonight.get(sid)
                if t and t.get("openSpaces") is not None and t["openSpaces"] >= n:
                    t["openSpaces"] -= n
                    t["heldSpaces"] += n
                    req.update({"status": AWAITING, "currentShelter": sid, "currentShelterName": name,
                                "idx": i, "heldAt": now_iso()})
                    req.pop("callRequested", None)
                    self._event(req, f"Held {n} space(s) at {name}; waiting for the operator")
                    return {"held": True, "exhausted": False, "shelterId": sid, "shelterName": name,
                            "partySize": n}
                self._event(req, f"No space to hold at {name}; trying the next shelter")
                i += 1
            req["idx"] = i
            self._event(req, "Every shortlisted shelter is full or declined")
            return {"held": False, "exhausted": True}

    def register_offer(self, rid, sid, token, timeout_seconds) -> None:
        with self._lock:
            req = self._requests[rid]
            if req["status"] != AWAITING or req.get("currentShelter") != sid:
                raise RuntimeError("request is no longer waiting on this shelter")
            req["taskToken"] = token
            req["offerExpiresAt"] = int(time.time()) + int(timeout_seconds)

    def _settle(self, rid, sid, new_status, event, shelter_change, req_change):
        with self._lock:
            req = self._requests.get(rid)
            if not req or req["status"] != AWAITING or req.get("currentShelter") != sid:
                return None
            before = copy.deepcopy(req)
            shelter_change(self._tonight[sid], req["partySize"])
            req["status"] = new_status
            req_change(req)
            req.pop("taskToken", None)
            req.pop("offerExpiresAt", None)
            self._event(req, event)
            return before

    def accept(self, rid, sid, by):
        def sh(t, n):
            t["heldSpaces"] -= n
            t["confirmedSpaces"] += n

        def rq(r):
            r["confirmedShelter"] = sid
            r["confirmedAt"] = now_iso()
        return self._settle(rid, sid, CONFIRMED, f"Operator ({by}) confirmed: go to this shelter", sh, rq)

    def decline(self, rid, sid, by, full):
        def sh(t, n):
            t["heldSpaces"] -= n
            t["openSpaces"] = 0 if full else t["openSpaces"] + n

        def rq(r):
            r["idx"] += 1
        event = (f"Operator ({by}) says the shelter is full; moving to the next shelter" if full
                 else f"Operator ({by}) cannot receive this group; moving to the next shelter")
        return self._settle(rid, sid, SEARCHING, event, sh, rq)

    def release_on_timeout(self, rid, sid) -> dict:
        def sh(t, n):
            t["heldSpaces"] -= n
            t["openSpaces"] += n

        def rq(r):
            r["idx"] += 1
        before = self._settle(rid, sid, SEARCHING,
                              "No answer from the operator in time; released the hold and moving on", sh, rq)
        if before is not None:
            return {"released": True, "confirmed": False}
        cur = self.get_request(rid)
        return {"released": False, "confirmed": cur["status"] in (CONFIRMED, ARRIVED)}

    def request_call(self, rid, sid, by) -> bool:
        with self._lock:
            req = self._requests.get(rid)
            if not req or req["status"] != AWAITING or req.get("currentShelter") != sid:
                return False
            req["callRequested"] = now_iso()
            self._event(req, f"Operator ({by}) asked the coordinator to call; hold kept")
            return True

    def escalate(self, rid) -> None:
        with self._lock:
            req = self._requests[rid]
            req["status"] = NEEDS_COORDINATOR
            self._event(req, "Handed to the coordinator: no shortlisted shelter could take this group")

    def mark_arrived(self, rid, by) -> bool:
        with self._lock:
            req = self._requests.get(rid)
            if not req or req["status"] != CONFIRMED:
                return False
            req["status"] = ARRIVED
            req["arrivedAt"] = now_iso()
            self._event(req, f"Arrival confirmed by {by}")
            return True

    def delete_requests(self) -> int:
        with self._lock:
            n = len(self._requests)
            self._requests.clear()
            return n
