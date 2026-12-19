"""WarmRoute outside health check, run every 5 minutes by EventBridge Scheduler.

For each URL in TARGETS ({"real": "https://...", "demo": "..."}): GET /api/health and
/api/status, publish HealthOk and DusibAgeMinutes (namespace WarmRoute, dimension
Environment) and send one SNS message when the state changes (ok, stale, down).
The last state is kept in the SSM parameter STATE_PARAM. No personal data is read.
This file is also inlined in infra/template.yaml; a test keeps the two equal.
"""
import json
import os
import urllib.error
import urllib.request

import boto3


def fetch(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "WarmRoute-healthcheck"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200, json.loads(r.read(20000)), "HTTP %d" % r.status
    except urllib.error.HTTPError as e:
        return False, None, "HTTP %d" % e.code
    except Exception as e:
        return False, None, type(e).__name__


def check(base):
    base = base.rstrip("/")
    ok_h, _, why_h = fetch(base + "/api/health")
    ok_s, st, why_s = fetch(base + "/api/status")
    up = ok_h and ok_s and bool(st and st.get("ok"))
    return {"up": up, "why": why_h if not ok_h else why_s,
            "stale": bool(st and st.get("stale")), "age": st.get("dusibAgeMinutes") if st else None}


def state_of(r):
    return "down" if not r["up"] else ("stale" if r["stale"] else "ok")


MESSAGES = {
    "down": "WarmRoute ({env}) is not answering at {base} ({why}). Check the EC2 instance and the log group.",
    "stale": "WarmRoute ({env}) is up but its DUSIB data is stale ({age} minutes old). Free-bed numbers are hidden.",
    "ok": "WarmRoute ({env}) is healthy again at {base}.",
}


def handler(event=None, context=None, clients=None):
    targets = json.loads(os.environ.get("TARGETS") or "{}")
    topic = os.environ.get("ALERT_TOPIC_ARN", "")
    param = os.environ.get("STATE_PARAM", "")
    c = clients or {}
    cw = c.get("cloudwatch") or boto3.client("cloudwatch")
    sns = c.get("sns") or boto3.client("sns")
    ssm = c.get("ssm") or boto3.client("ssm")
    try:
        before = json.loads(ssm.get_parameter(Name=param)["Parameter"]["Value"]) if param else {}
    except Exception:
        before = {}
    after, results, data = dict(before), {}, []
    for env, base in targets.items():
        r = results[env] = check(base)
        dims = [{"Name": "Environment", "Value": env}]
        data.append({"MetricName": "HealthOk", "Dimensions": dims, "Value": 1 if r["up"] else 0, "Unit": "Count"})
        if r["age"] is not None:
            data.append({"MetricName": "DusibAgeMinutes", "Dimensions": dims, "Value": float(r["age"]), "Unit": "None"})
        now = after[env] = state_of(r)
        if now != before.get(env, "ok") and topic:
            msg = MESSAGES[now].format(env=env, base=base, why=r["why"], age=r["age"])
            sns.publish(TopicArn=topic, Subject="[WarmRoute %s] health: %s" % (env, now), Message=msg)
    if data:
        cw.put_metric_data(Namespace="WarmRoute", MetricData=data)
    if param and after != before:
        try:
            ssm.put_parameter(Name=param, Value=json.dumps(after), Type="String", Overwrite=True)
        except Exception as e:
            print("could not save state: " + type(e).__name__)
    print(json.dumps(results))
    return {"results": results}
