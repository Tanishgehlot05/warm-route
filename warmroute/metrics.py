"""CloudWatch metrics through the Embedded Metric Format, and JSON log lines.

EMF: each metric is one JSON line on stdout. CloudWatch Logs (the container's awslogs
driver) turns those lines into metrics in the WarmRoute namespace, so no extra API
call is made from the request path.

METRICS_TRANSPORT=api is the fallback for hosts where the log pipeline does not extract
EMF: values are summed in memory and sent with one PutMetricData call a minute, on the
AWS background worker. Every metric has the dimension Environment
(real or demo); AwsCallErrors also has Service.

Nothing personal goes into a metric or a log line: no names, phone numbers, notes or
coordinates. The JSON formatter also masks anything that looks like a phone number
or a pair of coordinates, as a safety net.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time

NAMESPACE = "WarmRoute"
METRICS = {
    "RescuesCreated": "Count", "OperatorAccepted": "Count", "OperatorDeclined": "Count",
    "OperatorTimeout": "Count", "Reroutes": "Count", "Escalations": "Count",
    "SecondsToShelterAccept": "Seconds", "DusibRefreshFailures": "Count", "DusibDataAgeMinutes": "None",
    "RoutingFallbacks": "Count", "AwsCallErrors": "Count",
}

_lock = threading.Lock()
_state = {"on": False, "env": "real", "out": None, "transport": "emf"}
_pending: dict = {}   # (name, dims tuple) -> [count, sum, min, max]   (api transport)


def configure(settings, out=None) -> None:
    _state["on"] = bool(getattr(settings, "emf_metrics", False))
    _state["env"] = "demo" if getattr(settings, "demo_mode", False) else "real"
    _state["out"] = out
    _state["transport"] = "api" if getattr(settings, "metrics_transport", "emf") == "api" else "emf"
    with _lock:
        _pending.clear()


def _add_pending(name: str, value: float, dims: dict) -> None:
    key = (name, tuple(sorted(dims.items())))
    with _lock:
        cur = _pending.get(key)
        if cur is None:
            _pending[key] = [1, value, value, value]
        else:
            cur[0] += 1; cur[1] += value; cur[2] = min(cur[2], value); cur[3] = max(cur[3], value)


def flush(put=None) -> int:
    """api transport: send what was summed since the last flush. Called once a minute.

    put(metric_data) defaults to PutMetricData through awsx on the background worker.
    Returns the number of metric entries handed over. Never raises."""
    if not _state["on"] or _state["transport"] != "api":
        return 0
    with _lock:
        items = list(_pending.items())
        _pending.clear()
    if not items:
        return 0
    data = [{"MetricName": name, "Unit": METRICS.get(name, "None"),
             "Dimensions": [{"Name": k, "Value": v} for k, v in dims],
             "StatisticValues": {"SampleCount": c, "Sum": total, "Minimum": lo, "Maximum": hi}}
            for (name, dims), (c, total, lo, hi) in items]
    try:
        if put is None:
            from . import awsx

            def send():
                for i in range(0, len(data), 500):
                    chunk = data[i:i + 500]
                    try:
                        awsx.call("cloudwatch", "PutMetricData",
                                  lambda c: c.put_metric_data(Namespace=NAMESPACE, MetricData=chunk),
                                  note=f"{len(chunk)} metric values")
                    except awsx.AwsUnavailable:
                        pass
            awsx.background(send)
        else:
            put(data)
    except Exception:
        pass
    return len(data)


def emf_line(name: str, value: float, extra_dims: dict | None = None) -> dict:
    dims = {"Environment": _state["env"], **(extra_dims or {})}
    return {
        "_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
            "Namespace": NAMESPACE, "Dimensions": [sorted(dims)],
            "Metrics": [{"Name": name, "Unit": METRICS.get(name, "None")}]}]},
        **dims, name: value,
    }


def emit(name: str, value: float = 1, **dims) -> None:
    """Print one metric if EMF_METRICS is on. Never raises."""
    if not _state["on"]:
        return
    try:
        if _state["transport"] == "api":
            d = {"Environment": _state["env"], **{k[0].upper() + k[1:]: str(v) for k, v in dims.items()}}
            _add_pending(name, float(value), d)
            return
        line = json.dumps(emf_line(name, value, {k[0].upper() + k[1:]: str(v) for k, v in dims.items()}),
                          separators=(",", ":"))
        out = _state["out"] or sys.stdout
        with _lock:
            out.write(line + "\n")
            out.flush()
    except Exception:
        pass


# ------------------------------------------------------------------ logs
_PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)")
_COORD = re.compile(r"(?<![\d.])-?\d{1,3}\.\d{3,}\s*,\s*-?\d{1,3}\.\d{3,}")


def scrub(text: str) -> str:
    return _COORD.sub("[coords]", _PHONE.sub("[phone]", text))


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {"time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"), "level": record.levelname,
               "logger": record.name, "message": scrub(record.getMessage())}
        if record.exc_info:
            out["error"] = scrub(self.formatException(record.exc_info))[-2000:]
        return json.dumps(out, ensure_ascii=False)


def setup_logging(settings, debug: bool = False) -> None:
    level = logging.DEBUG if debug else logging.INFO
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    h = logging.StreamHandler(sys.stdout if settings.log_format == "json" else sys.stderr)
    if settings.log_format == "json":
        h.setFormatter(JsonFormatter())
    else:
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))
    root.addHandler(h)
    root.setLevel(level)
