"""AWS features against fake clients (tests/fakeaws.py). No network, no AWS account.

Each test checks one promise from docs/AWS_SETUP.md: the AWS path does its job, and
when AWS fails the rescue carries on exactly as it would without AWS.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.fakeaws import FakeAws  # noqa: E402
from tests.helpers import PICKUP, Client, World, tiny_png  # noqa: E402
from warmroute import alerts, awsx, dusib, metrics, speech, util  # noqa: E402
from warmroute.config import Settings  # noqa: E402
from warmroute.db import SCHEMA_VERSION, Database  # noqa: E402
from warmroute.directions import AwsDirections, Directions  # noqa: E402
from warmroute.routing import (AwsRouter, ChainRouter, GoogleRouter, NoRouter, RoutingUnavailable,  # noqa: E402
                               encode_polyline, make_router)
from warmroute.directions import decode_polyline  # noqa: E402

ONE_MAN = {"men": 1}
TOPIC = "arn:aws:sns:ap-south-1:000000000000:alerts"
DEMO_TOPIC = "arn:aws:sns:ap-south-1:000000000000:demo"


class StubRouter:
    """A second provider for the chain (stands in for Google)."""
    name, label, available, reason = "google-routes", "Google Maps", True, None

    def __init__(self, fail=False):
        self.fail, self.calls = fail, 0

    def matrix(self, origin, dests):
        self.calls += 1
        if self.fail:
            raise RoutingUnavailable("stub down")
        return [{"distanceM": 1000, "durationS": 120} for _ in dests]

    def route(self, origin, dest):
        self.calls += 1
        if self.fail:
            raise RoutingUnavailable("stub down")
        return {"distanceM": 1000, "durationS": 120, "polyline": encode_polyline([origin, dest])}


class AwsBase(unittest.TestCase):
    world_kw: dict = {}
    demo_after_setup = False     # switch demo mode on after the test operators exist

    def setUp(self):
        util.clock.offset = timedelta(0)
        awsx.SYNC = True
        self.fake = FakeAws()
        self.w = World(aws=self.fake, fake_router=False, **self.world_kw)
        if self.demo_after_setup:
            self.w.settings.demo_mode = True
        awsx.clear_activity()

    def tearDown(self):
        self.w.close()
        awsx.SYNC = False
        awsx.configure(None)

    def create(self, vol, **extra):
        return vol.ok("POST", "/api/requests", {"pickup": PICKUP, "party": ONE_MAN, **extra})

    def publishes(self):
        return [kw for s, op, kw in self.fake.calls if s == "sns" and op == "publish"]


# ---------------------------------------------------------------- routing
class Routing(AwsBase):
    def test_demo_reset_forgets_cached_routes(self):
        from warmroute import demo
        vol = self.w.helper()
        self.create(vol)
        n = self.fake.ops("geo-routes").count("calculate_route_matrix")
        self.create(vol)
        self.assertEqual(self.fake.ops("geo-routes").count("calculate_route_matrix"), n)   # 5-minute cache
        demo.reset(self.w.app)
        self.create(self.w.helper())
        self.assertGreater(self.fake.ops("geo-routes").count("calculate_route_matrix"), n)

    def test_amazon_location_ranks_shelters_and_draws_the_route(self):
        req = self.create(self.w.helper())
        self.assertEqual(req["destination"]["attempt"]["routing"], "aws-location")
        self.assertIn("calculate_route_matrix", self.fake.ops("geo-routes"))
        self.assertIn("calculate_routes", self.fake.ops("geo-routes"))
        full = self.w.ops[req["destination"]["shelter"]["id"]].ok("GET", f"/api/requests/{req['id']}")
        self.assertEqual(full["route"]["provider"], "aws-location")
        line = decode_polyline(full["route"]["polyline"])
        self.assertGreater(len(line), 10)                        # the road geometry, not two points
        self.assertAlmostEqual(line[0][0], PICKUP["lat"], places=3)
        matrix_kw = next(kw for s, op, kw in self.fake.calls if op == "calculate_route_matrix")
        self.assertEqual(matrix_kw["TravelMode"], "Car")
        self.assertIn("Circle", matrix_kw["RoutingBoundary"]["Geometry"])
        self.assertEqual(matrix_kw["Origins"][0]["Position"], [round(PICKUP["lng"], 4), round(PICKUP["lat"], 4)])

    def test_config_names_the_provider(self):
        cfg = Client(self.w.app).ok("GET", "/api/config")
        self.assertEqual(cfg["routing"]["provider"], "aws-location")
        self.assertEqual(cfg["routing"]["label"], "Amazon Location Service")

    def test_matrix_answers_are_cached_for_five_minutes(self):
        r = AwsRouter()
        dests = [(28.65, 77.21), (28.66, 77.22)]
        first = r.matrix((28.6509, 77.2125), dests)
        n = len(self.fake.ops("geo-routes"))
        second = r.matrix((28.6509, 77.2125), dests)
        self.assertEqual(first, second)
        self.assertEqual(len(self.fake.ops("geo-routes")), n)    # no new AWS call
        r.matrix((28.6509, 77.2125), dests + [(28.67, 77.23)])
        kw = self.fake.calls[-1][2]
        self.assertEqual(len(kw["Destinations"]), 1)             # only the new shelter is asked

    def test_no_road_route_is_none_not_a_guess(self):
        self.fake.no_route.add((77.22, 28.66))
        out = AwsRouter().matrix((28.6509, 77.2125), [(28.65, 77.21), (28.66, 77.22)])
        self.assertIsNotNone(out[0])
        self.assertIsNone(out[1])

    def test_provider_order_and_fallbacks(self):
        google = StubRouter()
        chain = ChainRouter([AwsRouter(), google])
        self.fake.fail["geo-routes"] = "AccessDeniedException"
        out = chain.matrix((28.65, 77.21), [(28.66, 77.22)])
        self.assertEqual(out[0]["provider"], "google-routes")    # AWS failed, Google answered
        self.assertEqual(google.calls, 1)
        self.assertIsNone(chain.fallback_since)
        self.assertIn("fell back to Google Maps", awsx.activity()[0]["note"])
        google.fail = True
        with self.assertRaises(RoutingUnavailable):
            chain.route((28.65, 77.21), (28.66, 77.22))
        self.assertIsNotNone(chain.fallback_since)               # both down: straight line from now
        self.assertEqual(awsx.activity()[0]["note"], "fell back to straight line")
        self.fake.fail.clear()
        google.fail = False
        chain.route((28.65, 77.21), (28.661, 77.221))
        self.assertIsNone(chain.fallback_since)

    def test_make_router_choices(self):
        s = self.w.settings
        s.google_maps_api_key = "test-key-not-real"
        self.assertEqual([p.name for p in make_router(s).providers], ["aws-location", "google-routes"])
        s.routing_provider = "google"
        self.assertEqual([p.name for p in make_router(s).providers], ["google-routes"])
        s.routing_provider = "aws"
        self.assertEqual([p.name for p in make_router(s).providers], ["aws-location"])
        s.routing_provider = "none"
        self.assertIsInstance(make_router(s), NoRouter)
        s.routing_provider, s.aws_enabled = "aws", False
        r = make_router(s)
        self.assertIsInstance(r, NoRouter)
        self.assertIn("AWS is not set up", r.reason)
        s.routing_provider = "auto"
        self.assertIsInstance(make_router(s).providers[0], GoogleRouter)
        s.aws_enabled = True

    def test_routing_failure_never_fails_a_rescue(self):
        self.fake.fail["geo-routes"] = "Timeout"
        self.fake.fail["sns"] = "InternalError"
        self.fake.fail["polly"] = "ServiceUnavailable"
        vol = self.w.helper()
        req = self.create(vol, transport="self")
        self.assertEqual(req["shelterState"], "PENDING")
        self.assertEqual(req["destination"]["attempt"]["routing"], "straight-line")
        self.assertIn("straight-line", req["routingNote"])
        op = self.w.ops[req["destination"]["shelter"]["id"]]
        self.assertEqual(op.call("GET", f"/api/requests/{req['id']}/alert-audio?lang=hi")[0], 503)
        out = op.ok("POST", f"/api/requests/{req['id']}/decision", {"decision": "accept"})
        self.assertEqual(out["shelterState"], "ACCEPTED")
        self.assertIsNone(out["route"])                          # no made-up line
        errors = [e for e in awsx.activity() if not e["ok"]]
        self.assertTrue(errors and all(e["error"] in ("Timeout",) for e in errors if e["service"] == "geo-routes"))

    def test_aws_turn_by_turn_directions(self):
        d = AwsDirections().get((28.6509, 77.2125), (28.66, 77.23), "car")
        self.assertEqual(d["provider"], "aws-location")
        self.assertGreater(len(d["path"]), 10)
        self.assertEqual(d["steps"][-1]["maneuver"], "arrive")
        self.assertIn("Fake Marg", " ".join(s["text"] for s in d["steps"]))
        kw = self.fake.calls[-1][2]
        self.assertEqual((kw["TravelMode"], kw["TravelStepType"]), ("Car", "TurnByTurn"))
        bike = AwsDirections().get((28.6509, 77.2125), (28.66, 77.23), "bike")
        self.assertEqual(self.fake.calls[-1][2]["TravelMode"], "Scooter")
        self.assertTrue(bike["steps"])
        with self.assertRaises(RoutingUnavailable):
            AwsDirections().get((28.6509, 77.2125), (28.66, 77.23), "bus")   # AWS has no transit: next provider

    def test_directions_fall_through_when_aws_fails(self):
        self.fake.fail["geo-routes"] = "ThrottlingException"
        out = Directions([AwsDirections()]).get((28.6509, 77.2125), (28.66, 77.23), "car")
        self.assertEqual(out["provider"], "estimate")
        self.assertTrue(out["estimate"])


# ---------------------------------------------------------------- S3 photos
class S3Photos(AwsBase):
    world_kw = {"photo_store": "s3", "photo_bucket": "test-photos"}

    def test_round_trip_and_access_rules_unchanged(self):
        vol = self.w.helper("Asha")
        st, up = vol.call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        self.assertEqual(st, 201, up)
        key = ("test-photos", "photos/" + up["photoId"])
        self.assertIn(key, self.fake.s3)
        self.assertEqual(self.fake.s3[key]["kw"]["ServerSideEncryption"], "AES256")
        self.assertFalse(os.path.exists(os.path.join(self.w.settings.data_dir, "photos", up["photoId"])))
        req = self.create(vol, photoId=up["photoId"], photoConsent=True)
        op = self.w.ops[req["destination"]["shelter"]["id"]]
        st, img = op.call("GET", f"/api/requests/{req['id']}/photo")
        self.assertEqual(st, 200)
        self.assertEqual(img.body, tiny_png())
        self.assertEqual(img.headers["Cache-Control"], "private, no-store")
        self.assertEqual(self.w.helper("Stranger").call("GET", f"/api/requests/{req['id']}/photo")[0], 403)
        self.assertEqual(Client(self.w.app).call("GET", f"/api/requests/{req['id']}/photo")[0], 401)
        self.assertEqual(self.w.ops["014" if op is not self.w.ops["014"] else "032"].call(
            "GET", f"/api/requests/{req['id']}/photo")[0], 403)

    def test_retention_deletes_the_object(self):
        vol = self.w.helper()
        st, up = vol.call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        util.clock.offset = timedelta(hours=2)                   # never attached: gone after an hour
        self.w.app.photos.cleanup(self.w.app.db, 7, 60)
        util.clock.offset = timedelta(0)
        self.assertNotIn(("test-photos", "photos/" + up["photoId"]), self.fake.s3)

    def test_s3_down_refuses_the_photo_not_the_rescue(self):
        self.fake.fail["s3"] = "ServiceUnavailable"
        vol = self.w.helper()
        st, err = vol.call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        self.assertEqual((st, err["error"]), (503, "photo_store_unavailable"))
        self.assertEqual(self.create(vol)["status"], "OPERATOR_PENDING")


# ---------------------------------------------------------------- Rekognition
class Rekognition(AwsBase):
    world_kw = {"rekognition_enabled": True}

    def test_explicit_or_violent_photo_is_refused(self):
        self.fake.moderation = [{"Name": "Graphic Violence", "ParentName": "Violence", "Confidence": 93.0}]
        st, err = self.w.helper().call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        self.assertEqual((st, err["error"]), (422, "photo_refused"))

    def test_visually_disturbing_is_not_refused(self):
        self.fake.moderation = [{"Name": "Emaciated Bodies", "ParentName": "Visually Disturbing", "Confidence": 95.0}]
        st, up = self.w.helper().call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        self.assertEqual(st, 201, up)

    def test_no_person_is_a_question_not_a_block(self):
        self.fake.labels = [{"Name": "Bench", "Confidence": 90.0}]
        vol = self.w.helper()
        st, up = vol.call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        self.assertEqual(st, 201)
        self.assertTrue(up["noPersonSeen"])
        req = self.create(vol, photoId=up["photoId"], photoConsent=True)     # the helper chose "Send anyway"
        self.assertEqual(req["status"], "OPERATOR_PENDING")
        with self.w.app.db.read() as tx:
            cols = [r[1] for r in tx.all("PRAGMA table_info(photos)")]
        self.assertFalse(any("label" in c for c in cols))       # labels are never stored

    def test_person_seen_has_no_flag(self):
        st, up = self.w.helper().call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        self.assertNotIn("noPersonSeen", up)

    def test_rekognition_down_accepts_the_photo(self):
        self.fake.fail["rekognition"] = "Timeout"
        st, up = self.w.helper().call("POST", "/api/uploads", raw=tiny_png(), ctype="image/png")
        self.assertEqual(st, 201)
        self.assertNotIn("noPersonSeen", up)


# ---------------------------------------------------------------- DUSIB archive
class Archive(AwsBase):
    world_kw = {"archive_bucket": "test-archive"}

    def test_successful_read_is_archived_raw(self):
        keys = [k for b, k in self.fake.s3 if b == "test-archive"]
        self.assertTrue(keys)
        k = keys[0]
        self.assertRegex(k, r"^archive/dusib/\d{4}-\d{2}-\d{2}/\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z\.html$")
        self.assertIn(b"NS Code", self.fake.s3[("test-archive", k)]["Body"])

    def test_fallback_to_the_archive_is_flagged_stale(self):
        self.w.dusib_down = True
        with self.w.app.db.tx() as tx:      # a new server with an empty database
            tx.q("DELETE FROM shelter_reports")
            tx.q("UPDATE source_status SET latest_night = NULL, last_success_at = NULL")
        out = self.w.refresh()
        self.assertFalse(out["ok"])
        self.assertTrue(out["archiveFallback"])
        src = Client(self.w.app).ok("GET", "/api/shelters")["source"]
        self.assertTrue(src["stale"])
        self.assertIn("archived copy", src["lastError"])
        with self.w.app.db.read() as tx:
            self.assertGreater(tx.one("SELECT COUNT(*) AS n FROM shelter_reports")["n"], 0)   # counts are back
        for s in Client(self.w.app).ok("GET", "/api/shelters")["shelters"]:
            self.assertIsNone(s["availability"]["reportedFree"])                           # but no free beds claimed
            self.assertEqual(s["availability"]["status"], "unknown")
        self.assertIsNone(Client(self.w.app).ok("GET", "/api/public/summary")["lastNight"])

    def test_replay_script_reads_the_newest_archive(self):
        got = dusib.newest_archive(self.w.settings)
        self.assertIsNotNone(got)
        self.assertIn("NS Code", got[1])


# ---------------------------------------------------------------- SNS
class OpsAlerts(AwsBase):
    world_kw = {"sns_alert_topic_arn": TOPIC}

    def test_escalation_alert_has_codes_and_counts_only(self):
        vol = self.w.helper("Asha Personal-Name")
        rid = self.create(vol, notes="Wears a red scarf, phone 9876543210")["id"]
        for _ in range(6):
            r = vol.ok("GET", f"/api/requests/{rid}")
            if r["shelterState"] != "PENDING":
                break
            self.w.ops[r["destination"]["shelter"]["id"]].ok("POST", f"/api/requests/{rid}/decision",
                                                              {"decision": "reject", "reason": "no_beds"})
        sent = [p for p in self.publishes() if p.get("TopicArn") == TOPIC]
        self.assertEqual(len(sent), 1)
        msg = sent[0]["Message"] + sent[0]["Subject"]
        self.assertIn("NS 032", msg)
        for secret in ("Asha", "red scarf", "9876543210", str(PICKUP["lat"]), "9100000000"):
            self.assertNotIn(secret, msg)

    def test_stale_and_routing_alerts_once_per_change(self):
        m = alerts.Monitor(clock=lambda: 10_000.0)
        stale = {"stale": True, "lastSuccessAt": util.iso(util.now() - timedelta(hours=4)), "replay": False}

        class R:
            fallback_since = 10_000.0 - 700
        self.assertEqual(m.check(stale, R()), ["stale", "routing"])
        self.assertEqual(m.check(stale, R()), [])                  # not again every minute
        R.fallback_since = None
        self.assertEqual(m.check({"stale": False, "lastSuccessAt": util.iso()}, R()), ["stale-recovered", "routing-recovered"])
        self.assertEqual(len([p for p in self.publishes() if p.get("TopicArn") == TOPIC]), 4)
        fresh_but_short = {"stale": True, "lastSuccessAt": util.iso(util.now() - timedelta(hours=2))}
        self.assertEqual(alerts.Monitor().check(fresh_but_short, R()), [])   # under 3 hours: no alert yet


class Texts(AwsBase):
    world_kw = {"sms_enabled": True, "public_url": "https://warmroute.example"}

    def _ride(self, reporter):
        return self.create(reporter, transport="help")["id"]

    def test_opt_in_only_and_no_personal_data(self):
        driver = self.w.helper("Rahul", opt_in=True, base={"lat": PICKUP["lat"] + 0.003, "lng": PICKUP["lng"]})
        quiet = self.w.helper("Quiet", opt_in=True, base={"lat": PICKUP["lat"] + 0.004, "lng": PICKUP["lng"]})
        driver.ok("PATCH", "/api/me", {"smsOptIn": True})
        self.assertTrue(driver.ok("GET", "/api/me")["smsOptIn"])
        self._ride(self.w.helper("Asha Reporter"))
        texts = [p for p in self.publishes() if "PhoneNumber" in p]
        rahul = driver.ok("GET", "/api/me")["phone"]
        self.assertEqual([p["PhoneNumber"] for p in texts], ["+91" + rahul])   # not the quiet helper
        self.assertEqual(texts[0]["MessageAttributes"]["AWS.SNS.SMS.SMSType"]["StringValue"], "Transactional")
        body = texts[0]["Message"]
        self.assertIn("https://warmroute.example/app", body)
        for secret in ("Asha", "Rahul", str(PICKUP["lat"])[:6]):
            self.assertNotIn(secret, body)
        self.assertIsNotNone(quiet)

    def test_operator_text_and_rate_limit(self):
        op = self.w.ops["032"]
        op.ok("PATCH", "/api/me", {"smsOptIn": True})
        self.w.settings.sms_per_user_per_hour = 2
        vol = self.w.helper()
        for _ in range(4):
            self.create(vol)
        texts = [p for p in self.publishes() if "PhoneNumber" in p]
        self.assertEqual(len(texts), 2)
        self.assertTrue(any(e.get("note") == "text not sent: rate limit" for e in awsx.activity()))

    def test_dlt_ids_go_with_each_text(self):
        self.w.settings.sms_dlt_entity_id = "1101000000000000001"
        self.w.settings.sms_dlt_template_operator = "1107000000000000011"
        self.w.settings.sms_dlt_template_helper = "1107000000000000022"
        op = self.w.ops["032"]
        op.ok("PATCH", "/api/me", {"smsOptIn": True})
        self.create(self.w.helper())
        attrs = [p for p in self.publishes() if "PhoneNumber" in p][0]["MessageAttributes"]
        self.assertEqual(attrs["AWS.MM.SMS.EntityId"]["StringValue"], "1101000000000000001")
        self.assertEqual(attrs["AWS.MM.SMS.TemplateId"]["StringValue"], "1107000000000000011")
        t = alerts.Texts(self.w.app.db, self.w.settings)
        self.assertEqual(t.sms_attributes("transport_offer")["AWS.MM.SMS.TemplateId"]["StringValue"],
                         "1107000000000000022")

    def test_daily_cap(self):
        t = alerts.Texts(self.w.app.db, self.w.settings)
        self.w.settings.sms_per_day = 1
        self.assertTrue(t._allow("a"))
        self.assertFalse(t._allow("b"))

    def test_texts_off_by_default(self):
        self.w.settings.sms_enabled = False
        op = self.w.ops["032"]
        op.ok("PATCH", "/api/me", {"smsOptIn": True})
        self.create(self.w.helper())
        self.assertFalse([p for p in self.publishes() if "PhoneNumber" in p])
        self.assertFalse(Client(self.w.app).ok("GET", "/api/config")["aws"]["texts"])


class DemoTexts(AwsBase):
    world_kw = {"sms_enabled": True, "demo_sms_sink": "+919999900000", "sns_demo_topic_arn": DEMO_TOPIC}
    demo_after_setup = True

    def test_demo_never_texts_a_user_phone(self):
        op = self.w.ops["032"]
        op.ok("PATCH", "/api/me", {"smsOptIn": True})
        self.create(self.w.helper())
        targets = [p.get("PhoneNumber") or p.get("TopicArn") for p in self.publishes()]
        self.assertEqual(targets, ["+919999900000"])
        self.assertTrue(self.publishes()[0]["Message"].startswith("[demo]"))

    def test_demo_topic_when_no_sink_and_hourly_cap(self):
        self.w.settings.demo_sms_sink = ""
        for op in self.w.ops.values():       # beds fill up, so later requests go to other shelters
            op.ok("PATCH", "/api/me", {"smsOptIn": True})
        self.w.settings.sms_per_user_per_hour = 100
        vol = self.w.helper()
        for _ in range(23):
            self.create(vol)
        pubs = self.publishes()
        self.assertTrue(all(p.get("TopicArn") == DEMO_TOPIC for p in pubs))
        self.assertEqual(len(pubs), alerts.DEMO_SNS_PER_HOUR)                 # 20 an hour, then skipped
        self.assertTrue(any(e["error"] == "Skipped" for e in awsx.activity()))

    def test_reset_clears_the_strip(self):
        self.create(self.w.helper())
        self.assertTrue(awsx.activity())
        Client(self.w.app).ok("POST", "/api/demo/reset")
        self.assertEqual(Client(self.w.app).ok("GET", "/api/demo/aws-activity")["calls"], [])


# ---------------------------------------------------------------- Polly
class Polly(AwsBase):
    world_kw = {"polly_enabled": True, "archive_bucket": "test-archive"}

    def test_operator_hears_the_template_only_and_it_is_cached(self):
        vol = self.w.helper("Asha")
        req = self.create(vol, notes="SECRET NOTE about him", party={"men": 2, "women": 1})
        op = self.w.ops[req["destination"]["shelter"]["id"]]
        st, audio = op.call("GET", f"/api/requests/{req['id']}/alert-audio?lang=hi")
        self.assertEqual(st, 200)
        self.assertEqual(audio.content_type, "audio/mpeg")
        synth = [kw for s, o, kw in self.fake.calls if o == "synthesize_speech"]
        self.assertEqual(len(synth), 1)
        text = synth[0]["Text"]
        self.assertTrue(text.startswith("नया अनुरोध।"))
        self.assertIn("तीन लोग", text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("Asha", text)
        self.assertEqual((synth[0]["VoiceId"], synth[0]["Engine"], synth[0]["LanguageCode"]), ("Kajal", "neural", "hi-IN"))
        miss = [e for e in awsx.activity() if e["service"] == "s3" and e["operation"] == "GetObject"]
        self.assertTrue(miss and miss[0]["ok"], miss)        # a cache miss is not shown as a failure
        self.assertEqual(miss[0]["note"], "spoken alert not in the S3 cache yet")
        op.call("GET", f"/api/requests/{req['id']}/alert-audio?lang=hi")
        self.assertEqual(len([o for o in self.fake.ops("polly") if o == "synthesize_speech"]), 1)   # memory cache
        self.assertTrue(any(k.startswith("polly-cache/") for b, k in self.fake.s3))                 # and S3 cache
        self.w.app.speech._mem.clear()
        op.call("GET", f"/api/requests/{req['id']}/alert-audio?lang=hi")
        self.assertEqual(len([o for o in self.fake.ops("polly") if o == "synthesize_speech"]), 1)   # from S3

    def test_access_rules(self):
        driver = self.w.helper("Rahul", opt_in=True, base={"lat": PICKUP["lat"] + 0.003, "lng": PICKUP["lng"]})
        vol = self.w.helper("Asha")
        req = self.create(vol, transport="help")
        self.assertEqual(driver.call("GET", f"/api/requests/{req['id']}/alert-audio")[0], 200)
        self.assertEqual(vol.call("GET", f"/api/requests/{req['id']}/alert-audio")[0], 403)      # the reporter
        self.assertEqual(self.w.helper("Stranger").call("GET", f"/api/requests/{req['id']}/alert-audio")[0], 403)
        other = "014" if req["destination"]["shelter"]["id"] != "014" else "032"
        self.assertEqual(self.w.ops[other].call("GET", f"/api/requests/{req['id']}/alert-audio")[0], 403)
        self.assertEqual(Client(self.w.app).call("GET", f"/api/requests/{req['id']}/alert-audio")[0], 401)
        self.assertEqual(driver.call("GET", f"/api/requests/{req['id']}/alert-audio?lang=xx")[0], 400)
        text = [kw for s, o, kw in self.fake.calls if o == "synthesize_speech"][0]["Text"]
        self.assertTrue(text.startswith("सवारी चाहिए।"))

    def test_voice_is_checked_and_replaced_if_missing(self):
        self.w.settings.polly_voice = "Nobody"
        self.w.app.speech._voice = None
        self.assertEqual(self.w.app.speech.voice(), ("Kajal", "neural"))
        self.fake.voices = [{"Id": "Aditi", "LanguageCode": "hi-IN", "SupportedEngines": ["standard"]}]
        self.w.app.speech._voice = None
        self.assertEqual(self.w.app.speech.voice(), ("Aditi", "standard"))

    def test_hindi_words(self):
        self.assertEqual(speech.distance_hi(1500), "डेढ़ किलोमीटर")
        self.assertEqual(speech.distance_hi(2400), "ढाई किलोमीटर")
        self.assertEqual(speech.distance_hi(480), "आधा किलोमीटर")
        self.assertEqual(speech.distance_hi(3000), "तीन किलोमीटर")
        self.assertEqual(speech.distance_hi(5600), "साढ़े पाँच किलोमीटर")
        self.assertEqual(speech.people_hi(1), "एक व्यक्ति")
        self.assertEqual(speech.template("transport_offer", "en", 2, 1200, None),
                         "Ride needed. Two people to take to a shelter. About 1 kilometre from you. Open WarmRoute if you can help.")


# ---------------------------------------------------------------- privacy of what is recorded and published
class NothingLeaks(AwsBase):
    world_kw = {"sms_enabled": True, "sns_alert_topic_arn": TOPIC}

    def test_ring_buffer_never_stores_sensitive_fields(self):
        op = self.w.ops["032"]
        op.ok("PATCH", "/api/me", {"smsOptIn": True})
        self.create(self.w.helper("Asha"), notes="Near gate 2")
        self.fake.fail["sns"] = "InvalidParameter"   # AWS error messages can echo the phone number
        self.create(self.w.helper("Asha"))
        acts = awsx.activity()
        self.assertTrue(acts)
        phone = op.ok("GET", "/api/me")["phone"]
        blob = json.dumps(acts, ensure_ascii=False)
        for secret in (phone, "Asha", "Near gate 2", str(PICKUP["lat"]), "Message", "PhoneNumber", "fake failure"):
            self.assertNotIn(secret, blob)
        for e in acts:
            self.assertLessEqual(set(e), {"time", "service", "operation", "ms", "ok", "error", "note"})

    def test_status_and_summary_leak_nothing(self):
        vol = self.w.helper("Asha Unique")
        self.create(vol, notes="Unique note text")
        st = Client(self.w.app).ok("GET", "/api/status")
        self.assertEqual(set(st), {"ok", "version", "routing", "dusibAgeMinutes", "stale", "environment"})
        self.assertEqual(st["environment"], "real")
        summ = Client(self.w.app).ok("GET", "/api/public/summary")
        blob = json.dumps([st, summ])
        for secret in ("Asha", "Unique note", "910000", str(PICKUP["lat"]), "phone"):
            self.assertNotIn(secret, blob)
        self.assertEqual(set(summ["lastNight"]), {"night", "shelters", "beds", "people", "emptyBeds", "overCapacity"})
        self.assertEqual(summ["lastNight"]["shelters"], 4)        # 030 has no count
        self.assertEqual(summ["lastNight"]["overCapacity"], 1)    # 013: 96 in 90 beds
        self.assertEqual(summ["lastNight"]["emptyBeds"], 10 + 10 + 40)

    def test_json_logs_mask_phones_and_coordinates(self):
        import logging
        rec = logging.LogRecord("x", logging.INFO, __file__, 1, "call 9876543210 at 28.65090, 77.21250", None, None)
        line = json.loads(metrics.JsonFormatter().format(rec))
        self.assertEqual(line["message"], "call [phone] at [coords]")


class Metrics(unittest.TestCase):
    def test_emf_lines(self):
        out = io.StringIO()
        s = Settings(emf_metrics=True, demo_mode=True)
        metrics.configure(s, out)
        try:
            metrics.emit("Escalations")
            metrics.emit("AwsCallErrors", 1, service="polly")
        finally:
            metrics.configure(Settings())
        a, b = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(a["_aws"]["CloudWatchMetrics"][0]["Namespace"], "WarmRoute")
        self.assertEqual(a["_aws"]["CloudWatchMetrics"][0]["Dimensions"], [["Environment"]])
        self.assertEqual((a["Environment"], a["Escalations"]), ("demo", 1))
        self.assertEqual(b["_aws"]["CloudWatchMetrics"][0]["Dimensions"], [["Environment", "Service"]])
        self.assertEqual(b["Service"], "polly")

    def test_api_transport_sums_and_sends_once_a_minute(self):
        out, sent = io.StringIO(), []
        metrics.configure(Settings(emf_metrics=True, metrics_transport="api"), out)
        try:
            metrics.emit("SecondsToShelterAccept", 30)
            metrics.emit("SecondsToShelterAccept", 90)
            metrics.emit("AwsCallErrors", 1, service="sns")
            self.assertEqual(out.getvalue(), "")          # no EMF lines in api mode
            self.assertEqual(metrics.flush(sent.extend), 2)
            self.assertEqual(metrics.flush(sent.extend), 0)  # nothing new since the last flush
        finally:
            metrics.configure(Settings())
        by = {d["MetricName"]: d for d in sent}
        self.assertEqual(by["SecondsToShelterAccept"]["StatisticValues"],
                         {"SampleCount": 2, "Sum": 120.0, "Minimum": 30.0, "Maximum": 90.0})
        self.assertEqual(by["SecondsToShelterAccept"]["Unit"], "Seconds")
        self.assertIn({"Name": "Service", "Value": "sns"}, by["AwsCallErrors"]["Dimensions"])

    def test_api_transport_through_fake_cloudwatch(self):
        fake = FakeAws()
        awsx.SYNC = True
        w = World(aws=fake, emf_metrics=True, metrics_transport="api")
        try:
            metrics.emit("Escalations")
            w.app.minutely()
            calls = [c for c in fake.calls if c[0] == "cloudwatch"]
            self.assertTrue(calls, fake.calls)
            self.assertEqual(calls[0][2]["Namespace"], "WarmRoute")
        finally:
            w.close()
            awsx.SYNC = False
            awsx.configure(None)
            metrics.configure(Settings())

    def test_off_by_default(self):
        out = io.StringIO()
        metrics.configure(Settings(), out)
        metrics.emit("Escalations")
        self.assertEqual(out.getvalue(), "")


# ---------------------------------------------------------------- AWS off, Parameter Store, demo endpoints
class AwsOff(unittest.TestCase):
    def setUp(self):
        self.w = World()

    def tearDown(self):
        self.w.close()

    def test_everything_off_by_default(self):
        self.assertFalse(awsx.enabled())
        cfg = Client(self.w.app).ok("GET", "/api/config")
        self.assertEqual(cfg["aws"], {"enabled": False, "spokenAlerts": False, "texts": False})
        with self.assertRaises(awsx.AwsUnavailable):
            awsx.client("s3")

    def test_demo_endpoints_404_when_demo_mode_is_off(self):
        c = Client(self.w.app)
        for method, path in (("GET", "/api/demo/aws-activity"), ("GET", "/api/demo/cast"), ("GET", "/api/demo/state"),
                             ("POST", "/api/demo/reset"), ("POST", "/api/demo/session")):
            self.assertEqual(c.call(method, path, {})[0], 404, path)

    def test_boto3_missing_reads_as_not_configured(self):
        s = Settings(aws_enabled=True)
        saved = (awsx._boto3, awsx._boto3_error)
        awsx._boto3, awsx._boto3_error = None, "boto3 is not installed (test)"
        try:
            awsx.configure(s)
            self.assertFalse(awsx.enabled())
            self.assertIn("boto3 is not installed", awsx.status()["reason"])
        finally:
            awsx._boto3, awsx._boto3_error = saved
            awsx.configure(None)


class ParameterStore(unittest.TestCase):
    def test_values_fill_only_unset_variables(self):
        fake = FakeAws()
        fake.params = {"/warmroute/real/PUBLIC_URL": "https://from-ssm.example",
                       "/warmroute/real/GOOGLE_MAPS_API_KEY": "ssm-key", "/warmroute/demo/PUBLIC_URL": "nope"}
        env = {"SSM_PREFIX": "/warmroute/real/", "AWS_ENABLED": "true", "PUBLIC_URL": "https://env-wins.example"}
        n = awsx.apply_ssm_defaults(env, factory=fake)
        self.assertEqual(n, 1)
        self.assertEqual(env["PUBLIC_URL"], "https://env-wins.example")
        self.assertEqual(env["GOOGLE_MAPS_API_KEY"], "ssm-key")
        kw = fake.calls[0][2]
        self.assertTrue(kw["WithDecryption"])

    def test_failure_is_quiet(self):
        fake = FakeAws()
        fake.fail["ssm"] = "AccessDeniedException"
        env = {"SSM_PREFIX": "/warmroute/real/", "AWS_ENABLED": "true"}
        self.assertEqual(awsx.apply_ssm_defaults(env, factory=fake), 0)

    def test_needs_aws_enabled(self):
        fake = FakeAws()
        self.assertEqual(awsx.apply_ssm_defaults({"SSM_PREFIX": "/warmroute/real/"}, factory=fake), 0)
        self.assertEqual(fake.calls, [])


# ---------------------------------------------------------------- schema migration
OLD_USERS = """CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL, phone TEXT UNIQUE, password_hash TEXT,
  role TEXT NOT NULL, status TEXT NOT NULL, shelter_id TEXT UNIQUE, assigned_by TEXT, assigned_at TEXT,
  transport_opt_in INTEGER NOT NULL DEFAULT 0, vehicle TEXT, base_lat REAL, base_lng REAL, live_lat REAL, live_lng REAL,
  live_accuracy REAL, live_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"""


class Migration(unittest.TestCase):
    def test_schema_1_database_gains_the_column(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "old.db")
            c = sqlite3.connect(p)
            c.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            c.execute("INSERT INTO meta VALUES ('schema_version', '1')")
            c.execute(OLD_USERS)
            c.execute("INSERT INTO users(id, name, phone, role, status, created_at, updated_at) VALUES ('u1','Old','9000000001','admin','active','x','x')")
            c.commit()
            c.close()
            db = Database(p)
            cols = [r[1] for r in db.conn.execute("PRAGMA table_info(users)")]
            self.assertIn("sms_opt_in", cols)
            self.assertEqual(db.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], str(SCHEMA_VERSION))
            self.assertIsNone(db.conn.execute("SELECT sms_opt_in FROM users").fetchone()[0])
            self.assertEqual(db.migrate(), SCHEMA_VERSION)       # safe to run again
            db.close()
        finally:
            shutil.rmtree(d)

    def test_fresh_database(self):
        db = Database(":memory:")
        self.assertIn("sms_opt_in", [r[1] for r in db.conn.execute("PRAGMA table_info(users)")])
        db.close()

    def test_copy_of_the_local_database(self):
        src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "warmroute.db")
        if not os.path.exists(src):
            self.skipTest("no local data/warmroute.db on this machine")
        d = tempfile.mkdtemp()
        try:
            dst = os.path.join(d, "copy.db")
            s = sqlite3.connect(src)
            t = sqlite3.connect(dst)
            s.backup(t)                                           # a consistent copy, WAL included
            s.close()
            t.close()
            db = Database(dst)
            self.assertIn("sms_opt_in", [r[1] for r in db.conn.execute("PRAGMA table_info(users)")])
            n = db.conn.execute("SELECT COUNT(*) FROM shelters").fetchone()[0]
            self.assertGreater(n, 0)
            db.close()
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
