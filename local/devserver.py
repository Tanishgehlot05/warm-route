"""Run Rain Basera on your computer, no AWS account needed.

    Windows:      double-click start.bat
    Mac / Linux:  ./start.sh
    By hand:      pip install -r local/requirements.txt && python local/devserver.py

Then open http://localhost:8080. Phones on the same Wi-Fi can use the
"On your phone" address it prints.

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
        pass  # keep the terminal readable; errors still print

    def end_headers(self):
        if not self.path.startswith("/api/"):
            self.send_header("cache-control", "no-cache")
        super().end_headers()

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


def lan_ip() -> str | None:
    """The address other devices on this Wi-Fi can reach (no packets are sent)."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None
    finally:
        s.close()


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Run Rain Basera locally")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    ap.add_argument("--open", action="store_true", help="open the browser when ready")
    a = ap.parse_args()
    port = a.port
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except OSError:
        sys.exit(f"Port {port} is busy. Close the other program or run with --port 8090")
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
        r = app.demo_reset()
        ip = lan_ip()
        print()
        print("  Rain Basera is running")
        print(f"  Shelters loaded: {r['loadedShelters']} (DUSIB report, replaying {os.environ['REPLAY_DATE']})")
        print(f"  On this computer:  http://localhost:{port}")
        if ip:
            print(f"  On your phone:     http://{ip}:{port}   (same Wi-Fi)")
        print("  Stop with Ctrl+C. Everything resets when you restart.")
        print()
        if a.open:
            import webbrowser
            webbrowser.open(f"http://localhost:{port}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("Stopped.")


if __name__ == "__main__":
    main()
