"""Turn-by-turn directions for the person taking someone to a shelter."""
import unittest

from warmroute import directions as D
from warmroute.routing import RoutingUnavailable

from .helpers import World
from .test_scenarios import PICKUP, shelter_point

OSRM_ROUTE = {
    "distance": 1500.0, "duration": 300.0,
    "legs": [{"steps": [
        {"distance": 400, "duration": 80, "name": "Lothian Road",
         "geometry": {"coordinates": [[77.2125, 28.6509], [77.2140, 28.6530]]},
         "maneuver": {"type": "depart", "bearing_after": 30, "location": [77.2125, 28.6509]}},
        {"distance": 1100, "duration": 220, "name": "Netaji Subhash Marg",
         "geometry": {"coordinates": [[77.2140, 28.6530], [77.2200, 28.6560]]},
         "maneuver": {"type": "turn", "modifier": "right", "location": [77.2140, 28.6530]}},
        {"distance": 0, "duration": 0, "name": "",
         "geometry": {"coordinates": [[77.2200, 28.6560], [77.2200, 28.6560]]},
         "maneuver": {"type": "arrive", "location": [77.2200, 28.6560]}},
    ]}],
}


class FakeOsm:
    name = "fake-osm"

    def __init__(self):
        self.calls = []

    def get(self, origin, dest, mode):
        self.calls.append((origin, dest, mode))
        if mode == "bus":
            raise RoutingUnavailable("no transit")
        return D.OsmDirections.parse(OSRM_ROUTE, mode)


class Parsing(unittest.TestCase):
    def test_google_polyline(self):
        pts = D.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
        self.assertEqual(pts, [[38.5, -120.2], [40.7, -120.95], [43.252, -126.453]])

    def test_osrm_steps_become_turn_instructions(self):
        out = D.OsmDirections.parse(OSRM_ROUTE, "bike")
        self.assertEqual([s["maneuver"] for s in out["steps"]], ["depart", "right", "arrive"])
        self.assertEqual(out["steps"][1]["text"], "Turn right onto Netaji Subhash Marg")
        self.assertTrue(out["steps"][0]["text"].startswith("Head northeast onto Lothian Road"))
        self.assertEqual(out["path"][out["steps"][1]["startIndex"]], [28.6530, 77.2140])
        self.assertEqual(out["distanceM"], 1500)

    def test_google_transit_step(self):
        route = {"distanceMeters": 3000, "duration": "900s", "legs": [{"steps": [
            {"distanceMeters": 3000, "staticDuration": "900s", "polyline": {"encodedPolyline": "_p~iF~ps|U_ulLnnqC"},
             "navigationInstruction": {"instructions": "Bus towards Mori Gate"},
             "transitDetails": {"transitLine": {"nameShort": "181", "vehicle": {"name": {"text": "Bus"}}},
                                "stopDetails": {"departureStop": {"name": "ISBT"}, "arrivalStop": {"name": "Mori Gate"}},
                                "stopCount": 3, "headsign": "Mori Gate"}}]}]}
        out = D.GoogleDirections.parse(route, "bus")
        self.assertEqual(out["steps"][0]["transit"]["line"], "181")
        self.assertEqual(out["steps"][0]["maneuver"], "transit")
        self.assertEqual(out["steps"][-1]["maneuver"], "arrive")

    def test_fallback_estimate_and_bus_note(self):
        dirs = D.Directions([FakeOsm()])
        out = dirs.get((28.65, 77.21), (28.66, 77.22), "bus")
        self.assertTrue(out["estimate"])
        self.assertIn("Google Maps key", out["note"])
        self.assertIn("travelmode=transit", out["googleMapsUrl"])
        self.assertFalse(dirs.get((28.65, 77.21), (28.66, 77.22), "car")["estimate"])


class Endpoint(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.osm = FakeOsm()
        self.w.app.directions = D.Directions([self.osm])

    def tearDown(self):
        self.w.close()

    def test_driver_gets_pickup_then_shelter_others_refused(self):
        driver = self.w.volunteer("Driver", opt_in=True, base={"lat": 28.6520, "lng": 77.2130})
        helper = self.w.volunteer()
        rid = helper.ok("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 1}})["id"]
        helper.ok("POST", f"/api/requests/{rid}/transport", {"mode": "help"})
        st, _ = driver.call("GET", f"/api/requests/{rid}/directions?mode=car")
        self.assertEqual(st, 403)  # not the driver yet
        driver.ok("POST", f"/api/requests/{rid}/transport/claim")
        self.w.ops["032"].ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})

        out = driver.ok("GET", f"/api/requests/{rid}/directions?mode=bike")
        self.assertEqual(out["to"], "pickup")
        self.assertEqual(self.osm.calls[-1][0], (28.6520, 77.2130))  # from the driver's base
        self.assertEqual(self.osm.calls[-1][2], "bike")
        self.assertEqual(out["steps"][1]["maneuver"], "right")

        driver.ok("POST", f"/api/requests/{rid}/start")
        out = driver.ok("GET", f"/api/requests/{rid}/directions?mode=car&lat=28.6512&lng=77.2127")
        self.assertEqual(out["to"], "shelter")
        dest = shelter_point(self.w, "032")
        self.assertEqual(self.osm.calls[-1][1], (dest["lat"], dest["lng"]))
        self.assertEqual(self.osm.calls[-1][0], (28.6512, 77.2127))

        self.assertEqual(helper.call("GET", f"/api/requests/{rid}/directions?mode=car")[0], 403)
        self.assertEqual(driver.call("GET", f"/api/requests/{rid}/directions?mode=plane")[0], 400)

    def test_helper_taking_them_gets_shelter_directions(self):
        helper = self.w.volunteer()
        rid = helper.ok("POST", "/api/requests", {"pickup": PICKUP, "party": {"men": 1}})["id"]
        helper.ok("POST", f"/api/requests/{rid}/transport", {"mode": "self"})
        self.w.ops["032"].ok("POST", f"/api/requests/{rid}/decision", {"decision": "accept"})
        out = helper.ok("GET", f"/api/requests/{rid}/directions?mode=walk")
        self.assertEqual(out["to"], "shelter")
        self.assertEqual(self.osm.calls[-1][0], (PICKUP["lat"], PICKUP["lng"]))


if __name__ == "__main__":
    unittest.main()


class GoogleKeyRefused(unittest.TestCase):
    """A key without the Routes API: short message, one call, then no calls for a while."""

    def test_403_trips_the_breaker(self):
        import http.server
        import threading
        from warmroute import routing
        hits = []
        body = b'{"error": {"code": 403, "message": "Permission denied on the service.", "status": "PERMISSION_DENIED"}}'

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                hits.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(403); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        routing.BREAKER.until = 0
        try:
            g = routing.GoogleRouter("test-key", base_url=f"http://127.0.0.1:{srv.server_address[1]}")
            with self.assertLogs("warmroute.routing", "ERROR"):
                with self.assertRaises(RoutingUnavailable) as e:
                    g.matrix((28.65, 77.21), [(28.66, 77.22)])
            self.assertEqual(str(e.exception), "the Google Maps key is not allowed to use the Routes API")
            with self.assertRaises(RoutingUnavailable):
                g.route((28.65, 77.21), (28.66, 77.22))
            self.assertEqual(len(hits), 1)  # the second call did not reach Google
            d = D.Directions([D.GoogleDirections("test-key", f"http://127.0.0.1:{srv.server_address[1]}")])
            self.assertTrue(d.get((28.65, 77.21), (28.66, 77.22), "car")["estimate"])  # directions still answer
        finally:
            routing.BREAKER.until = 0
            srv.shutdown()
