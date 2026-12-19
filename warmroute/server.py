"""HTTP server: the JSON API, the live event stream and the website's static files.

Standard library only (ThreadingHTTPServer), so it runs on any Python 3.10+
without installing packages. Put it behind HTTPS in production: phones only
share GPS with secure pages.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import queue
import ssl
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import api
from .errors import ApiError
from .notify import hub

log = logging.getLogger("warmroute.http")
WEB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
PAGES = {"/": "index.html", "/app": "app.html", "/privacy": "privacy.html", "/demo": "demo.html"}
JSON_LIMIT = 64 * 1024
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("application/manifest+json", ".webmanifest")


def _origin_of(url: str) -> str:
    p = urlsplit(url.replace("{s}", "a").replace("{z}", "0").replace("{x}", "0").replace("{y}", "0"))
    return f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else ""


def make_handler(app):
    tiles = _origin_of(app.s.tile_url)
    ancestors = "'self'" if app.s.demo_mode else "'none'"  # the /demo page frames the app
    csp = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
           f"img-src 'self' data: blob: {tiles}; connect-src 'self'; font-src 'self'; "
           f"frame-ancestors {ancestors}; base-uri 'none'; form-action 'self'; object-src 'none'")

    class Handler(BaseHTTPRequestHandler):
        server_version = "WarmRoute"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        # ------------------------------------------------------------ plumbing
        def log_message(self, fmt, *args):
            log.debug("%s " + fmt, self.client_address[0], *args)

        def _common_headers(self):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("X-Frame-Options", "SAMEORIGIN" if app.s.demo_mode else "DENY")
            self.send_header("Permissions-Policy", "geolocation=(self), camera=(self), microphone=()")
            if app.s.cookie_secure:
                self.send_header("Strict-Transport-Security", "max-age=31536000")

        def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None, cookies=()):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self._common_headers()
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            for c in cookies:
                self.send_header("Set-Cookie", c)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, obj, cookies=()):
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send(status, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"}, cookies)

        def _ip(self) -> str:
            if app.s.trust_proxy and self.headers.get("X-Forwarded-For"):
                # The proxy (CloudFront, a load balancer) appends the address it saw, so the
                # last entry is the one to trust; earlier entries can be set by the client.
                return self.headers["X-Forwarded-For"].split(",")[-1].strip()
            return self.client_address[0]

        def _base_url(self) -> str:
            if app.s.public_url:
                return app.s.public_url
            scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
            if app.s.trust_proxy and self.headers.get("X-Forwarded-Proto"):
                scheme = self.headers["X-Forwarded-Proto"].split(",")[0].strip()
            return f"{scheme}://{self.headers.get('Host') or 'localhost'}"

        def _token(self) -> str | None:
            if app.s.demo_mode:
                # Demo frames share one browser, so each keeps its own session in memory and sends it here.
                t = self.headers.get("X-WarmRoute-Session") or parse_qs(urlsplit(self.path).query).get("session", [None])[0]
                if t:
                    return t
            raw = self.headers.get("Cookie")
            if not raw:
                return None
            try:
                c = SimpleCookie(raw)
            except Exception:
                return None
            m = c.get(api.COOKIE)
            return m.value if m else None

        # ------------------------------------------------------------ verbs
        def do_GET(self):
            self._route()

        def do_HEAD(self):
            self._route()

        def do_POST(self):
            self._route()

        def do_PATCH(self):
            self._route()

        def do_PUT(self):
            self._route()

        def do_DELETE(self):
            self._route()

        def _route(self):
            parts = urlsplit(self.path)
            path = parts.path
            try:
                if path == "/api/stream":
                    return self._stream()
                if path.startswith("/api/"):
                    return self._api(path, parse_qs(parts.query))
                if self.command not in ("GET", "HEAD"):
                    return self._send(405, b"Method not allowed", "text/plain")
                return self._static(path)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _api(self, path, query):
            length = int(self.headers.get("Content-Length") or 0)
            limit = app.s.photo_max_bytes if path == "/api/uploads" else JSON_LIMIT
            if length > limit:
                self.close_connection = True
                if path == "/api/uploads":
                    return self._json(413, {"error": "photo_too_large", "message":
                                            f"The photo is larger than {limit // (1024 * 1024)} MB."})
                return self._json(413, {"error": "too_large", "message": "Request body too large."})
            body = self.rfile.read(length) if length else b""
            ctx = api.Ctx(method=self.command if self.command != "HEAD" else "GET", path=path, query=query,
                          headers={k.lower(): v for k, v in self.headers.items()}, body=body, ip=self._ip(),
                          base_url=self._base_url(), token=self._token())
            try:
                api.load_user(app, ctx)
                res = api.dispatch(app, ctx)
            except ApiError as e:
                return self._json(e.status, e.body(), ctx.set_cookies)
            except Exception:
                log.exception("%s %s failed", self.command, path)
                return self._json(500, {"error": "server_error", "message": "Something went wrong on the server."})
            if isinstance(res, api.Raw):
                return self._send(res.status, res.body, res.content_type, res.headers, ctx.set_cookies)
            status, obj = res
            return self._json(status, obj, ctx.set_cookies)

        def _stream(self):
            ctx = api.Ctx(method="GET", path="/api/stream", query={}, headers={}, body=b"", ip=self._ip(),
                          base_url="", token=self._token())
            api.load_user(app, ctx)
            if ctx.user is None:
                return self._json(401, {"error": "signed_out", "message": "Please sign in."})
            uid = ctx.user["id"]
            q = hub.subscribe(uid)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "keep-alive")
                self._common_headers()
                self.end_headers()
                self.close_connection = True
                self.wfile.write(b"retry: 3000\nevent: hello\ndata: {}\n\n")
                self.wfile.flush()
                while not app._stop.is_set():
                    try:
                        data = q.get(timeout=20)
                        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                    except queue.Empty:
                        self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
                pass
            finally:
                hub.unsubscribe(uid, q)

        def _static(self, path):
            if path.rstrip("/") in ("/demo", "/demo.html", "/start.html") and not app.s.demo_mode:
                return self._send(404, b"Demo mode is off. Start the server with DEMO_MODE=true.", "text/plain; charset=utf-8")
            key = path.rstrip("/") or "/"
            if key == "/home":
                name = "index.html"                      # the landing page, also behind the demo gateway
            elif key == "/" and app.s.demo_mode:
                name = "start.html"                      # demo mode: a gateway with "Enter" and "Try the demo"
            else:
                name = PAGES.get(key, path.lstrip("/"))
            full = os.path.realpath(os.path.join(WEB, name))
            if not full.startswith(os.path.realpath(WEB) + os.sep) or not os.path.isfile(full):
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            with open(full, "rb") as f:
                body = f.read()
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/json", "image/svg+xml"):
                ctype += "; charset=utf-8"
            cache = "no-cache" if name.endswith((".html", ".js", ".css", ".webmanifest")) else "public, max-age=86400"
            headers = {"Cache-Control": cache}
            if name.endswith(".html"):
                headers["Content-Security-Policy"] = csp
            self._send(200, body, ctype, headers)

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def serve(app, host: str, port: int, certfile: str | None = None, keyfile: str | None = None) -> Server:
    httpd = Server((host, port), make_handler(app))
    if certfile:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile, keyfile)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    return httpd
