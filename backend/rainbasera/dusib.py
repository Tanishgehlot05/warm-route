"""Parse the public DUSIB night-shelter occupancy pages.

Source: https://delhishelterboard.in/occupancy-report/
  index-dt.php       range report: capacity, agency, day/night counts per date
  ns-detail.php?id   one shelter: purpose, type, district, map location

Staff names, phone numbers and email addresses on those pages are never kept.
"""
from __future__ import annotations

import re
from datetime import datetime

from bs4 import BeautifulSoup

BASE = "https://www.delhishelterboard.in/occupancy-report/"
RANGE_URL = BASE + "index-dt.php"
DETAIL_URL = BASE + "ns-detail.php?nsid={}"

# DUSIB "Purpose" -> who the shelter is for, in our terms
PURPOSE_GROUPS = {
    "general": ["general"],
    "families": ["family"],
    "women": ["women"],
    "children": ["children"],
    "drug addicts": ["drug-recovery"],
    "recovery shelter": ["recovery"],
    "disabled person": ["disabled"],
}


def _int(v: str):
    v = (v or "").strip()
    return int(v) if v.isdigit() else None


def parse_range_report(html: str) -> dict:
    """-> {"updatedAt": str|None, "dates": [iso], "shelters": [...]}

    Each shelter: code, name, capacity, agency, type, nights {iso: {day, night}}.
    A missing count stays None; it never becomes zero.
    """
    soup = BeautifulSoup(html, "html.parser")
    upd = re.search(r"Report Last Updated on\s*(.+?)\s*<", html, re.S)
    tables = [t for t in soup.find_all("table") if t.find("td", string=re.compile("NS Code"))]
    rows = tables[0].find_all("tr")
    header = [c.get_text(strip=True) for c in rows[0].find_all("td")]
    dates = [datetime.strptime(d, "%d/%m/%Y").date().isoformat()
             for d in header if re.fullmatch(r"\d{2}/\d{2}/\d{4}", d)]
    shelters, section = [], None
    width = 5 + 2 * len(dates) + 2
    for r in rows:
        cells = [c.get_text(" ", strip=True) for c in r.find_all("td")]
        if len(cells) == 1 and cells[0]:
            section = cells[0]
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
    return {"updatedAt": upd.group(1).strip() if upd else None, "dates": dates, "shelters": shelters}


def list_detail_ids(html: str) -> list[str]:
    return sorted(set(re.findall(r"ns-detail\.php\?nsid=(\d+)", html)), key=int)


def parse_detail(html: str) -> dict:
    """-> code, name, status, capacity, type, purpose, groups, district, lat, lng"""
    soup = BeautifulSoup(html, "html.parser")
    cells = [c.get_text(" ", strip=True) for c in soup.find_all("td")]
    fields = {}
    for i in range(len(cells) - 1):
        k = cells[i]
        if k in ("NS Code", "Status", "Capacity", "NS Name", "Type", "Purpose", "Revenue Dist Name"):
            fields.setdefault(k, cells[i + 1])
    lat = re.search(r"\b(28\.\d{4,})\b", html)
    lng = re.search(r"\b(77\.\d{4,})\b", html)
    purpose = (fields.get("Purpose") or "").strip()
    return {
        "code": fields.get("NS Code"),
        "name": fields.get("NS Name"),
        "status": fields.get("Status"),
        "capacity": _int(fields.get("Capacity", "")),
        "type": fields.get("Type"),
        "purpose": purpose or None,
        "groups": PURPOSE_GROUPS.get(purpose.lower()),
        "district": fields.get("Revenue Dist Name"),
        "lat": round(float(lat.group(1)), 6) if lat else None,
        "lng": round(float(lng.group(1)), 6) if lng else None,
    }
