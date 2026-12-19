"""Turn-by-turn directions for whoever takes the person to the shelter.

Modes: ``bike`` (motorbike or scooter), ``car`` (car, auto or e-rickshaw), ``bus``
(public transport) and ``walk``. Every provider returns the same shape:

    {"mode", "provider", "estimate", "distanceM", "durationS",
     "path": [[lat, lng], ...],                      # the whole route, start to end
     "steps": [{"text", "maneuver", "distanceM", "durationS", "at": [lat, lng],
                "startIndex", "transit"?}],          # startIndex points into path
     "note"?}

Providers, best first:

0. Amazon Location Service Routes API v2 (when AWS is on): car, motorbike (its
   "Scooter" mode) and walking, with turn-by-turn steps. A response is used only if
   it has a route line and steps; otherwise the next provider is asked.
1. Google Routes API (``GOOGLE_MAPS_API_KEY``): car, two-wheeler, transit (bus and
   metro with line numbers and stops) and walking.
2. OpenStreetMap routing (``DIRECTIONS_OSM_URL``, by default the free FOSSGIS servers
   at routing.openstreetmap.de): car, bike and walking. Not transit. Only the two
   points are sent, never who the person is. Set DIRECTIONS_OSM_URL=off to disable.
3. A straight-line estimate, clearly labelled, so the screen still shows the
   distance and the direction to head when no routing service can be reached.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import util
from .routing import BREAKER, RoutingUnavailable, _dur, _wp, explain_http

log = logging.getLogger("warmroute.directions")

MODES = ("bike", "car", "bus", "walk")
GOOGLE_MODE = {"bike": "TWO_WHEELER", "car": "DRIVE", "bus": "TRANSIT", "walk": "WALK"}
OSM_PROFILE = {"car": "routed-car", "bike": "routed-bike", "walk": "routed-foot"}
# Straight-line speeds for the estimate, in metres per second, with a road-detour factor.
EST_SPEED = {"bike": 6.5, "car": 6.0, "bus": 3.5, "walk": 1.3}
DETOUR = 1.35


def decode_polyline(s: str) -> list[list[float]]:
    """Google's encoded polyline format -> [[lat, lng], ...]."""
    out, i, lat, lng = [], 0, 0, 0
    while i < len(s):
        vals = []
        for _ in range(2):
            shift = result = 0
            while True:
                b = ord(s[i]) - 63
                i += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            vals.append(~(result >> 1) if result & 1 else result >> 1)
        lat += vals[0]
        lng += vals[1]
        out.append([lat / 1e5, lng / 1e5])
    return out


def bearing(a, b) -> float:
    p = math.pi / 180
    y = math.sin((b[1] - a[1]) * p) * math.cos(b[0] * p)
    x = math.cos(a[0] * p) * math.sin(b[0] * p) - math.sin(a[0] * p) * math.cos(b[0] * p) * math.cos((b[1] - a[1]) * p)
    return (math.atan2(y, x) / p + 360) % 360


COMPASS = ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"]


