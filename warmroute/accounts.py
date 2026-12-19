"""Account administration: helpers sign up; operators and admins are invited.

Roles: 'volunteer' = helper account (the stored value predates the name "helper"; a helper with
transport_opt_in = 1 also gives rides); 'operator' = shelter operator; 'admin' = DUSIB administrator.

An operator account is bound to exactly one shelter (enforced by a UNIQUE column)
and keeps that shelter until an administrator reassigns it. Every change is
written to the audit log.
"""
from __future__ import annotations

from . import auth, notify, util
from .db import dumps
from .errors import ApiError


def _audit(tx, actor, type_, message, data=None):
    tx.q("INSERT INTO events(request_id, at, actor_id, actor_role, type, message, data) VALUES (NULL,?,?,?,?,?,?)",
         (util.iso(), actor["id"] if actor else None, actor["role"] if actor else "system", type_, message,
          dumps(data) if data else None))


def user_view(u, include_phone=True) -> dict:
    out = {"id": u["id"], "name": u["name"], "role": u["role"], "status": u["status"],
           "shelterId": u["shelter_id"], "transportOptIn": bool(u["transport_opt_in"]), "vehicle": u["vehicle"],
           "baseLocation": {"lat": u["base_lat"], "lng": u["base_lng"]} if u["base_lat"] is not None else None,
           "liveLocationAt": u["live_at"], "createdAt": u["created_at"],
           "smsOptIn": bool(u["sms_opt_in"]) if "sms_opt_in" in u.keys() else False}
    if include_phone:
        out["phone"] = u["phone"]
    return out


def register_helper(tx, settings, body) -> dict:
    """A helper account (role 'volunteer'). transportOptIn: optional, off unless the helper offers rides."""
    name = (body.get("name") or "").strip()
    if not 2 <= len(name) <= 80:
        raise ApiError(400, "bad_name", "Enter your name (2 to 80 characters).")
    phone = auth.normalize_phone(body.get("phone"))
    auth.check_password_strength(body.get("password"))
    if tx.one("SELECT 1 FROM users WHERE phone = ?", (phone,)):
        raise ApiError(409, "phone_taken", "An account with this number already exists. Sign in instead.")
    uid = util.new_id("u")
    now = util.iso()
    tx.q("""INSERT INTO users(id, name, phone, password_hash, role, status, transport_opt_in, vehicle, created_at, updated_at)
            VALUES (?,?,?,?, 'volunteer', 'active', ?, ?, ?, ?)""",
         (uid, name, phone, auth.hash_password(body["password"], settings.pbkdf2_iterations),
          1 if body.get("transportOptIn") else 0, (body.get("vehicle") or "").strip()[:60] or None, now, now))
    _audit(tx, {"id": uid, "role": "volunteer"}, "account_created", f"Helper account created: {name}")
    return tx.one("SELECT * FROM users WHERE id = ?", (uid,))


register_volunteer = register_helper  # older name


def update_profile(tx, user, body) -> None:
    sets, vals = [], []
    if "name" in body:
        name = (body.get("name") or "").strip()
        if not 2 <= len(name) <= 80:
            raise ApiError(400, "bad_name", "Enter your name (2 to 80 characters).")
        sets.append("name = ?"); vals.append(name)
    if "vehicle" in body:
        sets.append("vehicle = ?"); vals.append((body.get("vehicle") or "").strip()[:60] or None)
    if "transportOptIn" in body:
        if user["role"] != "volunteer" and body["transportOptIn"]:
            raise ApiError(400, "not_helper", "Only helper accounts can offer rides.")
        sets.append("transport_opt_in = ?"); vals.append(1 if body["transportOptIn"] else 0)
        if not body["transportOptIn"]:
            sets += ["live_lat = NULL", "live_lng = NULL", "live_accuracy = NULL", "live_at = NULL"]
    if "smsOptIn" in body:
        if user["role"] == "admin" and body["smsOptIn"]:
            raise ApiError(400, "not_for_admins", "Texts are for helpers who give rides and shelter operators.")
        sets.append("sms_opt_in = ?"); vals.append(1 if body["smsOptIn"] else 0)
    if "baseLocation" in body:
        b = body["baseLocation"]
        if b is None:
            sets += ["base_lat = NULL", "base_lng = NULL"]
        else:
            if not isinstance(b, dict) or not util.valid_latlng(b.get("lat"), b.get("lng")):
                raise ApiError(400, "bad_location", "Base location needs lat and lng.")
            sets += ["base_lat = ?", "base_lng = ?"]; vals += [round(float(b["lat"]), 5), round(float(b["lng"]), 5)]
    if not sets:
        return
    tx.q(f"UPDATE users SET {', '.join(sets)}, updated_at = ? WHERE id = ?", (*vals, util.iso(), user["id"]))


