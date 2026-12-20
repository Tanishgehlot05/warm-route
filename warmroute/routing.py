"""Road distances, travel times and route lines.

Providers, tried in this order when ROUTING_PROVIDER=auto:

1. Amazon Location Service, Routes API v2 (boto3 'geo-routes', through awsx):
   CalculateRouteMatrix ranks up to ROUTE_CANDIDATES shelters by driving time;
   CalculateRoutes gives the line drawn on the map and the ETA.
2. Google Maps Platform Routes API (GOOGLE_MAPS_API_KEY, server side only):
   computeRouteMatrix and computeRoutes.
3. Nothing: the app says road routing is unavailable and orders shelters by
   straight-line distance as a labelled estimate. It never draws a made-up route.

Only coordinates are sent to a routing service. Answers are cached for 5 minutes.
"""
from __future__ import annotations

import json
import logging
import math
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


LABELS = {"aws-location": "Amazon Location Service", "google-routes": "Google Maps", "none": "none",
          "straight-line": "straight-line estimate"}


def encode_polyline(points) -> str:
    """[[lat, lng], ...] -> Google's encoded polyline format (what the browser already decodes)."""
    out, plat, plng = [], 0, 0
    for lat, lng in points:
        ilat, ilng = int(round(lat * 1e5)), int(round(lng * 1e5))
        for v in (ilat - plat, ilng - plng):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plng = ilat, ilng
    return "".join(out)


class _Cache:
    cache_s = 300

    def _cache_init(self):
        self._cache: dict = {}
        self._lock = threading.Lock()

    def _cached(self, key):
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < self.cache_s:
                return hit[1]
        return None

    def clear_cache(self):
        with self._lock:
            self._cache.clear()

    def _store(self, key, value):
        with self._lock:
            if len(self._cache) > 5000:
                self._cache.clear()
            self._cache[key] = (time.monotonic(), value)


class NoRouter:
    name = "none"
    label = "none"
    available = False
    reason = "Road routing is not configured (set up Amazon Location Service or GOOGLE_MAPS_API_KEY)"

    def matrix(self, origin, dests):
        raise RoutingUnavailable(self.reason)

    def route(self, origin, dest):
        raise RoutingUnavailable(self.reason)


class GoogleRouter(_Cache):
    name = "google-routes"
    label = "Google Maps"
    available = True
    reason = None

    def __init__(self, api_key: str, traffic: str = "TRAFFIC_UNAWARE",
                 base_url: str = "https://routes.googleapis.com", timeout: float = 12, cache_s: int = 300):
        self.key, self.traffic, self.base, self.timeout, self.cache_s = api_key, traffic, base_url, timeout, cache_s
        self._cache_init()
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


class AwsRouter(_Cache):
    """Amazon Location Service Routes API v2 through awsx (boto3 'geo-routes')."""
    name = "aws-location"
    label = "Amazon Location Service"
    available = True
    reason = None

    def __init__(self, cache_s: int = 300):
        self.cache_s = cache_s
        self._cache_init()
        self.calls = 0

    def _call(self, operation: str, fn):
        from . import awsx
        self.calls += 1
        try:
            return awsx.call("geo-routes", operation, fn)
        except awsx.AwsUnavailable as e:
            raise RoutingUnavailable(f"Amazon Location Service is unavailable ({e.code})")

    def matrix(self, origin: tuple, dests: list[tuple]) -> list[dict | None]:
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
        if not missing:
            return out
        far = max(_haversine(o, dests[i]) for i in missing)
        # A circle around the origin that holds every candidate with room for detours.
        boundary = {"Geometry": {"Circle": {"Center": [o[1], o[0]], "Radius": min(200_000.0, far * 2 + 5000)}}}
        res = self._call("CalculateRouteMatrix", lambda c: c.calculate_route_matrix(
            Origins=[{"Position": [o[1], o[0]]}],
            Destinations=[{"Position": [dests[i][1], dests[i][0]]} for i in missing],
            TravelMode="Car", RoutingBoundary=boundary))
        rows = res.get("RouteMatrix") or []
        row = rows[0] if rows else []
        if len(row) != len(missing):
            raise RoutingUnavailable("Amazon Location Service returned an unexpected matrix")
        for j, el in enumerate(row):
            i = missing[j]
            ok = not el.get("Error") and el.get("Distance") is not None
            val = {"distanceM": int(el.get("Distance") or 0), "durationS": int(el["Duration"]) if el.get("Duration") is not None else None} if ok else None
            out[i] = val
            self._store(("m", o, round(dests[i][0], 5), round(dests[i][1], 5)), val or "none")
        return out

    def route(self, origin: tuple, dest: tuple) -> dict:
        key = ("r", round(origin[0], 4), round(origin[1], 4), round(dest[0], 5), round(dest[1], 5))
        hit = self._cached(key)
        if hit:
            return hit
        res = self._call("CalculateRoutes", lambda c: c.calculate_routes(
            Origin=[origin[1], origin[0]], Destination=[dest[1], dest[0]], TravelMode="Car",
            LegGeometryFormat="Simple"))
        routes = res.get("Routes") or []
        if not routes:
            raise RoutingUnavailable("Amazon Location Service found no driving route")
        r = routes[0]
        path = aws_path(r)
        if len(path) < 2:
            raise RoutingUnavailable("Amazon Location Service returned no route line")
        dist, dur = aws_totals(r)
        val = {"distanceM": dist, "durationS": dur, "polyline": encode_polyline(path)}
        self._store(key, val)
        return val


