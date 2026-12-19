"""Settings from environment variables (and an optional .env file next to run.py).

Every value has a safe default, so a plain `python run.py` works on a laptop.
See .env.example for the full list with explanations.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_dotenv(path: str) -> None:
    """Minimal KEY=VALUE reader. Real environment variables win."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _float(name: str, default: float) -> float:
    v = os.environ.get(name)
    return float(v) if v not in (None, "") else default


def _int(name: str, default: int) -> int:
    v = os.environ.get(name)
    return int(v) if v not in (None, "") else default


@dataclass
class Settings:
    data_dir: str = os.path.join(ROOT, "data")
    host: str = "0.0.0.0"
    port: int = 8080
    public_url: str = ""                      # e.g. https://warmroute.example.gov.in (used in invite links)

    # Google Maps Platform (server-side key: Routes API). Never sent to the browser.
    google_maps_api_key: str = ""
    routes_traffic: str = "TRAFFIC_UNAWARE"   # TRAFFIC_UNAWARE (cheapest) or TRAFFIC_AWARE
    routes_base_url: str = "https://routes.googleapis.com"
    directions_osm_url: str = "https://routing.openstreetmap.de"  # free turn-by-turn without a Google key; "off" disables

    # Official occupancy source
    dusib_url: str = "https://www.delhishelterboard.in/occupancy-report/index-dt.php"
    dusib_enabled: bool = True
    dusib_refresh_minutes: int = 30
    stale_after_hours: float = 6.0           # a successful refresh older than this is stale

    # Workflow
    operator_timeout_s: int = 300             # no answer in time: ask the next shelter
    transport_radius_km: float = 3.0          # who hears "a driver is needed"
    helper_location_max_age_min: int = 120    # live location older than this falls back to base location
    search_radius_km: float = 15.0            # straight-line pre-filter before road routing
    search_radius_wide_km: float = 40.0       # used by an administrator's "search wider"
    route_candidates: int = 10                # shelters sent to the route matrix per search
    tracker_fresh_s: int = 180                # driver GPS older than this is shown as old

    # Photos
    photo_max_bytes: int = 6 * 1024 * 1024
    photo_retention_days: int = 7
    upload_unclaimed_minutes: int = 60

    # Accounts
    session_days: int = 14
    invite_hours: int = 72
    pbkdf2_iterations: int = 260_000
    cookie_secure: bool = False

    # Map display (browser). OpenStreetMap's public tiles suit pilots and demos only;
    # a production deployment should point this at its own or a commercial tile service.
    tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    tile_attribution: str = "&copy; OpenStreetMap contributors"

    demo_mode: bool = False                   # DEMO_MODE=true: seeded cast, replayed DUSIB night, /demo page
    demo_url: str = ""                        # DEMO_URL: where "Try the demo" links point (another server's /demo)
    trust_proxy: bool = False                 # behind a load balancer: read X-Forwarded-For / -Proto
    background_jobs: bool = True
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(os.path.join(ROOT, ".env"))
        s = cls()
        s.data_dir = os.environ.get("DATA_DIR") or s.data_dir
        s.host = os.environ.get("HOST") or s.host
        s.port = _int("PORT", s.port)
        s.public_url = (os.environ.get("PUBLIC_URL") or "").rstrip("/")
        s.google_maps_api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
        s.routes_traffic = os.environ.get("ROUTES_TRAFFIC", s.routes_traffic)
        s.routes_base_url = os.environ.get("ROUTES_BASE_URL", s.routes_base_url).rstrip("/")
        s.directions_osm_url = os.environ.get("DIRECTIONS_OSM_URL", s.directions_osm_url).strip()
        s.dusib_url = os.environ.get("DUSIB_URL", s.dusib_url)
        s.dusib_enabled = _bool("DUSIB_ENABLED", s.dusib_enabled)
        s.dusib_refresh_minutes = _int("DUSIB_REFRESH_MINUTES", s.dusib_refresh_minutes)
        s.stale_after_hours = _float("STALE_AFTER_HOURS", s.stale_after_hours)
        s.operator_timeout_s = _int("OPERATOR_TIMEOUT_SECONDS", s.operator_timeout_s)
        s.transport_radius_km = _float("TRANSPORT_RADIUS_KM", s.transport_radius_km)
        s.helper_location_max_age_min = _int("HELPER_LOCATION_MAX_AGE_MIN", s.helper_location_max_age_min)
        s.search_radius_km = _float("SEARCH_RADIUS_KM", s.search_radius_km)
        s.route_candidates = _int("ROUTE_CANDIDATES", s.route_candidates)
        s.photo_max_bytes = _int("PHOTO_MAX_BYTES", s.photo_max_bytes)
        s.photo_retention_days = _int("PHOTO_RETENTION_DAYS", s.photo_retention_days)
        s.session_days = _int("SESSION_DAYS", s.session_days)
        s.pbkdf2_iterations = _int("PBKDF2_ITERATIONS", s.pbkdf2_iterations)
        s.cookie_secure = _bool("COOKIE_SECURE", s.public_url.startswith("https://"))
        s.tile_url = os.environ.get("TILE_URL") or s.tile_url
        s.tile_attribution = os.environ.get("TILE_ATTRIBUTION") or s.tile_attribution
        s.trust_proxy = _bool("TRUST_PROXY", s.trust_proxy)
        s.demo_mode = _bool("DEMO_MODE", s.demo_mode)
        s.demo_url = (os.environ.get("DEMO_URL") or "").strip()
        if s.demo_mode and "OPERATOR_TIMEOUT_SECONDS" not in os.environ:
            s.operator_timeout_s = 90  # a shelter that does not answer is skipped quickly in a demo
        s.operator_timeout_s = max(60, s.operator_timeout_s)
        s.transport_radius_km = min(15.0, max(0.5, s.transport_radius_km))
        return s