def set_live_location(tx, user, body) -> dict:
    if not user["transport_opt_in"]:
        return {"stored": False, "reason": "Turn on 'I can help with transport' to share your location."}
    if not util.valid_latlng(body.get("lat"), body.get("lng")):
        raise ApiError(400, "bad_location", "lat and lng are required.")
    tx.q("UPDATE users SET live_lat = ?, live_lng = ?, live_accuracy = ?, live_at = ? WHERE id = ?",
         (round(float(body["lat"]), 5), round(float(body["lng"]), 5), body.get("accuracy"), util.iso(), user["id"]))
    return {"stored": True}


def invite_link(settings, token: str, base_url: str) -> str:
    return f"{(settings.public_url or base_url).rstrip('/')}/app#/setup/{token}"


def create_operator(tx, settings, admin, body, base_url: str) -> dict:
    sid = (body.get("shelterId") or "").strip()
    name = (body.get("name") or "").strip()
    sh = tx.one("SELECT * FROM shelters WHERE id = ?", (sid,))
    if not sh:
        raise ApiError(404, "no_shelter", "No shelter with that code.")
    if tx.one("SELECT 1 FROM users WHERE shelter_id = ?", (sid,)):
        raise ApiError(409, "shelter_has_operator",
                       "This shelter already has an operator. Reassign or suspend that account first.")
    if not 2 <= len(name) <= 80:
        raise ApiError(400, "bad_name", "Enter the operator's name.")
    phone = auth.normalize_phone(body.get("phone"))
    if tx.one("SELECT 1 FROM users WHERE phone = ?", (phone,)):
        raise ApiError(409, "phone_taken", "That number already has an account.")
    uid, now = util.new_id("u"), util.iso()
    tx.q("""INSERT INTO users(id, name, phone, role, status, shelter_id, assigned_by, assigned_at, created_at, updated_at)
            VALUES (?,?,?, 'operator', 'invited', ?, ?, ?, ?, ?)""", (uid, name, phone, sid, admin["id"], now, now, now))
    token = auth.create_invite(tx, uid, "setup", admin["id"], settings.invite_hours)
    _audit(tx, admin, "operator_created", f"Operator {name} assigned to {sh['name']} (NS {sid})",
           {"userId": uid, "shelterId": sid})
    return {"user": user_view(tx.one("SELECT * FROM users WHERE id = ?", (uid,))),
            "inviteLink": invite_link(settings, token, base_url), "inviteExpiresHours": settings.invite_hours}


