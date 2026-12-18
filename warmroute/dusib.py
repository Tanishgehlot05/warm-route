"""Official occupancy data from the Delhi Urban Shelter Improvement Board (DUSIB).

Source: https://www.delhishelterboard.in/occupancy-report/index-dt.php

What the site offers (checked 18 Dec 2026): no API and no JSON endpoint. The page is
a server-rendered HTML form; a POST with a date range (fdt, tdt as dd-mm-yyyy)
returns one table with, per shelter: serial, NS code, name, capacity, agency, then a
day count and a night count for each date, then averages. Rows are grouped under
section rows (RCC BUILDING, PORTA CABIN, TENT ...). A count not yet reported is "NA".
There is no robots.txt (the path returns "File Not Found").

So the integration is a polite server-side fetch: one request per refresh (default
every 30 minutes), parsed with the Python standard library. Raw counts are stored
per shelter per night. A missing count stays missing; it never becomes zero.
"""
from __future__ import annotations

import logging
import re
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from html.parser import HTMLParser

from . import util
from .db import dumps

log = logging.getLogger("warmroute.dusib")

USER_AGENT = "WarmRoute/1.0 (night-shelter rescue coordination; occupancy refresh)"

# DUSIB "Purpose" -> who the shelter is for
PURPOSE_GROUPS = {
    "general": ["general"],
    "families": ["family"],
    "women": ["women"],
    "children": ["children"],
    "drug addicts": ["drug-recovery"],
    "recovery shelter": ["recovery"],
    "disabled person": ["disabled"],
}


