"""Lambda entry points.

api_handler       API Gateway HTTP API -> handlers.app (also serves the web app)
workflow_handler  steps called by the Step Functions handoff state machine
import_handler    EventBridge schedule -> DUSIB import, raw page kept in S3
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import boto3

from handlers import app
from rainbasera import dusib
from rainbasera.store import Store

_store = None


def store() -> Store:
    global _store
    if _store is None:
        _store = Store(os.environ["TABLE_NAME"])
    return _store


class StepFunctions:
    """Starts the handoff workflow and returns operator replies to it."""

    def __init__(self):
        self.sfn = boto3.client("stepfunctions")
        self.arn = os.environ["STATE_MACHINE_ARN"]

    def start(self, request_id: str, timeout: int):
        self.sfn.start_execution(stateMachineArn=self.arn, name=f"req-{request_id}",
                                 input=json.dumps({"requestId": request_id, "timeoutSeconds": timeout}))

    def reply(self, token: str, decision: str):
        try:
            self.sfn.send_task_success(taskToken=token, output=json.dumps({"decision": decision}))
        except self.sfn.exceptions.TaskTimedOut:
            pass  # the workflow already moved on; DynamoDB state is the truth
        except self.sfn.exceptions.InvalidToken:
            pass


STATIC = os.path.join(os.path.dirname(__file__), "..", "web")


def api_handler(event, _ctx):
    app.deps.store = store()
    if app.deps.orchestrator is None:
        app.deps.orchestrator = StepFunctions()
    method = event["requestContext"]["http"]["method"]
    path = event.get("rawPath", "/")
    if not path.startswith("/api/"):
        return _static(path)
    body = event.get("body")
    if body and event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode()
    status, out = app.http(method, path, body)
    return {"statusCode": status, "headers": {"content-type": "application/json",
                                              "cache-control": "no-store"}, "body": out}


def _static(path: str):
    rel = "index.html" if path in ("/", "") else path.lstrip("/")
    full = os.path.normpath(os.path.join(STATIC, rel))
    if not full.startswith(os.path.normpath(STATIC)) or not os.path.isfile(full):
        return {"statusCode": 404, "body": "not found"}
    ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
    return {"statusCode": 200, "headers": {"content-type": ctype},
            "body": open(full, encoding="utf-8").read()}


def workflow_handler(event, _ctx):
    s, step = store(), event["step"]
    rid = event["requestId"]
    if step == "try_hold":
        return s.try_hold(rid)
    if step == "register_offer":
        s.register_offer(rid, event["shelterId"], event["token"], event["timeoutSeconds"])
        topic = os.environ.get("OPERATOR_TOPIC_ARN")
        if topic:
            req = s.get_request(rid)
            boto3.client("sns").publish(
                TopicArn=topic, Subject="Rain Basera: can you receive a group?",
                Message=(f"Request {rid}: {req['partySize']} people for shelter {event['shelterId']}. "
                         f"Answer within {event['timeoutSeconds']} seconds in the operator screen."),
                MessageAttributes={"shelterId": {"DataType": "String", "StringValue": event["shelterId"]}})
        return {"ok": True}
    if step == "release_on_timeout":
        return s.release_on_timeout(rid, event["shelterId"])
    if step == "escalate":
        s.escalate(rid)
        return {"ok": True}
    raise ValueError(f"unknown step {step}")


def import_handler(event, _ctx):
    """Fetch the public DUSIB range report, keep the raw page in S3, update latest counts."""
    today = datetime.now(timezone.utc).astimezone().date()
    fdt = today.replace(day=1) if today.day > 3 else today.replace(day=1, month=today.month - 1 or 12)
    data = urllib.parse.urlencode({"fdt": fdt.strftime("%d-%m-%Y"), "tdt": today.strftime("%d-%m-%Y"),
                                   "purpose": "", "day_night": "day", "submit": "Go"}).encode()
    req = urllib.request.Request(dusib.RANGE_URL, data=data,
                                 headers={"User-Agent": "RainBasera-prototype (public data import)"})
    html = urllib.request.urlopen(req, timeout=60).read().decode("latin-1")
    key = f"raw/{today.isoformat()}/range-{datetime.now(timezone.utc):%H%M%S}.html"
    boto3.client("s3").put_object(Bucket=os.environ["RAW_BUCKET"], Key=key, Body=html.encode(),
                                  ContentType="text/html")
    report = dusib.parse_range_report(html)
    s, updated = store(), 0
    for sh in report["shelters"]:
        dated = [(d, c["night"]) for d, c in sh["nights"].items() if c["night"] is not None]
        if dated:
            d, night = max(dated)
            updated += s.put_report(sh["code"], d, night, sh["capacity"], key)
    return {"sourceKey": key, "shelters": len(report["shelters"]), "updated": updated}
