"""Optional photo of the person, kept private.

- Accepted: JPEG, PNG, WebP, checked by their first bytes (not by the file name).
- The browser shrinks and re-encodes the photo before upload, which also drops
  EXIF metadata such as the camera's GPS tag.
- Stored outside the web root under DATA_DIR/photos with a random name, or with
  PHOTO_STORE=s3 in a private, encrypted S3 bucket (PHOTO_BUCKET) under photos/.
  Either way the app serves the photo itself with the same access rules; there are
  no public or presigned links. A bucket lifecycle rule deletes objects after 8 days
  as a backstop to the app's own cleanup.
- With REKOGNITION_ENABLED, Amazon Rekognition checks the bytes once at upload:
  explicit or violent images are refused, and when no person is seen the helper is
  asked to confirm. The labels are never stored. If Rekognition fails, the upload
  goes ahead as it would without it.
- Served only through /api/requests/{id}/photo to people involved in that request.
- Never included in notifications. Deleted after PHOTO_RETENTION_DAYS once the
  request is closed, and within an hour if it was never attached to a request.
"""
from __future__ import annotations

import hashlib
import logging
import os
from datetime import timedelta

from . import awsx, util
from .errors import ApiError

log = logging.getLogger("warmroute.photos")

TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


def sniff(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


# Rekognition moderation: top-level categories (both taxonomy versions) that are refused.
# "Visually Disturbing" is not refused: a person in need may look unwell or hurt.
BLOCKED_MODERATION = {"Explicit", "Explicit Nudity", "Violence", "Graphic Violence", "Graphic Violence Or Gore"}
MODERATION_MIN_CONFIDENCE = 80
PERSON_MIN_CONFIDENCE = 70


def _check_id(photo_id: str) -> str:
    if not photo_id or not photo_id.replace("_", "").isalnum():
        raise ApiError(400, "bad_photo", "Bad photo id.")
    return photo_id


class LocalBlobs:
    name = "local"

    def __init__(self, directory: str):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)

    def path(self, photo_id: str) -> str:
        return os.path.join(self.dir, _check_id(photo_id))

    def put(self, photo_id: str, data: bytes, ctype: str) -> None:
        tmp = self.path(photo_id) + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, self.path(photo_id))

    def get(self, photo_id: str) -> bytes:
        with open(self.path(photo_id), "rb") as f:
            return f.read()

    def delete(self, photo_id: str) -> None:
        try:
            os.remove(self.path(photo_id))
        except FileNotFoundError:
            pass


class S3Blobs:
    """Private S3 objects under photos/ (demo/photos/ for the demo). Server-side encryption is requested on every put."""
    name = "s3"

    def __init__(self, bucket: str, prefix: str = "photos/"):
        self.bucket, self.prefix = bucket, prefix

    def key(self, photo_id: str) -> str:
        return self.prefix + _check_id(photo_id)

    def put(self, photo_id: str, data: bytes, ctype: str) -> None:
        try:
            awsx.call("s3", "PutObject", lambda c: c.put_object(
                Bucket=self.bucket, Key=self.key(photo_id), Body=data, ContentType=ctype,
                ServerSideEncryption="AES256", CacheControl="private, no-store"), note="photo stored")
        except awsx.AwsUnavailable:
            raise ApiError(503, "photo_store_unavailable",
                           "The photo could not be saved right now. Send the request without it, or try again.")

    def get(self, photo_id: str) -> bytes:
        try:
            res = awsx.call("s3", "GetObject", lambda c: c.get_object(Bucket=self.bucket, Key=self.key(photo_id)),
                            note="photo read for an allowed viewer")
            return res["Body"].read()
        except awsx.AwsUnavailable as e:
            if e.code in ("NoSuchKey", "404"):
                raise FileNotFoundError(photo_id)
            raise ApiError(503, "photo_store_unavailable", "The photo cannot be loaded right now. Try again shortly.")

    def delete(self, photo_id: str) -> None:
        try:
            awsx.call("s3", "DeleteObject", lambda c: c.delete_object(Bucket=self.bucket, Key=self.key(photo_id)),
                      note="photo deleted (retention)")
        except awsx.AwsUnavailable:
            pass  # the bucket's lifecycle rule removes it after 8 days anyway