class _Rows(HTMLParser):
    """Collects every table row as a list of cell texts."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        self.text.append(data)
        if self._cell is not None:
            self._cell.append(data)


def _int(v: str | None):
    v = (v or "").strip()
    return int(v) if v.isdigit() else None


def parse_range_report(html: str) -> dict:
    """-> {"updatedText": str|None, "dates": [iso], "shelters": [...]}

    Each shelter: code, name, capacity, agency, type, nights {iso: {"day", "night"}}.
    """
    p = _Rows()
    p.feed(html)
    text = re.sub(r"\s+", " ", " ".join(p.text))
    upd = re.search(r"Report Last Updated on\s*(.{5,60}?(?:am|pm|AM|PM))", text)
    header_i = next((i for i, r in enumerate(p.rows) if "NS Code" in r), None)
    if header_i is None:
        raise ValueError("occupancy table not found (no 'NS Code' header)")
    header = p.rows[header_i]
    dates = [datetime.strptime(d, "%d/%m/%Y").date().isoformat()
             for d in header if re.fullmatch(r"\d{2}/\d{2}/\d{4}", d)]
    if not dates:
        raise ValueError("no dates in the occupancy table header")
    width = 5 + 2 * len(dates) + 2
    shelters, section = [], None
    for cells in p.rows[header_i + 1:]:
        nonempty = [c for c in cells if c]
        if len(nonempty) == 1 and not nonempty[0].isdigit() and nonempty[0] != "Total":
            section = nonempty[0]
            continue
        if len(cells) != width or not cells[1].isdigit():
            continue
        counts = cells[5:5 + 2 * len(dates)]
        shelters.append({
            "code": cells[1],
            "name": cells[2],
            "capacity": _int(cells[3]),
            "agency": cells[4],
            "type": section,
            "nights": {d: {"day": _int(counts[2 * i]), "night": _int(counts[2 * i + 1])}
                       for i, d in enumerate(dates)},
        })
    return {"updatedText": upd.group(1).strip() if upd else None, "dates": dates, "shelters": shelters}


def fetch_range(url: str, start: date, end: date, timeout: float = 60) -> str:
    body = urllib.parse.urlencode({
        "fdt": start.strftime("%d-%m-%Y"), "tdt": end.strftime("%d-%m-%Y"),
        "purpose": "", "day_night": "day", "submit": "Go",
    }).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "User-Agent": USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if r.status != 200:
            raise IOError(f"DUSIB answered HTTP {r.status}")
        return r.read().decode("utf-8", errors="replace")


def refresh(db, settings, fetch=fetch_range, on_done=None) -> dict:
    """Fetch the last four nights and store them. Never raises; failures are recorded."""
    now = util.now()
    today = util.today_ist()
    try:
        html = fetch(settings.dusib_url, today - timedelta(days=3), today)
        report = parse_range_report(html)
        if not report["shelters"]:
            raise ValueError("the report had no shelter rows")
    except Exception as e:  # network, HTTP or layout change: all count as a failed refresh
        msg = f"{type(e).__name__}: {e}"[:300]
        log.warning("DUSIB refresh failed: %s", msg)
        with db.tx() as tx:
            _ensure_status(tx)
            tx.q("""UPDATE source_status SET last_attempt_at = ?, last_error = ?,
                    consecutive_failures = consecutive_failures + 1 WHERE id = 'dusib'""", (util.iso(now), msg))
            if on_done:
                tx.after(on_done)
        return {"ok": False, "error": msg}

    latest = None
    with db.tx() as tx:
        _ensure_status(tx)
        seen = set()
        for s in report["shelters"]:
            seen.add(s["code"])
            row = tx.one("SELECT id FROM shelters WHERE id = ?", (s["code"],))
            if row is None:
                tx.q("""INSERT INTO shelters(id, name, capacity, agency, type, active, in_latest_report,
                        created_at, updated_at, source_url) VALUES (?,?,?,?,?,1,1,?,?,?)""",
                     (s["code"], s["name"], s["capacity"], s["agency"], s["type"], util.iso(now), util.iso(now),
                      settings.dusib_url))
            else:
                tx.q("""UPDATE shelters SET name = ?, capacity = COALESCE(?, capacity), agency = ?,
                        type = COALESCE(?, type), in_latest_report = 1, updated_at = ? WHERE id = ?""",
                     (s["name"], s["capacity"], s["agency"], s["type"], util.iso(now), s["code"]))
            for night, c in s["nights"].items():
                if c["night"] is None and c["day"] is None:
                    continue
                if c["night"] is not None and (latest is None or night > latest):
                    latest = night
                tx.q("""INSERT INTO shelter_reports(shelter_id, night, day_count, night_count, capacity, fetched_at)
                        VALUES (?,?,?,?,?,?)
                        ON CONFLICT(shelter_id, night) DO UPDATE SET day_count = excluded.day_count,
                          night_count = excluded.night_count, capacity = excluded.capacity,
                          fetched_at = excluded.fetched_at""",
                     (s["code"], night, c["day"], c["night"], s["capacity"], util.iso(now)))
        if seen:
            marks = ",".join("?" * len(seen))
            tx.q(f"UPDATE shelters SET in_latest_report = 0 WHERE id NOT IN ({marks})", tuple(seen))
        tx.q("""UPDATE source_status SET last_attempt_at = ?, last_success_at = ?, last_error = NULL,
                consecutive_failures = 0, latest_night = COALESCE(?, latest_night), source_updated_text = ?,
                shelters_seen = ? WHERE id = 'dusib'""",
             (util.iso(now), util.iso(now), latest, report["updatedText"], len(seen)))
        tx.q("""INSERT INTO events(request_id, at, actor_id, actor_role, type, message, data)
                VALUES (NULL, ?, NULL, 'system', 'source_refreshed', ?, ?)""",
             (util.iso(now), f"DUSIB report read: {len(seen)} shelters, newest night {latest}",
              dumps({"shelters": len(seen), "latestNight": latest})))
        if on_done:
            tx.after(on_done)
    log.info("DUSIB refresh: %d shelters, newest night %s", len(seen), latest)
    return {"ok": True, "shelters": len(seen), "latestNight": latest}


def _ensure_status(tx) -> None:
    tx.q("INSERT OR IGNORE INTO source_status(id) VALUES ('dusib')")
