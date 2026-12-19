"""Amazon SNS: operations alerts for the owner, and best-effort texts to opted-in people.

Operations alerts (SNS_ALERT_TOPIC_ARN; the owner subscribes an email address once):
- a rescue was escalated because no shelter is left to ask,
- the DUSIB data has been stale for more than 3 hours,
- road routing has fallen back to straight-line estimates for more than 10 minutes.
Each message is a fixed template with shelter codes and counts only: no names,
phone numbers, notes, photos or locations. Stale data and routing alerts are sent
once per change of state (and once when it recovers), never every minute.

Texts (SMS_ENABLED, off by default; each person opts in on their profile):
- "operator_request" to a shelter operator, "transport_offer" to a helper who gives rides.
The text says what kind of alert it is and links to the app. Nothing else.
Rate limits: SMS_PER_USER_PER_HOUR per person and SMS_PER_DAY in total.
In demo mode a real phone number is never texted: texts go only to DEMO_SMS_SINK
numbers or to SNS_DEMO_TOPIC_ARN, and at most 20 SNS publishes an hour.

Texts are a backup to the app's live alerts. They can be delayed or blocked (for
India, operator DLT registration applies), so the app never promises delivery.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from . import awsx

log = logging.getLogger("warmroute.alerts")

DEMO_SNS_PER_HOUR = 20
STALE_ALERT_AFTER_S = 3 * 3600
ROUTING_ALERT_AFTER_S = 10 * 60
SMS_KINDS = ("operator_request", "transport_offer")
SMS_TEXT = {
    "operator_request": "WarmRoute: a new rescue request is waiting for your shelter. Open the app to accept or decline: {url}",
    "transport_offer": "WarmRoute: a helper near you needs a ride to a night shelter. Open the app if you can help: {url}",
}


def _env() -> str:
    s = awsx.settings()
    return "demo" if s and s.demo_mode else "real"


def _publish(params: dict, what: str) -> bool:
    """One SNS Publish, on the background worker. Demo mode caps publishes per hour."""
    if not awsx.enabled():
        return False
    s = awsx.settings()
    if s.demo_mode and not awsx.allow("sns-demo", DEMO_SNS_PER_HOUR):
        awsx.skipped("sns", "Publish", f"demo limit of {DEMO_SNS_PER_HOUR} an hour reached; {what} not sent")
        return False

    def go():
        try:
            awsx.call("sns", "Publish", lambda c: c.publish(**params), note=what)
        except awsx.AwsUnavailable:
            pass
    awsx.background(go)
    return True


def ops_alert(subject: str, message: str) -> bool:
    s = awsx.settings()
    if not s or not s.sns_alert_topic_arn:
        return False
    return _publish({"TopicArn": s.sns_alert_topic_arn, "Subject": f"[WarmRoute {_env()}] {subject}"[:100],
                     "Message": message}, "operations alert")


def escalated(tried_codes: list) -> bool:
    codes = ", ".join(f"NS {c}" for c in tried_codes[:20]) or "none"
    return ops_alert("Rescue escalated",
                     f"WarmRoute ({_env()}): a rescue was escalated because no shelter with an operator is left to ask. "
                     f"Shelters already tried: {len(tried_codes)} ({codes}). "
                     "An administrator should open the WarmRoute admin page now.")


class Monitor:
    """Called every minute from the app's ticker. Sends an alert when a state changes."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.stale_alerted = False
        self.routing_alerted = False
        self._lock = threading.Lock()

    def check(self, source: dict, router) -> list[str]:
        sent = []
        with self._lock:
            age = _age_s(source.get("lastSuccessAt"))
            stale = source.get("stale") and (age is None or age > STALE_ALERT_AFTER_S) and not source.get("replay")
            if stale and not self.stale_alerted:
                self.stale_alerted = True
                hours = "unknown" if age is None else f"{age / 3600:.1f}"
                ops_alert("DUSIB data is stale",
                          f"WarmRoute ({_env()}): no fresh DUSIB occupancy report for {hours} hours. "
                          "Free-bed numbers are hidden until a refresh succeeds. Check delhishelterboard.in and the app logs.")
                sent.append("stale")
            elif not stale and self.stale_alerted and not source.get("stale"):
                self.stale_alerted = False
                ops_alert("DUSIB data is fresh again", f"WarmRoute ({_env()}): the DUSIB occupancy report was read again.")
                sent.append("stale-recovered")
            since = getattr(router, "fallback_since", None)
            down = since is not None and self.clock() - since > ROUTING_ALERT_AFTER_S
            if down and not self.routing_alerted:
                self.routing_alerted = True
                ops_alert("Road routing unavailable",
                          f"WarmRoute ({_env()}): road routing has failed for more than 10 minutes. Shelters are ranked "
                          "by straight-line distance and no route lines are drawn. Check Amazon Location Service "
                          "permissions and the region, and the app logs.")
                sent.append("routing")
            elif since is None and self.routing_alerted:
                self.routing_alerted = False
                ops_alert("Road routing is back", f"WarmRoute ({_env()}): road routing answers again.")
                sent.append("routing-recovered")
        return sent


