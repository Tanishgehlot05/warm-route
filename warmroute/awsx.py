"""The only module that talks to boto3.

Every AWS feature in WarmRoute is optional. When AWS_ENABLED is off, boto3 is not
installed, credentials are missing or a call fails, the caller gets AwsUnavailable
and carries on exactly as it would without AWS. A failed AWS call never breaks a
rescue.

- client(service): a cached boto3 client with short timeouts (3 s connect, 5 s read,
  one retry) and a WarmRoute user agent. Credentials come only from boto3's default
  chain (the EC2 instance role in production), never from WarmRoute's own settings.
- call(service, operation, fn): runs fn(client), measures it and records
  {time, service, operation, ms, ok, error?, note?} in a ring buffer of the last 100
  calls. The record never holds request or response bodies, phone numbers, photos or
  AWS error messages (those can echo the input); only the error code.
- allow(bucket, per_hour): a small hourly budget, used for the demo's SNS and Polly caps.
- background(fn): run a best-effort job (an SMS, an archive upload) on one worker thread
  so a slow AWS call never holds up the person who triggered it.
"""
from __future__ import annotations

import collections
import logging
import os
import queue
import threading
import time

from . import __version__

log = logging.getLogger("warmroute.aws")

CONNECT_TIMEOUT_S = 3
READ_TIMEOUT_S = 5
MAX_ATTEMPTS = 2           # botocore counts the first try: 2 = one retry
USER_AGENT = f"WarmRoute/{__version__} (Delhi night-shelter rescue coordination)"


class AwsUnavailable(Exception):
    """The AWS feature is off, not set up, or the call failed. Callers fall back."""

    def __init__(self, reason: str, code: str = "unavailable"):
        super().__init__(reason)
        self.code = code


_lock = threading.RLock()
_settings = None
_factory = None            # tests inject a function (service, region) -> client
_clients: dict = {}
_ring: collections.deque = collections.deque(maxlen=100)
_budgets: dict = {}
_error_hooks: dict = {}
_boto3 = None
_boto3_error: str | None = None


def configure(settings, factory=None) -> None:
    """Called once at start (and by tests). factory replaces boto3 with fakes."""
    global _settings, _factory
    with _lock:
        _settings, _factory = settings, factory
        _clients.clear()
        _budgets.clear()


def settings():
    return _settings


def on_error(fn, key: str = "default") -> None:
    """fn(service, operation, code) runs after every failed call (used for the AwsCallErrors metric)."""
    _error_hooks[key] = fn


def _import_boto3():
    global _boto3, _boto3_error
    if _boto3 is None and _boto3_error is None:
        try:
            import boto3  # noqa: imported lazily: the core app runs without it
            _boto3 = boto3
        except ImportError as e:
            _boto3_error = f"boto3 is not installed ({e})"
    return _boto3


def enabled() -> bool:
    s = _settings
    if not s or not getattr(s, "aws_enabled", False):
        return False
    return _factory is not None or _import_boto3() is not None


def status() -> dict:
    """What the demo strip and /api/config say about AWS on this machine."""
    s = _settings
    if not s or not getattr(s, "aws_enabled", False):
        return {"enabled": False, "reason": "AWS not configured on this machine"}
    if _factory is None and _import_boto3() is None:
        return {"enabled": False, "reason": "AWS is switched on but boto3 is not installed (pip install -r requirements.txt)"}
    return {"enabled": True, "region": s.aws_region, "reason": None,
            "fake": bool(_factory is not None and getattr(_factory, "fake", False))}


def region_for(service: str) -> str:
    s = _settings
    if service == "geo-routes":
        return s.aws_location_region or s.aws_region
    return s.aws_region


def client(service: str):
    if not enabled():
        raise AwsUnavailable(status()["reason"] or "AWS is off", "disabled")
    region = region_for(service)
    key = (service, region)
    with _lock:
        c = _clients.get(key)
        if c is not None:
            return c
        if _factory is not None:
            c = _factory(service, region)
        else:
            from botocore.config import Config
            c = _boto3.session.Session().client(service, region_name=region, config=Config(
                connect_timeout=CONNECT_TIMEOUT_S, read_timeout=READ_TIMEOUT_S,
                retries={"max_attempts": MAX_ATTEMPTS, "mode": "standard"}, user_agent_extra=USER_AGENT))
        _clients[key] = c
        return c


def _error_code(e: Exception) -> str:
    resp = getattr(e, "response", None)
    if isinstance(resp, dict):
        code = (resp.get("Error") or {}).get("Code")
        if code:
            return str(code)[:60]
    name = type(e).__name__
    if "Timeout" in name or isinstance(e, TimeoutError):
        return "Timeout"
    if "Credential" in name:
        return "NoCredentials"
    if "Endpoint" in name or "Connect" in name:
        return "Unreachable"
    return name[:60]


def record(service: str, operation: str, ms: int, ok: bool, error: str | None = None, note: str | None = None) -> None:
    entry = {"time": time.time(), "service": service, "operation": operation, "ms": int(ms), "ok": bool(ok)}
    if error:
        entry["error"] = error
    if note:
        entry["note"] = note
    with _lock:
        _ring.append(entry)


def annotate_last(service: str, note: str) -> None:
    """Add what the app did after a call (for example 'fell back to straight line')."""
    with _lock:
        for e in reversed(_ring):
            if e["service"] == service:
                e["note"] = note
                return


