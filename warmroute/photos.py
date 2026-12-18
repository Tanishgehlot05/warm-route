"""Optional photo of the person, kept private.

- Accepted: JPEG, PNG, WebP, checked by their first bytes (not by the file name).
- The browser shrinks and re-encodes the photo before upload, which also drops
  EXIF metadata such as the camera's GPS tag.
- Stored outside the web root under DATA_DIR/photos with a random name.
- Served only through /api/requests/{id}/photo to people involved in that request.
- Never included in notifications. Deleted after PHOTO_RETENTION_DAYS once the
  request is closed, and within an hour if it was never attached to a request.
"""
from __future__ import annotations

import hashlib
import os
from datetime import timedelta

from . import util
from .errors import ApiError

TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


def sniff(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class PhotoStore:
    def __init__(self, directory: str, max_bytes: int):
        self.dir, self.max_bytes = directory, max_bytes
        os.makedirs(directory, exist_ok=True)

    def path(self, photo_id: str) -> str:
        if not photo_id.replace("_", "").isalnum():
            raise ApiError(400, "bad_photo", "Bad photo id.")
        return os.path.join(self.dir, photo_id)

    def save(self, tx, owner_id: str, data: bytes, declared: str | None) -> dict:
        if not data:
            raise ApiError(400, "bad_photo", "The photo is empty.")
        if len(data) > self.max_bytes:
            raise ApiError(413, "photo_too_large",
                           f"The photo is larger than {self.max_bytes // (1024 * 1024)} MB. Try again; the app shrinks photos before sending.")
        ctype = sniff(data)
        if ctype is None:
            raise ApiError(415, "bad_photo_type", "Only JPG, PNG or WebP photos are accepted.")
        if declared and declared.split(";")[0].strip() not in TYPES:
            raise ApiError(415, "bad_photo_type", "Only JPG, PNG or WebP photos are accepted.")
        pid = util.new_id("ph")
        tmp = self.path(pid) + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, self.path(pid))
        tx.q("INSERT INTO photos(id, owner_id, content_type, size, sha256, created_at) VALUES (?,?,?,?,?,?)",
             (pid, owner_id, ctype, len(data), hashlib.sha256(data).hexdigest(), util.iso()))
        return {"photoId": pid, "contentType": ctype, "size": len(data)}

    def read(self, photo_id: str) -> bytes:
        with open(self.path(photo_id), "rb") as f:
            return f.read()

    def delete_file(self, photo_id: str) -> None:
        try:
            os.remove(self.path(photo_id))
        except FileNotFoundError:
            pass

    def cleanup(self, db, retention_days: int, unclaimed_minutes: int) -> int:
        now = util.now()
        cut_unclaimed = util.iso(now - timedelta(minutes=unclaimed_minutes))
        cut_closed = util.iso(now - timedelta(days=retention_days))
        with db.tx() as tx:
            rows = tx.all("""SELECT p.id FROM photos p LEFT JOIN requests r ON r.id = p.request_id
                             WHERE p.deleted_at IS NULL AND (
                               (p.request_id IS NULL AND p.created_at < ?) OR
                               (r.closed_at IS NOT NULL AND r.closed_at < ?))""", (cut_unclaimed, cut_closed))
            for r in rows:
                self.delete_file(r["id"])
                tx.q("UPDATE photos SET deleted_at = ? WHERE id = ?", (util.iso(now), r["id"]))
        return len(rows)
