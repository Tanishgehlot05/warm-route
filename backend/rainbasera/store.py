"""DynamoDB access. One table, a few item kinds:

  SHELTER#<id> / META            directory entry (name, location, groups, agency)
                                 + latestReport {date, occupancy, capacity, sourceKey in S3}
  SHELTER#<id> / TONIGHT         operator-declared openSpaces, heldSpaces, confirmedSpaces
  REQUEST#<id> / META            one party's request, its candidates and history

Spaces only move inside DynamoDB transactions, so two volunteers can never
both hold the same last space.
"""
from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

TABLE_NAME = os.environ.get("TABLE_NAME", "RainBasera")

# Request states
SEARCHING = "SEARCHING"                  # looking for the next shelter to hold
AWAITING = "AWAITING_OPERATOR"           # space held, operator asked to confirm
CONFIRMED = "CONFIRMED"                  # operator said yes; volunteer has a destination
ARRIVED = "ARRIVED"                      # handoff complete
NEEDS_COORDINATOR = "NEEDS_COORDINATOR"  # every candidate failed; a human takes over


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _plain(v):
    """DynamoDB Decimals back to int/float, recursively."""
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    return v


def _dec(v):
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, list):
        return [_dec(x) for x in v]
    if isinstance(v, dict):
        return {k: _dec(x) for k, x in v.items()}
    return v


class NoSpace(Exception):
    pass


