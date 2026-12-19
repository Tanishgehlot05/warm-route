"""Demo mode: the seeded cast, the replayed DUSIB night and the whole story on one machine."""
import http.client
import json
import re
import tempfile
import threading
import unittest
from unittest import mock

from warmroute import demo, util
from warmroute.server import serve
from warmroute.app import App
from warmroute.config import Settings

from .helpers import Client, FakeRouter


class DemoMode(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        s = Settings(data_dir=self.dir.name, pbkdf2_iterations=1000, dusib_enabled=True, background_jobs=False,
                     demo_mode=True, operator_timeout_s=90, directions_osm_url="off")
        self.app = App(s, router=FakeRouter())

    def tearDown(self):
        # Close the database before deleting its folder: Windows will not delete a file that is still open.
        self.app.stop()
        self.app.db.close()
        self.dir.cleanup()

    def who(self, name):
        out = demo.session(self.app, name)
        return Client(self.app, out["token"])

    def test_demo_cast_is_opted_in_to_texts(self):
        """So the demo shows SNS; demo texts only ever go to sink numbers or the demo topic."""
        with self.app.db.read() as tx:
            h2 = tx.one("SELECT sms_opt_in FROM users WHERE phone = ?", (demo.HELPER_2["phone"],))
            h1 = tx.one("SELECT sms_opt_in FROM users WHERE phone = ?", (demo.HELPER_1["phone"],))
            ops = tx.all("SELECT sms_opt_in FROM users WHERE role = 'operator' AND phone LIKE '900000%'")
        self.assertEqual(h2["sms_opt_in"], 1)
        self.assertFalse(h1["sms_opt_in"])
        self.assertTrue(ops and all(o["sms_opt_in"] == 1 for o in ops))

    def test_cast_and_replayed_night(self):
        st = demo.state(self.app)
        self.assertGreater(st["operators"], 10)
        self.assertEqual(st["replayNight"], "2026-12-17")
        cfg = Client(self.app).ok("GET", "/api/config")
        self.assertIsNotNone(cfg["demo"])
        src = Client(self.app).ok("GET", "/api/shelters")["source"]
        self.assertTrue(src["replay"])
        self.assertFalse(src["stale"])
        demo.setup(self.app)  # a second start creates nobody twice
        self.assertEqual(demo.state(self.app)["operators"], st["operators"])

    def test_story_decline_reroute_accept_drive_handover(self):
        helper, vol = self.who("helper1"), self.who("helper2")
        pickup = {**{k: demo.PICKUP[k] for k in ("lat", "lng")}, "accuracy": 10, "source": "gps"}
        req = helper.ok("POST", "/api/requests", {"pickup": pickup, "party": {"men": 1}})
        rid, first = req["id"], req["destination"]["shelter"]["id"]
        helper.ok("POST", f"/api/requests/{rid}/transport", {"mode": "help"})
        self.assertEqual(demo.state(self.app)["currentShelter"]["id"], first)
        op1 = self.who("operator")
        op1.ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "no_beds"})
        second = helper.ok("GET", f"/api/requests/{rid}")["destination"]["shelter"]["id"]
        self.assertNotEqual(first, second)
        op2 = self.who("operator")  # follows the request to the next shelter
        op2.ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        vol.ok("POST", f"/api/requests/{rid}/transport/claim")
        vol.ok("POST", f"/api/requests/{rid}/start")
        self.assertEqual(vol.ok("POST", f"/api/requests/{rid}/arrived")["status"], "ARRIVED")
        op2.ok("POST", f"/api/requests/{rid}/complete")

        epoch = demo.state(self.app)["epoch"]
        demo.reset(self.app)
        self.assertEqual(demo.state(self.app)["epoch"], epoch + 1)  # every frame starts again
        with self.app.db.read() as tx:
            self.assertEqual(tx.one("SELECT COUNT(*) AS n FROM requests")["n"], 0)

    def test_demo_routes_are_off_outside_demo(self):
        self.app.s.demo_mode = False
        st, _ = Client(self.app).call("POST", "/api/demo/session", {"who": "helper1"})
        self.assertEqual(st, 404)
        self.app.s.demo_mode = True
        st, out = Client(self.app).call("POST", "/api/demo/session", {"who": "helper1"})
        self.assertEqual(st, 200)
        self.assertTrue(out["token"])

    def test_demo_sessions_are_two_helpers_and_an_operator(self):
        h1, h2, op = self.who("helper1"), self.who("helper2"), self.who("operator")
        me1, me2, meo = h1.ok("GET", "/api/me"), h2.ok("GET", "/api/me"), op.ok("GET", "/api/me")
        self.assertEqual((me1["name"], me1["role"], me1["transportOptIn"]), ("Asha", "volunteer", False))
        self.assertEqual((me2["name"], me2["role"], me2["transportOptIn"], me2["vehicle"]), ("Rahul", "volunteer", True, "E-rickshaw"))
        self.assertEqual(meo["role"], "operator")
        sid = demo.cast(self.app)["operators"][1]["shelterId"]
        self.assertEqual(self.who("operator:" + sid).ok("GET", "/api/me")["shelter"]["id"], sid)
        for old in ("volunteer", "helper", "driver", ""):
            st, out = Client(self.app).call("POST", "/api/demo/session", {"who": old})
            self.assertEqual((st, out["error"]), (400, "bad_role"), old)
        st = demo.state(self.app)
        self.assertIn("helper2Base", st)
        self.assertNotIn("volunteerBase", st)
        # The demo passwords work for a normal sign-in too.
        for person in (demo.HELPER_1, demo.HELPER_2):
            Client(self.app).ok("POST", "/api/auth/login", {"phone": person["phone"], "password": person["password"]})

    def test_setup_updates_an_older_demo_cast_in_place(self):
        from warmroute import auth
        with self.app.db.tx() as tx:   # the old cast: "Helper" and "Volunteer" with the old passwords
            tx.q("UPDATE users SET name = 'Old helper', password_hash = ?, transport_opt_in = 1 WHERE phone = ?",
                 (auth.hash_password("demo-helper", 1000), demo.HELPER_1["phone"]))
            tx.q("UPDATE users SET name = 'Old volunteer', password_hash = ?, transport_opt_in = 0, base_lat = NULL, base_lng = NULL WHERE phone = ?",
                 (auth.hash_password("demo-volunteer", 1000), demo.HELPER_2["phone"]))
            n = tx.one("SELECT COUNT(*) AS n FROM users")["n"]
        demo.setup(self.app)
        demo.setup(self.app)   # idempotent
        with self.app.db.read() as tx:
            self.assertEqual(tx.one("SELECT COUNT(*) AS n FROM users")["n"], n)
            h1 = tx.one("SELECT * FROM users WHERE phone = ?", (demo.HELPER_1["phone"],))
            h2 = tx.one("SELECT * FROM users WHERE phone = ?", (demo.HELPER_2["phone"],))
        self.assertEqual((h1["name"], h1["transport_opt_in"], h1["base_lat"]), ("Asha", 0, None))
        self.assertEqual((h2["name"], h2["transport_opt_in"], h2["vehicle"], h2["base_lat"]),
                         ("Rahul", 1, "E-rickshaw", demo.HELPER_2_BASE["lat"]))
        self.assertTrue(auth.verify_password("demo-helper-1", h1["password_hash"]))
        self.assertTrue(auth.verify_password("demo-helper-2", h2["password_hash"]))
        self.assertFalse(auth.verify_password("demo-volunteer", h2["password_hash"]))

    # ------------------------------------------------------------ /api/demo/cast (the intro page)
    def test_cast_shape_sorted_and_private(self):
        out = Client(self.app).ok("GET", "/api/demo/cast")
        self.assertEqual(out["replayNight"], "2026-12-17")
        self.assertEqual(out["transportRadiusKm"], self.app.s.transport_radius_km)
        self.assertNotIn("volunteer", out)
        self.assertEqual(set(out["helper1"]), {"name", "place", "lat", "lng"})
        self.assertEqual(out["helper1"]["name"], "Asha")
        self.assertEqual(out["helper1"]["place"], demo.PICKUP["name"])
        v = out["helper2"]
        self.assertEqual(set(v), {"name", "vehicle", "place", "lat", "lng", "distanceFromPickupM"})
        self.assertEqual((v["name"], v["vehicle"]), ("Rahul", "E-rickshaw"))
        expect = util.haversine_m(demo.PICKUP["lat"], demo.PICKUP["lng"], demo.HELPER_2_BASE["lat"], demo.HELPER_2_BASE["lng"])
        self.assertAlmostEqual(v["distanceFromPickupM"], expect, delta=1)
        ops = out["operators"]
        self.assertEqual(len(ops), demo.state(self.app)["operators"])
        self.assertGreater(len(ops), 6)
        dists = [o["distanceM"] for o in ops]
        self.assertEqual(dists, sorted(dists))
        self.assertTrue(all(d <= demo.OPERATOR_RADIUS_M for d in dists))
        for o in ops:
            self.assertEqual(set(o), {"name", "shelterId", "shelterName", "distanceM", "reportedFree", "freeStatus"})
            self.assertIn(o["freeStatus"], ("known", "unverified", "not_reported"))
            if o["freeStatus"] == "known":
                self.assertIsInstance(o["reportedFree"], int)
            else:
                self.assertIsNone(o["reportedFree"])  # missing is null, never 0
        self.assertTrue(any(o["freeStatus"] == "not_reported" for o in ops), "the saved report has shelters without a count")
        # No phone numbers or passwords anywhere in the payload, nor in /api/demo/state or /api/config.
        for path in ("/api/demo/cast", "/api/demo/state", "/api/config"):
            text = json.dumps(Client(self.app).ok("GET", path))
            self.assertNotRegex(text, r"9\d{9}", path)
            self.assertNotIn("password", text.lower(), path)
            for secret in (demo.HELPER_1["password"], demo.HELPER_2["password"], demo.OPERATOR_PASSWORD):
                self.assertNotIn(secret, text, path)

    def test_cast_marks_unverified_counts_when_the_report_is_stale(self):
        from warmroute import availability as av
        real = av.source_state
        def stale(tx, settings):
            out = real(tx, settings)
            return {**out, "stale": True, "staleReason": "No successful refresh"}
        with mock.patch.object(av, "source_state", stale):
            ops = demo.cast(self.app)["operators"]
        self.assertTrue(ops)
        self.assertTrue(all(o["freeStatus"] == "unverified" and o["reportedFree"] is None for o in ops))

    def test_operator_names_are_unique_and_old_names_are_renamed(self):
        names = [o["name"] for o in demo.cast(self.app)["operators"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(names[:2], ["Meena Sharma", "Imran Qureshi"])
        self.assertEqual(len({demo.operator_name(i) for i in range(500)}), 500)
        # An older database: duplicate first names and "Operator, NS ..." names.
        with self.app.db.tx() as tx:
            ids = [r["id"] for r in tx.all("SELECT id FROM users WHERE role = 'operator' AND phone LIKE '900000%' ORDER BY phone")]
            for i, uid in enumerate(ids):
                tx.q("UPDATE users SET name = ? WHERE id = ?", ("Meena" if i % 2 else f"Operator, NS {i:03d}", uid))
        demo.setup(self.app)
        again = [o["name"] for o in demo.cast(self.app)["operators"]]
        self.assertEqual(again, names)
        demo.setup(self.app)  # idempotent
        self.assertEqual([o["name"] for o in demo.cast(self.app)["operators"]], names)

    def test_cast_is_404_when_demo_mode_is_off(self):
        self.app.s.demo_mode = False
        for method, path in (("GET", "/api/demo/cast"), ("GET", "/api/demo/state"), ("POST", "/api/demo/reset")):
            st, _ = Client(self.app).call(method, path, {} if method == "POST" else None)
            self.assertEqual(st, 404, path)
        cfg = Client(self.app).ok("GET", "/api/config")
        self.assertFalse(cfg["demoMode"])
        self.assertIsNone(cfg["demoUrl"])
        self.assertIsNone(cfg["demo"])

    def test_demo_url_setting(self):
        self.assertEqual(Client(self.app).ok("GET", "/api/config")["demoUrl"], "/demo")
        self.app.s.demo_url = "https://demo.example.org/demo"
        self.assertEqual(Client(self.app).ok("GET", "/api/config")["demoUrl"], "https://demo.example.org/demo")
        self.app.s.demo_mode = False   # a public site can point "Try the demo" at a separate demo server
        self.assertEqual(Client(self.app).ok("GET", "/api/config")["demoUrl"], "https://demo.example.org/demo")
        self.app.s.demo_url = "javascript:alert(1)"
        self.assertIsNone(Client(self.app).ok("GET", "/api/config")["demoUrl"])

    # ------------------------------------------------------------ reset at every stage
    def _story_until(self, stage):
        helper, vol = self.who("helper1"), self.who("helper2")
        pickup = {**{k: demo.PICKUP[k] for k in ("lat", "lng")}, "accuracy": 10, "source": "gps"}
        rid = helper.ok("POST", "/api/requests", {"pickup": pickup, "party": {"men": 1}})["id"]
        helper.ok("POST", f"/api/requests/{rid}/transport", {"mode": "help"})
        if stage == "pending":
            return
        self.who("operator").ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "no_beds"})
        if stage == "declined":
            return
        self.who("operator").ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        vol.ok("POST", f"/api/requests/{rid}/transport/claim")
        vol.ok("POST", f"/api/requests/{rid}/start")
        vol.ok("POST", f"/api/requests/{rid}/location", {"lat": 28.664, "lng": 77.226, "accuracy": 8})
        if stage == "trip":
            return
        vol.ok("POST", f"/api/requests/{rid}/arrived")

    def test_reset_leaves_a_clean_state_at_every_stage(self):
        nearest = demo.cast(self.app)["operators"][0]["shelterId"]
        for stage in ("pending", "declined", "trip", "arrived"):
            with self.subTest(stage=stage):
                self._story_until(stage)
                with self.app.db.read() as tx:
                    self.assertGreater(tx.one("SELECT COUNT(*) AS n FROM notifications")["n"], 0)
                    last_note = tx.one("SELECT MAX(id) AS n FROM notifications")["n"]
                epoch = demo.state(self.app)["epoch"]
                Client(self.app).ok("POST", "/api/demo/reset", {})
                st = demo.state(self.app)
                self.assertEqual(st["epoch"], epoch + 1)
                self.assertIsNone(st["currentShelter"])
                with self.app.db.read() as tx:
                    for t in ("requests", "attempts", "transport_offers", "notifications", "shelter_nights", "photos",
                              "cleared_requests"):
                        self.assertEqual(tx.one(f"SELECT COUNT(*) AS n FROM {t}")["n"], 0, t)
                    self.assertEqual(tx.one("SELECT COUNT(*) AS n FROM events WHERE request_id IS NOT NULL")["n"], 0)
                    v = tx.one("SELECT * FROM users WHERE phone = ?", (demo.HELPER_2["phone"],))
                    self.assertEqual((v["transport_opt_in"], v["base_lat"], v["base_lng"], v["live_lat"]),
                                     (1, demo.HELPER_2_BASE["lat"], demo.HELPER_2_BASE["lng"], None))
                    h = tx.one("SELECT * FROM users WHERE phone = ?", (demo.HELPER_1["phone"],))
                    self.assertEqual((h["transport_opt_in"], h["live_lat"]), (0, None))
                # The operator phone goes back to the shelter nearest the pickup.
                op = self.who("operator")
                self.assertEqual(op.ok("GET", "/api/me")["shelter"]["id"], nearest)
                # Notification ids are never reused, so an old "last seen" id cannot hide a new one.
                self._story_until("pending")
                with self.app.db.read() as tx:
                    self.assertGreater(tx.one("SELECT MIN(id) AS n FROM notifications")["n"], last_note)
                Client(self.app).ok("POST", "/api/demo/reset", {})


