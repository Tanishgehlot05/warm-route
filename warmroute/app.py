"""Wires storage, routing, the official data source and background jobs together."""
from __future__ import annotations

import json
import logging
import os
import threading
import time

from . import accounts, alerts, awsx, demo, dusib, metrics, notify, util
from .auth import LoginLimiter
from .db import Database, dumps
from .notify import broadcast
from .photos import PhotoStore, make_blobs
from .speech import Speech
from .directions import make_directions
from .routing import make_router
from .workflow import Service

log = logging.getLogger("warmroute")
SEED = os.path.join(os.path.dirname(__file__), "shelters_seed.json")


def seed_shelters(db) -> int:
    """Static shelter facts (name, capacity, purpose, map location). Never occupancy."""
    with open(SEED, encoding="utf-8") as f:
        shelters = json.load(f)["shelters"]
    now = util.iso()
    added = 0
    with db.tx() as tx:
        for s in shelters:
            row = tx.one("SELECT lat FROM shelters WHERE id = ?", (s["id"],))
            if row is None:
                tx.q("""INSERT INTO shelters(id, name, capacity, agency, type, purpose, groups, district, lat, lng,
                        location_source, source_url, active, in_latest_report, created_at, updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,0,?,?)""",
                     (s["id"], s["name"].strip().rstrip(".").strip(), s["capacity"], s["agency"], s["type"], s["purpose"],
                      dumps(s["groups"]) if s["groups"] else None, s["district"], s["lat"], s["lng"],
                      "dusib-detail-page" if s["lat"] is not None else None, s["sourceUrl"], now, now))
                added += 1
            elif row["lat"] is None and s["lat"] is not None:
                tx.q("UPDATE shelters SET lat = ?, lng = ?, location_source = 'dusib-detail-page' WHERE id = ?",
                     (s["lat"], s["lng"], s["id"]))
    return added


class App:
    def __init__(self, settings, router=None, fetch=None, db_path: str | None = None, aws_factory=None):
        self.s = settings
        awsx.configure(settings, aws_factory)
        metrics.configure(settings)
        awsx.on_error(lambda service, op, code: metrics.emit("AwsCallErrors", 1, service=service), "metrics")
        self.db = Database(db_path or os.path.join(settings.data_dir, "warmroute.db"))
        photo_dir = os.path.join(settings.data_dir, "photos")
        self.photos = PhotoStore(photo_dir, settings.photo_max_bytes, make_blobs(settings, photo_dir))
        self.router = router or make_router(settings)
        self.speech = Speech(settings)
        self.texts = alerts.Texts(self.db, settings)
        self.monitor = alerts.Monitor()
        notify.set_listener("texts", self.texts.on_notification)
        self._last_minute = 0.0
        self.directions = make_directions(settings)
        self.service = Service(self.db, settings, self.router, self.photos)
        self.limiter = LoginLimiter()
        self.fetch = fetch or (demo.make_fetch(settings) if settings.demo_mode else dusib.fetch_range)
        self.started_at = util.iso()
        seed_shelters(self.db)
        self._stop = threading.Event()
        self._refresh_lock = threading.Lock()
        if settings.demo_mode:
            self.refresh_source()
            demo.setup(self)

    def bootstrap_token(self) -> str | None:
        return accounts.ensure_bootstrap(self.db, self.s)

    def refresh_source(self) -> dict:
        with self._refresh_lock:
            return dusib.refresh(self.db, self.s, self.fetch, on_done=lambda: broadcast({"type": "shelters"}),
                                 archive=not self.s.demo_mode)  # the demo replays an archive; it never adds to it

    def tick(self) -> None:
        try:
            self.service.expire_offers()
        except Exception:
            log.exception("expiring offers failed")
        try:
            self.photos.cleanup(self.db, self.s.photo_retention_days, self.s.upload_unclaimed_minutes)
        except Exception:
            log.exception("photo cleanup failed")
        if time.monotonic() - self._last_minute >= 60:
            self._last_minute = time.monotonic()
            self.minutely()

    def minutely(self) -> None:
        """Operations alerts on a change of state, and the data-age metric."""
        try:
            from .availability import source_state
            with self.db.read() as tx:
                src = source_state(tx, self.s)
            age = util.age_s(src["lastSuccessAt"])
            if age is not None:
                metrics.emit("DusibDataAgeMinutes", int(age // 60))
            self.monitor.check(src, self.router)
        except Exception:
            log.exception("minute checks failed")
        metrics.flush()

    def start_background(self) -> None:
        def refresher():
            while not self._stop.is_set():
                if self.s.dusib_enabled:
                    self.refresh_source()
                self._stop.wait(self.s.dusib_refresh_minutes * 60)

        def ticker():
            while not self._stop.is_set():
                self.tick()
                self._stop.wait(5)

        threading.Thread(target=refresher, name="dusib-refresh", daemon=True).start()
        threading.Thread(target=ticker, name="ticker", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        notify.remove_listener("texts", self.texts.on_notification)
