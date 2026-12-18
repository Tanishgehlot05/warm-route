"""Shortlist shelters for one request.

Code decides. Every candidate carries plain-language reasons, and every
unknown (missing report, unknown eligibility) stays visible instead of
being silently treated as good news.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

# Who a shelter is for, from the DUSIB "Purpose" field (see dusib.PURPOSE_GROUPS).
GENERAL, FAMILY, WOMEN, CHILDREN = "general", "family", "women", "children"
SPECIAL = {"drug-recovery": "drug rehabilitation", "recovery": "people who are unwell (recovery shelter)",
           "disabled": "persons with disabilities"}

STALE_REPORT_DAYS = 2      # older than this, the count is shown as stale
MAX_DISTANCE_KM = 8.0      # beyond this a shelter is not suggested on foot
SHORTLIST_SIZE = 5


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


@dataclass
class Party:
    men: int = 0
    women: int = 0
    children: int = 0
    special: str | None = None   # "recovery", "disabled" or "drug-recovery" when someone needs it

    @property
    def size(self) -> int:
        return self.men + self.women + self.children

    def describe(self) -> str:
        if self.children and not (self.men or self.women):
            return "unaccompanied children"
        if self.men and (self.women or self.children):
            return "a family with an adult man"
        if self.women or self.children:
            return "women and children" if self.children else "women"
        return "adult men"

    def fits(self, groups: list[str] | None) -> tuple[bool | None, str]:
        """(True/False/None, reason). None means the directory cannot tell us."""
        if not groups:
            return None, "Purpose not recorded"
        g = set(groups)
        if self.special and self.special in g:
            return True, f"Shelter for {SPECIAL[self.special]}"
        for sp, label in SPECIAL.items():
            if sp in g:
                return False, f"Specialised shelter for {label}"
        if self.children and not (self.men or self.women):
            return (True, "Shelter for children") if CHILDREN in g else (False, "Not a children's shelter")
        if CHILDREN in g:
            return False, "Children's shelter"
        if self.men and (self.women or self.children):
            if FAMILY in g:
                return True, "Family shelter"
            if WOMEN in g:
                return False, "Women's shelter; this group includes an adult man"
            return None, "General shelter: confirm it can take a family"
        if self.women or self.children:
            if WOMEN in g or FAMILY in g:
                return True, "Women's shelter" if WOMEN in g else "Family shelter"
            return None, "General shelter: confirm it can take women"
        if GENERAL in g:
            return True, "General shelter"
        return False, "Shelter for women or families"


@dataclass
class Candidate:
    shelter_id: str
    name: str
    distance_km: float
    score: float
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    report: dict | None = None
    open_spaces: int | None = None

    def to_dict(self) -> dict:
        return {
            "shelterId": self.shelter_id,
            "name": self.name,
            "distanceKm": round(self.distance_km, 2),
            "score": round(self.score, 2),
            "reasons": self.reasons,
            "warnings": self.warnings,
            "report": self.report,
            "openSpaces": self.open_spaces,
        }


def _report_age_days(report_date: str, today: date) -> int:
    return (today - date.fromisoformat(report_date)).days


def shortlist(shelters: list[dict], lat: float, lng: float, party: Party,
              today: date | None = None, size: int = SHORTLIST_SIZE):
    """Return (candidates, excluded). Both lists explain themselves.

    shelters: dicts with id, name, lat, lng, groups (list|None),
      capacity, latestReport {date, occupancy, capacity} | None,
      openSpaces (operator-declared tonight) | None.
    """
    today = today or datetime.now(timezone.utc).date()
    candidates: list[Candidate] = []
    excluded: list[dict] = []

    for s in shelters:
        if s.get("lat") is None or s.get("lng") is None:
            continue   # counted separately by the API: DUSIB publishes no location for it
        d = haversine_km(lat, lng, s["lat"], s["lng"])
        if d > MAX_DISTANCE_KM:
            continue
        ok, why = party.fits(s.get("groups"))
        if ok is False:
            excluded.append({"shelterId": s["id"], "name": s["name"], "distanceKm": round(d, 2),
                             "why": f"{why}; this group is {party.describe()}"})
            continue

        c = Candidate(s["id"], s["name"], d, score=d)
        c.reasons.append(f"{d:.1f} km away")
        if ok is True:
            c.reasons.append(why)
        else:
            c.warnings.append(f"{why} with the operator" if "confirm" in why
                              else "Admission rules not recorded: confirm with the operator")
            c.score += 1.5

        rep = s.get("latestReport")
        if rep is None:
            c.warnings.append("No occupancy report on file")
            c.score += 2.0
        else:
            age = _report_age_days(rep["date"], today)
            occ, cap = rep.get("occupancy"), rep.get("capacity") or s.get("capacity")
            c.report = {"date": rep["date"], "ageDays": age, "occupancy": occ, "capacity": cap}
            when = "today" if age == 0 else ("yesterday" if age == 1 else f"{age} days ago")
            if occ is not None and cap:
                c.reasons.append(f"Reported {occ}/{cap} occupied {when}")
                if occ >= cap:
                    c.warnings.append(f"Was at or over capacity ({occ}/{cap}) when last reported")
                    c.score += 3.0
                else:
                    c.score -= min(1.0, (cap - occ) / cap)
            if age > STALE_REPORT_DAYS:
                c.warnings.append(f"Report is {age} days old")
                c.score += 1.0

        spaces = s.get("openSpaces")
        c.open_spaces = spaces
        if spaces is None:
            c.warnings.append("Operator has not declared tonight's spaces")
            c.score += 2.5
        elif spaces >= party.size:
            c.reasons.append(f"Operator declared {spaces} spaces tonight")
            c.score -= 2.0
        else:
            c.warnings.append(f"Operator declared only {spaces} spaces tonight")
            c.score += 4.0

        candidates.append(c)

    candidates.sort(key=lambda c: c.score)
    return [c.to_dict() for c in candidates[:size]], excluded
