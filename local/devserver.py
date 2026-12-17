"""Run Rain Basera on your laptop, no AWS account needed.

    pip install -r local/requirements.txt
    python local/devserver.py            # then open http://localhost:8080

DynamoDB runs in-process (moto, same transactions and conditions as AWS),
and the handoff steps run in a thread that mirrors the Step Functions
state machine. Deploy to AWS with `sam build && sam deploy` (see README).
"""
import json
import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "backend"))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-south-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "local")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "local")
os.environ.setdefault("REPLAY_DATE", "2026-12-17")

from moto import mock_aws  # noqa: E402
import boto3  # noqa: E402
import threading  # noqa: E402
import botocore.client  # noqa: E402

# moto keeps tables in plain Python dicts and is not safe for concurrent writes.
# Real DynamoDB is. Serialising calls here keeps the same semantics: a transaction
# whose condition fails is still cancelled, so the two-volunteer race behaves as on AWS.
_moto_lock = threading.RLock()
_orig_call = botocore.client.BaseClient._make_api_call


def _locked_call(self, *a, **kw):
    with _moto_lock:
        return _orig_call(self, *a, **kw)


botocore.client.BaseClient._make_api_call = _locked_call

WEB = os.path.join(ROOT, "backend", "web")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WEB, **kw)

    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else "") and "GET" not in (args[0] if args else ""):
            sys.stderr.write("%s\n" % (fmt % args))

    def _api(self, method):
        from handlers import app
        n = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(n).decode() if n else None
        status, out = app.http(method, urlparse(self.path).path, body)
        data = out.encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("cache-control", "no-store")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/api/"):
            return self._api("GET")
        return super().do_GET()

    def do_POST(self):
        return self._api("POST")


def main():
    port = int(os.environ.get("PORT", "8080"))
    with mock_aws():
        from handlers import app
        from rainbasera.local_orchestrator import LocalOrchestrator
        from rainbasera.schema import create_table
        from rainbasera.store import Store

        ddb = boto3.resource("dynamodb")
        create_table(ddb, "RainBasera")
        store = Store("RainBasera", ddb)
        app.deps.store = store
        app.deps.orchestrator = LocalOrchestrator(store)
        print(json.dumps(app.demo_reset()))
        print(f"Rain Basera running at http://localhost:{port}  (replay date {os.environ['REPLAY_DATE']})")
        ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
