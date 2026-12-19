"""Every action of each profile, allowed and refused: Helper (with and without rides) and Shelter operator.

The scenario tests follow whole rescues; these go action by action and check three things each time:
what a profile may do, what it is refused (with a clear 4xx, never a 5xx), and that a refused
action leaves the rescue exactly as it was.

Run:  python -m unittest tests.test_roles -v
"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.helpers import PICKUP, Client, World  # noqa: E402
from warmroute import util  # noqa: E402

NEAR = {"lat": 28.6520, "lng": 77.2130}        # ~150 m from the pickup
FAR = {"lat": 28.7000, "lng": 77.2125}         # ~5.5 km away


def point(w, sid):
    with w.app.db.read() as tx:
        s = tx.one("SELECT lat, lng FROM shelters WHERE id = ?", (sid,))
    return {"lat": s["lat"], "lng": s["lng"], "accuracy": 5}


def kinds(c):
    return [n["kind"] for n in c.ok("GET", "/api/notifications")["notifications"]]


class Base(unittest.TestCase):
    def setUp(self):
        util.clock.offset = timedelta(0)
        self.w = World()
        self.helper = self.w.helper("Asha")
        self.op = self.w.ops["032"]          # the nearest shelter is asked first
        self.other_op = self.w.ops["014"]

    def tearDown(self):
        self.w.close()
        util.clock.offset = timedelta(0)

    def new(self, transport=None, party=None, by=None):
        body = {"pickup": PICKUP, "party": party or {"men": 1}}
        if transport:
            body["transport"] = transport
        return (by or self.helper).ok("POST", "/api/requests", body)["id"]

    def driver(self, name="Rahul", base=NEAR):
        return self.w.helper(name, opt_in=True, base=base)

    def state(self, rid):
        with self.w.app.db.read() as tx:
            r = tx.one("SELECT status, phase, shelter_state, transport_state, transport_user_id, current_shelter_id "
                       "FROM requests WHERE id = ?", (rid,))
        return dict(r) if r else None

    def refused(self, client, method, path, body=None, status=None, error=None):
        """The call fails cleanly and changes nothing."""
        rid = path.split("/")[3].split("?")[0] if path.startswith("/api/requests/") else None
        before = self.state(rid) if rid else None
        if before is None:
            rid = None
        st, out = client.call(method, path, body if body is not None else ({} if method != "GET" else None))
        self.assertTrue(400 <= st < 500, f"{method} {path} should be refused, got {st} {out}")
        if status:
            self.assertEqual(st, status, out)
        if error:
            self.assertEqual(out.get("error"), error, out)
        if rid:
            self.assertEqual(self.state(rid), before, f"{method} {path} changed the rescue although refused")
        return out

    def driven(self):
        """Helper asks for a driver, the operator accepts, the driver claims: ready to start."""
        d = self.driver()
        rid = self.new(transport="help")
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        d.ok("POST", f"/api/requests/{rid}/transport/claim")
        return d, rid


# ====================================================================== Helper
class Helper(Base):
    def test_report_validation(self):
        bad = [
            {"pickup": PICKUP, "party": {"men": 0}},                                   # nobody
            {"pickup": PICKUP, "party": {"men": -1}},
            {"pickup": PICKUP, "party": {"men": 500}},                                 # absurd group
            {"pickup": {"lat": 19.07, "lng": 72.87, "accuracy": 10, "source": "gps"}, "party": {"men": 1}},  # Mumbai
            {"pickup": {"lat": "x", "lng": 77.2}, "party": {"men": 1}},
            {"party": {"men": 1}},                                                      # no location
            {"pickup": PICKUP, "party": {"men": 1}, "transport": "teleport"},
            {"pickup": PICKUP, "party": {"men": 1}, "notes": "x" * 5000},
        ]
        for body in bad:
            st, out = self.helper.call("POST", "/api/requests", body)
            self.assertTrue(400 <= st < 500, f"{body} -> {st} {out}")
        self.assertEqual(self.helper.ok("GET", "/api/requests")["requests"], [])

    def test_each_transport_choice(self):
        for choice, state in (("self", "SELF"), ("help", "REQUIRED"), (None, "UNDECIDED")):
            rid = self.new(transport=choice)
            self.assertEqual(self.state(rid)["transport_state"], state, choice)

    def test_decide_later_then_switch_between_self_and_drivers(self):
        d = self.driver()
        rid = self.new()
        r = self.helper.ok("GET", f"/api/requests/{rid}")
        self.assertTrue(r["allowed"]["transportSelf"] and r["allowed"]["transportHelp"])
        self.helper.ok("POST", f"/api/requests/{rid}/transport", {"mode": "help"})
        self.assertIn("transport_offer", kinds(d))
        self.helper.ok("POST", f"/api/requests/{rid}/transport", {"mode": "self"})   # changed their mind
        self.assertEqual(self.state(rid)["transport_state"], "SELF")
        self.assertIn("transport_closed", kinds(d))
        self.refused(d, "POST", f"/api/requests/{rid}/transport/claim")              # the offer is closed
        self.helper.ok("POST", f"/api/requests/{rid}/transport", {"mode": "help"})   # and back again
        self.assertEqual(kinds(d).count("transport_offer"), 2, "the driver is asked again")
        self.helper.ok("POST", f"/api/requests/{rid}/transport", {"mode": "self"})
        self.refused(self.helper, "POST", f"/api/requests/{rid}/transport", {"mode": "fly"})

    def test_cannot_change_transport_once_a_driver_accepted(self):
        d, rid = self.driven()
        self.refused(self.helper, "POST", f"/api/requests/{rid}/transport", {"mode": "self"})
        self.assertEqual(self.state(rid)["transport_user_id"] is not None, True)

    def test_ask_more_drivers_with_a_wider_radius(self):
        far = self.driver("Far", base=FAR)
        rid = self.new(transport="help")
        self.assertNotIn("transport_offer", kinds(far))
        out = self.helper.ok("POST", f"/api/requests/{rid}/transport/rebroadcast", {"radiusKm": 8})
        self.assertGreaterEqual(out["notified"], 1)
        self.assertIn("transport_offer", kinds(far))
        self.refused(self.helper, "POST", f"/api/requests/{rid}/transport/rebroadcast", {"radiusKm": 500})

    def test_helper_takes_them_all_the_way(self):
        rid = self.new(transport="self")
        r = self.helper.ok("GET", f"/api/requests/{rid}")
        self.assertTrue(r["allowed"]["start"] and r["allowed"]["directions"])
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.helper.ok("POST", f"/api/requests/{rid}/start")
        self.helper.ok("POST", f"/api/requests/{rid}/location", point(self.w, "032"))
        self.assertEqual(self.helper.ok("POST", f"/api/requests/{rid}/arrived")["status"], "ARRIVED")
        self.refused(self.helper, "POST", f"/api/requests/{rid}/complete")             # only the shelter confirms
        self.assertEqual(self.op.ok("POST", f"/api/requests/{rid}/complete")["status"], "COMPLETED")

    def test_cannot_arrive_before_the_shelter_says_yes(self):
        rid = self.new(transport="self")
        self.helper.ok("POST", f"/api/requests/{rid}/start")                          # may set off early
        r = self.helper.ok("GET", f"/api/requests/{rid}")
        self.assertFalse(r["allowed"]["arrive"])
        self.refused(self.helper, "POST", f"/api/requests/{rid}/arrived")
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.assertEqual(self.helper.ok("POST", f"/api/requests/{rid}/arrived")["status"], "ARRIVED")

    def test_cancel_needs_a_known_reason_and_tells_everyone(self):
        d, rid = self.driven()
        self.refused(self.helper, "POST", f"/api/requests/{rid}/cancel", {}, error="reason_required")
        self.refused(self.helper, "POST", f"/api/requests/{rid}/cancel", {"reason": "bored"})
        out = self.helper.ok("POST", f"/api/requests/{rid}/cancel", {"reason": "person_declined"})
        self.assertEqual(out["status"], "CANCELLED")
        self.assertIn("cancelled", kinds(self.op))
        self.assertTrue({"cancelled", "transport_closed"} & set(kinds(d)), kinds(d))
        for path in ("cancel", "start", "transport/release"):
            self.refused(self.helper if path == "cancel" else d, "POST", f"/api/requests/{rid}/{path}",
                         {"reason": "other"})
        self.refused(self.op, "POST", f"/api/requests/{rid}/decision", {"decision": "accept"})

    def test_cannot_cancel_after_handover(self):
        rid = self.new(transport="self")
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.helper.ok("POST", f"/api/requests/{rid}/start")
        self.helper.ok("POST", f"/api/requests/{rid}/arrived")
        self.op.ok("POST", f"/api/requests/{rid}/complete")
        self.refused(self.helper, "POST", f"/api/requests/{rid}/cancel", {"reason": "other"})

    def test_operator_only_actions_are_refused(self):
        rid = self.new()
        self.refused(self.helper, "POST", f"/api/requests/{rid}/decision", {"decision": "accept"}, status=403)
        self.refused(self.helper, "POST", f"/api/requests/{rid}/withdraw", {"reason": "no_beds"}, status=403)
        self.refused(self.helper, "GET", "/api/operator/shelter", status=403)
        self.refused(self.helper, "GET", "/api/admin/users", status=403)
        self.refused(self.helper, "POST", f"/api/requests/{rid}/retry", {}, status=403)

    def test_another_helper_cannot_see_or_touch_the_rescue(self):
        stranger = self.w.helper("Stranger")
        rid = self.new()
        self.refused(stranger, "GET", f"/api/requests/{rid}")
        self.refused(stranger, "GET", f"/api/requests/{rid}/photo")
        self.refused(stranger, "POST", f"/api/requests/{rid}/cancel", {"reason": "other"})
        self.refused(stranger, "POST", f"/api/requests/{rid}/transport", {"mode": "help"})
        self.refused(stranger, "POST", f"/api/requests/{rid}/start")
        self.assertEqual(stranger.ok("GET", "/api/requests")["requests"], [])

    def test_my_reports_lists_only_mine(self):
        mine = self.new()
        other = self.new(by=self.w.helper("Someone else"))
        ids = [r["id"] for r in self.helper.ok("GET", "/api/requests")["requests"]]
        self.assertIn(mine, ids)
        self.assertNotIn(other, ids)

    def test_helper_follows_each_stage(self):
        d = self.driver()
        rid = self.new(transport="help")
        seen = [self.helper.ok("GET", f"/api/requests/{rid}")["status"]]
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        seen.append(self.helper.ok("GET", f"/api/requests/{rid}")["status"])
        d.ok("POST", f"/api/requests/{rid}/transport/claim")
        seen.append(self.helper.ok("GET", f"/api/requests/{rid}")["status"])
        d.ok("POST", f"/api/requests/{rid}/start")
        seen.append(self.helper.ok("GET", f"/api/requests/{rid}")["status"])
        d.ok("POST", f"/api/requests/{rid}/arrived")
        seen.append(self.helper.ok("GET", f"/api/requests/{rid}")["status"])
        self.op.ok("POST", f"/api/requests/{rid}/complete")
        seen.append(self.helper.ok("GET", f"/api/requests/{rid}")["status"])
        self.assertEqual(seen[-3:], ["IN_TRANSIT", "ARRIVED", "COMPLETED"])
        self.assertEqual(seen[2], "TRANSPORT_ASSIGNED")
        for k in ("shelter_accepted", "transport_assigned", "completed"):
            self.assertIn(k, kinds(self.helper))


# ====================================================================== Helper who offered rides (the driver)
class RideGiver(Base):
    def test_only_opted_in_helpers_hear_about_rides(self):
        plain = self.w.helper("Not driving", opt_in=False, base=NEAR)
        d = self.driver()
        rid = self.new(transport="help")
        self.assertNotIn("transport_offer", kinds(plain))
        self.refused(plain, "POST", f"/api/requests/{rid}/transport/claim")
        self.assertIn("transport_offer", kinds(d))

    def test_turning_driving_off_and_on(self):
        d = self.driver()
        d.ok("PATCH", "/api/me", {"transportOptIn": False})
        rid = self.new(transport="help")
        self.assertNotIn("transport_offer", kinds(d))
        d.ok("PATCH", "/api/me", {"transportOptIn": True})
        self.helper.ok("POST", f"/api/requests/{rid}/transport/rebroadcast", {"radiusKm": 5})
        self.assertIn("transport_offer", kinds(d))

    def test_offer_hides_details_until_claimed(self):
        d = self.driver()
        rid = self.new(transport="help")
        r = d.ok("GET", f"/api/requests/{rid}")
        self.assertEqual(r["access"], "offer")
        self.assertNotIn("pickup", r)
        self.assertTrue(r["allowed"]["claim"])
        for path in ("start", "arrived", "reroute"):
            self.refused(d, "POST", f"/api/requests/{rid}/{path}")
        self.refused(d, "GET", f"/api/requests/{rid}/directions?mode=car")
        r = d.ok("POST", f"/api/requests/{rid}/transport/claim")
        self.assertEqual(r["access"], "full")
        self.assertIn("pickup", r)

    def test_claim_twice_and_second_driver(self):
        d, rid = self.driven()
        self.refused(d, "POST", f"/api/requests/{rid}/transport/claim")
        late = self.driver("Late")
        self.refused(late, "POST", f"/api/requests/{rid}/transport/claim")

    def test_first_claim_wins_and_the_next_gets_409(self):
        a, b = self.driver("First"), self.driver("Second")
        rid = self.new(transport="help")
        a.ok("POST", f"/api/requests/{rid}/transport/claim")
        st, out = b.call("POST", f"/api/requests/{rid}/transport/claim")
        self.assertEqual((st, out["error"]), (409, "already_assigned"))
        self.assertIn("Another helper accepted first", out["message"])
        self.assertEqual(self.state(rid)["transport_user_id"], a.ok("GET", "/api/me")["id"])

    def test_the_reporter_is_never_alerted_about_their_own_request(self):
        reporter = self.driver("Reporter who drives", base=NEAR)
        other = self.driver("Nearby", base=NEAR)
        rid = self.new(transport="help", by=reporter)
        self.assertNotIn("transport_offer", kinds(reporter))
        self.assertEqual(reporter.ok("GET", "/api/requests?scope=offers")["requests"], [])
        self.assertIn("transport_offer", kinds(other))
        st, out = reporter.call("POST", f"/api/requests/{rid}/transport/claim")
        self.assertEqual((st, out["error"]), (400, "own_request"))
        self.assertEqual(reporter.ok("POST", f"/api/requests/{rid}/transport", {"mode": "self"})["transportState"], "SELF")

    def test_ride_alert_has_no_photo_name_or_exact_spot(self):
        d = self.driver()
        rid = self.new(transport="help")
        note = [n for n in d.ok("GET", "/api/notifications")["notifications"] if n["kind"] == "transport_offer"][0]
        self.assertNotIn("Asha", note["title"] + note["body"])
        self.assertIn("helper needs help", note["body"])
        r = d.ok("GET", f"/api/requests/{rid}")
        for k in ("pickup", "photo", "notes", "createdBy"):
            self.assertNotIn(k, r)
        far = self.driver("Far away", base=FAR)
        self.assertNotIn("transport_offer", kinds(far))

    def test_release_puts_the_ride_back_and_others_can_take_it(self):
        d1 = self.driver("First")
        d2 = self.driver("Second")
        rid = self.new(transport="help")
        d1.ok("POST", f"/api/requests/{rid}/transport/claim")
        self.refused(d2, "POST", f"/api/requests/{rid}/transport/claim")
        self.assertIn("transport_closed", kinds(d2))                             # "another volunteer is driving"
        out = d1.ok("POST", f"/api/requests/{rid}/transport/release")
        self.assertIn("transport_released", kinds(self.helper))
        self.assertEqual(kinds(d2).count("transport_offer"), 2, "the other driver hears the ride is open again")
        self.refused(d1, "POST", f"/api/requests/{rid}/transport/claim")         # the one who dropped out is not re-asked
        self.assertEqual(self.state(rid)["transport_state"], "REQUIRED")
        self.assertIsNone(self.state(rid)["transport_user_id"])
        self.assertNotEqual(out.get("access"), "full")                          # the details are hidden again
        d2.ok("POST", f"/api/requests/{rid}/transport/claim")
        self.assertEqual(self.state(rid)["transport_state"], "ASSIGNED")

    def test_cannot_release_once_driving(self):
        d, rid = self.driven()
        d.ok("POST", f"/api/requests/{rid}/start")
        self.refused(d, "POST", f"/api/requests/{rid}/transport/release")

    def test_order_of_the_trip(self):
        d, rid = self.driven()
        self.refused(d, "POST", f"/api/requests/{rid}/arrived")                  # not started yet
        r = d.ok("GET", f"/api/requests/{rid}/directions?mode=bike")
        self.assertEqual(r["to"], "pickup")
        d.ok("POST", f"/api/requests/{rid}/start")
        self.refused(d, "POST", f"/api/requests/{rid}/start")                    # twice
        r = d.ok("GET", f"/api/requests/{rid}/directions?mode=car")
        self.assertEqual(r["to"], "shelter")
        d.ok("POST", f"/api/requests/{rid}/arrived")
        self.refused(d, "POST", f"/api/requests/{rid}/arrived")
        self.refused(d, "GET", f"/api/requests/{rid}/directions?mode=car")       # trip over
        self.refused(d, "POST", f"/api/requests/{rid}/complete")                 # shelter confirms, not the driver

    def test_every_travel_mode_and_a_bad_one(self):
        d, rid = self.driven()
        for m in ("bike", "car", "bus", "walk"):
            self.assertEqual(d.ok("GET", f"/api/requests/{rid}/directions?mode={m}")["mode"], m)
        self.refused(d, "GET", f"/api/requests/{rid}/directions?mode=rocket", status=400)

    def test_location_sharing_rules(self):
        d, rid = self.driven()
        d.ok("POST", f"/api/requests/{rid}/start")
        d.ok("POST", f"/api/requests/{rid}/location", {**NEAR, "accuracy": 10})
        st, _ = d.call("POST", f"/api/requests/{rid}/location", {"lat": 19.07, "lng": 72.87, "accuracy": 10})
        self.assertTrue(400 <= st < 500, "a position far outside Delhi is refused")
        st, _ = d.call("POST", f"/api/requests/{rid}/location", {"lat": "north"})
        self.assertTrue(400 <= st < 500)
        stranger = self.driver("Stranger")
        st, _ = stranger.call("POST", f"/api/requests/{rid}/location", {**NEAR, "accuracy": 10})
        self.assertTrue(400 <= st < 500, "only the driver shares the trip position")

    def test_driver_recalculates_the_route_from_where_they_are(self):
        d, rid = self.driven()
        d.ok("POST", f"/api/requests/{rid}/start")
        here = {**point(self.w, "028"), "accuracy": 8}
        d.ok("POST", f"/api/requests/{rid}/location", here)
        r = d.ok("POST", f"/api/requests/{rid}/reroute")
        self.assertEqual(r["destination"]["shelter"]["id"], "032")                 # same confirmed bed
        self.assertAlmostEqual(r["route"]["origin"]["lat"], here["lat"], places=4)  # new route starts here

    def test_driver_cannot_cancel_or_answer_for_the_shelter(self):
        d, rid = self.driven()
        self.refused(d, "POST", f"/api/requests/{rid}/cancel", {"reason": "other"})
        self.refused(d, "POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "no_beds"}, status=403)
        self.refused(d, "POST", f"/api/requests/{rid}/transport", {"mode": "self"})

    def test_driver_chosen_before_the_shelter_answers_is_not_a_confirmed_bed(self):
        d = self.driver()
        rid = self.new(transport="help")
        d.ok("POST", f"/api/requests/{rid}/transport/claim")                    # a driver, but no bed yet
        for c in (self.helper, d, self.op):
            r = c.ok("GET", f"/api/requests/{rid}")
            self.assertEqual(r["status"], "SHELTER_PENDING")
            self.assertFalse(r["destination"]["confirmed"])
        d.ok("POST", f"/api/requests/{rid}/start")                              # setting off early
        r = self.helper.ok("GET", f"/api/requests/{rid}")
        self.assertEqual((r["phase"], r["shelterState"]), ("IN_TRANSIT", "PENDING"))
        self.assertFalse(r["destination"]["confirmed"])
        self.assertFalse(r["allowed"]["arrive"] if "arrive" in r["allowed"] else False)
        self.refused(d, "POST", f"/api/requests/{rid}/arrived", error="not_confirmed")
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.assertTrue(self.helper.ok("GET", f"/api/requests/{rid}")["destination"]["confirmed"])

    def test_volunteer_can_also_report_someone(self):
        d = self.driver()
        rid = self.new(by=d, transport="self")
        self.assertEqual(self.state(rid)["transport_state"], "SELF")
        self.assertTrue(d.ok("GET", f"/api/requests/{rid}")["allowed"]["start"])


# ====================================================================== Shelter operator
class Operator(Base):
    def test_sees_only_requests_for_their_shelter(self):
        rid = self.new()
        self.assertEqual(self.op.ok("GET", f"/api/requests/{rid}")["access"], "full")
        self.refused(self.other_op, "GET", f"/api/requests/{rid}")
        self.refused(self.other_op, "POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        home = self.op.ok("GET", "/api/operator/shelter")
        self.assertEqual(home["shelter"]["id"], "032")

    def test_reject_needs_a_reason(self):
        rid = self.new()
        self.refused(self.op, "POST", f"/api/requests/{rid}/decision", {"decision": "reject"})
        self.refused(self.op, "POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "dislike"})
        self.refused(self.op, "POST", f"/api/requests/{rid}/decision", {"decision": "maybe"})
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "other", "note": "Water leak"})
        r = self.helper.ok("GET", f"/api/requests/{rid}")
        self.assertEqual(r["attempts"][0]["reason"], "other")
        self.assertNotEqual(r["destination"]["shelter"]["id"], "032")              # the next shelter is asked
        self.refused(self.op, "POST", f"/api/requests/{rid}/decision", {"decision": "accept"})  # too late

    def test_each_reject_reason(self):
        for reason in ("no_beds", "temporarily_unavailable", "other"):
            rid = self.new()
            if reason == "other":                                                   # 'other' must say why
                self.refused(self.op, "POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "other"},
                             error="note_required")
            self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": reason, "note": "Water leak"})
            self.assertEqual(self.helper.ok("GET", f"/api/requests/{rid}")["attempts"][0]["reason"], reason)

    def test_accept_once(self):
        rid = self.new()
        out = self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.assertTrue(out["destination"]["confirmed"])
        self.refused(self.op, "POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.refused(self.op, "POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "no_beds"})
        self.assertIn("shelter_accepted", kinds(self.helper))

    def test_withdraw_only_after_accepting(self):
        rid = self.new()
        self.refused(self.op, "POST", f"/api/requests/{rid}/withdraw", {"reason": "no_beds"})
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.refused(self.op, "POST", f"/api/requests/{rid}/withdraw", {})
        self.op.ok("POST", f"/api/requests/{rid}/withdraw", {"reason": "no_beds"})
        r = self.helper.ok("GET", f"/api/requests/{rid}")
        self.assertNotEqual(r["destination"]["shelter"]["id"], "032")
        self.refused(self.op, "GET", f"/api/requests/{rid}/directions?mode=car")

    def test_complete_only_after_arrival(self):
        d, rid = self.driven()
        self.refused(self.op, "POST", f"/api/requests/{rid}/complete")
        d.ok("POST", f"/api/requests/{rid}/start")
        self.refused(self.op, "POST", f"/api/requests/{rid}/complete")
        d.ok("POST", f"/api/requests/{rid}/arrived")
        self.refused(self.other_op, "POST", f"/api/requests/{rid}/complete")
        self.op.ok("POST", f"/api/requests/{rid}/complete")
        self.refused(self.op, "POST", f"/api/requests/{rid}/complete")

    def test_operator_cannot_report_or_drive(self):
        rid = self.new(transport="help")
        st, _ = self.op.call("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 1}})
        self.assertEqual(st, 403)
        for path in ("transport/claim", "start", "arrived"):
            self.refused(self.op, "POST", f"/api/requests/{rid}/{path}", status=403)
        self.refused(self.op, "POST", f"/api/requests/{rid}/cancel", {"reason": "other"})

    def test_unanswered_request_moves_to_the_next_shelter(self):
        rid = self.new()
        util.clock.advance(301)
        self.w.app.tick()
        self.refused(self.op, "POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.assertEqual(self.state(rid)["current_shelter_id"], "014")
        self.other_op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})

    def test_every_shelter_declines_then_admin_retries(self):
        rid = self.new()
        asked = []
        for _ in range(10):
            s = self.state(rid)
            if s["shelter_state"] == "EXHAUSTED" or not s["current_shelter_id"]:
                break
            asked.append(s["current_shelter_id"])
            self.w.ops[s["current_shelter_id"]].ok("POST", f"/api/requests/{rid}/decision",
                                                   {"decision": "reject", "reason": "no_beds"})
        self.assertEqual(len(asked), len(set(asked)), "a shelter was asked twice")
        r = self.helper.ok("GET", f"/api/requests/{rid}")
        self.assertEqual(r["status"], "ESCALATED")
        self.refused(self.helper, "POST", f"/api/requests/{rid}/retry", {}, status=403)
        self.refused(self.w.admin, "POST", f"/api/requests/{rid}/retry", {"shelterId": "028"}, error="already_declined")
        self.w.ops["028"]  # every shelter said no; the administrator can still start a wider search
        self.w.admin.ok("POST", f"/api/requests/{rid}/retry", {})

    def test_operator_list_and_history(self):
        rid = self.new()
        lst = self.op.ok("GET", "/api/requests?scope=shelter")["requests"]
        self.assertIn(rid, [r["id"] for r in lst])
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "no_beds"})
        # after declining, the operator keeps a record but loses the person's details
        r = self.op.call("GET", f"/api/requests/{rid}")[1]
        self.assertNotIn("photo", r.get("person", {}) if isinstance(r, dict) else {})
        self.assertNotIn("transport_offer", kinds(self.op))


# ====================================================================== Everyone
class Security(Base):
    def test_signed_out_and_missing_csrf(self):
        rid = self.new()
        anon = Client(self.w.app)
        for method, path in (("GET", f"/api/requests/{rid}"), ("POST", "/api/requests"),
                             ("POST", f"/api/requests/{rid}/decision"), ("GET", "/api/operator/shelter")):
            st, _ = anon.call(method, path, {} if method == "POST" else None)
            self.assertEqual(st, 401, path)
        st, _ = self.helper.call("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 1}}, csrf=False)
        self.assertEqual(st, 403)
        st, _ = self.op.call("POST", f"/api/requests/{rid}/decision", {"decision": "accept"}, csrf=False)
        self.assertEqual(st, 403)
        self.assertEqual(self.state(rid)["shelter_state"], "PENDING")

    def test_unknown_request(self):
        for c in (self.helper, self.op):
            self.refused(c, "GET", "/api/requests/rq_doesnotexist", status=404)

    def test_sign_out_ends_the_session(self):
        self.helper.ok("POST", "/api/auth/logout")
        st, _ = self.helper.call("GET", "/api/me")
        self.assertEqual(st, 401)

    def test_wrong_password_and_wrong_tab(self):
        st, _ = Client(self.w.app).call("POST", "/api/auth/login", {"phone": "9000000100", "password": "nope-nope"})
        self.assertEqual(st, 401)

    def test_signing_in_never_changes_ride_alerts(self):
        for opt_in in (False, True):
            phone = str(9188800000 + opt_in)
            c = Client(self.w.app)
            c.ok("POST", "/api/auth/register", {"name": "Meera", "phone": phone, "password": "helper-pass-1", "transportOptIn": opt_in})
            c.ok("POST", "/api/auth/logout")
            for _ in range(2):
                me = Client(self.w.app).ok("POST", "/api/auth/login", {"phone": phone, "password": "helper-pass-1"})
                self.assertEqual((me["role"], me["transportOptIn"]), ("volunteer", opt_in))

    def test_registration_with_and_without_rides(self):
        c = Client(self.w.app)
        me = c.ok("POST", "/api/auth/register", {"name": "Ravi", "phone": "9188800010", "password": "helper-pass-1",
                                                  "transportOptIn": True, "vehicle": "Auto-rickshaw"})
        self.assertEqual((me["role"], me["transportOptIn"], me["vehicle"]), ("volunteer", True, "Auto-rickshaw"))
        me = Client(self.w.app).ok("POST", "/api/auth/register", {"name": "Sita", "phone": "9188800011", "password": "helper-pass-1"})
        self.assertEqual((me["transportOptIn"], me["vehicle"]), (False, None))   # optional and off by default
        with self.w.app.db.read() as tx:
            msgs = [r["message"] for r in tx.all("SELECT message FROM events WHERE type = 'account_created'")]
        self.assertIn("Helper account created: Ravi", msgs)
        self.assertFalse([m for m in msgs if "olunteer" in m])



# ====================================================================== Clearing history
class ClearHistory(Base):
    def ids(self, c, scope="mine"):
        return [r["id"] for r in c.ok("GET", f"/api/requests?scope={scope}")["requests"]]

    def finished(self, d):
        """One rescue handed over, one cancelled, one still open."""
        done = self.new(transport="help")
        self.op.ok("POST", f"/api/requests/{done}/decision", {"decision": "accept"})
        d.ok("POST", f"/api/requests/{done}/transport/claim")
        d.ok("POST", f"/api/requests/{done}/start")
        d.ok("POST", f"/api/requests/{done}/arrived")
        self.op.ok("POST", f"/api/requests/{done}/complete")
        gone = self.new()
        self.helper.ok("POST", f"/api/requests/{gone}/cancel", {"reason": "duplicate"})
        live = self.new()
        return done, gone, live

    def test_clear_notifications_only_mine(self):
        d = self.driver()
        rid = self.new(transport="help")
        self.op.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})      # the helper is told
        self.assertTrue(kinds(self.helper) and kinds(d) and kinds(self.op))
        out = self.helper.ok("POST", "/api/notifications/clear")
        self.assertGreater(out["cleared"], 0)
        self.assertEqual(kinds(self.helper), [])
        self.assertTrue(kinds(d), "the driver keeps theirs")
        self.assertTrue(kinds(self.op), "the operator keeps theirs")
        self.assertEqual(self.helper.ok("POST", "/api/notifications/clear")["cleared"], 0)
        rid2 = self.new()                                                        # new updates still arrive
        self.op.ok("POST", f"/api/requests/{rid2}/decision", {"decision": "accept"})
        self.assertTrue(kinds(self.helper))
        for c in (d, self.op, self.w.admin):
            c.ok("POST", "/api/notifications/clear")
            self.assertEqual(kinds(c), [])

    def test_helper_clears_finished_rescues_only(self):
        d = self.driver()
        done, gone, live = self.finished(d)
        out = self.helper.ok("POST", "/api/me/clear-history")
        self.assertEqual(out["cleared"], 2)
        self.assertEqual(self.ids(self.helper), [live])                          # still in progress: kept
        self.assertEqual(self.helper.ok("GET", f"/api/requests/{done}")["status"], "COMPLETED")  # still openable
        self.assertIn(done, self.ids(d))                                         # the driver's list is untouched
        self.assertIn(done, self.ids(self.w.admin, "all"))                       # DUSIB keeps everything
        self.assertEqual(self.helper.ok("POST", "/api/me/clear-history")["cleared"], 0)
        with self.w.app.db.read() as tx:                                         # nothing deleted
            self.assertEqual(tx.one("SELECT COUNT(*) AS n FROM requests")["n"], 3)
            self.assertGreater(tx.one("SELECT COUNT(*) AS n FROM events WHERE request_id = ?", (done,))["n"], 0)

    def test_driver_clears_their_finished_rides(self):
        d = self.driver()
        done, _, _ = self.finished(d)
        self.assertIn(done, self.ids(d))
        self.assertEqual(d.ok("POST", "/api/me/clear-history")["cleared"], 1)
        self.assertNotIn(done, self.ids(d))
        self.assertIn(done, self.ids(self.helper))

    def test_operator_clears_answered_requests_but_not_open_ones(self):
        d = self.driver()
        done, _, live = self.finished(d)
        declined = self.new()
        self.op.ok("POST", f"/api/requests/{declined}/decision", {"decision": "reject", "reason": "no_beds"})
        before = self.ids(self.op, "shelter")
        self.assertTrue({done, declined, live} <= set(before), before)
        self.op.ok("POST", "/api/me/clear-history")
        after = self.ids(self.op, "shelter")
        self.assertIn(live, after)                                               # still waiting for their answer
        self.assertNotIn(done, after)
        self.assertNotIn(declined, after)                                        # now another shelter's job
        self.assertIn(declined, self.ids(self.helper))

    def test_a_cleared_rescue_that_comes_back_is_not_hidden(self):
        """Only finished rescues are hidden, so an open one can never disappear from someone's list."""
        live = self.new()
        self.helper.ok("POST", "/api/me/clear-history")
        self.assertIn(live, self.ids(self.helper))

    def test_must_be_signed_in(self):
        anon = Client(self.w.app)
        self.assertEqual(anon.call("POST", "/api/notifications/clear", {})[0], 401)
        self.assertEqual(anon.call("POST", "/api/me/clear-history", {})[0], 401)
        self.assertEqual(self.helper.call("POST", "/api/notifications/clear", {}, csrf=False)[0], 403)


if __name__ == "__main__":
    unittest.main()
