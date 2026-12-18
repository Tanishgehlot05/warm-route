"""Source parsing, accounts and permissions, and the real HTTP server (static pages, CSRF, live stream)."""
from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.helpers import PICKUP, Client, World  # noqa: E402
from warmroute import util  # noqa: E402
from warmroute.dusib import parse_range_report  # noqa: E402
from warmroute.server import serve  # noqa: E402
from warmroute.workflow import derive_status  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "dusib_report_sample.html")


class DusibParser(unittest.TestCase):
    def test_real_markup(self):
        with open(FIXTURE, encoding="utf-8") as f:
            r = parse_range_report(f.read())
        self.assertEqual(r["updatedText"], "Fri, 18 Dec, 2026 at 08:21:13 pm")
        self.assertEqual(r["dates"], ["2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"])
        by = {s["code"]: s for s in r["shelters"]}
        self.assertEqual(len(by), 6)
        self.assertEqual(by["001"]["capacity"], 150)
        self.assertEqual(by["001"]["type"], "RCC BUILDING")
        self.assertEqual(by["080"]["type"], "PORTA CABIN")
        self.assertEqual(by["001"]["nights"]["2026-12-17"], {"day": 35, "night": 67})
        self.assertEqual(by["001"]["nights"]["2026-12-18"], {"day": None, "night": None})  # "NA" stays missing

    def test_layout_change_is_an_error_not_zero_beds(self):
        with self.assertRaises(ValueError):
            parse_range_report("<html><table><tr><td>Something else</td></tr></table></html>")


class StatusModel(unittest.TestCase):
    def test_derived_statuses(self):
        cases = [
            (("OPEN", "SEARCHING", "UNDECIDED", False), "REQUEST_CREATED"),
            (("OPEN", "PENDING", "UNDECIDED", False), "OPERATOR_PENDING"),
            (("OPEN", "PENDING", "REQUIRED", False), "TRANSPORT_REQUIRED"),
            (("OPEN", "PENDING", "ASSIGNED", False), "SHELTER_PENDING"),
            (("OPEN", "ACCEPTED", "ASSIGNED", False), "TRANSPORT_ASSIGNED"),
            (("OPEN", "ACCEPTED", "SELF", False), "SHELTER_ACCEPTED"),
            (("OPEN", "PENDING", "SELF", True), "REROUTING"),
            (("IN_TRANSIT", "ACCEPTED", "SELF", True), "IN_TRANSIT"),
            (("IN_TRANSIT", "PENDING", "SELF", True), "REROUTING"),
            (("OPEN", "EXHAUSTED", "SELF", True), "ESCALATED"),
            (("ARRIVED", "ACCEPTED", "SELF", False), "ARRIVED"),
            (("COMPLETED", "ACCEPTED", "SELF", False), "COMPLETED"),
            (("CANCELLED", "PENDING", "REQUIRED", False), "CANCELLED"),
        ]
        for args, want in cases:
            self.assertEqual(derive_status(*args), want, args)


