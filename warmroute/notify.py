"""Real-time delivery: stored notifications plus a Server-Sent Events hub.

Every notification is written to the database inside the same transaction as the
change it reports, then pushed to open browser connections after the commit.
A browser that was offline catches up from /api/notifications. Pushed events only
say *what changed*; the browser then fetches the request through the API, so the
same access rules apply to everyone watching it and they all see the same state.
"""
from __future__ import annotations

import json
import queue
import threading

from . import util


class Hub:
    def __init__(self):
        self._subs: dict[str, set[queue.Queue]] = {}
        self._lock = threading.Lock()

    def subscribe(self, user_id: str) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self._lock:
            self._subs.setdefault(user_id, set()).add(q)
        return q

    def unsubscribe(self, user_id: str, q: queue.Queue) -> None:
        with self._lock:
            s = self._subs.get(user_id)
            if s:
                s.discard(q)
                if not s:
                    self._subs.pop(user_id, None)

    def publish(self, user_ids, event: dict) -> None:
        data = json.dumps(event, ensure_ascii=False)
        with self._lock:
            targets = [q for u in set(user_ids) for q in self._subs.get(u, ())]
        for q in targets:
            try:
                q.put_nowait(data)
            except queue.Full:
                pass

    def online(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._subs.values())


hub = Hub()
_listeners: dict = {}


def set_listener(key: str, fn) -> None:
    """fn(user_ids, request_id, kind) runs after a notification is committed (used for texts).
    One listener per key: the newest app instance replaces the previous one."""
    _listeners[key] = fn


def remove_listener(key: str, fn=None) -> None:
    if fn is None or _listeners.get(key) is fn:
        _listeners.pop(key, None)


def _fire(ids, request_id, kind) -> None:
    for fn in list(_listeners.values()):
        try:
            fn(ids, request_id, kind)
        except Exception:
            import logging
            logging.getLogger("warmroute.notify").exception("notification listener failed")


def admins(tx) -> list[str]:
    return [r["id"] for r in tx.all("SELECT id FROM users WHERE role = 'admin' AND status = 'active'")]


def operator_of(tx, shelter_id: str | None) -> str | None:
    if not shelter_id:
        return None
    r = tx.one("SELECT id FROM users WHERE role = 'operator' AND shelter_id = ? AND status = 'active'", (shelter_id,))
    return r["id"] if r else None


def notify(tx, user_ids, request_id: str | None, kind: str, title: str, body: str) -> None:
    """Store one notification per user and push it once the transaction commits."""
    ids = [u for u in dict.fromkeys(user_ids) if u]
    at = util.iso()
    for u in ids:
        cur = tx.q("""INSERT INTO notifications(user_id, request_id, kind, title, body, created_at)
                      VALUES (?,?,?,?,?,?)""", (u, request_id, kind, title, body, at))
        note = {"id": cur.lastrowid, "requestId": request_id, "kind": kind, "title": title, "body": body,
                "createdAt": at, "readAt": None}
        tx.after(lambda u=u, note=note: hub.publish([u], {"type": "notification", "notification": note}))
    if ids and _listeners:
        tx.after(lambda: _fire(ids, request_id, kind))


def request_changed(tx, user_ids, request_id: str, version: int) -> None:
    ids = [u for u in dict.fromkeys(user_ids) if u]
    tx.after(lambda: hub.publish(ids, {"type": "request", "id": request_id, "version": version}))


def broadcast(event: dict, tx=None) -> None:
    """Send to every connected user (used for 'shelter data refreshed')."""
    def go():
        with hub._lock:
            users = list(hub._subs)
        hub.publish(users, event)
    if tx is not None:
        tx.after(go)
    else:
        go()
