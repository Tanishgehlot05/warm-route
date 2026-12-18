"""Run Rain Basera on your computer, no AWS account needed.

    Windows:      double-click start.bat
    Mac / Linux:  ./start.sh
    By hand:      python local/devserver.py

Then open http://localhost:8080. Phones on the same Wi-Fi can use the
"On your phone" address it prints.

Only Python 3.10+ is needed: no packages to install. Data lives in memory
(rainbasera/memory_store.py, same rules as the DynamoDB store; the tests check
both), and the handoff steps run in a thread that mirrors the Step Functions
state machine. Deploy to AWS with `sam build && sam deploy` (see README).
"""
import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "backend"))
os.environ.setdefault("REPLAY_DATE", "2026-12-17")

from handlers import app  # noqa: E402
from rainbasera.local_orchestrator import LocalOrchestrator  # noqa: E402
from rainbasera.memory_store import MemoryStore  # noqa: E402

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
    store = MemoryStore()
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