def compass(deg: float) -> str:
    return COMPASS[int((deg + 22.5) // 45) % 8]


def _join(paths: list[list[list[float]]]) -> tuple[list, list[int]]:
    """Concatenate step paths into one route; return it and where each step starts."""
    path: list = []
    starts: list[int] = []
    for p in paths:
        if path and p and path[-1] == p[0]:
            p = p[1:]
            starts.append(len(path) - 1)
        else:
            starts.append(len(path))
        path.extend(p)
    return path, starts


# ---------------------------------------------------------------- Google Routes API
GOOGLE_MANEUVER = {
    "TURN_LEFT": "left", "TURN_RIGHT": "right", "TURN_SLIGHT_LEFT": "slight-left", "TURN_SLIGHT_RIGHT": "slight-right",
    "TURN_SHARP_LEFT": "sharp-left", "TURN_SHARP_RIGHT": "sharp-right", "UTURN_LEFT": "uturn", "UTURN_RIGHT": "uturn",
    "STRAIGHT": "straight", "RAMP_LEFT": "slight-left", "RAMP_RIGHT": "slight-right", "MERGE": "straight",
    "FORK_LEFT": "slight-left", "FORK_RIGHT": "slight-right", "ROUNDABOUT_LEFT": "roundabout",
    "ROUNDABOUT_RIGHT": "roundabout", "DEPART": "depart", "NAME_CHANGE": "straight", "FERRY": "straight",
}


class GoogleDirections:
    name = "google-routes"

    def __init__(self, api_key, base_url="https://routes.googleapis.com", timeout=12):
        self.key, self.base, self.timeout = api_key, base_url, timeout

    def get(self, origin, dest, mode):
        body = {"origin": _wp(*origin), "destination": _wp(*dest), "travelMode": GOOGLE_MODE[mode],
                "languageCode": "en-IN", "units": "METRIC", "polylineQuality": "HIGH_QUALITY"}
        if mode == "car":
            body["routingPreference"] = "TRAFFIC_AWARE"
        mask = ",".join("routes." + f for f in (
            "distanceMeters", "duration", "polyline.encodedPolyline", "legs.steps.distanceMeters",
            "legs.steps.staticDuration", "legs.steps.polyline.encodedPolyline", "legs.steps.startLocation",
            "legs.steps.navigationInstruction", "legs.steps.travelMode", "legs.steps.transitDetails"))
        BREAKER.check()
        req = urllib.request.Request(self.base + "/directions/v2:computeRoutes", data=json.dumps(body).encode(),
                                     method="POST", headers={"Content-Type": "application/json",
                                                             "X-Goog-Api-Key": self.key, "X-Goog-FieldMask": mask})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                res = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")[:2000]
            reason, key_refused = explain_http(e.code, raw)
            if key_refused:
                BREAKER.trip(reason, raw)
            raise RoutingUnavailable(reason)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise RoutingUnavailable(f"Routes API unreachable: {e}")
        routes = res.get("routes") or []
        if not routes:
            raise RoutingUnavailable("No route for this mode")
        return self.parse(routes[0], mode)

    @staticmethod
    def parse(route, mode) -> dict:
        raw = [s for leg in route.get("legs") or [] for s in leg.get("steps") or []]
        paths = [decode_polyline((s.get("polyline") or {}).get("encodedPolyline") or "") for s in raw]
        path, starts = _join(paths)
        if not path:
            path = decode_polyline((route.get("polyline") or {}).get("encodedPolyline") or "")
        steps = []
        for s, start, p in zip(raw, starts, paths):
            nav = s.get("navigationInstruction") or {}
            loc = ((s.get("startLocation") or {}).get("latLng") or {})
            at = [loc.get("latitude"), loc.get("longitude")] if loc else (p[0] if p else None)
            step = {"text": nav.get("instructions") or "Continue", "maneuver": GOOGLE_MANEUVER.get(nav.get("maneuver"), "straight"),
                    "distanceM": int(s.get("distanceMeters") or 0), "durationS": _dur(s.get("staticDuration")),
                    "at": at, "startIndex": start}
            td = s.get("transitDetails")
            if td:
                line = td.get("transitLine") or {}
                stops = td.get("stopDetails") or {}
                step["maneuver"] = "transit"
                step["transit"] = {
                    "line": line.get("nameShort") or line.get("name"),
                    "vehicle": ((line.get("vehicle") or {}).get("name") or {}).get("text"),
                    "headsign": td.get("headsign"),
                    "from": (stops.get("departureStop") or {}).get("name"),
                    "to": (stops.get("arrivalStop") or {}).get("name"),
                    "stops": td.get("stopCount"),
                    "departs": ((td.get("localizedValues") or {}).get("departureTime") or {}).get("time", {}).get("text"),
                }
            steps.append(step)
        steps.append({"text": "Arrive at the destination", "maneuver": "arrive", "distanceM": 0, "durationS": 0,
                      "at": path[-1] if path else None, "startIndex": max(0, len(path) - 1)})
        return {"mode": mode, "provider": "google-routes", "estimate": False,
                "distanceM": int(route.get("distanceMeters") or 0), "durationS": _dur(route.get("duration")),
                "path": path, "steps": steps}


# ---------------------------------------------------------------- Amazon Location Service (Routes v2)
AWS_MODE = {"car": "Car", "bike": "Scooter", "walk": "Pedestrian"}
AWS_STEER = {"Left": "left", "Right": "right", "Straight": "straight"}
STEP_DETAILS = ("TurnStepDetails", "KeepStepDetails", "ExitStepDetails", "RampStepDetails", "UTurnStepDetails",
                "RoundaboutEnterStepDetails", "RoundaboutExitStepDetails", "RoundaboutPassStepDetails",
                "EnterHighwayStepDetails", "ContinueHighwayStepDetails")


def _road(step: dict) -> str:
    for k in ("NextRoad", "CurrentRoad"):
        r = step.get(k) or {}
        for name in r.get("RoadName") or []:
            if name.get("Value"):
                return name["Value"]
        for num in r.get("RouteNumber") or []:
            if num.get("Value"):
                return num["Value"]
    return ""


def aws_step_text(step: dict) -> tuple[str, str]:
    t = step.get("Type") or "Continue"
    det = next((step[k] for k in STEP_DETAILS if step.get(k)), {}) or {}
    steer = AWS_STEER.get(det.get("SteeringDirection"), "straight")
    intensity = det.get("TurnIntensity")
    icon = steer
    if steer in ("left", "right") and intensity == "Slight":
        icon = "slight-" + steer
    elif steer in ("left", "right") and intensity == "Sharp":
        icon = "sharp-" + steer
    road = _road(step)
    onto = (" onto " + road) if road else ""
    if step.get("Instruction"):
        text = step["Instruction"]
    elif t == "Depart":
        text, icon = "Start" + onto, "depart"
    elif t == "Arrive":
        text, icon = "Arrive at the destination", "arrive"
    elif t.startswith("Roundabout"):
        text, icon = "At the roundabout, follow the road" + onto, "roundabout"
    elif t == "UTurn":
        text, icon = "Make a U-turn" + onto, "uturn"
    elif t == "Turn":
        text = {"left": "Turn left", "right": "Turn right"}.get(steer, "Continue") + onto
    elif t == "Keep":
        text = {"left": "Keep left", "right": "Keep right"}.get(steer, "Keep straight") + onto
    else:
        text = "Continue" + onto
    if t == "Depart":
        icon = "depart"
    elif t == "Arrive":
        icon = "arrive"
    return text, icon


class AwsDirections:
    name = "aws-location"

    def get(self, origin, dest, mode):
        from . import awsx
        if mode not in AWS_MODE:
            raise RoutingUnavailable("Amazon Location Service has no public transport directions")
        try:
            res = awsx.call("geo-routes", "CalculateRoutes", lambda c: c.calculate_routes(
                Origin=[origin[1], origin[0]], Destination=[dest[1], dest[0]], TravelMode=AWS_MODE[mode],
                LegGeometryFormat="Simple", TravelStepType="TurnByTurn", Languages=["en"]),
                note=f"turn-by-turn directions ({mode})")
        except awsx.AwsUnavailable as e:
            raise RoutingUnavailable(f"Amazon Location Service is unavailable ({e.code})")
        routes = res.get("Routes") or []
        if not routes:
            raise RoutingUnavailable("Amazon Location Service found no route for this mode")
        out = self.parse(routes[0], mode)
        if len(out["path"]) < 2 or len(out["steps"]) < 2:
            awsx.annotate_last("geo-routes", "no usable steps; used the next directions service")
            raise RoutingUnavailable("Amazon Location Service gave no usable steps")
        return out

    @staticmethod
    def parse(route, mode) -> dict:
        from .routing import aws_totals
        path: list = []
        steps: list = []
        for leg in route.get("Legs") or []:
            pts = [[p[1], p[0]] for p in ((leg.get("Geometry") or {}).get("LineString") or []) if len(p) >= 2]
            base = len(path)
            if path and pts and path[-1] == pts[0]:
                pts = pts[1:]
                base -= 1
            path.extend(pts)
            det = leg.get("VehicleLegDetails") or leg.get("PedestrianLegDetails") or {}
            for st in det.get("TravelSteps") or []:
                if st.get("Type") == "Arrive":
                    continue
                text, icon = aws_step_text(st)
                idx = max(0, min(len(path) - 1, base + int(st.get("GeometryOffset") or 0))) if path else 0
                steps.append({"text": text, "maneuver": icon, "distanceM": int(st.get("Distance") or 0),
                              "durationS": int(st.get("Duration") or 0), "at": path[idx] if path else None,
                              "startIndex": idx})
        if path:
            steps.append({"text": "Arrive at the destination", "maneuver": "arrive", "distanceM": 0, "durationS": 0,
                          "at": path[-1], "startIndex": len(path) - 1})
        dist, dur = aws_totals(route)
        return {"mode": mode, "provider": "aws-location", "estimate": False, "distanceM": dist, "durationS": dur,
                "path": path, "steps": steps}


# ---------------------------------------------------------------- OpenStreetMap routing (OSRM)
def osrm_text(m: dict, name: str, exit_no=None) -> tuple[str, str]:
    t, mod = m.get("type"), (m.get("modifier") or "straight")
    onto = (" onto " + name) if name else ""
    if t == "depart":
        return "Head " + compass(m.get("bearing_after", 0)) + onto, "depart"
    if t == "arrive":
        return "Arrive at the destination", "arrive"
    if t in ("roundabout", "rotary", "roundabout turn"):
        nth = {1: "1st", 2: "2nd", 3: "3rd"}.get(exit_no, f"{exit_no}th" if exit_no else "")
        return "At the roundabout, take the " + (nth + " " if nth else "") + "exit" + onto, "roundabout"
    word = {"uturn": "Make a U-turn", "sharp right": "Turn sharp right", "right": "Turn right",
            "slight right": "Keep slightly right", "straight": "Continue straight", "slight left": "Keep slightly left",
            "left": "Turn left", "sharp left": "Turn sharp left"}.get(mod, "Continue")
    if t in ("continue", "new name") and mod == "straight":
        word = "Continue"
    icon = {"uturn": "uturn", "sharp right": "sharp-right", "right": "right", "slight right": "slight-right",
            "straight": "straight", "slight left": "slight-left", "left": "left", "sharp left": "sharp-left"}.get(mod, "straight")
    return word + onto, icon


class OsmDirections:
    name = "openstreetmap"

    def __init__(self, base_url="https://routing.openstreetmap.de", timeout=6):
        self.base, self.timeout = base_url.rstrip("/"), timeout

    def get(self, origin, dest, mode):
        if mode not in OSM_PROFILE:
            raise RoutingUnavailable("Public transport directions need a Google Maps key")
        coords = f"{origin[1]:.6f},{origin[0]:.6f};{dest[1]:.6f},{dest[0]:.6f}"
        url = (f"{self.base}/{OSM_PROFILE[mode]}/route/v1/driving/{coords}?"
               + urllib.parse.urlencode({"overview": "full", "geometries": "geojson", "steps": "true"}))
        req = urllib.request.Request(url, headers={"User-Agent": "WarmRoute night-shelter rescue"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                res = json.loads(r.read().decode())
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise RoutingUnavailable(f"OpenStreetMap routing unreachable: {e}")
        if res.get("code") != "Ok" or not res.get("routes"):
            raise RoutingUnavailable("OpenStreetMap routing found no route")
        return self.parse(res["routes"][0], mode)

    @staticmethod
    def parse(route, mode) -> dict:
        raw = [s for leg in route.get("legs") or [] for s in leg.get("steps") or []]
        paths = [[[c[1], c[0]] for c in (s.get("geometry") or {}).get("coordinates") or []] for s in raw]
        path, starts = _join(paths)
        steps = []
        for s, start in zip(raw, starts):
            m = s.get("maneuver") or {}
            text, icon = osrm_text(m, s.get("name") or s.get("ref") or "", m.get("exit"))
            loc = m.get("location") or [None, None]
            steps.append({"text": text, "maneuver": icon, "distanceM": int(s.get("distance") or 0),
                          "durationS": int(s.get("duration") or 0), "at": [loc[1], loc[0]], "startIndex": start})
        return {"mode": mode, "provider": "openstreetmap", "estimate": False,
                "distanceM": int(route.get("distance") or 0), "durationS": int(route.get("duration") or 0),
                "path": path, "steps": steps}


# ---------------------------------------------------------------- straight-line estimate
def straight(origin, dest, mode, note: str | None = None) -> dict:
    d = util.haversine_m(origin[0], origin[1], dest[0], dest[1])
    road = d * DETOUR
    head = compass(bearing(origin, dest))
    return {"mode": mode, "provider": "estimate", "estimate": True, "distanceM": int(road),
            "durationS": int(road / EST_SPEED[mode]),
            "path": [list(origin), list(dest)],
            "steps": [{"text": f"Head {head} towards the destination ({d / 1000:.1f} km in a straight line)",
                       "maneuver": "depart", "distanceM": int(d), "durationS": int(road / EST_SPEED[mode]),
                       "at": list(origin), "startIndex": 0},
                      {"text": "Arrive at the destination", "maneuver": "arrive", "distanceM": 0, "durationS": 0,
                       "at": list(dest), "startIndex": 1}],
            "note": note or "Turn-by-turn directions are unavailable, so this is a straight-line estimate."}


def maps_url(origin, dest, mode) -> str:
    travel = {"bike": "two-wheeler", "car": "driving", "bus": "transit", "walk": "walking"}[mode]
    # Google Maps' URL scheme has no two-wheeler mode on every platform; driving is the safe choice.
    travel = "driving" if travel == "two-wheeler" else travel
    return ("https://www.google.com/maps/dir/?" + urllib.parse.urlencode(
        {"api": 1, "origin": f"{origin[0]:.6f},{origin[1]:.6f}", "destination": f"{dest[0]:.6f},{dest[1]:.6f}",
         "travelmode": travel}))


class Directions:
    """Tries each provider in turn and caches answers for a few minutes."""

    def __init__(self, providers, cache_s=300):
        self.providers = providers
        self.cache_s = cache_s
        self._cache: dict = {}
        self._lock = threading.Lock()

    def get(self, origin, dest, mode) -> dict:
        if mode not in MODES:
            raise ValueError("mode")
        key = (mode, round(origin[0], 4), round(origin[1], 4), round(dest[0], 5), round(dest[1], 5))
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < self.cache_s:
                return hit[1]
        reasons = []
        out = None
        for p in self.providers:
            try:
                out = p.get(origin, dest, mode)
                break
            except RoutingUnavailable as e:
                reasons.append(str(e))
                log.info("directions via %s failed: %s", getattr(p, "name", p), e)
        if out is None:
            note = ("Bus and metro directions need a Google Maps key on the server. Open Google Maps for live "
                    "bus times; this is a straight-line estimate." if mode == "bus" else None)
            out = straight(origin, dest, mode, note)
        out["googleMapsUrl"] = maps_url(origin, dest, mode)
        with self._lock:
            if len(self._cache) > 2000:
                self._cache.clear()
            self._cache[key] = (time.monotonic(), out)
        return out


def make_directions(settings) -> Directions:
    from . import awsx
    providers = []
    if getattr(settings, "routing_provider", "auto") in ("auto", "aws") and awsx.enabled():
        providers.append(AwsDirections())
    if settings.google_maps_api_key:
        providers.append(GoogleDirections(settings.google_maps_api_key, settings.routes_base_url))
    osm = (settings.directions_osm_url or "").strip()
    if osm and osm.lower() != "off":
        providers.append(OsmDirections(osm))
    return Directions(providers)
