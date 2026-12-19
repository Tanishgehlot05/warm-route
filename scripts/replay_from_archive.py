#!/usr/bin/env python3
"""List, inspect or download archived DUSIB reports from the S3 archive bucket.

    python3 scripts/replay_from_archive.py --list
    python3 scripts/replay_from_archive.py --night 2026-12-17
    python3 scripts/replay_from_archive.py --night 2026-12-17 --out night.html

To replay a night in the demo, set DEMO_ARCHIVE_NIGHT=2026-12-17 (or "latest") on the
demo container and press Reset: the demo loads that archived report instead of the
bundled snapshot. The real site uses the newest archive by itself when a live DUSIB
fetch fails.

Needs boto3, AWS credentials (an instance role on EC2) and ARCHIVE_BUCKET, AWS_REGION
in the environment or in .env.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from warmroute import awsx, dusib  # noqa: E402
from warmroute.config import Settings  # noqa: E402


def main(argv=None, factory=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--list", action="store_true", help="list archived reports, oldest first")
    ap.add_argument("--night", help="night date (YYYY-MM-DD); the newest copy of that night is used")
    ap.add_argument("--out", help="write the raw HTML report to this file")
    a = ap.parse_args(argv)

    s = Settings.from_env()
    s.aws_enabled = True
    awsx.configure(s, factory=factory)
    if not awsx.enabled():
        print(f"AWS is not available: {awsx.status().get('reason')}", file=sys.stderr)
        return 2
    if not s.archive_bucket:
        print("Set ARCHIVE_BUCKET.", file=sys.stderr)
        return 2
    try:
        if a.list or not a.night:
            for k in dusib.list_archive(s.archive_bucket):
                print(k)
            return 0
        keys = dusib.list_archive(s.archive_bucket, a.night)
        if not keys:
            print(f"No archived report for {a.night}.", file=sys.stderr)
            return 1
        html = dusib.read_archive(s.archive_bucket, keys[-1])
    except awsx.AwsUnavailable as e:
        print(f"S3 call failed: {e.code or e}", file=sys.stderr)
        return 1
    report = dusib.parse_range_report(html)
    night = report["dates"][-1] if report["dates"] else None
    rows = report["shelters"]
    beds = sum(r["capacity"] or 0 for r in rows)
    people = sum((r["nights"].get(night) or {}).get("night") or 0 for r in rows) if night else 0
    print(f"{keys[-1]}: {len(rows)} shelters, {beds} beds, {people} people on the night of {night}")
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"Wrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