def create_admin(tx, settings, admin, body, base_url: str) -> dict:
    name = (body.get("name") or "").strip()
    if not 2 <= len(name) <= 80:
        raise ApiError(400, "bad_name", "Enter a name.")
    phone = auth.normalize_phone(body.get("phone"))
    if tx.one("SELECT 1 FROM users WHERE phone = ?", (phone,)):
        raise ApiError(409, "phone_taken", "That number already has an account.")
    uid, now = util.new_id("u"), util.iso()
    tx.q("""INSERT INTO users(id, name, phone, role, status, created_at, updated_at)
            VALUES (?,?,?, 'admin', 'invited', ?, ?)""", (uid, name, phone, now, now))
    token = auth.create_invite(tx, uid, "setup", admin["id"], settings.invite_hours)
    _audit(tx, admin, "admin_created", f"Administrator {name} invited", {"userId": uid})
    return {"user": user_view(tx.one("SELECT * FROM users WHERE id = ?", (uid,))),
            "inviteLink": invite_link(settings, token, base_url), "inviteExpiresHours": settings.invite_hours}


def reassign_operator(tx, admin, uid: str, shelter_id: str) -> None:
    u = tx.one("SELECT * FROM users WHERE id = ? AND role = 'operator'", (uid,))
    if not u:
        raise ApiError(404, "not_found", "No such operator.")
    sh = tx.one("SELECT * FROM shelters WHERE id = ?", (shelter_id,))
    if not sh:
        raise ApiError(404, "no_shelter", "No shelter with that code.")
    other = tx.one("SELECT id FROM users WHERE shelter_id = ? AND id != ?", (shelter_id, uid))
    if other:
        raise ApiError(409, "shelter_has_operator", "That shelter already has an operator.")
    busy = tx.one("""SELECT 1 FROM requests WHERE current_shelter_id = ? AND phase IN ('OPEN','IN_TRANSIT','ARRIVED')""",
                  (u["shelter_id"],))
    if busy:
        raise ApiError(409, "operator_busy", "The current shelter has an active request. Reassign after it is finished.")
    tx.q("UPDATE users SET shelter_id = ?, assigned_by = ?, assigned_at = ?, updated_at = ? WHERE id = ?",
         (shelter_id, admin["id"], util.iso(), util.iso(), uid))
    _audit(tx, admin, "operator_reassigned", f"{u['name']} moved from NS {u['shelter_id']} to NS {shelter_id}",
           {"userId": uid, "from": u["shelter_id"], "to": shelter_id})


def set_status(tx, admin, uid: str, status: str) -> None:
    if status not in ("active", "suspended"):
        raise ApiError(400, "bad_status", "status must be active or suspended.")
    u = tx.one("SELECT * FROM users WHERE id = ?", (uid,))
    if not u:
        raise ApiError(404, "not_found", "No such user.")
    if u["id"] == admin["id"]:
        raise ApiError(400, "self", "You cannot change your own status.")
    if status == "active" and not u["password_hash"]:
        raise ApiError(400, "not_set_up", "This account has not set a password yet; send a new invite link.")
    tx.q("UPDATE users SET status = ?, updated_at = ? WHERE id = ?", (status, util.iso(), uid))
    if status == "suspended":
        auth.end_all_sessions(tx, uid)
    _audit(tx, admin, f"user_{status}", f"{u['name']} ({u['role']}) {status}", {"userId": uid})


def reset_link(tx, settings, admin, uid: str, base_url: str) -> dict:
    u = tx.one("SELECT * FROM users WHERE id = ?", (uid,))
    if not u:
        raise ApiError(404, "not_found", "No such user.")
    token = auth.create_invite(tx, uid, "reset" if u["password_hash"] else "setup", admin["id"], settings.invite_hours)
    _audit(tx, admin, "invite_sent", f"New sign-in link created for {u['name']}", {"userId": uid})
    return {"inviteLink": invite_link(settings, token, base_url), "inviteExpiresHours": settings.invite_hours}


