# API

JSON over HTTPS. Browsers authenticate with the `wr_session` cookie set by sign-in. Every non-GET request must send `X-Requested-With: WarmRoute`.

Errors look like `{"error": "code", "message": "Human readable"}` with an HTTP status: 400 invalid input, 401 signed out, 403 not allowed, 404 not found, 409 state changed or conflict, 413 too large, 415 wrong photo type, 429 too many sign-in attempts.

## Public

| Method | Path | Notes |
|---|---|---|
| GET | `/api/config` | routing provider and availability, transport radius, photo limit, map tiles |
| GET | `/api/health` | liveness |
| GET | `/api/public/summary` | data freshness and counts (no personal data) |
| GET | `/api/shelters` | all active shelters with availability and whether they have an operator |

## Accounts

| Method | Path | Role | Body |
|---|---|---|---|
| POST | `/api/auth/register` | public | `name, phone, password, transportOptIn?, vehicle?` |
| POST | `/api/auth/login` | public | `phone, password`. A number with a waiting operator request gets `403 operator_pending` (or `operator_rejected` with the reason). |
| POST | `/api/auth/operator-apply` | public | `shelterId, name, phone, password, designation?, note?`: ask to become a shelter's operator. Grants nothing until a coordinator approves. At most 8 per address in 15 minutes. |
| POST | `/api/auth/logout` | any | |
| GET / POST | `/api/setup/{token}` | public | invite info / `password` (plus `name, phone` for the first coordinator) |
| GET / PATCH | `/api/me` | any | `name?, vehicle?, transportOptIn?, baseLocation?{lat,lng}` |
| POST | `/api/me/password` | any | `current, new` |
| POST | `/api/me/location` | volunteer | `lat, lng, accuracy?` (opted-in helpers only) |

## Rescues

| Method | Path | Role | Body / notes |
|---|---|---|---|
| POST | `/api/uploads` | volunteer | raw JPEG, PNG or WebP bytes → `{photoId}` |
| POST | `/api/requests` | volunteer | `pickup{lat,lng,accuracy?,at?,source: gps \| gps-adjusted \| manual}, party{men,women,children,special?}, notes?, transport?: self \| help, photoId?, photoConsent?` |
| GET | `/api/requests?scope=` | any | `mine`, `offers` (helpers), `shelter` (operators), `all` (coordinators) |
| GET | `/api/requests/{id}` | involved | full, offer or past view depending on the viewer |
| GET | `/api/requests/{id}/photo` | handlers | volunteer, assigned driver, current operator, coordinators |
| POST | `/api/requests/{id}/decision` | operator | `decision: accept \| reject, reason?: no_beds \| temporarily_unavailable \| other, note?` |
| POST | `/api/requests/{id}/withdraw` | operator | `reason, note?`; withdraw an acceptance, which reroutes |
| POST | `/api/requests/{id}/transport` | creator | `mode: self \| help` |
| POST | `/api/requests/{id}/transport/rebroadcast` | creator | `radiusKm` (0.5–15) |
| POST | `/api/requests/{id}/transport/claim` | notified helper | first claim wins; later ones get `409 already_assigned` |
| POST | `/api/requests/{id}/transport/release` | driver | before the trip starts |
| POST | `/api/requests/{id}/start` | driver | |
| POST | `/api/requests/{id}/location` | driver | `lat, lng, accuracy?, at?`; `409 tracking_stopped` once finished |
| POST | `/api/requests/{id}/reroute` | driver | recompute the route from the latest position |
| POST | `/api/requests/{id}/arrived` | driver | only at an accepted shelter |
| POST | `/api/requests/{id}/complete` | operator or coordinator | handover confirmed |
| POST | `/api/requests/{id}/cancel` | creator or coordinator | `reason: person_declined \| person_left \| duplicate \| other, note?` |
| POST | `/api/requests/{id}/retry` | coordinator | escalated only; `shelterId?` (never one that declined) |

## Operator and coordinator

| Method | Path | Role |
|---|---|---|
| GET | `/api/operator/shelter` | operator: own shelter, availability, last 7 nights |
| GET | `/api/admin/users?role=` | coordinator |
| POST | `/api/admin/operators` | coordinator: `shelterId, name, phone` → invite link |
| POST | `/api/admin/admins` | coordinator: `name, phone` → invite link |
| GET | `/api/admin/operator-applications?status=pending\|approved\|rejected\|all` | coordinator: operator access requests |
| POST | `/api/admin/operator-applications/{id}/approve` | coordinator: creates the operator account, bound to the shelter |
| POST | `/api/admin/operator-applications/{id}/reject` | coordinator: `note?` (shown to the applicant at sign-in) |
| POST | `/api/admin/users/{id}/reassign` | coordinator: `shelterId` |
| POST | `/api/admin/users/{id}/status` | coordinator: `status: active \| suspended` |
| POST | `/api/admin/users/{id}/invite` | coordinator: new one-time link |
| PATCH | `/api/admin/shelters/{id}` | coordinator: `lat, lng` and/or `active` |
| GET | `/api/admin/source` | coordinator: DUSIB status and recent reads |
| POST | `/api/admin/source/refresh` | coordinator: read the report now |
| GET | `/api/admin/audit` | coordinator: last 200 events |

## Live updates

| Method | Path | Notes |
|---|---|---|
| GET | `/api/stream` | Server-Sent Events, signed in. Event data: `{"type":"notification", "notification":{…}}`, `{"type":"request","id","version"}` (refetch it), `{"type":"shelters"}` (availability changed). Keep-alive every 20 s. |
| GET | `/api/notifications?after=` | catch up after being offline |
| POST | `/api/notifications/read` | mark all read |
