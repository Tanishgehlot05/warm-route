"""data/shelters.json + data/reports.json -> backend/seed/shelters.json and demo.json.

seed/shelters.json  every active DUSIB shelter with its latest dated night count
seed/demo.json      tonight's operator-declared spaces for the pilot area (demo values)
"""
import json
import math
import os

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DELHI_GATE = (28.6400, 77.2405)


def km(a, b):
    r, t = 6371, math.pi / 180
    dlat, dlng = (b[0] - a[0]) * t, (b[1] - a[1]) * t
    h = math.sin(dlat / 2) ** 2 + math.cos(a[0] * t) * math.cos(b[0] * t) * math.sin(dlng / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def main():
    sh = json.load(open(os.path.join(ROOT, "data", "shelters.json"), encoding="utf-8"))
    reps = json.load(open(os.path.join(ROOT, "data", "reports.json")))["reports"]
    latest = {}
    for r in reps:
        if r["night"] is None:
            continue
        cur = latest.get(r["shelterId"])
        if cur is None or r["date"] > cur["date"]:
            latest[r["shelterId"]] = {"date": r["date"], "occupancy": r["night"], "capacity": r["capacity"],
                                      "sourceKey": f"raw/{sh['meta']['fetchedOn']}/range.html"}
    out = []
    for s in sh["shelters"]:
        if s.get("status") and s["status"].lower() != "active":
            continue
        if (s.get("type") or "").lower().startswith("summer"):
            continue                      # summer shelters are not open in December
        out.append({**s, "latestReport": latest.get(s["id"])})
    os.makedirs(os.path.join(ROOT, "backend", "seed"), exist_ok=True)
    json.dump({"meta": sh["meta"], "shelters": out},
              open(os.path.join(ROOT, "backend", "seed", "shelters.json"), "w"), indent=1, ensure_ascii=False)

    # Pilot area: located shelters within 3.5 km of Delhi Gate
    near = sorted((s for s in out if s.get("lat")), key=lambda s: km(DELHI_GATE, (s["lat"], s["lng"])))
    near = [s for s in near if km(DELHI_GATE, (s["lat"], s["lng"])) <= 3.5]
    kind = lambda s: (s.get("groups") or [None])[0]  # noqa: E731
    fam = [s for s in near if kind(s) == "family"]
    women = [s for s in near if kind(s) == "women"]
    gen = [s for s in near if kind(s) == "general"]
    spaces = {}
    if fam:
        spaces[fam[0]["id"]] = 3          # the "last spaces" the two volunteers race for
    if len(fam) > 1:
        spaces[fam[1]["id"]] = 6          # where the other family is sent next
    for s, n in zip(women[:2], (4, 2)):
        spaces[s["id"]] = n
    for s, n in zip(gen[:4], (4, 2, 5, 3)):
        spaces[s["id"]] = n
    for s in near:                        # anything over capacity last night declares 0
        rep = latest.get(s["id"])
        if rep and rep["capacity"] and rep["occupancy"] > rep["capacity"]:
            spaces[s["id"]] = 0
    json.dump({"note": "Demo values played by the team, not real declarations.", "openSpaces": spaces},
              open(os.path.join(ROOT, "backend", "seed", "demo.json"), "w"), indent=1)
    print(f"seed: {len(out)} shelters, {sum(1 for s in out if s.get('lat'))} located, "
          f"{sum(1 for s in out if s['latestReport'])} with a report; pilot {len(near)} near Delhi Gate")
    for s in near:
        print(f"  {s['id']} {km(DELHI_GATE, (s['lat'], s['lng'])):.1f}km {s.get('purpose')!s:18} "
              f"{latest.get(s['id'])} spaces={spaces.get(s['id'])}  {s['name'][:50]}")


if __name__ == "__main__":
    main()
