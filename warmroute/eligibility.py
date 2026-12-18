"""Which shelters may take a given group of people.

Based on the DUSIB "Purpose" field. The answer is True (fits), False (does not fit)
or None (the directory cannot tell; the operator must confirm). The operator's
decision is always final; this only decides whom to ask first.
"""
from __future__ import annotations

from dataclasses import dataclass

from .errors import ApiError

GENERAL, FAMILY, WOMEN, CHILDREN = "general", "family", "women", "children"
SPECIAL = {"drug-recovery": "drug rehabilitation", "recovery": "people who are unwell (recovery shelter)",
           "disabled": "persons with disabilities"}


@dataclass
class Party:
    men: int = 0
    women: int = 0
    children: int = 0
    special: str | None = None   # "recovery", "disabled" or "drug-recovery"

    @classmethod
    def parse(cls, raw) -> "Party":
        if not isinstance(raw, dict):
            raise ApiError(400, "bad_party", "Say how many men, women and children need shelter.")
        try:
            p = cls(int(raw.get("men") or 0), int(raw.get("women") or 0), int(raw.get("children") or 0),
                    raw.get("special") or None)
        except (TypeError, ValueError):
            raise ApiError(400, "bad_party", "Counts must be whole numbers.")
        if min(p.men, p.women, p.children) < 0 or p.size == 0:
            raise ApiError(400, "bad_party", "At least one person must need shelter.")
        if p.size > 20:
            raise ApiError(400, "bad_party", "For more than 20 people, call the DUSIB control room.")
        if p.special and p.special not in SPECIAL:
            raise ApiError(400, "bad_party", "Unknown special need.")
        return p

    def to_dict(self) -> dict:
        return {"men": self.men, "women": self.women, "children": self.children, "special": self.special}

    @property
    def size(self) -> int:
        return self.men + self.women + self.children

    def describe(self) -> str:
        bits = []
        for n, one, many in ((self.men, "man", "men"), (self.women, "woman", "women"),
                             (self.children, "child", "children")):
            if n:
                bits.append(f"{n} {one if n == 1 else many}")
        s = ", ".join(bits)
        if self.special:
            s += f" (needs a shelter for {SPECIAL[self.special]})"
        return s

    def fits(self, groups: list[str] | None) -> tuple[bool | None, str]:
        if not groups:
            return None, "Purpose not recorded: operator to confirm"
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
            return None, "General shelter: operator to confirm it can take a family"
        if self.women or self.children:
            if WOMEN in g or FAMILY in g:
                return True, "Women's shelter" if WOMEN in g else "Family shelter"
            return None, "General shelter: operator to confirm it can take women"
        if GENERAL in g:
            return True, "General shelter"
        return False, "Shelter for women or families"