def _age_s(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - d).total_seconds()


# ------------------------------------------------------------------ texts
class Texts:
    """Best-effort SMS for people who opted in. Listens to stored notifications."""

    def __init__(self, db, settings, clock=time.time):
        self.db, self.s, self.clock = db, settings, clock
        self._sent: dict[str, list[float]] = {}
        self._day: list[float] = []
        self._lock = threading.Lock()

    def available(self) -> bool:
        return bool(self.s.sms_enabled and awsx.enabled())

    def _allow(self, user_id: str) -> bool:
        now = self.clock()
        with self._lock:
            mine = [t for t in self._sent.get(user_id, []) if now - t < 3600]
            self._day = [t for t in self._day if now - t < 86400]
            if len(mine) >= self.s.sms_per_user_per_hour or len(self._day) >= self.s.sms_per_day:
                self._sent[user_id] = mine
                return False
            mine.append(now)
            self._sent[user_id] = mine
            self._day.append(now)
            return True

    def sms_attributes(self, kind: str) -> dict:
        """Transactional type, plus India's DLT entity and template IDs when they are set.

        Indian carriers drop SMS that do not carry a registered DLT entity and a template
        that matches the text. The IDs come from SMS_DLT_ENTITY_ID and SMS_DLT_TEMPLATE_OPERATOR
        / SMS_DLT_TEMPLATE_HELPER (one registered template per text in SMS_TEXT)."""
        template = {"operator_request": self.s.sms_dlt_template_operator,
                    "transport_offer": self.s.sms_dlt_template_helper}.get(kind, "")
        attrs = {"AWS.SNS.SMS.SMSType": {"DataType": "String", "StringValue": "Transactional"}}
        if self.s.sms_dlt_entity_id:
            attrs["AWS.MM.SMS.EntityId"] = {"DataType": "String", "StringValue": self.s.sms_dlt_entity_id}
        if template:
            attrs["AWS.MM.SMS.TemplateId"] = {"DataType": "String", "StringValue": template}
        if self.s.sms_sender_id:
            attrs["AWS.SNS.SMS.SenderID"] = {"DataType": "String", "StringValue": self.s.sms_sender_id}
        return attrs

    def sinks(self) -> list[str]:
        return [n.strip() for n in (self.s.demo_sms_sink or "").split(",") if n.strip().startswith("+")]

    def on_notification(self, user_ids, request_id, kind) -> int:
        """Called after a notification is committed. Returns how many texts were queued."""
        if kind not in SMS_KINDS or not self.available():
            return 0
        with self.db.read() as tx:
            rows = [tx.one("SELECT id, phone, sms_opt_in, status FROM users WHERE id = ?", (u,)) for u in user_ids if u]
        url = (self.s.public_url or "").rstrip("/") + "/app" if self.s.public_url else "the WarmRoute app"
        text = SMS_TEXT[kind].format(url=url)
        queued = 0
        for u in rows:
            if not u or not u["sms_opt_in"] or u["status"] != "active" or not u["phone"]:
                continue
            if not self._allow(u["id"]):
                awsx.skipped("sns", "Publish", "text not sent: rate limit")
                continue
            if self.s.demo_mode:
                queued += self._demo_send(text, kind)
            else:
                number = u["phone"] if u["phone"].startswith("+") else "+91" + u["phone"][-10:]
                if _publish({"PhoneNumber": number, "Message": text, "MessageAttributes": self.sms_attributes(kind)},
                            "text to a person"):
                    queued += 1
        return queued

    def _demo_send(self, text: str, kind: str) -> int:
        """Demo: never a real user's phone. The sink numbers, or else the demo topic."""
        n = 0
        for number in self.sinks():
            if _publish({"PhoneNumber": number, "Message": "[demo] " + text, "MessageAttributes": self.sms_attributes(kind)},
                        "demo text to the sink number"):
                n += 1
        if not n and self.s.sns_demo_topic_arn:
            if _publish({"TopicArn": self.s.sns_demo_topic_arn, "Subject": "[WarmRoute demo] text alert",
                         "Message": "[demo] " + text}, "demo text to the demo topic"):
                n += 1
        return n
