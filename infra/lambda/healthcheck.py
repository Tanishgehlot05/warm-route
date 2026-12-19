"""Outside health check for WarmRoute, run every 5 minutes by EventBridge Scheduler.

For each URL in TARGETS (JSON: {"real": "https://dxxxx.cloudfront.net", "demo": "..."}):
- GET /api/health and /api/status (5 s timeout each),
- publish CloudWatch metrics HealthOk (1 or 0) and DusibAgeMinutes, dimension Environment,
- publish to the SNS alert topic only when a state changes (down, stale, back to normal),
  so a dead app produces one email, not one every 5 minutes.

The last known state per environment is kept in the String parameter named by
STATE_PARAM (the stack creates it), so alerts survive cold starts.

Standard library plus boto3 (included in the Lambda Python runtime). No personal data is
read or sent: /api/status returns only ok, version, routing provider, data age, a stale
flag and the environment name.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

import boto3

TIMEOUT_S = 5
NAMESPACE = "WarmRoute"


def fetch_json(url: str) -> tuple[bool, dict | None, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "WarmRoute-healthcheck/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            body = r.read(20000).decode("utf-8", errors="replace")
            return r.status == 200, json.loads(body), f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return False, None, f"HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return False, None, type(e).__name__


def check(base: str) -> dict:
    base = base.rstrip("/")
    ok_h, _, why_h = fetch_json(base + "/api/health")
    ok_s, status, why_s = fetch_json(base + "/api/status")
    up = ok_h and ok_s and bool(status and status.get("ok"))
    return {"up": up, "why": why_h if not ok_h else why_s,
            "stale": bool(status and status.get("stale")),
            "age": status.get("dusibAgeMinutes") if status else None,
            "routing": status.get("routing") if status else None}


def state_of(r: dict) -> str:
    if not r["up"]:
        return "down"
    return "stale" if r["stale"] else "ok"


def load_states(ssm, name: str) -> dict:
    try:
        return json.loads(ssm.get_parameter(Name=name)["Parameter"]["Value"] or "{}")
    except Exception:
        return {}


def save_states(ssm, name: str, states: dict) -> None:
    try:
        ssm.put_parameter(Name=name, Value=json.dumps(states), Type="String", Overwrite=True)
    except Exception as e:
        print(json.dumps({"level": "WARNING", "message": f"could not save state: {type(e).__name__}"}))


def handler(event=None, context=None, clients=None):
    targets = json.loads(os.environ.get("TARGETS") or "{}")
    topic = os.environ.get("ALERT_TOPIC_ARN", "")
    state_param = os.environ.get("STATE_PARAM", "")
    c = clients or {}
    cw = c.get("cloudwatch") or boto3.client("cloudwatch")
    sns = c.get("sns") or boto3.client("sns")
    ssm = c.get("ssm") or (boto3.client("ssm") if state_param else None)
    before = load_states(ssm, state_param) if ssm and state_param else {}
    after, results, data = dict(before), {}, []
    for env, base in targets.items():
        r = check(base)
        results[env] = r
        dims = [{"Name": "Environment", "Value": env}]
        data.append({"MetricName": "HealthOk", "Dimensions": dims, "Value": 1 if r["up"] else 0, "Unit": "Count"})
        if r["age"] is not None:
            data.append({"MetricName": "DusibAgeMinutes", "Dimensions": dims, "Value": float(r["age"]), "Unit": "None"})
        now = state_of(r)
        after[env] = now
        was = before.get(env, "ok")
        if now != was and topic:
            if now == "down":
                msg = f"WarmRoute ({env}) is not answering at {base} ({r['why']}). Open the EC2 console and the WarmRoute log group."
            elif now == "stale":
                msg = f"WarmRoute ({env}) is up, but its DUSIB data is stale ({r['age']} minutes old). Free-bed numbers are hidden until it refreshes."
            else:
                msg = f"WarmRoute ({env}) is healthy again at {base}."
            sns.publish(TopicArn=topic, Subject=f"[WarmRoute {env}] health: {now}"[:100], Message=msg)
    if data:
        cw.put_metric_data(Namespace=NAMESPACE, MetricData=data)
    if ssm and state_param and after != before:
        save_states(ssm, state_param, after)
    out = {"checkedAt": int(time.time()), "results": results}
    print(json.dumps(out))
    return out
