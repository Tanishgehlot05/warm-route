"""Test harness: a real App on a temporary database, driven through the HTTP API layer.

Only two outside systems are replaced, both at their network boundary:
- the Google Routes API, by FakeRouter (deterministic road distance = 1.3 x straight line);
- the DUSIB website, by an HTML report written in the site's own markup.
Everything else (accounts, sessions, permissions, the workflow, notifications)
is the production code.
"""
from __future__ import annotations

import json
import os
import struct
import tempfile
import zlib
from datetime import timedelta

from warmroute import api, util
from warmroute.app import App
from warmroute.config import Settings
from warmroute.errors import ApiError
from warmroute.routing import RoutingUnavailable

# Paharganj / Motia Khan cluster, Central Delhi (shelter coordinates from DUSIB detail pages)
PICKUP = {"lat": 28.6509, "lng": 77.2125, "accuracy": 12, "source": "gps"}


class FakeRouter:
    name = "fake-routes"
    available = True
    reason = None

    def __init__(self):
        self.fail = False
        self.matrix_calls: list = []
        self.route_calls: list = []

    def _leg(self, o, d):
        m = util.haversine_m(o[0], o[1], d[0], d[1]) * 1.3
        return {"distanceM": int(m), "durationS": int(m / 6) + 60}

    def matrix(self, origin, dests):
        if self.fail:
            raise RoutingUnavailable("test: routing down")
        self.matrix_calls.append((tuple(origin), [tuple(d) for d in dests]))
        return [self._leg(origin, d) for d in dests]

    def route(self, origin, dest):
        if self.fail:
            raise RoutingUnavailable("test: routing down")
        self.route_calls.append((tuple(origin), tuple(dest)))
        leg = self._leg(origin, dest)
        return {**leg, "polyline": "_p~iF~ps|U_ulLnnqC_mqNvxq`@"}


def report_html(rows: dict, updated="Fri, 18 Dec, 2026 at 08:21:13 pm") -> str:
    """rows: {code: (name, capacity, agency, [night counts for today-3 .. today; None = NA])}"""
    today = util.today_ist()
    dates = [today - timedelta(days=i) for i in (3, 2, 1, 0)]
    head = "".join(f'<td colspan="2">{d.strftime("%d/%m/%Y")}</td>' for d in dates)
    sub = "<td>Day</td><td>Night</td>" * 5
    na = '<span style="color:#FF0000;font-size:10px;">NA</span>'
    body = []
    for i, (code, (name, cap, agency, nights)) in enumerate(rows.items(), 1):
        bold = '<span style="font-weight:bold">%d</span>'
        cells = "".join("<td>" + na + "</td><td>" + (bold % n if n is not None else na) + "</td>" for n in nights)
        body.append(f'<tr style="background:#EEFFFF"><td>{i}</td><td>{code}</td><td style="text-align:left;">{name}</td>'
                    f'<td>{cap}</td><td style="text-align:left;">{agency}</td>{cells}<td>0</td><td>0</td></tr>')
    return f"""<html><body><center><strong>Report Last Updated on
  {updated}  </strong></center>
<table cellpadding="0" cellspacing="0" border="1" align="center">
<tr style="background:#222222"><td rowspan="2">&nbsp;</td><td rowspan="2">NS Code</td> <td rowspan="2">Night Shelter</td>
<td rowspan="2">Capacity</td> <td rowspan="2">Agancy Name</td>{head}<td colspan="2">Average</td></tr>
<tr>{sub}</tr>
<tr><td colspan="15">PORTA CABIN</td></tr>
{''.join(body)}
</table></body></html>"""


# Last night's count (index 2 = yesterday) drives reported availability.
DEFAULT_ROWS = {
    "032": ("9386-87/XV, Pahar Ganj", 50, "Agency A", [40, 41, 40, None]),          # 10 free, nearest
    "014": ("Property No. 10788-89, Jhandewalan, Road", 70, "Agency B", [60, 61, 60, None]),  # 10 free
    "013": ("Prop. NO. 10615, Jhandewalan Road", 90, "Agency C", [95, 96, 95, None]),        # over capacity
    "028": ("Commercial Building, Motia Khan", 540, "Agency D", [500, 501, 500, None]),      # 40 free
    "030": ("Property No. 9090/XV, Gali No.2, Multani", 30, "Agency E", [None, None, None, None]),  # no count
}


