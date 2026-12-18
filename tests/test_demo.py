"""Demo mode: the seeded cast, the replayed DUSIB night and the whole story on one machine."""
import tempfile
import unittest

from warmroute import demo, util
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
        helper, vol = self.who("helper"), self.who("volunteer")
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
        st, _ = Client(self.app).call("POST", "/api/demo/session", {"who": "helper"})
        self.assertEqual(st, 404)
        self.app.s.demo_mode = True
        st, out = Client(self.app).call("POST", "/api/demo/session", {"who": "helper"})
        self.assertEqual(st, 200)
        self.assertTrue(out["token"])


if __name__ == "__main__":
    unittest.main()
