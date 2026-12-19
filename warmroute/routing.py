"""Road distances, travel times and routes from the Google Maps Platform Routes API.

- computeRouteMatrix ranks candidate shelters by driving time from the person's
  location (or the driver's current GPS position when already moving).
- computeRoutes returns the encoded polyline drawn on the map.

The key is read from GOOGLE_MAPS_API_KEY on the server and never sent to the
browser. Restrict it to the Routes API in Google Cloud. Without a key, or when
the API fails, the app says road routing is unavailable and orders shelters by
straight-line distance as a labelled estimate; it never draws a made-up route.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("warmroute.routing")


class RoutingUnavailable(Exception):
    pass


KEY_HELP = ("In Google Cloud: open the project that owns GOOGLE_MAPS_API_KEY, enable 'Routes API' "
            "(APIs & Services > Library), make sure billing is on, and if the key has API restrictions "
            "add 'Routes API' to them. Then restart WarmRoute.")


def explain_http(code: int, body: str) -> tuple[str, bool]:
    """-> (short reason for logs and staff, whether the key itself is refused)."""
    low = body.lower()
    if code in (401, 403) or "api_key_invalid" in low or "permission_denied" in low:
        if "api_key_invalid" in low or "api key not valid" in low:
            return "the Google Maps key is not valid", True
        if "billing" in low:
            return "billing is not enabled for the Google Maps key's project", True
        return "the Google Maps key is not allowed to use the Routes API", True
    if code == 429:
        return "the Google Maps quota is used up for now", False
    return f"Google Routes API answered HTTP {code}", False


class KeyBreaker:
    """After Google refuses the key, stop asking for a while instead of failing on every request."""

    def __init__(self, pause_s: int = 600):
        self.pause_s, self.until, self.reason = pause_s, 0.0, None
        self._lock = threading.Lock()

    def check(self):
        with self._lock:
            if self.until and time.monotonic() < self.until:
                raise RoutingUnavailable(self.reason)

    def trip(self, reason: str, body: str):
        with self._lock:
            first = not self.until or time.monotonic() >= self.until
            self.until, self.reason = time.monotonic() + self.pause_s, reason
        if first:
            log.error("Google Routes API refused the key: %s. Falling back to straight-line distances for %d min. %s "
                      "Google said: %s", reason, self.pause_s // 60, KEY_HELP, body[:300])


BREAKER = KeyBreaker()


def _dur(s) -> int | None:
    if isinstance(s, str) and s.endswith("s"):
        try:
            return int(float(s[:-1]))
        except ValueError:
            return None
    return None


def _wp(lat: float, lng: float) -> dict:
    return {"location": {"latLng": {"latitude": lat, "longitude": lng}}}


class NoRouter:
    name = "none"
    available = False
    reason = "Road routing is not configured (set GOOGLE_MAPS_API_KEY)"

    def matrix(self, origin, dests):
        raise RoutingUnavailable(self.reason)

    def route(self, origin, dest):
        raise RoutingUnavailable(self.reason)


class GoogleRouter:
    name = "google-routes"
    available = True

    def __init__(self, api_key: str, traffic: str = "TRAFFIC_UNAWARE",
                 base_url: str = "https://routes.googleapis.com", timeout: float = 12, cache_s: int = 300):
        self.key, self.traffic, self.base, self.timeout, self.cache_s = api_key, traffic, base_url, timeout, cache_s
        self._cache: dict = {}
        self._lock = threading.Lock()
        self.calls = 0

    def _post(self, path: str, body: dict, field_mask: str):
        BREAKER.check()
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST", headers={
            "Content-Type": "application/json", "X-Goog-Api-Key": self.key, "X-Goog-FieldMask": field_mask})
        self.calls += 1
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")[:2000]
            reason, key_refused = explain_http(e.code, raw)
            if key_refused:
                BREAKER.trip(reason, raw)
            else:
                log.warning("Routes API HTTP %s: %s", e.code, raw[:300])
            raise RoutingUnavailable(reason)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            log.warning("Routes API unreachable: %s", e)
            raise RoutingUnavailable("Google Maps could not be reached")

    def _cached(self, key):
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < self.cache_s:
                return hit[1]
        return None

    def _store(self, key, value):
        with self._lock:
            if len(self._cache) > 5000:
                self._cache.clear()
            self._cache[key] = (time.monotonic(), value)

    def matrix(self, origin: tuple, dests: list[tuple]) -> list[dict | None]:
        """-> one {distanceM, durationS} per destination, or None where no road route exists."""
        if not dests:
            return []
        o = (round(origin[0], 4), round(origin[1], 4))
        out: list = [None] * len(dests)
        missing = []
        for i, d in enumerate(dests):
            hit = self._cached(("m", o, round(d[0], 5), round(d[1], 5)))
            if hit is not None:
                out[i] = hit if hit != "none" else None
            else:
                missing.append(i)
        if missing:
            body = {"origins": [{"waypoint": _wp(*o)}],
                    "destinations": [{"waypoint": _wp(*dests[i])} for i in missing],
                    "travelMode": "DRIVE", "routingPreference": self.traffic}
            res = self._post("/distanceMatrix/v2:computeRouteMatrix", body,
                             "originIndex,destinationIndex,duration,distanceMeters,status,condition")
            if isinstance(res, dict):  # an error object instead of the element list
                raise RoutingUnavailable(f"Routes API: {res.get('error', res)}")
            for el in res:
                j = el.get("destinationIndex")
                if j is None or j >= len(missing):
                    continue
                i = missing[j]
                ok = el.get("condition") == "ROUTE_EXISTS" and not (el.get("status") or {}).get("code")
                val = {"distanceM": int(el.get("distanceMeters") or 0), "durationS": _dur(el.get("duration"))} if ok else None
                out[i] = val
                self._store(("m", o, round(dests[i][0], 5), round(dests[i][1], 5)), val or "none")
        return out

    def route(self, origin: tuple, dest: tuple) -> dict:
        key = ("r", round(origin[0], 4), round(origin[1], 4), round(dest[0], 5), round(dest[1], 5))
        hit = self._cached(key)
        if hit:
            return hit
        body = {"origin": _wp(*origin), "destination": _wp(*dest), "travelMode": "DRIVE",
                "routingPreference": self.traffic, "polylineQuality": "OVERVIEW"}
        res = self._post("/directions/v2:computeRoutes", body,
                         "routes.duration,routes.distanceMeters,routes.polyline.encodedPolyline")
        routes = res.get("routes") or []
        if not routes:
            raise RoutingUnavailable("Routes API found no driving route")
        r = routes[0]
        val = {"distanceM": int(r.get("distanceMeters") or 0), "durationS": _dur(r.get("duration")),
               "polyline": (r.get("polyline") or {}).get("encodedPolyline")}
        self._store(key, val)
        return val


def make_router(settings):
    if settings.google_maps_api_key:
        return GoogleRouter(settings.google_maps_api_key, settings.routes_traffic, settings.routes_base_url)
    return NoRouter()