class Store:
    def __init__(self, table_name: str | None = None, dynamodb=None):
        self.ddb = dynamodb or boto3.resource("dynamodb")
        self.table = self.ddb.Table(table_name or TABLE_NAME)
        self.client = self.table.meta.client
        self.name = self.table.name

    # ---------- shelters and reports ----------
    def put_shelter(self, s: dict) -> None:
        item = {"pk": f"SHELTER#{s['id']}", "sk": "META", "kind": "shelter", **_dec(s)}
        self.table.put_item(Item=item)

    def put_report(self, shelter_id: str, night: str, occupancy: int | None,
                   capacity: int | None, source_key: str | None) -> bool:
        """Keep the newest dated count on the shelter. Older or missing counts never overwrite it."""
        rep = {"date": night, "occupancy": occupancy, "capacity": capacity, "sourceKey": source_key}
        try:
            self.table.update_item(
                Key={"pk": f"SHELTER#{shelter_id}", "sk": "META"},
                UpdateExpression="SET latestReport = :r",
                ConditionExpression="attribute_exists(pk) AND (attribute_not_exists(latestReport) "
                                    "OR latestReport.#d <= :d)",
                ExpressionAttributeNames={"#d": "date"},
                ExpressionAttributeValues=_dec({":r": rep, ":d": night}))
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def set_open_spaces(self, shelter_id: str, spaces: int, by: str, demo: bool = False) -> dict:
        r = self.table.update_item(
            Key={"pk": f"SHELTER#{shelter_id}", "sk": "TONIGHT"},
            UpdateExpression=("SET openSpaces = :n, heldSpaces = if_not_exists(heldSpaces, :z), "
                              "confirmedSpaces = if_not_exists(confirmedSpaces, :z), "
                              "updatedAt = :t, updatedBy = :b, demo = :d"),
            ExpressionAttributeValues={":n": spaces, ":z": 0, ":t": now_iso(), ":b": by, ":d": demo},
            ReturnValues="ALL_NEW")
        return _plain(r["Attributes"])

    def list_shelters(self) -> list[dict]:
        """Directory entries merged with the latest report and tonight's spaces."""
        items = self._scan_prefix("SHELTER#")
        by_id: dict[str, dict] = {}
        for it in items:
            sid = it["pk"].split("#", 1)[1]
            s = by_id.setdefault(sid, {"id": sid, "openSpaces": None})
            if it["sk"] == "META":
                s.update({k: v for k, v in it.items() if k not in ("pk", "sk", "kind")})
            elif it["sk"] == "TONIGHT":
                s["openSpaces"] = it.get("openSpaces")
                s["heldSpaces"] = it.get("heldSpaces", 0)
                s["confirmedSpaces"] = it.get("confirmedSpaces", 0)
                s["tonightUpdatedAt"] = it.get("updatedAt")
                s["tonightDemo"] = it.get("demo", False)
        out = [_plain(s) for s in by_id.values() if "name" in s]
        for s in out:
            s.setdefault("latestReport", None)
        return out

    def _scan_prefix(self, prefix: str) -> list[dict]:
        out, kw = [], {}
        while True:
            r = self.table.scan(**kw)
            out += [i for i in r["Items"] if i["pk"].startswith(prefix)]
            if "LastEvaluatedKey" not in r:
                return out
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    # ---------- requests ----------
    def create_request(self, *, lat, lng, party: dict, candidates: list[dict],
                       excluded: list[dict], volunteer: str, landmark: str | None,
                       demo: bool, timeout_seconds: int) -> dict:
        rid = uuid.uuid4().hex[:8].upper()
        t = now_iso()
        item = {
            "pk": f"REQUEST#{rid}", "sk": "META", "kind": "request",
            "gsi1pk": "REQ", "gsi1sk": t, "id": rid, "createdAt": t,
            "status": SEARCHING, "lat": lat, "lng": lng, "landmark": landmark,
            "party": party,
            "partySize": sum(int(party.get(k) or 0) for k in ("men", "women", "children")),
            "candidates": candidates, "excluded": excluded, "idx": 0,
            "volunteer": volunteer, "demo": demo, "timeoutSeconds": timeout_seconds,
            "history": [{"t": t, "event": f"Request created by {volunteer}"}],
        }
        self.table.put_item(Item=_dec(item))
        return _plain(item)

    def get_request(self, rid: str) -> dict | None:
        r = self.table.get_item(Key={"pk": f"REQUEST#{rid}", "sk": "META"}, ConsistentRead=True)
        return _plain(r["Item"]) if "Item" in r else None

    def list_requests(self, limit: int = 100) -> list[dict]:
        r = self.table.query(IndexName="gsi1", KeyConditionExpression=Key("gsi1pk").eq("REQ"),
                             ScanIndexForward=False, Limit=limit)
        return [_plain(i) for i in r["Items"]]

    def _event(self, rid: str, text: str, extra_set: str = "", values: dict | None = None):
        expr = "SET history = list_append(history, :ev)" + (", " + extra_set if extra_set else "")
        vals = {":ev": [{"t": now_iso(), "event": text}], **(values or {})}
        self.table.update_item(Key={"pk": f"REQUEST#{rid}", "sk": "META"},
                               UpdateExpression=expr, ExpressionAttributeValues=_dec(vals))

    # ---------- the handoff ----------
    def try_hold(self, rid: str) -> dict:
        """Hold spaces at the next candidate that has them.

        Each attempt is one transaction: the shelter's open spaces go down and
        the request moves to AWAITING_OPERATOR together, or neither happens.
        """
        req = self.get_request(rid)
        if req["status"] == AWAITING:   # a retried step after a hold that already happened
            return {"held": True, "exhausted": False, "shelterId": req["currentShelter"],
                    "shelterName": req.get("currentShelterName"), "partySize": req["partySize"]}
        if req["status"] != SEARCHING:
            return {"held": False, "exhausted": False, "status": req["status"]}
        n = req["partySize"]
        cands = req["candidates"]
        i = req["idx"]
        while i < len(cands):
            sid, name = cands[i]["shelterId"], cands[i]["name"]
            try:
                ev = [{"t": now_iso(), "event": f"Held {n} space(s) at {name}; waiting for the operator"}]
                self.client.transact_write_items(TransactItems=[
                    {"Update": {
                        "TableName": self.name,
                        "Key": {"pk": f"SHELTER#{sid}", "sk": "TONIGHT"},
                        "UpdateExpression": "SET openSpaces = openSpaces - :n, heldSpaces = heldSpaces + :n",
                        "ConditionExpression": "attribute_exists(openSpaces) AND openSpaces >= :n",
                        "ExpressionAttributeValues": {":n": n},
                    }},
                    {"Update": {
                        "TableName": self.name,
                        "Key": {"pk": f"REQUEST#{rid}", "sk": "META"},
                        "UpdateExpression": ("SET #st = :aw, currentShelter = :s, currentShelterName = :sn, "
                                             "idx = :i, heldAt = :t, history = list_append(history, :ev) "
                                             "REMOVE callRequested"),
                        "ConditionExpression": "#st = :searching",
                        "ExpressionAttributeNames": {"#st": "status"},
                        "ExpressionAttributeValues": {
                            ":aw": AWAITING, ":searching": SEARCHING, ":s": sid, ":sn": name,
                            ":i": i, ":t": now_iso(), ":ev": ev},
                    }},
                ])
                return {"held": True, "exhausted": False, "shelterId": sid, "shelterName": name,
                        "partySize": n}
            except ClientError as e:
                if e.response["Error"]["Code"] != "TransactionCanceledException":
                    raise
                codes = [r.get("Code") for r in e.response.get("CancellationReasons", [])]
                if len(codes) > 1 and codes[1] == "ConditionalCheckFailed":
                    # the request itself moved on (e.g. cancelled); stop quietly
                    return {"held": False, "exhausted": False, "status": self.get_request(rid)["status"]}
                if not codes or codes[0] != "ConditionalCheckFailed":
                    raise
                self._event(rid, f"No space to hold at {name}; trying the next shelter")
                i += 1
        self._event(rid, "Every shortlisted shelter is full or declined", "idx = :i", {":i": i})
        return {"held": False, "exhausted": True}

    def register_offer(self, rid: str, sid: str, token: str, timeout_seconds: int) -> None:
        expires = int(time.time()) + int(timeout_seconds)
        self.table.update_item(
            Key={"pk": f"REQUEST#{rid}", "sk": "META"},
            UpdateExpression="SET taskToken = :tk, offerExpiresAt = :e",
            ConditionExpression="#st = :aw AND currentShelter = :s",
            ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={":tk": token, ":e": expires, ":aw": AWAITING, ":s": sid})

    def _settle(self, rid: str, sid: str, new_status: str, shelter_expr: str,
                req_extra: str, event: str, values: dict) -> dict | None:
        """Move the request out of AWAITING and adjust the shelter's spaces atomically.
        Returns the request (with taskToken) as it was, or None if it had already moved on."""
        req = self.get_request(rid)
        if not req or req["status"] != AWAITING or req.get("currentShelter") != sid:
            return None
        n = req["partySize"]
        ev = [{"t": now_iso(), "event": event}]
        try:
            self.client.transact_write_items(TransactItems=[
                {"Update": {
                    "TableName": self.name,
                    "Key": {"pk": f"REQUEST#{rid}", "sk": "META"},
                    "UpdateExpression": ("SET #st = :ns, history = list_append(history, :ev)"
                                         + (", " + req_extra if req_extra else "") + " REMOVE taskToken, offerExpiresAt"),
                    "ConditionExpression": "#st = :aw AND currentShelter = :s",
                    "ExpressionAttributeNames": {"#st": "status"},
                    "ExpressionAttributeValues": {
                        ":ns": new_status, ":aw": AWAITING, ":s": sid, ":ev": ev,
                        **{k: v for k, v in values.items() if k in req_extra}},
                }},
                {"Update": {
                    "TableName": self.name,
                    "Key": {"pk": f"SHELTER#{sid}", "sk": "TONIGHT"},
                    "UpdateExpression": shelter_expr,
                    "ExpressionAttributeValues": {
                        ":n": n, **{k: v for k, v in values.items() if k in shelter_expr}},
                }},
            ])
        except ClientError as e:
            if e.response["Error"]["Code"] == "TransactionCanceledException":
                return None
            raise
        return req

    def accept(self, rid: str, sid: str, by: str) -> dict | None:
        return self._settle(
            rid, sid, CONFIRMED,
            "SET heldSpaces = heldSpaces - :n, confirmedSpaces = confirmedSpaces + :n",
            "confirmedShelter = :s, confirmedAt = :t",
            f"Operator ({by}) confirmed: go to this shelter",
            {":t": now_iso()})

    def decline(self, rid: str, sid: str, by: str, full: bool) -> dict | None:
        if full:
            shelter_expr = "SET heldSpaces = heldSpaces - :n, openSpaces = :zero"
            event = f"Operator ({by}) says the shelter is full; moving to the next shelter"
        else:
            shelter_expr = "SET heldSpaces = heldSpaces - :n, openSpaces = openSpaces + :n"
            event = f"Operator ({by}) cannot receive this group; moving to the next shelter"
        return self._settle(rid, sid, SEARCHING, shelter_expr, "idx = idx + :one", event,
                            {":zero": 0, ":one": 1})

    def release_on_timeout(self, rid: str, sid: str) -> dict:
        """Called by the workflow when the operator did not answer in time."""
        req = self._settle(rid, sid, SEARCHING,
                           "SET heldSpaces = heldSpaces - :n, openSpaces = openSpaces + :n",
                           "idx = idx + :one",
                           "No answer from the operator in time; released the hold and moving on",
                           {":one": 1})
        if req is not None:
            return {"released": True, "confirmed": False}
        cur = self.get_request(rid)
        # The operator's "yes" can land in the same instant as the timeout.
        return {"released": False, "confirmed": cur["status"] in (CONFIRMED, ARRIVED)}

    def request_call(self, rid: str, sid: str, by: str) -> bool:
        try:
            self.table.update_item(
                Key={"pk": f"REQUEST#{rid}", "sk": "META"},
                UpdateExpression="SET callRequested = :t, history = list_append(history, :ev)",
                ConditionExpression="#st = :aw AND currentShelter = :s",
                ExpressionAttributeNames={"#st": "status"},
                ExpressionAttributeValues={":t": now_iso(), ":aw": AWAITING, ":s": sid, ":ev": [
                    {"t": now_iso(), "event": f"Operator ({by}) asked the coordinator to call; hold kept"}]})
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def escalate(self, rid: str) -> None:
        self.table.update_item(
            Key={"pk": f"REQUEST#{rid}", "sk": "META"},
            UpdateExpression="SET #st = :nc, history = list_append(history, :ev)",
            ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={":nc": NEEDS_COORDINATOR, ":ev": [
                {"t": now_iso(), "event": "Handed to the coordinator: no shortlisted shelter could take this group"}]})

    def mark_arrived(self, rid: str, by: str) -> bool:
        try:
            self.table.update_item(
                Key={"pk": f"REQUEST#{rid}", "sk": "META"},
                UpdateExpression="SET #st = :ar, arrivedAt = :t, history = list_append(history, :ev)",
                ConditionExpression="#st = :c",
                ExpressionAttributeNames={"#st": "status"},
                ExpressionAttributeValues={":ar": ARRIVED, ":c": CONFIRMED, ":t": now_iso(), ":ev": [
                    {"t": now_iso(), "event": f"Arrival confirmed by {by}"}]})
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def delete_requests(self) -> int:
        items = self._scan_prefix("REQUEST#")
        with self.table.batch_writer() as b:
            for it in items:
                b.delete_item(Key={"pk": it["pk"], "sk": it["sk"]})
        return len(items)