def tiny_png() -> bytes:
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"\x00\xff\x00\x00"
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class Client:
    """Calls the API exactly as the browser does (cookie session, CSRF header), without sockets."""

    def __init__(self, app, token=None):
        self.app, self.token = app, token

    def call(self, method, path, body=None, raw: bytes | None = None, ctype="application/json", csrf=True):
        q = {}
        if "?" in path:
            path, qs = path.split("?", 1)
            from urllib.parse import parse_qs
            q = parse_qs(qs)
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        headers = {"content-type": ctype}
        if csrf:
            headers["x-requested-with"] = "WarmRoute"
        ctx = api.Ctx(method=method, path=path, query=q, headers=headers, body=data, ip="127.0.0.1",
                      base_url="http://test", token=self.token)
        try:
            api.load_user(self.app, ctx)
            res = api.dispatch(self.app, ctx)
        except ApiError as e:
            return e.status, e.body()
        for c in ctx.set_cookies:
            v = c.split(";")[0].split("=", 1)[1]
            self.token = v or None
        if isinstance(res, api.Raw):
            return res.status, res
        return res

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body if body is not None else {})

    def ok(self, method, path, body=None, expect=(200, 201)):
        st, out = self.call(method, path, body if body is not None or method == "GET" else {})
        if st not in expect:
            raise AssertionError(f"{method} {path} -> {st} {out}")
        return out


class World:
    """A fresh deployment: bootstrap admin, DUSIB data loaded, operators for the test shelters."""

    def __init__(self, rows=None, operators=("032", "014", "013", "028", "030"), timeout_s=300, aws=None,
                 fake_router=True, **settings):
        """aws: a tests.fakeaws.FakeAws to switch the AWS features on against fakes.
        fake_router=False uses the production router chain (Amazon Location first when aws is given)."""
        self.dir = tempfile.TemporaryDirectory()
        s = Settings(data_dir=self.dir.name, pbkdf2_iterations=1000, dusib_enabled=False, background_jobs=False, directions_osm_url="off",
                     operator_timeout_s=timeout_s, aws_enabled=aws is not None, **settings)
        self.settings = s
        self.aws = aws
        self.router = FakeRouter() if fake_router else None
        self.rows = dict(rows or DEFAULT_ROWS)
        self.dusib_down = False

        def fetch(url, start, end, timeout=60):
            if self.dusib_down:
                raise OSError("test: DUSIB unreachable")
            return report_html(self.rows)
        self.app = App(s, router=self.router, fetch=fetch, aws_factory=aws)
        if self.router is None:
            self.router = self.app.router
        self.refresh()
        token = self.app.bootstrap_token()
        self.admin = Client(self.app)
        self.admin.ok("POST", f"/api/setup/{token}", {"name": "City Coordinator", "phone": "9000000001",
                                                       "password": "admin-pass-1"})
        self.ops: dict[str, Client] = {}
        for i, sid in enumerate(operators):
            self.ops[sid] = self.operator(sid, f"90000001{i:02d}")
        self._phones = iter(range(9100000000, 9199999999))

    def refresh(self):
        return self.app.refresh_source()

    def operator(self, sid, phone):
        out = self.admin.ok("POST", "/api/admin/operators", {"name": f"Operator NS {sid}", "phone": phone, "shelterId": sid})
        token = out["inviteLink"].rsplit("/", 1)[1]
        c = Client(self.app)
        c.ok("POST", f"/api/setup/{token}", {"password": "operator-pass-1"})
        return c

    def helper(self, name="Helper", opt_in=False, base=None):
        """A helper account (role 'volunteer'). opt_in: the helper offered rides."""
        c = Client(self.app)
        c.ok("POST", "/api/auth/register", {"name": name, "phone": str(next(self._phones)), "password": "helper-pass-1",
                                            "transportOptIn": opt_in})
        if base:
            c.ok("PATCH", "/api/me", {"baseLocation": base})
        return c

    volunteer = helper  # older name

    def close(self):
        self.app.stop()
        self.app.db.close()
        self.dir.cleanup()
