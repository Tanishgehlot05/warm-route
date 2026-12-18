import os
import sys
import threading
from datetime import date

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rainbasera import store as st  # noqa: E402
from rainbasera.ranking import Party, shortlist  # noqa: E402
from rainbasera.schema import create_table  # noqa: E402
from rainbasera.memory_store import MemoryStore  # noqa: E402

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-south-1")

# Test fixtures only. Real shelters come from the DUSIB import.
SHELTERS = [
    {"id": "T1", "name": "Test Shelter One", "lat": 28.6400, "lng": 77.2400,
     "groups": ["general"], "capacity": 50},
    {"id": "T2", "name": "Test Shelter Two", "lat": 28.6450, "lng": 77.2300,
     "groups": ["family"], "capacity": 30},
    {"id": "T3", "name": "Test Shelter Three", "lat": 28.6500, "lng": 77.2200,
     "groups": None, "capacity": 40},
    {"id": "T4", "name": "Test Women's Shelter", "lat": 28.6420, "lng": 77.2410,
     "groups": ["women"], "capacity": 20},
]
HERE = (28.6405, 77.2405)


@pytest.fixture(params=["dynamodb", "memory"])
def s(request):
    with mock_aws():
        if request.param == "dynamodb":
            ddb = boto3.resource("dynamodb", region_name="ap-south-1")
            create_table(ddb, "T")
            store = st.Store("T", ddb)
        else:
            store = MemoryStore()
        for sh in SHELTERS:
            store.put_shelter(sh)
        store.put_report("T1", "2026-12-16", 66, 50, "raw/2026-12-16.html")
        store.put_report("T2", "2026-12-16", 20, 30, "raw/2026-12-16.html")
        yield store


def make_request(s, party, name="vol"):
    p = Party(**party)
    cands, excl = shortlist(s.list_shelters(), *HERE, p, today=date(2026, 12, 17))
    return s.create_request(lat=HERE[0], lng=HERE[1], party=party, candidates=cands,
                            excluded=excl, volunteer=name, landmark=None, demo=True,
                            timeout_seconds=60)


def test_ranking_explains_itself(s):
    cands, excl = shortlist(s.list_shelters(), *HERE, Party(men=1, women=1, children=2),
                            today=date(2026, 12, 17))
    ids = [c["shelterId"] for c in cands]
    assert "T4" not in ids                              # women-only; group has a man
    assert "T4" in {e["shelterId"] for e in excl}
    t3 = next(c for c in cands if c["shelterId"] == "T3")
    assert any("Admission rules not recorded" in w for w in t3["warnings"])
    t1 = next(c for c in cands if c["shelterId"] == "T1")   # general: kept, with a warning
    assert any("confirm it can take a family" in w for w in t1["warnings"])
    assert any("No occupancy report" in w for w in t3["warnings"])


def test_over_capacity_report_is_a_warning(s):
    cands, _ = shortlist(s.list_shelters(), *HERE, Party(men=1), today=date(2026, 12, 17))
    t1 = next(c for c in cands if c["shelterId"] == "T1")
    assert any("over capacity" in w for w in t1["warnings"])


def test_race_for_last_spaces_one_wins_other_falls_back(s):
    s.set_open_spaces("T2", 3, "op")
    s.set_open_spaces("T3", 5, "op")
    a = make_request(s, {"men": 1, "women": 1, "children": 1}, "A")
    b = make_request(s, {"men": 1, "women": 1, "children": 1}, "B")
    assert a["candidates"][0]["shelterId"] == "T2" == b["candidates"][0]["shelterId"]

    results = {}
    barrier = threading.Barrier(2)

    def go(r):
        barrier.wait()
        results[r["id"]] = s.try_hold(r["id"])

    ts = [threading.Thread(target=go, args=(r,)) for r in (a, b)]
    [t.start() for t in ts]
    [t.join() for t in ts]

    got = sorted(r["shelterId"] for r in results.values())
    assert got == ["T2", "T3"], results          # one got the last spaces, the other fell back
    t2 = next(x for x in s.list_shelters() if x["id"] == "T2")
    assert t2["openSpaces"] == 0 and t2["heldSpaces"] == 3


def test_decline_moves_on_and_returns_space(s):
    s.set_open_spaces("T2", 3, "op")
    s.set_open_spaces("T3", 5, "op")
    r = make_request(s, {"men": 1, "women": 1}, "A")
    assert s.try_hold(r["id"])["shelterId"] == "T2"
    assert s.decline(r["id"], "T2", "op", full=False) is not None
    t2 = next(x for x in s.list_shelters() if x["id"] == "T2")
    assert t2["openSpaces"] == 3 and t2["heldSpaces"] == 0
    assert s.try_hold(r["id"])["shelterId"] == "T3"
    assert s.accept(r["id"], "T3", "op") is not None
    assert s.get_request(r["id"])["status"] == st.CONFIRMED
    assert s.mark_arrived(r["id"], "A")


def test_full_sets_spaces_to_zero(s):
    s.set_open_spaces("T2", 6, "op")
    r = make_request(s, {"men": 1, "women": 1}, "A")
    s.try_hold(r["id"])
    s.decline(r["id"], "T2", "op", full=True)
    t2 = next(x for x in s.list_shelters() if x["id"] == "T2")
    assert t2["openSpaces"] == 0 and t2["heldSpaces"] == 0


def test_timeout_and_late_accept_cannot_both_win(s):
    s.set_open_spaces("T2", 3, "op")
    r = make_request(s, {"men": 1, "women": 1}, "A")
    s.try_hold(r["id"])
    assert s.accept(r["id"], "T2", "op") is not None
    out = s.release_on_timeout(r["id"], "T2")     # timer fires a moment too late
    assert out == {"released": False, "confirmed": True}
    t2 = next(x for x in s.list_shelters() if x["id"] == "T2")
    assert t2["confirmedSpaces"] == 2 and t2["heldSpaces"] == 0 and t2["openSpaces"] == 1


def test_exhausted_goes_to_coordinator(s):
    r = make_request(s, {"men": 1, "women": 1}, "A")   # nobody declared spaces
    assert s.try_hold(r["id"]) == {"held": False, "exhausted": True}