def make_blobs(settings, directory: str):
    if getattr(settings, "photo_store", "local") == "s3" and settings.photo_bucket and awsx.enabled():
        # The demo shares the bucket but keeps its photos under its own prefix.
        return S3Blobs(settings.photo_bucket, "demo/photos/" if settings.demo_mode else "photos/")
    return LocalBlobs(directory)


def rekognition_check(data: bytes) -> dict:
    """-> {"checked": bool, "personSeen": bool|None}. Raises ApiError for explicit or violent images.

    Only the image bytes go to Rekognition. Nothing it returns is stored."""
    s = awsx.settings()
    if not s or not s.rekognition_enabled or not awsx.enabled():
        return {"checked": False, "personSeen": None}
    try:
        mod = awsx.call("rekognition", "DetectModerationLabels", lambda c: c.detect_moderation_labels(
            Image={"Bytes": data}, MinConfidence=MODERATION_MIN_CONFIDENCE), note="photo checked for unsafe content")
    except awsx.AwsUnavailable:
        return {"checked": False, "personSeen": None}
    for lab in mod.get("ModerationLabels") or []:
        top = lab.get("ParentName") or lab.get("Name")
        if (lab.get("Name") in BLOCKED_MODERATION or top in BLOCKED_MODERATION) and \
                (lab.get("Confidence") or 0) >= MODERATION_MIN_CONFIDENCE:
            raise ApiError(422, "photo_refused",
                           "This photo can't be sent because it looks explicit or violent. Send the request without a photo.")
    try:
        labels = awsx.call("rekognition", "DetectLabels", lambda c: c.detect_labels(
            Image={"Bytes": data}, MaxLabels=25, MinConfidence=PERSON_MIN_CONFIDENCE), note="looked for a person")
    except awsx.AwsUnavailable:
        return {"checked": True, "personSeen": None}
    seen = any(lab.get("Name") == "Person" and (lab.get("Confidence") or 0) >= PERSON_MIN_CONFIDENCE
               for lab in labels.get("Labels") or [])
    return {"checked": True, "personSeen": seen}


class PhotoStore:
    def __init__(self, directory: str, max_bytes: int, blobs=None):
        self.dir, self.max_bytes = directory, max_bytes
        self.blobs = blobs or LocalBlobs(directory)

    def path(self, photo_id: str) -> str:
        return os.path.join(self.dir, _check_id(photo_id))

    def store(self, data: bytes, declared: str | None) -> dict:
        """Check and store the bytes. Runs outside any database transaction (S3 and Rekognition can be slow)."""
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
        check = rekognition_check(data)
        pid = util.new_id("ph")
        self.blobs.put(pid, data, ctype)
        return {"photoId": pid, "contentType": ctype, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                "noPersonSeen": check["checked"] and check["personSeen"] is False}

    def record(self, tx, owner_id: str, stored: dict) -> dict:
        tx.q("INSERT INTO photos(id, owner_id, content_type, size, sha256, created_at) VALUES (?,?,?,?,?,?)",
             (stored["photoId"], owner_id, stored["contentType"], stored["size"], stored["sha256"], util.iso()))
        out = {"photoId": stored["photoId"], "contentType": stored["contentType"], "size": stored["size"]}
        if stored["noPersonSeen"]:
            out["noPersonSeen"] = True   # the app asks "Send anyway?"; nothing is blocked
        return out

    def save(self, tx, owner_id: str, data: bytes, declared: str | None) -> dict:
        return self.record(tx, owner_id, self.store(data, declared))

    def read(self, photo_id: str) -> bytes:
        return self.blobs.get(photo_id)

    def delete_file(self, photo_id: str) -> None:
        self.blobs.delete(photo_id)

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
