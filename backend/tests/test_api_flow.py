"""End to end through the HTTP routes and the handoff workflow (local orchestrator)."""
import json
import os
import sys
import time

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from handlers import app  # noqa: E402
from rainbasera.local_orchestrator import LocalOrchestrator  # noqa: E402
from rainbasera.schema import create_table  # noqa: E402
from rainbasera.store import Store  # noqa: E402
from rainbasera.memory_store import MemoryStore  # noqa: E402
from test_handoff import SHELTERS  # noqa: E402


@pytest.fixture(params=["dynamodb", "memory"])
def api(request):
    with mock_aws():
        if request.param == "dynamodb":
            ddb = boto3.resource("dynamodb", region_name="ap-south-1")
            create_table(ddb, "T")
            s = Store("T", ddb)
        else:
            s = MemoryStore()
        for sh in SHELTERS:
            s.put_shelter(dict(sh))
        s.set_open_spaces("T2", 3, "op")
        s.set_open_spaces("T3", 5, "op")
        app.deps.store, app.deps.orchestrator = s, LocalOrchestrator(s)

        def call(method, path, body=None):
            status, out = app.http(method, path, json.dumps(body) if body else None)
            return status, json.loads(out)
        yield call


def wait_for(call, rid, status, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        _, r = call("GET", f"/api/requests/{rid}")
        if r["status"] == status:
            return r
        time.sleep(0.05)
    raise AssertionError(f"{rid} stuck in {r['status']}: {r['history']}")


FAMILY = {"lat": 28.6405, "lng": 77.2405, "party": {"men": 1, "women": 1, "children": 1}}


def test_decline_then_accept_then_arrive(api):
    st, r = api("POST", "/api/requests", {**FAMILY, "volunteer": "Asha"})
    assert st == 201
    r = wait_for(api, r["id"], "AWAITING_OPERATOR")
    assert r["currentShelter"] == "T2"
    st, _ = api("POST", f"/api/requests/{r['id']}/respond", {"shelterId": "T2", "decision": "full"})
    assert st == 200
    r = wait_for(api, r["id"], "AWAITING_OPERATOR")
    assert r["currentShelter"] == "T3"
    api("POST", f"/api/requests/{r['id']}/respond", {"shelterId": "T3", "decision": "accept"})
    r = wait_for(api, r["id"], "CONFIRMED")
    st, r = api("POST", f"/api/requests/{r['id']}/arrived", {"by": "Asha"})
    assert r["status"] == "ARRIVED"
    # a late answer from the first shelter cannot undo anything
    st, _ = api("POST", f"/api/requests/{r['id']}/respond", {"shelterId": "T2", "decision": "accept"})
    assert st == 409


def test_operator_screen_lists_only_its_groups(api):
    _, r = api("POST", "/api/requests", {**FAMILY, "volunteer": "Asha"})
    wait_for(api, r["id"], "AWAITING_OPERATOR")
    _, t2 = api("GET", "/api/operator/T2")
    _, t3 = api("GET", "/api/operator/T3")
    assert [p["id"] for p in t2["pending"]] == [r["id"]] and t3["pending"] == []
    assert "taskToken" not in t2["pending"][0]


def test_timeout_moves_on_by_itself(api):
    s = app.deps.store
    orch = app.deps.orchestrator
    from rainbasera.ranking import Party, shortlist
    cands, excl = shortlist(s.list_shelters(), 28.6405, 77.2405, Party(men=1, women=1))
    req = s.create_request(lat=28.6405, lng=77.2405, party={"men": 1, "women": 1}, candidates=cands,
                           excluded=excl, volunteer="A", landmark=None, demo=True, timeout_seconds=1)
    orch.start(req["id"], 1)              # nobody answers within 1 s at either shelter
    r = wait_for(api, req["id"], "NEEDS_COORDINATOR", timeout=6)
    events = " ".join(h["event"] for h in r["history"])
    assert events.count("No answer from the operator in time") == 2
    _, sh = api("GET", "/api/shelters")
    t2 = next(x for x in sh["shelters"] if x["id"] == "T2")
    assert t2["openSpaces"] == 3 and t2["heldSpaces"] == 0      # holds were given back


def test_bad_input(api):
    assert api("POST", "/api/requests", {"lat": 1, "lng": 2, "party": {}})[0] == 400
    assert api("POST", "/api/requests/XYZ/respond", {"decision": "maybe"})[0] == 400
    assert api("GET", "/api/nope")[0] == 404
