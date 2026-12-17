"""Runs the handoff steps in a thread, the same way statemachine/handoff.asl.json
does on AWS. Used by the local server and tests, so the demo works without an
AWS account. Production uses Step Functions (handlers/aws.py)."""
from __future__ import annotations

import logging
import threading
import time
import uuid

log = logging.getLogger("rainbasera.local")


def _retry(fn, *a, attempts=3):
    """Mirror of the state machine's Retry blocks."""
    for i in range(attempts):
        try:
            return fn(*a)
        except Exception:  # noqa: BLE001
            if i == attempts - 1:
                raise
            log.exception("step failed, retrying")
            time.sleep(0.2 * 2 ** i)


class LocalOrchestrator:
    def __init__(self, store):
        self.store = store
        self._waits: dict[str, tuple[threading.Event, dict]] = {}
        self._lock = threading.Lock()

    def start(self, request_id: str, timeout: int):
        threading.Thread(target=self._safe_run, args=(request_id, timeout), daemon=True).start()

    def reply(self, token: str, decision: str):
        with self._lock:
            w = self._waits.get(token)
        if w:
            w[1]["decision"] = decision
            w[0].set()

    def _safe_run(self, rid, timeout):
        try:
            self._run(rid, timeout)
        except Exception:  # noqa: BLE001
            log.exception("handoff for %s failed; handing to the coordinator", rid)
            try:
                self.store.escalate(rid)
            except Exception:  # noqa: BLE001
                log.exception("escalate failed too")

    def _run(self, rid: str, timeout: int):
        s = self.store
        while True:                                          # TryHold
            hold = _retry(s.try_hold, rid)
            if hold.get("exhausted"):                        # Escalate
                _retry(s.escalate, rid)
                return
            if not hold.get("held"):                         # Stopped
                return
            token = uuid.uuid4().hex                         # AwaitOperator (task token)
            ev, box = threading.Event(), {}
            with self._lock:
                self._waits[token] = (ev, box)
            _retry(s.register_offer, rid, hold["shelterId"], token, timeout)
            answered = ev.wait(timeout)
            with self._lock:
                self._waits.pop(token, None)
            if answered:
                if box.get("decision") == "accept":          # Confirmed
                    return
                continue                                     # declined -> TryHold
            out = _retry(s.release_on_timeout, rid, hold["shelterId"])   # ReleaseHold
            if out["confirmed"]:
                return
