"""Build data/shelters.json and data/reports.json from the public DUSIB pages.

Run once from India (or anywhere the site answers):
    python local/fetch_dusib.py [--from 01-12-2026] [--to 17-12-2026]

Raw pages go to data/raw/<date>/ so every number can be traced to its source.
No staff names, phone numbers or emails are written to the JSON.
"""
import argparse
import json
import os
import sys
import time
from datetime import date

import requests

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "backend"))
from rainbasera import dusib  # noqa: E402

UA = {"User-Agent": "RainBasera-hackathon-prototype (public data import)"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="fdt", default=None, help="dd-mm-yyyy")
    ap.add_argument("--to", dest="tdt", default=None, help="dd-mm-yyyy")
    ap.add_argument("--delay", type=float, default=0.4)
    a = ap.parse_args()
    today = date.today()
    fdt = a.fdt or today.replace(day=1).strftime("%d-%m-%Y")
    tdt = a.tdt or today.strftime("%d-%m-%Y")

    raw = os.path.join(ROOT, "data", "raw", today.isoformat())
    os.makedirs(raw, exist_ok=True)

    r = requests.post(dusib.RANGE_URL, data={"fdt": fdt, "tdt": tdt, "purpose": "",
                                             "day_night": "day", "submit": "Go"}, headers=UA, timeout=90)
    r.raise_for_status()
    open(os.path.join(raw, "range.html"), "w", encoding="utf-8").write(r.text)
    report = dusib.parse_range_report(r.text)
    print(f"range report: {len(report['shelters'])} shelters, {report['dates'][0]}..{report['dates'][-1]}")

    idx = requests.get(dusib.BASE, headers=UA, timeout=90)
    ids = dusib.list_detail_ids(idx.text)
    print(f"detail pages: {len(ids)}")
    details = {}
    for i, nsid in enumerate(ids):
        try:
            d = requests.get(dusib.DETAIL_URL.format(nsid), headers=UA, timeout=40)
            info = dusib.parse_detail(d.text)
            if info["code"]:
                info["nsid"] = nsid
                details[info["code"]] = info
        except Exception as e:  # keep going; a missing page stays visible as missing data
            print("  skip", nsid, e)
        if i % 25 == 0:
            print(f"  {i}/{len(ids)}")
        time.sleep(a.delay)

    shelters, reports = [], []
    for s in report["shelters"]:
        d = details.get(s["code"], {})
        shelters.append({
            "id": s["code"], "name": s["name"], "capacity": s["capacity"],
            "agency": s["agency"], "type": s["type"],
            "purpose": d.get("purpose"), "groups": d.get("groups"),
            "district": d.get("district"), "status": d.get("status"),
            "lat": d.get("lat"), "lng": d.get("lng"),
            "sourceUrl": dusib.DETAIL_URL.format(d["nsid"]) if d.get("nsid") else dusib.BASE,
        })
        for night, c in s["nights"].items():
            reports.append({"shelterId": s["code"], "date": night,
                            "day": c["day"], "night": c["night"], "capacity": s["capacity"]})

    meta = {"source": dusib.BASE, "reportUpdatedAt": report["updatedAt"],
            "fetchedOn": today.isoformat(), "range": [fdt, tdt]}
    json.dump({"meta": meta, "shelters": shelters},
              open(os.path.join(ROOT, "data", "shelters.json"), "w"), indent=1, ensure_ascii=False)
    json.dump({"meta": meta, "reports": reports},
              open(os.path.join(ROOT, "data", "reports.json"), "w"), indent=0)
    located = sum(1 for s in shelters if s["lat"])
    print(f"wrote {len(shelters)} shelters ({located} with map location), {len(reports)} nightly counts")


if __name__ == "__main__":
    main()