class DemoPages(unittest.TestCase):
    """The gateway at "/" exists only in demo mode; the landing page stays at /home."""

    def serve(self, demo_mode):
        d = tempfile.TemporaryDirectory()
        s = Settings(data_dir=d.name, pbkdf2_iterations=1000, dusib_enabled=demo_mode, background_jobs=False,
                     demo_mode=demo_mode, directions_osm_url="off")
        app = App(s, router=FakeRouter())
        httpd = serve(app, "127.0.0.1", 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        def stop():
            httpd.shutdown(); httpd.server_close(); app.stop(); app.db.close(); d.cleanup()
        self.addCleanup(stop)
        return httpd.server_address[1]

    def get(self, port, path):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", path)
        r = c.getresponse()
        body = r.read()
        c.close()
        return r, body

    def test_demo_mode_on(self):
        port = self.serve(True)
        r, body = self.get(port, "/")
        self.assertEqual(r.status, 200)
        self.assertIn(b"Try demo without login", body)
        self.assertIn(b'href="/home"', body)
        self.assertIn("script-src 'self'", r.getheader("Content-Security-Policy"))
        for path in ("/home", "/index.html"):
            r, body = self.get(port, path)
            self.assertEqual(r.status, 200, path)
            self.assertIn(b'class="demo-link"', body, path)
        r, body = self.get(port, "/demo")
        self.assertEqual(r.status, 200)
        self.assertNotRegex(body.decode(), r"<iframe[^>]*\ssrc=")   # frames load only after Start
        self.assertIn(b'allow="autoplay"', body)
        for path in ("/start.css", "/start.js", "/sounds.js", "/demo.js", "/demo.css"):
            self.assertEqual(self.get(port, path)[0].status, 200, path)
        self.assertEqual(self.get(port, "/api/demo/cast")[0].status, 200)
        for page in ("/", "/demo", "/home"):  # no inline scripts or handlers under the strict CSP
            body = self.get(port, page)[1].decode()
            self.assertNotRegex(body, r"<script(?![^>]*\ssrc=)[^>]*>", page)
            self.assertNotRegex(body, r"\son[a-z]+\s*=", page)

    def test_demo_mode_off(self):
        port = self.serve(False)
        r, body = self.get(port, "/")
        self.assertEqual(r.status, 200)
        self.assertIn(b'class="demo-link"', body)          # the normal landing page
        self.assertNotIn(b"Try demo without login", body)
        self.assertEqual(self.get(port, "/home")[0].status, 200)
        for path in ("/demo", "/demo.html", "/start.html", "/api/demo/cast", "/api/demo/state"):
            self.assertEqual(self.get(port, path)[0].status, 404, path)


if __name__ == "__main__":
    unittest.main()
