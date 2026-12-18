"""Small shared helpers: time (with a test clock), ids, distances."""
from __future__ import annotations

import math
import secrets
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


class Clock:
    """Wall clock. Tests replace `offset` to move time forward."""

    def __init__(self) -> None:
        self.offset = timedelta(0)

    def now(self) -> datetime:
        return datetime.now(timezone.utc) + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += timedelta(seconds=seconds)


clock = Clock()


def now() -> datetime:
    return clock.now()


def iso(dt: datetime | None = None) -> str:
    dt = dt or now()
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def age_s(s: str | None) -> float | None:
    d = parse_iso(s)
    return None if d is None else (now() - d).total_seconds()


def today_ist():
    return now().astimezone(IST).date()


def night_key(dt: datetime | None = None) -> str:
    """The shelter night a moment belongs to. Before noon IST counts as the previous night."""
    dt = (dt or now()).astimezone(IST) - timedelta(hours=12)
    return dt.date().isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def valid_latlng(lat, lng) -> bool:
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return False
    return -90 <= lat <= 90 and -180 <= lng <= 180 and not (lat == 0 and lng == 0)


def in_delhi_region(lat: float, lng: float) -> bool:
    """Generous box around the NCT of Delhi and its edges."""
    return 28.2 <= lat <= 29.0 and 76.7 <= lng <= 77.6
