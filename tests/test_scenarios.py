"""The twelve required scenarios, end to end through the API, plus timeouts and holds.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.helpers import PICKUP, Client, World, tiny_png  # noqa: E402
from warmroute import util  # noqa: E402

ONE_MAN = {"men": 1}


def shelter_point(w, sid):
    with w.app.db.read() as tx:
        s = tx.one("SELECT lat, lng FROM shelters WHERE id = ?", (sid,))
    return {"lat": s["lat"], "lng": s["lng"]}


def kinds(client):
    return [n["kind"] for n in client.ok("GET", "/api/notifications")["notifications"]]


class Base(unittest.TestCase):
    def setUp(self):
        util.clock.offset = timedelta(0)
        self.w = World()

    def tearDown(self):
        self.w.close()
        util.clock.offset = timedelta(0)

    def create(self, vol, **extra):
        body = {"pickup": PICKUP, "party": ONE_MAN, **extra}
        return vol.ok("POST", "/api/requests", body)


class S01RequestWithPhoto(Base):
    def test_gps_and_photo_reach_the_nearest_operator(self):
        vol = self.w.volunteer("Asha")
        st, up = vol.call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        self.assertEqual(st, 201, up)
        req = self.create(vol, photoId=up["photoId"], photoConsent=True, notes="Near the bus stop, has a blanket")
        self.assertEqual(req["status"], "OPERATOR_PENDING")
        self.assertEqual(req["pickup"]["source"], "gps")
        self.assertEqual(req["pickup"]["accuracy"], 12)
        self.assertEqual(req["destination"]["shelter"]["id"], "032")  # nearest by road with reported beds
        self.assertEqual(req["destination"]["attempt"]["routing"], "fake-routes")

        op = self.w.ops["032"]
        self.assertIn("operator_request", kinds(op))
        listed = op.ok("GET", "/api/requests?scope=shelter")["requests"]
        self.assertEqual([r["id"] for r in listed], [req["id"]])
        full = op.ok("GET", f"/api/requests/{req['id']}")
        self.assertEqual(full["pickup"]["lat"], PICKUP["lat"])
        self.assertEqual(full["createdBy"]["name"], "Asha")
        self.assertIn("phone", full["createdBy"])
        self.assertEqual(full["destination"]["availability"]["reportedFree"], 10)
        self.assertTrue(full["allowed"]["decide"])
        st, img = op.call("GET", f"/api/requests/{req['id']}/photo")
        self.assertEqual(st, 200)
        self.assertEqual(img.body, tiny_png())
        self.assertEqual(img.headers["Cache-Control"], "private, no-store")

        # nobody else sees the photo or the request
        self.assertEqual(self.w.ops["014"].call("GET", f"/api/requests/{req['id']}/photo")[0], 403)
        self.assertEqual(self.w.ops["014"].call("GET", f"/api/requests/{req['id']}")[0], 403)
        stranger = self.w.volunteer("Stranger")
        self.assertEqual(stranger.call("GET", f"/api/requests/{req['id']}/photo")[0], 403)
        self.assertEqual(Client(self.w.app).call("GET", f"/api/requests/{req['id']}/photo")[0], 401)

    def test_photo_rules(self):
        vol = self.w.volunteer()
        self.assertEqual(vol.call("POST", "/api/uploads", raw=b"GIF89a....", ctype="image/gif")[0], 415)
        self.assertEqual(vol.call("POST", "/api/uploads", raw=b"<svg></svg>", ctype="image/png")[0], 415)
        _, up = vol.call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        st, err = vol.call("POST", "/api/requests", {"pickup": PICKUP, "party": ONE_MAN, "photoId": up["photoId"]})
        self.assertEqual((st, err["error"]), (400, "photo_consent_required"))
        other = self.w.volunteer("Other")
        st, err = other.call("POST", "/api/requests", {"pickup": PICKUP, "party": ONE_MAN, "photoId": up["photoId"],
                                                        "photoConsent": True})
        self.assertEqual((st, err["error"]), (400, "bad_photo"))  # cannot attach someone else's upload


class S02RequestWithoutPhoto(Base):
    def test_no_photo(self):
        vol = self.w.volunteer()
        req = self.create(vol)
        self.assertIsNone(req["photo"])
        self.assertEqual(req["status"], "OPERATOR_PENDING")
        self.assertEqual(self.w.ops["032"].call("GET", f"/api/requests/{req['id']}/photo")[0], 404)
        self.assertIn("operator_request", kinds(self.w.ops["032"]))


class S03SelfTransport(Base):
    def test_self_transport_sends_no_helper_notifications(self):
        near = shelter_point(self.w, "014")
        helper = self.w.volunteer("Helper", opt_in=True, base=near)
        vol = self.w.volunteer()
        req = self.create(vol, transport="self")
        self.assertEqual(req["transportState"], "SELF")
        self.assertEqual(req["status"], "SHELTER_PENDING")
        self.assertNotIn("transport_offer", kinds(helper))
        with self.w.app.db.read() as tx:
            self.assertEqual(tx.one("SELECT COUNT(*) AS n FROM transport_offers")["n"], 0)


class S04TransportHelpers(Base):
    def test_only_opted_in_helpers_inside_the_radius_are_notified_and_one_is_assigned(self):
        inside = self.w.volunteer("Inside", opt_in=True, base={"lat": 28.6590, "lng": 77.2125})     # ~0.9 km
        far = self.w.volunteer("Far", opt_in=True, base={"lat": 28.7000, "lng": 77.2125})          # ~5.5 km
        not_opted = self.w.volunteer("NotOptedIn", opt_in=False, base={"lat": 28.6520, "lng": 77.2125})
        live = self.w.volunteer("Live", opt_in=True, base={"lat": 28.7500, "lng": 77.3000})        # base far away...
        live.ok("POST", "/api/me/location", {"lat": 28.6480, "lng": 77.2100, "accuracy": 20})  # ...but live nearby
        vol = self.w.volunteer("Creator")
        _, up = vol.call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        req = self.create(vol, photoId=up["photoId"], photoConsent=True, notes="Wearing a red shawl")
        out = vol.ok("POST", f"/api/requests/{req['id']}/transport", {"mode": "help"})
        self.assertEqual(out["status"], "TRANSPORT_REQUIRED")
        self.assertEqual(out["transport"]["radiusKm"], 3.0)

        self.assertIn("transport_offer", kinds(inside))
        self.assertIn("transport_offer", kinds(live))
        self.assertNotIn("transport_offer", kinds(far))
        self.assertNotIn("transport_offer", kinds(not_opted))

        # what a helper sees before accepting: no photo, no exact point, no names, no notes
        view = inside.ok("GET", f"/api/requests/{req['id']}")
        self.assertEqual(view["access"], "offer")
        blob = json.dumps(view)
        for leaked in ("photo", "pickup", "Creator", "red shawl", "notes", "phone"):
            self.assertNotIn(leaked, blob)
        self.assertEqual(inside.call("GET", f"/api/requests/{req['id']}/photo")[0], 403)
        note = [n for n in inside.ok("GET", "/api/notifications")["notifications"] if n["kind"] == "transport_offer"][0]
        self.assertNotIn("Creator", note["body"])

        claimed = inside.ok("POST", f"/api/requests/{req['id']}/transport/claim")
        self.assertEqual(claimed["access"], "full")
        self.assertEqual(claimed["transportState"], "ASSIGNED")
        self.assertEqual(claimed["transport"]["driver"]["name"], "Inside")
        self.assertEqual(inside.call("GET", f"/api/requests/{req['id']}/photo")[0], 200)  # accepted driver may see it
        self.assertIn("transport_assigned", kinds(vol))
        self.assertIn("transport_assigned", kinds(self.w.ops["032"]))
        self.assertIn("transport_closed", kinds(live))
        st, err = live.call("POST", f"/api/requests/{req['id']}/transport/claim")
        self.assertEqual((st, err["error"]), (409, "already_assigned"))
        self.assertEqual(live.call("GET", f"/api/requests/{req['id']}/photo")[0], 403)

    def test_nobody_in_range_keeps_request_open(self):
        vol = self.w.volunteer()
        req = self.create(vol)
        out = vol.ok("POST", f"/api/requests/{req['id']}/transport", {"mode": "help"})
        self.assertEqual(out["status"], "TRANSPORT_REQUIRED")
        self.assertEqual(out["phase"], "OPEN")
        self.assertIn("transport_none", kinds(vol))
        far = self.w.volunteer("Far", opt_in=True, base={"lat": 28.7000, "lng": 77.2125})
        res = vol.ok("POST", f"/api/requests/{req['id']}/transport/rebroadcast", {"radiusKm": 8})
        self.assertEqual(res["notified"], 1)
        self.assertIn("transport_offer", kinds(far))


class S05OperatorAccepts(Base):
    def test_accept_confirms_destination_and_route(self):
        vol = self.w.volunteer()
        req = self.create(vol, transport="self")
        self.assertIsNotNone(req["route"])  # route to the shelter being asked is drawn already
        out = self.w.ops["032"].ok("POST", f"/api/requests/{req['id']}/decision", {"decision": "accept"})
        self.assertEqual(out["status"], "SHELTER_ACCEPTED")
        self.assertTrue(out["destination"]["confirmed"])
        mine = vol.ok("GET", f"/api/requests/{req['id']}")
        self.assertEqual(mine["route"]["shelterId"], "032")
        self.assertEqual(mine["route"]["provider"], "fake-routes")
        self.assertEqual(mine["route"]["originKind"], "pickup")
        self.assertTrue(mine["route"]["polyline"])
        self.assertTrue(mine["allowed"]["start"])
        self.assertIn("shelter_accepted", kinds(vol))
        with self.w.app.db.read() as tx:
            n = tx.one("SELECT pending, admitted FROM shelter_nights WHERE shelter_id = '032'")
        self.assertEqual((n["pending"], n["admitted"]), (0, 1))


class S06RejectBeforeTransport(Base):
    def test_reject_needs_reason_and_finds_alternative(self):
        vol = self.w.volunteer()
        req = self.create(vol)
        op = self.w.ops["032"]
        st, err = op.call("POST", f"/api/requests/{req['id']}/decision", {"decision": "reject"})
        self.assertEqual((st, err["error"]), (400, "reason_required"))
        st, err = op.call("POST", f"/api/requests/{req['id']}/decision", {"decision": "reject", "reason": "other"})
        self.assertEqual((st, err["error"]), (400, "note_required"))
        op.ok("POST", f"/api/requests/{req['id']}/decision", {"decision": "reject", "reason": "no_beds"})
        now = vol.ok("GET", f"/api/requests/{req['id']}")
        self.assertEqual(now["destination"]["shelter"]["id"], "014")
        self.assertEqual(now["status"], "REROUTING")
        self.assertEqual(now["attempts"][0]["decision"], "rejected")
        self.assertEqual(now["attempts"][0]["reasonText"], "No available beds")
        self.assertIn("shelter_rejected", kinds(vol))
        self.assertIn("operator_request", kinds(self.w.ops["014"]))
        # the rejecting operator keeps only a record of its own decision
        past = op.ok("GET", f"/api/requests/{req['id']}")
        self.assertEqual(past["access"], "past")
        self.assertNotIn("pickup", past)
        self.assertEqual(op.call("GET", f"/api/requests/{req['id']}/photo")[0], 403)
        with self.w.app.db.read() as tx:
            n = {r["shelter_id"]: r["pending"] for r in tx.all("SELECT * FROM shelter_nights")}
        self.assertEqual(n, {"032": 0, "014": 1})  # hold moved with the request


class S07RejectInTransit(Base):
    def _moving_request(self, accept_first: bool):
        vol = self.w.volunteer()
        req = self.create(vol, transport="self")
        rid = req["id"]
        if accept_first:
            self.w.ops["032"].ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        vol.ok("POST", f"/api/requests/{rid}/start")
        near_028 = shelter_point(self.w, "028")
        here = {"lat": near_028["lat"] + 0.0008, "lng": near_028["lng"] + 0.0008, "accuracy": 8}
        vol.ok("POST", f"/api/requests/{rid}/location", here)
        return vol, rid, here

    def test_rejection_while_moving_reroutes_from_latest_gps(self):
        vol, rid, here = self._moving_request(accept_first=False)
        self.w.ops["032"].ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "temporarily_unavailable"})
        r = vol.ok("GET", f"/api/requests/{rid}")
        self.assertEqual(r["phase"], "IN_TRANSIT")
        self.assertEqual(r["destination"]["shelter"]["id"], "028")  # nearest to the driver, not to the pickup
        self.assertEqual(r["destination"]["attempt"]["originKind"], "driver")
        origin, _ = self.w.router.matrix_calls[-1]
        self.assertAlmostEqual(origin[0], here["lat"], places=4)
        self.assertEqual(r["route"]["originKind"], "driver")
        self.assertNotEqual(r["route"]["shelterId"], "032")
        self.assertEqual(r["status"], "REROUTING")

    def test_withdrawal_after_acceptance_reroutes_and_new_acceptance_replaces_destination(self):
        vol, rid, here = self._moving_request(accept_first=True)
        self.w.ops["032"].ok("POST", f"/api/requests/{rid}/withdraw", {"reason": "no_beds"})
        r = vol.ok("GET", f"/api/requests/{rid}")
        self.assertEqual(r["destination"]["shelter"]["id"], "028")
        self.assertFalse(r["allowed"]["arrive"])  # cannot arrive at an unconfirmed shelter
        moved = {"lat": here["lat"] - 0.0003, "lng": here["lng"] - 0.0003, "accuracy": 6}
        vol.ok("POST", f"/api/requests/{rid}/location", moved)
        self.w.ops["028"].ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        r = vol.ok("GET", f"/api/requests/{rid}")
        self.assertEqual(r["status"], "IN_TRANSIT")
        self.assertTrue(r["destination"]["confirmed"])
        self.assertEqual(r["route"]["shelterId"], "028")
        self.assertAlmostEqual(r["route"]["origin"]["lat"], moved["lat"], places=4)  # recalculated from current GPS
        with self.w.app.db.read() as tx:
            n = {x["shelter_id"]: (x["pending"], x["admitted"]) for x in tx.all("SELECT * FROM shelter_nights")}
        self.assertEqual(n["032"], (0, 0))
        self.assertEqual(n["028"], (0, 1))


class S08RepeatedRejections(Base):
    def test_never_repeats_a_shelter_and_escalates_when_none_left(self):
        vol = self.w.volunteer()
        rid = self.create(vol)["id"]
        asked = []
        for _ in range(10):
            r = vol.ok("GET", f"/api/requests/{rid}")
            if r["shelterState"] != "PENDING":
                break
            sid = r["destination"]["shelter"]["id"]
            asked.append(sid)
            self.w.ops[sid].ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "no_beds"})
        self.assertEqual(asked, ["032", "014", "028", "030"])  # 013 was full in the report: never asked
        self.assertEqual(len(set(asked)), len(asked))
        r = vol.ok("GET", f"/api/requests/{rid}")
        self.assertEqual(r["status"], "ESCALATED")
        self.assertEqual(r["phase"], "OPEN")  # still active
        self.assertIn("escalated", kinds(self.w.admin))
        self.assertIn("escalated", kinds(vol))
        st, err = self.w.admin.call("POST", f"/api/requests/{rid}/retry", {"shelterId": "032"})
        self.assertEqual((st, err["error"]), (400, "already_declined"))
        st, err = vol.call("POST", f"/api/requests/{rid}/start")
        self.assertEqual((st, err["error"]), (403, "forbidden"))  # transport not decided; nobody can start

    def test_admin_can_widen_after_escalation(self):
        vol = self.w.volunteer()
        rid = self.create(vol)["id"]
        for sid in ("032", "014", "028", "030"):
            self.w.ops[sid].ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "no_beds"})
        far = self.w.operator("011", "9000000999")  # Fatehpuri, a newly onboarded shelter
        out = self.w.admin.ok("POST", f"/api/requests/{rid}/retry", {})
        self.assertEqual(out["destination"]["shelter"]["id"], "011")
        self.assertIn("operator_request", kinds(far))


class S09GpsDenied(Base):
    def test_manual_location(self):
        vol = self.w.volunteer()
        manual = {"lat": 28.6512, "lng": 77.2130, "source": "manual"}
        req = vol.ok("POST", "/api/requests", {"pickup": manual, "party": {"women": 1, "children": 2}})
        self.assertEqual(req["pickup"]["source"], "manual")
        self.assertIsNone(req["pickup"]["accuracy"])
        self.assertIn("location by manual", req["events"][0]["message"])
        self.assertEqual(req["status"], "OPERATOR_PENDING")
        for bad, code in (({}, "bad_location"), ({"lat": 19.07, "lng": 72.87}, "outside_delhi"),
                          ({"lat": "x", "lng": 77.2}, "bad_location")):
            st, err = vol.call("POST", "/api/requests", {"pickup": bad, "party": ONE_MAN})
            self.assertEqual((st, err["error"]), (400, code))


class S10SourceDown(Base):
    def test_failed_refresh_marks_everything_unverified(self):
        self.w.dusib_down = True
        res = self.w.refresh()
        self.assertFalse(res["ok"])
        sh = Client(self.w.app).ok("GET", "/api/shelters")
        self.assertTrue(sh["source"]["stale"])
        self.assertIn("last refresh failed", sh["source"]["staleReason"])
        for s in sh["shelters"]:
            self.assertEqual(s["availability"]["status"], "unknown")
            self.assertIsNone(s["availability"]["reportedFree"])
        summary = Client(self.w.app).ok("GET", "/api/public/summary")
        self.assertIsNone(summary["reportedFreeBeds"])
        self.assertEqual(summary["sheltersWithFreeBeds"], 0)
        vol = self.w.volunteer()
        req = self.create(vol)
        self.assertEqual(req["destination"]["availability"]["status"], "unknown")
        self.assertIsNone(req["destination"]["attempt"]["reportedFreeAtAsk"])
        self.assertIn("Availability unverified", [e for e in req["events"] if e["type"] == "shelter_asked"][0]["message"])
        self.assertIn("operator_request", kinds(self.w.ops["032"]))  # the operator decides
        self.w.dusib_down = False
        self.assertTrue(self.w.refresh()["ok"])
        self.assertFalse(Client(self.w.app).ok("GET", "/api/shelters")["source"]["stale"])

    def test_old_success_becomes_stale(self):
        util.clock.advance(7 * 3600)
        sh = Client(self.w.app).ok("GET", "/api/shelters")
        self.assertTrue(sh["source"]["stale"])
        self.assertIn("over 6 hours", sh["source"]["staleReason"])

    def test_old_report_night_is_stale(self):
        self.w.rows = {k: (n, c, a, [v[0], None, None, None]) for k, (n, c, a, v) in self.w.rows.items()}
        self.w.refresh()
        src = Client(self.w.app).ok("GET", "/api/shelters")["source"]
        self.assertTrue(src["stale"])
        self.assertIn("newest DUSIB count", src["staleReason"])


class S11SimultaneousClaims(Base):
    def test_only_one_claim_wins(self):
        helpers = [self.w.volunteer(f"H{i}", opt_in=True, base={"lat": 28.652 + i * 0.001, "lng": 77.212}) for i in range(6)]
        vol = self.w.volunteer()
        rid = self.create(vol)["id"]
        vol.ok("POST", f"/api/requests/{rid}/transport", {"mode": "help"})
        barrier = threading.Barrier(len(helpers))
        results = []

        def go(h):
            barrier.wait()
            results.append(h.call("POST", f"/api/requests/{rid}/transport/claim"))
        threads = [threading.Thread(target=go, args=(h,)) for h in helpers]
        [t.start() for t in threads]
        [t.join() for t in threads]
        codes = sorted(st for st, _ in results)
        self.assertEqual(codes, [200] + [409] * (len(helpers) - 1))
        self.assertTrue(all(b["error"] in ("already_assigned", "changed_meanwhile") for st, b in results if st == 409))
        r = vol.ok("GET", f"/api/requests/{rid}")
        self.assertEqual(r["transportState"], "ASSIGNED")
        with self.w.app.db.read() as tx:
            outcomes = [x["outcome"] for x in tx.all("SELECT outcome FROM transport_offers WHERE request_id = ?", (rid,))]
        self.assertEqual(outcomes.count("accepted"), 1)
        self.assertEqual(outcomes.count("fulfilled"), len(helpers) - 1)


class S12ArrivalAndHandover(Base):
    def test_complete_and_tracking_stops(self):
        driver = self.w.volunteer("Driver", opt_in=True, base={"lat": 28.6520, "lng": 77.2130})
        vol = self.w.volunteer()
        rid = self.create(vol)["id"]
        vol.ok("POST", f"/api/requests/{rid}/transport", {"mode": "help"})
        driver.ok("POST", f"/api/requests/{rid}/transport/claim")
        op = self.w.ops["032"]
        op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.assertEqual(vol.ok("GET", f"/api/requests/{rid}")["status"], "TRANSPORT_ASSIGNED")
        st, err = vol.call("POST", f"/api/requests/{rid}/start")
        self.assertEqual(st, 403)  # only the assigned driver starts the trip
        driver.ok("POST", f"/api/requests/{rid}/start")
        dest = shelter_point(self.w, "032")
        driver.ok("POST", f"/api/requests/{rid}/location", {**dest, "accuracy": 5})
        seen = op.ok("GET", f"/api/requests/{rid}")
        self.assertAlmostEqual(seen["tracker"]["lat"], dest["lat"], places=4)  # operator watches the driver
        out = driver.ok("POST", f"/api/requests/{rid}/arrived")
        self.assertEqual(out["status"], "ARRIVED")
        self.assertFalse(out["allowed"]["shareLocation"])
        st, err = driver.call("POST", f"/api/requests/{rid}/location", {**dest, "accuracy": 5})
        self.assertEqual((st, err["error"]), (409, "tracking_stopped"))
        self.assertEqual(vol.call("POST", f"/api/requests/{rid}/complete")[0], 403)
        done = op.ok("POST", f"/api/requests/{rid}/complete")
        self.assertEqual(done["status"], "COMPLETED")
        self.assertIsNotNone(done["closedAt"])
        self.assertIn("completed", kinds(vol))
        self.assertIn("completed", kinds(driver))
        st, err = driver.call("POST", f"/api/requests/{rid}/location", {**dest, "accuracy": 5})
        self.assertEqual((st, err["error"]), (409, "tracking_stopped"))
        summary = Client(self.w.app).ok("GET", "/api/public/summary")
        self.assertEqual(summary["rescuesCompleted"], 1)


class OperatorTimeoutAndHolds(Base):
    def test_unanswered_request_moves_on(self):
        vol = self.w.volunteer()
        rid = self.create(vol)["id"]
        util.clock.advance(301)
        self.w.app.tick()
        r = vol.ok("GET", f"/api/requests/{rid}")
        self.assertEqual(r["destination"]["shelter"]["id"], "014")
        self.assertEqual(r["attempts"][0]["decision"], "timeout")
        self.assertIn("offer_expired", kinds(self.w.ops["032"]))
        st, err = self.w.ops["032"].call("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.assertEqual((st, err["error"]), (409, "not_pending"))

    def test_party_larger_than_reported_free_beds_skips_shelter(self):
        vol = self.w.volunteer()
        r = vol.ok("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 12}})
        self.assertEqual(r["destination"]["shelter"]["id"], "028")  # 032 and 014 report only 10 free

    def test_holds_count_against_estimated_free_beds(self):
        vols = [self.w.volunteer(f"V{i}") for i in range(3)]
        dests = [v.ok("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 4}})["destination"]["shelter"]["id"]
                 for v in vols]
        self.assertEqual(dests, ["032", "032", "014"])  # 10 free: 4 + 4 held, the third group of 4 does not fit
        sh = {s["id"]: s for s in Client(self.w.app).ok("GET", "/api/shelters")["shelters"]}
        self.assertEqual(sh["032"]["availability"]["reportedFree"], 10)
        self.assertEqual(sh["032"]["availability"]["estimatedFree"], 2)

    def test_cancel_releases_hold_and_closes_offers(self):
        helper = self.w.volunteer("Helper", opt_in=True, base={"lat": 28.652, "lng": 77.212})
        vol = self.w.volunteer()
        rid = self.create(vol)["id"]
        vol.ok("POST", f"/api/requests/{rid}/transport", {"mode": "help"})
        st, err = vol.call("POST", f"/api/requests/{rid}/cancel", {})
        self.assertEqual((st, err["error"]), (400, "reason_required"))
        out = vol.ok("POST", f"/api/requests/{rid}/cancel", {"reason": "person_left"})
        self.assertEqual(out["status"], "CANCELLED")
        self.assertIn("cancelled", kinds(self.w.ops["032"]))
        self.assertIn("transport_closed", kinds(helper))
        with self.w.app.db.read() as tx:
            self.assertEqual(tx.one("SELECT pending FROM shelter_nights WHERE shelter_id = '032'")["pending"], 0)


if __name__ == "__main__":
    unittest.main()
