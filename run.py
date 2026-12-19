"""Start WarmRoute.

    python run.py            serve on http://localhost:8080
    python run.py --open     ...and open the browser
    python run.py --port 9000 --cert cert.pem --key key.pem   (HTTPS, needed for GPS on phones)

Needs only Python 3.10 or newer. Settings come from environment variables or a
.env file next to this script (see .env.example).
"""
from __future__ import annotations

import argparse
import errno
import logging
import socket
import sys
import threading
import webbrowser

from warmroute import __version__
from warmroute.app import App
from warmroute.config import Settings
from warmroute.metrics import setup_logging
from warmroute import awsx
from warmroute.routing import LABELS
from warmroute.server import serve


def lan_ip() -> str | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="WarmRoute: winter night-shelter rescue and transport coordination")
    p.add_argument("--host", help="interface to listen on (default 0.0.0.0)")
    p.add_argument("--port", type=int, help="port (default 8080)")
    p.add_argument("--open", action="store_true", help="open the website in the browser")
    p.add_argument("--cert", help="TLS certificate (PEM) for HTTPS")
    p.add_argument("--key", help="TLS private key (PEM)")
    p.add_argument("--no-refresh", action="store_true", help="do not fetch the official occupancy report")
    p.add_argument("--debug", action="store_true", help="verbose logging")
    a = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    s = Settings.from_env()
    setup_logging(s, a.debug)   # LOG_FORMAT=json: one JSON object per line for CloudWatch Logs
    if a.host:
        s.host = a.host
    if a.port:
        s.port = a.port
    if a.no_refresh:
        s.dusib_enabled = False
    if a.cert:
        s.cookie_secure = True

    app = App(s)
    try:
        httpd = serve(app, s.host, s.port, a.cert, a.key)
    except OSError as e:
        if e.errno in (errno.EADDRINUSE, 10048):
            print(f"\nPort {s.port} is already in use. Close the other program or run:  python run.py --port {s.port + 1}\n")
            return 1
        raise

    scheme = "https" if a.cert else "http"
    local = f"{scheme}://localhost:{s.port}"
    base = s.public_url or local
    line = "-" * 64
    print(f"\n{line}\n  WarmRoute {__version__} is running\n{line}")
    print(f"  On this computer:   {local}")
    ip = lan_ip()
    if ip and s.host in ("0.0.0.0", ""):
        print(f"  On your network:    {scheme}://{ip}:{s.port}")
        if scheme == "http":
            print("    (phones only share GPS over HTTPS; see docs/DEPLOYMENT.md)")
    chain = [LABELS.get(p.name, p.name) for p in getattr(app.router, "providers", [])]
    print(f"  Road routing:       {', then '.join(chain) + ', then straight-line estimates' if chain else 'NOT CONFIGURED: straight-line estimates only (set up AWS or GOOGLE_MAPS_API_KEY)'}")
    st = awsx.status()
    print(f"  AWS:                {('on, region ' + st['region']) if st['enabled'] else st['reason']}")
    data_line = ("replaying a saved DUSIB report (demo)" if s.demo_mode else
                 "refreshing every %d min from DUSIB" % s.dusib_refresh_minutes if s.dusib_enabled else "refresh disabled")
    print(f"  Official data:      {data_line}")
    print(f"  Data folder:        {s.data_dir}")
    if s.demo_mode:
        print(f"\n  DEMO MODE: open {local}/demo  (two helpers and a shelter operator side by side)")
        print("  Simulated people and locations; DUSIB's real report for one night is replayed.")
    token = app.bootstrap_token()
    if token:
        print(f"\n  FIRST RUN: create the first administrator account with this one-time link:\n"
              f"  {base}/app#/setup/{token}\n  (keep it private; it stops working once used)")
    print(f"{line}\n  Press Ctrl+C to stop.\n")

    if s.background_jobs:
        app.start_background()
    if a.open:
        threading.Timer(1.0, lambda: webbrowser.open(local)).start()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        app.stop()
        httpd.server_close()
        app.db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