def call(service: str, operation: str, fn, note: str | None = None, expected: tuple = (), expected_note: str = ""):
    """Run fn(client) once, record it, and turn every failure into AwsUnavailable.

    expected: error codes that are a normal answer, not a failure (a cache miss is NoSuchKey).
    They are recorded as successful calls with expected_note, are not counted as errors, and
    still raise AwsUnavailable so the caller can take the other path."""
    c = client(service)
    t0 = time.monotonic()
    try:
        out = fn(c)
    except Exception as e:
        ms = (time.monotonic() - t0) * 1000
        code = _error_code(e)
        if code in expected:
            record(service, operation, ms, True, None, expected_note or note)
            raise AwsUnavailable(f"{service} {operation}: {code}", code) from None
        record(service, operation, ms, False, code, note)
        log.warning("AWS %s.%s failed after %d ms: %s", service, operation, ms, code)
        for h in list(_error_hooks.values()):
            try:
                h(service, operation, code)
            except Exception:
                pass
        raise AwsUnavailable(f"{service} {operation} failed ({code})", code) from None
    record(service, operation, (time.monotonic() - t0) * 1000, True, None, note)
    return out


def skipped(service: str, operation: str, why: str) -> None:
    """Show a call the app chose not to make (for example over the demo's hourly cap)."""
    record(service, operation, 0, False, "Skipped", why)


def activity(limit: int = 100) -> list:
    with _lock:
        return [dict(e) for e in list(_ring)[-limit:]][::-1]


def clear_activity() -> None:
    with _lock:
        _ring.clear()
        _budgets.clear()


def allow(bucket: str, per_hour: int) -> bool:
    """True and counts one use if the bucket has room in the current rolling hour."""
    now = time.monotonic()
    with _lock:
        uses = [t for t in _budgets.get(bucket, []) if now - t < 3600]
        if len(uses) >= per_hour:
            _budgets[bucket] = uses
            return False
        uses.append(now)
        _budgets[bucket] = uses
        return True


# ------------------------------------------------------------------ background worker
_jobs: queue.Queue = queue.Queue(maxsize=500)
_worker: threading.Thread | None = None
SYNC = False               # tests set this to run jobs inline


def background(fn) -> None:
    global _worker
    if SYNC:
        try:
            fn()
        except Exception:
            log.exception("background AWS job failed")
        return
    with _lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run_jobs, name="aws-jobs", daemon=True)
            _worker.start()
    try:
        _jobs.put_nowait(fn)
    except queue.Full:
        log.warning("AWS job queue full; dropping a best-effort job")


def _run_jobs() -> None:
    while True:
        fn = _jobs.get()
        try:
            fn()
        except Exception:
            log.exception("background AWS job failed")


# ------------------------------------------------------------------ Parameter Store
def load_ssm_parameters(prefix: str, region: str, factory=None) -> dict:
    """Read every parameter under prefix (SecureString decrypted) -> {NAME: value}.

    /warmroute/real/GOOGLE_MAPS_API_KEY becomes GOOGLE_MAPS_API_KEY. Returns {} on any
    failure; the app then runs on its environment variables alone."""
    prefix = prefix.rstrip("/") + "/"
    try:
        if factory is not None:
            c = factory("ssm", region)
        else:
            import boto3
            from botocore.config import Config
            c = boto3.session.Session().client("ssm", region_name=region, config=Config(
                connect_timeout=CONNECT_TIMEOUT_S, read_timeout=READ_TIMEOUT_S,
                retries={"max_attempts": MAX_ATTEMPTS, "mode": "standard"}, user_agent_extra=USER_AGENT))
        out, token = {}, None
        for _ in range(20):
            kw = {"Path": prefix, "Recursive": False, "WithDecryption": True, "MaxResults": 10}
            if token:
                kw["NextToken"] = token
            res = c.get_parameters_by_path(**kw)
            for p in res.get("Parameters", []):
                name = p["Name"][len(prefix):] if p["Name"].startswith(prefix) else p["Name"].rsplit("/", 1)[-1]
                if name and name.replace("_", "").isalnum():
                    out[name.upper()] = p.get("Value", "")
            token = res.get("NextToken")
            if not token:
                break
        record("ssm", "GetParametersByPath", 0, True, None, f"{len(out)} settings read at start")
        return out
    except Exception as e:
        record("ssm", "GetParametersByPath", 0, False, _error_code(e), "using environment variables only")
        log.warning("Parameter Store read under %s failed: %s; using environment variables only", prefix, _error_code(e))
        return {}


def apply_ssm_defaults(environ=os.environ, factory=None) -> int:
    """If SSM_PREFIX is set and AWS is on, fill unset environment variables from Parameter Store."""
    prefix = (environ.get("SSM_PREFIX") or "").strip()
    on = (environ.get("AWS_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")
    if not prefix or not on:
        return 0
    region = environ.get("AWS_REGION") or environ.get("AWS_DEFAULT_REGION") or "ap-south-1"
    n = 0
    for k, v in load_ssm_parameters(prefix, region, factory).items():
        if k in ("SSM_PREFIX", "AWS_ENABLED"):
            continue
        if k not in environ:
            environ[k] = v
            n += 1
    return n