class AccountsAndPermissions(unittest.TestCase):
    def setUp(self):
        util.clock.offset = timedelta(0)
        self.w = World(operators=("032", "014"))

    def tearDown(self):
        self.w.close()

    def test_bootstrap_link_is_single_use(self):
        self.assertIsNone(self.w.app.bootstrap_token())  # an admin exists now

    def test_roles_are_enforced(self):
        vol = self.w.volunteer()
        anon = Client(self.w.app)
        self.assertEqual(anon.call("GET", "/api/me")[0], 401)
        self.assertEqual(vol.call("GET", "/api/admin/users")[0], 403)
        self.assertEqual(self.w.ops["032"].call("POST", "/api/admin/operators", {"name": "X Y", "phone": "9333333333",
                                                                                  "shelterId": "030"})[0], 403)
        self.assertEqual(self.w.ops["032"].call("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 1}})[0], 403)
        st, err = vol.call("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 1}}, csrf=False)
        self.assertEqual((st, err["error"]), (403, "csrf"))

    def test_operator_is_bound_to_one_shelter(self):
        st, err = self.w.admin.call("POST", "/api/admin/operators", {"name": "Second", "phone": "9444444444", "shelterId": "032"})
        self.assertEqual((st, err["error"]), (409, "shelter_has_operator"))
        me = self.w.ops["014"].ok("GET", "/api/me")
        self.assertEqual(me["shelterId"], "014")
        vol = self.w.volunteer()
        rid = vol.ok("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 1}})["id"]
        st, err = self.w.ops["014"].call("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        self.assertEqual((st, err["error"]), (409, "not_pending"))  # it is waiting for 032, not 014
        op032 = self.w.ops["032"].ok("GET", "/api/me")
        st, err = self.w.admin.call("POST", f"/api/admin/users/{op032['id']}/reassign", {"shelterId": "028"})
        self.assertEqual((st, err["error"]), (409, "operator_busy"))
        self.w.ops["032"].ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "no_beds"})
        self.w.ops["014"].ok("POST", f"/api/requests/{rid}/decision", {"decision": "reject", "reason": "no_beds"})
        self.w.admin.ok("POST", f"/api/admin/users/{op032['id']}/reassign", {"shelterId": "028"})
        self.assertEqual(self.w.ops["032"].ok("GET", "/api/me")["shelterId"], "028")
        audit = [e["type"] for e in self.w.admin.ok("GET", "/api/admin/audit")["events"]]
        self.assertIn("operator_reassigned", audit)
        self.assertIn("operator_created", audit)

    def test_suspended_user_is_signed_out(self):
        vol = self.w.volunteer()
        uid = vol.ok("GET", "/api/me")["id"]
        self.w.admin.ok("POST", f"/api/admin/users/{uid}/status", {"status": "suspended"})
        self.assertEqual(vol.call("GET", "/api/me")[0], 401)

    def test_login_and_rate_limit(self):
        c = Client(self.w.app)
        c.ok("POST", "/api/auth/register", {"name": "Ravi", "phone": "+91 98111 22233", "password": "longenough"})
        c2 = Client(self.w.app)
        self.assertEqual(c2.call("POST", "/api/auth/login", {"phone": "9811122233", "password": "nope"})[0], 401)
        c2.ok("POST", "/api/auth/login", {"phone": "09811122233", "password": "longenough"})
        for _ in range(8):
            c2.call("POST", "/api/auth/login", {"phone": "9811122233", "password": "wrong"})
        st, err = c2.call("POST", "/api/auth/login", {"phone": "9811122233", "password": "longenough"})
        self.assertEqual((st, err["error"]), (429, "too_many_attempts"))

    def test_passwords_are_hashed(self):
        with self.w.app.db.read() as tx:
            for row in tx.all("SELECT password_hash FROM users WHERE password_hash IS NOT NULL"):
                self.assertTrue(row["password_hash"].startswith("pbkdf2_sha256$"))
            for row in tx.all("SELECT token_hash FROM sessions"):
                self.assertEqual(len(row["token_hash"]), 64)

    def test_admin_shelter_location(self):
        st, err = self.w.admin.call("PATCH", "/api/admin/shelters/030", {"lat": 19.0, "lng": 72.8})
        self.assertEqual((st, err["error"]), (400, "bad_location"))
        self.w.admin.ok("PATCH", "/api/admin/shelters/030", {"lat": 28.6505, "lng": 77.2101})
        s = {x["id"]: x for x in Client(self.w.app).ok("GET", "/api/shelters")["shelters"]}["030"]
        self.assertEqual((s["lat"], s["lng"]), (28.6505, 77.2101))

    def test_operator_requests_access_and_coordinator_approves(self):
        anon = Client(self.w.app)
        body = {"shelterId": "028", "name": "Meena Devi", "designation": "Caretaker", "phone": "9555500011",
                "password": "shelter-pass-1", "note": "Day caretaker since 2023"}
        app_ = anon.ok("POST", "/api/auth/operator-apply", body)["application"]
        self.assertEqual((app_["status"], app_["shelterId"]), ("pending", "028"))
        self.assertNotIn("passwordHash", app_)
        # Nothing is granted yet: no session, and sign-in explains the wait.
        self.assertEqual(anon.call("GET", "/api/me")[0], 401)
        st, err = Client(self.w.app).call("POST", "/api/auth/login", {"phone": "9555500011", "password": "shelter-pass-1"})
        self.assertEqual((st, err["error"]), (403, "operator_pending"))
        st, err = Client(self.w.app).call("POST", "/api/auth/login", {"phone": "9555500011", "password": "wrong-pass"})
        self.assertEqual((st, err["error"]), (401, "bad_credentials"))
        # A pending request does not hold the shelter, and the same number cannot ask twice.
        st, err = anon.call("POST", "/api/auth/operator-apply", {**body, "shelterId": "030"})
        self.assertEqual((st, err["error"]), (409, "already_applied"))
        # Only coordinators see and decide requests; they are told about new ones.
        self.assertEqual(self.w.ops["032"].call("GET", "/api/admin/operator-applications")[0], 403)
        notes = self.w.admin.ok("GET", "/api/notifications")["notifications"]
        self.assertTrue(any(n["kind"] == "operator_application" for n in notes))
        listed = self.w.admin.ok("GET", "/api/admin/operator-applications")["applications"]
        self.assertEqual([a["id"] for a in listed], [app_["id"]])
        self.w.admin.ok("POST", f"/api/admin/operator-applications/{app_['id']}/approve", {})
        st, err = self.w.admin.call("POST", f"/api/admin/operator-applications/{app_['id']}/approve", {})
        self.assertEqual((st, err["error"]), (409, "already_decided"))
        op = Client(self.w.app)
        me = op.ok("POST", "/api/auth/login", {"phone": "9555500011", "password": "shelter-pass-1"})
        self.assertEqual((me["role"], me["shelterId"]), ("operator", "028"))
        op.ok("GET", "/api/operator/shelter")
        audit = [e["type"] for e in self.w.admin.ok("GET", "/api/admin/audit")["events"]]
        self.assertIn("operator_applied", audit)
        self.assertIn("operator_approved", audit)

    def test_operator_access_rules(self):
        anon = Client(self.w.app)
        base = {"name": "Raju", "phone": "9555500022", "password": "shelter-pass-2"}
        st, err = anon.call("POST", "/api/auth/operator-apply", {**base, "shelterId": "032"})
        self.assertEqual((st, err["error"]), (409, "shelter_has_operator"))
        st, err = anon.call("POST", "/api/auth/operator-apply", {**base, "shelterId": "999"})
        self.assertEqual((st, err["error"]), (404, "no_shelter"))
        st, err = anon.call("POST", "/api/auth/operator-apply", {**base, "shelterId": "030", "phone": "9000000001"})
        self.assertEqual((st, err["error"]), (409, "phone_taken"))  # the coordinator's own number
        # Declined: sign-in shows the reason; the number may ask again.
        a = anon.ok("POST", "/api/auth/operator-apply", {**base, "shelterId": "030"})["application"]
        self.w.admin.ok("POST", f"/api/admin/operator-applications/{a['id']}/reject", {"note": "Not on the staff list"})
        st, err = Client(self.w.app).call("POST", "/api/auth/login", {"phone": base["phone"], "password": base["password"]})
        self.assertEqual((st, err["error"]), (403, "operator_rejected"))
        self.assertIn("Not on the staff list", err["message"])
        # Two people ask for the same shelter: the second approval is refused.
        a1 = anon.ok("POST", "/api/auth/operator-apply", {**base, "shelterId": "030"})["application"]
        a2 = anon.ok("POST", "/api/auth/operator-apply", {**base, "phone": "9555500033", "shelterId": "030"})["application"]
        self.w.admin.ok("POST", f"/api/admin/operator-applications/{a1['id']}/approve", {})
        st, err = self.w.admin.call("POST", f"/api/admin/operator-applications/{a2['id']}/approve", {})
        self.assertEqual((st, err["error"]), (409, "shelter_has_operator"))


class HttpServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.w = World(operators=("032",))
        cls.httpd = serve(cls.w.app, "127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.w.app.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.w.close()

    def req(self, method, path, body=None, cookie=None, csrf=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"}
        if csrf:
            h["X-Requested-With"] = "WarmRoute"
        if cookie:
            h["Cookie"] = cookie
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def test_pages_and_headers(self):
        for path in ("/", "/app"):
            r, body = self.req("GET", path)
            self.assertEqual(r.status, 200, path)
            self.assertIn("text/html", r.getheader("Content-Type"))
            self.assertIn("script-src 'self'", r.getheader("Content-Security-Policy"))
            self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")
            self.assertIn(b"WarmRoute", body)
        self.assertEqual(self.req("GET", "/../warmroute/db.py")[0].status, 404)
        self.assertEqual(self.req("GET", "/%2e%2e/run.py")[0].status, 404)
        r, _ = self.req("GET", "/vendor/leaflet/leaflet.js")
        self.assertEqual(r.status, 200)

    def test_cookie_session_and_live_stream(self):
        r, body = self.req("POST", "/api/auth/register", {"name": "Stream Tester", "phone": "9555555555",
                                                          "password": "streaming1"})
        self.assertEqual(r.status, 201, body)
        set_cookie = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        cookie = set_cookie.split(";")[0]
        r, _ = self.req("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 1}}, cookie=cookie, csrf=False)
        self.assertEqual(r.status, 403)

        got = []
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/stream", headers={"Cookie": cookie})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertIn("text/event-stream", resp.getheader("Content-Type"))

        def reader():
            for raw in resp:
                line = raw.decode().strip()
                if line.startswith("data: {") and line != "data: {}":
                    got.append(json.loads(line[6:]))
                    if any(e.get("type") == "request" for e in got):
                        return
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        time.sleep(0.3)
        r, body = self.req("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 1}}, cookie=cookie)
        self.assertEqual(r.status, 201, body)
        t.join(5)
        resp.close()
        conn.close()
        self.assertTrue(any(e.get("type") == "request" for e in got), got)

    def test_upload_limit(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("POST", "/api/uploads")
        c.putheader("Content-Length", str(self.w.app.s.photo_max_bytes + 1))
        c.putheader("X-Requested-With", "WarmRoute")
        c.endheaders()
        r = c.getresponse()
        self.assertEqual(r.status, 413)
        c.close()


if __name__ == "__main__":
    unittest.main()