def _haversine(a, b) -> float:
    p = math.pi / 180
    h = (math.sin((b[0] - a[0]) * p / 2) ** 2 +
         math.cos(a[0] * p) * math.cos(b[0] * p) * math.sin((b[1] - a[1]) * p / 2) ** 2)
    return 2 * 6371000 * math.asin(math.sqrt(h))


def aws_path(route: dict) -> list:
    """All legs' Simple geometry joined -> [[lat, lng], ...]."""
    path: list = []
    for leg in route.get("Legs") or []:
        pts = [[p[1], p[0]] for p in ((leg.get("Geometry") or {}).get("LineString") or []) if len(p) >= 2]
        if path and pts and path[-1] == pts[0]:
            pts = pts[1:]
        path.extend(pts)
    return path


def aws_totals(route: dict) -> tuple[int, int | None]:
    summ = route.get("Summary") or {}
    if summ.get("Distance") is not None:
        return int(summ["Distance"]), (int(summ["Duration"]) if summ.get("Duration") is not None else None)
    dist = dur = 0
    for leg in route.get("Legs") or []:
        det = leg.get("VehicleLegDetails") or leg.get("PedestrianLegDetails") or {}
        ov = (det.get("Summary") or {}).get("Overview") or {}
        dist += int(ov.get("Distance") or 0)
        dur += int(ov.get("Duration") or 0)
    return dist, (dur or None)


class ChainRouter:
    """Tries each provider in turn. The answer says which provider produced it."""
    available = True
    reason = None

    def __init__(self, providers: list):
        self.providers = providers
        self.name = providers[0].name
        self.label = providers[0].label
        self.fallback_since: float | None = None   # all providers failing since (monotonic); used by ops alerts
        self.last_provider: str | None = None
        self._lock = threading.Lock()

    def clear_cache(self):
        for p in self.providers:
            if hasattr(p, "clear_cache"):
                p.clear_cache()

    def _run(self, what: str, *args):
        from . import awsx
        reasons, aws_failed = [], False
        for p in self.providers:
            try:
                out = getattr(p, what)(*args)
            except RoutingUnavailable as e:
                reasons.append(str(e))
                aws_failed = aws_failed or p.name == "aws-location"
                continue
            if aws_failed:
                awsx.annotate_last("geo-routes", f"fell back to {LABELS.get(p.name, p.name)}")
            with self._lock:
                self.fallback_since = None
                self.last_provider = p.name
            return p.name, out
        if aws_failed:
            awsx.annotate_last("geo-routes", "fell back to straight line")
        with self._lock:
            if self.fallback_since is None:
                self.fallback_since = time.monotonic()
        raise RoutingUnavailable(reasons[-1] if reasons else "Road routing is unavailable")

    def matrix(self, origin, dests):
        name, out = self._run("matrix", origin, dests)
        return [dict(m, provider=name) if m is not None else None for m in out]

    def route(self, origin, dest):
        name, out = self._run("route", origin, dest)
        return dict(out, provider=name)


def make_router(settings):
    from . import awsx
    choice = getattr(settings, "routing_provider", "auto")
    aws_ok = awsx.enabled()
    providers = []
    if choice in ("auto", "aws") and aws_ok:
        providers.append(AwsRouter())
    if choice in ("auto", "google") and settings.google_maps_api_key:
        providers.append(GoogleRouter(settings.google_maps_api_key, settings.routes_traffic, settings.routes_base_url))
    if providers:
        return ChainRouter(providers)
    r = NoRouter()
    if choice == "aws":
        r.reason = "ROUTING_PROVIDER=aws but AWS is not set up on this server (" + (awsx.status()["reason"] or "off") + ")"
    elif choice == "none":
        r.reason = "Road routing is switched off (ROUTING_PROVIDER=none)"
    return r