def complete_setup(tx, settings, token: str, body) -> dict:
    inv = auth.find_invite(tx, token)
    auth.check_password_strength(body.get("password"))
    pw = auth.hash_password(body["password"], settings.pbkdf2_iterations)
    now = util.iso()
    if inv["purpose"] == "bootstrap":
        if tx.one("SELECT 1 FROM users WHERE role = 'admin' AND status = 'active'"):
            raise ApiError(409, "already_set_up", "An administrator already exists.")
        name = (body.get("name") or "").strip()
        if not 2 <= len(name) <= 80:
            raise ApiError(400, "bad_name", "Enter your name.")
        phone = auth.normalize_phone(body.get("phone"))
        if tx.one("SELECT 1 FROM users WHERE phone = ?", (phone,)):
            raise ApiError(409, "phone_taken", "That number already has an account.")
        uid = util.new_id("u")
        tx.q("""INSERT INTO users(id, name, phone, password_hash, role, status, created_at, updated_at)
                VALUES (?,?,?,?, 'admin', 'active', ?, ?)""", (uid, name, phone, pw, now, now))
        _audit(tx, {"id": uid, "role": "admin"}, "admin_bootstrap", f"First administrator set up: {name}")
    else:
        uid = inv["user_id"]
        u = tx.one("SELECT * FROM users WHERE id = ?", (uid,))
        if u is None or u["status"] == "suspended":
            raise ApiError(403, "suspended", "This account is suspended.")
        tx.q("UPDATE users SET password_hash = ?, status = 'active', updated_at = ? WHERE id = ?", (pw, now, uid))
        auth.end_all_sessions(tx, uid)
        _audit(tx, {"id": uid, "role": u["role"]}, "password_set", f"{u['name']} set a password")
    tx.q("UPDATE invites SET used_at = ? WHERE token_hash = ?", (now, inv["token_hash"]))
    return tx.one("SELECT * FROM users WHERE id = ?", (uid,))


def ensure_bootstrap(db, settings) -> str | None:
    """If there is no administrator yet, return a one-time setup token (printed to the console)."""
    with db.tx() as tx:
        if tx.one("SELECT 1 FROM users WHERE role = 'admin' AND status = 'active'"):
            return None
        tx.q("UPDATE invites SET used_at = ? WHERE purpose = 'bootstrap' AND used_at IS NULL", (util.iso(),))
        return auth.create_invite(tx, None, "bootstrap", None, 24 * 30)


# ---------------------------------------------------------------- operator access requests
# Shelter staff can ask for an operator account themselves. Nothing is granted until a
# administrator approves: a pending request does not hold the shelter, cannot sign in and
# receives no rescue details. On approval the operator account is created, bound to the
# shelter, with the password the applicant chose.

APPLICATION_STATUS_TEXT = {
    "pending": "Waiting for an administrator",
    "approved": "Approved",
    "rejected": "Not approved",
    "withdrawn": "Withdrawn",
}


def application_view(a, shelter_name: str | None = None) -> dict:
    return {"id": a["id"], "name": a["name"], "phone": a["phone"], "shelterId": a["shelter_id"],
            "shelterName": shelter_name, "designation": a["designation"], "note": a["note"],
            "status": a["status"], "statusText": APPLICATION_STATUS_TEXT.get(a["status"], a["status"]),
            "createdAt": a["created_at"], "decidedAt": a["decided_at"], "decisionNote": a["decision_note"]}


def apply_operator(tx, settings, body) -> dict:
    sid = (body.get("shelterId") or "").strip()
    name = (body.get("name") or "").strip()
    sh = tx.one("SELECT * FROM shelters WHERE id = ? AND active = 1", (sid,))
    if not sh:
        raise ApiError(404, "no_shelter", "Choose your shelter from the list.")
    if not 2 <= len(name) <= 80:
        raise ApiError(400, "bad_name", "Enter your name (2 to 80 characters).")
    phone = auth.normalize_phone(body.get("phone"))
    auth.check_password_strength(body.get("password"))
    if tx.one("SELECT 1 FROM users WHERE phone = ?", (phone,)):
        raise ApiError(409, "phone_taken",
                       "This number already has a WarmRoute account. Sign in, or ask a DUSIB administrator to make it an operator.")
    if tx.one("SELECT 1 FROM operator_applications WHERE phone = ? AND status = 'pending'", (phone,)):
        raise ApiError(409, "already_applied", "A request from this number is already waiting for an administrator.")
    if tx.one("SELECT 1 FROM users WHERE shelter_id = ?", (sid,)):
        raise ApiError(409, "shelter_has_operator",
                       "This shelter already has an operator account. Ask a DUSIB administrator if it should be moved to you.")
    designation = (body.get("designation") or "").strip()[:60] or None
    note = (body.get("note") or "").strip()[:300] or None
    aid, now = util.new_id("oa"), util.iso()
    tx.q("""INSERT INTO operator_applications(id, name, phone, password_hash, shelter_id, designation, note, status, created_at)
            VALUES (?,?,?,?,?,?,?, 'pending', ?)""",
         (aid, name, phone, auth.hash_password(body["password"], settings.pbkdf2_iterations), sid, designation, note, now))
    _audit(tx, None, "operator_applied", f"{name} asked to operate {sh['name']} (NS {sid})",
           {"applicationId": aid, "shelterId": sid})
    notify.notify(tx, notify.admins(tx), None, "operator_application", "Operator access requested",
                  f"{name} asked to be the operator of {sh['name']} (NS {sid}). Check it under Operators.")
    return application_view(tx.one("SELECT * FROM operator_applications WHERE id = ?", (aid,)), sh["name"])


def pending_application_for_login(tx, phone: str, password: str):
    """The newest application for this number whose password matches, if any (for a clear sign-in message)."""
    a = tx.one("SELECT * FROM operator_applications WHERE phone = ? ORDER BY created_at DESC LIMIT 1", (phone,))
    if a and a["status"] in ("pending", "rejected") and auth.verify_password(password, a["password_hash"]):
        return a
    return None


def decide_application(tx, admin, aid: str, approve: bool, note: str | None = None) -> dict:
    a = tx.one("SELECT * FROM operator_applications WHERE id = ?", (aid,))
    if not a:
        raise ApiError(404, "not_found", "No such request.")
    if a["status"] != "pending":
        raise ApiError(409, "already_decided", "This request was already handled.")
    sh = tx.one("SELECT * FROM shelters WHERE id = ?", (a["shelter_id"],))
    now = util.iso()
    note = (note or "").strip()[:300] or None
    uid = None
    if approve:
        if tx.one("SELECT 1 FROM users WHERE shelter_id = ?", (a["shelter_id"],)):
            raise ApiError(409, "shelter_has_operator",
                           "That shelter got an operator in the meantime. Move or suspend that account first, or decline this request.")
        if tx.one("SELECT 1 FROM users WHERE phone = ?", (a["phone"],)):
            raise ApiError(409, "phone_taken", "That number now has another account. Decline this request.")
        uid = util.new_id("u")
        tx.q("""INSERT INTO users(id, name, phone, password_hash, role, status, shelter_id, assigned_by, assigned_at, created_at, updated_at)
                VALUES (?,?,?,?, 'operator', 'active', ?, ?, ?, ?, ?)""",
             (uid, a["name"], a["phone"], a["password_hash"], a["shelter_id"], admin["id"], now, now, now))
    tx.q("""UPDATE operator_applications SET status = ?, decided_by = ?, decided_at = ?, decision_note = ?, user_id = ?
            WHERE id = ?""", ("approved" if approve else "rejected", admin["id"], now, note, uid, aid))
    _audit(tx, admin, "operator_approved" if approve else "operator_application_rejected",
           f"{'Approved' if approve else 'Declined'} {a['name']} as operator of {sh['name']} (NS {a['shelter_id']})",
           {"applicationId": aid, "userId": uid, "shelterId": a["shelter_id"]})
    return application_view(tx.one("SELECT * FROM operator_applications WHERE id = ?", (aid,)), sh["name"])
