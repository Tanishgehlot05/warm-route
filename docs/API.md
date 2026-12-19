# API

JSON over HTTPS. Browsers authenticate with the `wr_session` cookie set by sign-in. Every non-GET request must send `X-Requested-With: WarmRoute`.

Errors look like `{"error": "code", "message": "Human readable"}` with an HTTP status: 400 invalid input, 401 signed out, 403 not allowed, 404 not found, 409 state changed or conflict, 413 too large, 415 wrong photo type, 429 too many sign-in attempts.

## Public

| Method | Path | Notes |
|---|---|---|
| GET | `/api/config` | routing provider (`routing.provider`, its `label` and the chain of `providers`) and availability, transport radius, photo limit, map tiles, `aws{enabled, spokenAlerts, texts}`, `demoMode`, and `demoUrl` (where "Try the demo" links point: `DEMO_URL`, else `/demo` in demo mode, else null) |
| GET | `/api/health` | liveness |
| GET | `/api/status` | for the outside health check: `{ok, version, routing, dusibAgeMinutes, stale, environment}`; no personal data |
| GET | `/api/public/summary` | data freshness and counts (no personal data), and `lastNight{night, shelters, beds, people, emptyBeds, overCapacity}` from the newest DUSIB count, or null while the data is stale |
| GET | `/api/shelters` | all active shelters with availability and whether they have an operator |

## Accounts

Roles: `volunteer` = helper account (anyone who reports people; with `transportOptIn` true they also give rides; the value is kept from an older name to avoid a table rebuild), `operator` = shelter operator (one shelter), `admin` = DUSIB administrator. User-facing text always says "helper".

| Method | Path | Role | Body |
|---|---|---|---|
| POST | `/api/auth/register` | public | `name, phone, password, transportOptIn?, vehicle?`: creates a helper account (role `volunteer`). `transportOptIn` (offer rides) is optional and off by default. |
| POST | `/api/auth/login` | public | `phone, password`. Never changes `transportOptIn`. A number with a waiting operator request gets `403 operator_pending` (or `operator_rejected` with the reason). |
| POST | `/api/auth/operator-apply` | public | `shelterId, name, phone, password, designation?, note?`: ask to become a shelter's operator. Grants nothing until a administrator approves. At most 8 per address in 15 minutes. |
| POST | `/api/auth/logout` | any | |
| GET / POST | `/api/setup/{token}` | public | invite info / `password` (plus `name, phone` for the first administrator) |
| GET / PATCH | `/api/me` | any | `name?, vehicle?, transportOptIn?, baseLocation?{lat,lng}, smsOptIn?` (`smsOptIn`: texts for urgent requests; not for administrators) |
| POST | `/api/me/password` | any | `current, new` |
| POST | `/api/me/location` | volunteer (helper) | `lat, lng, accuracy?` (opted-in helpers only) |

## Rescues

| Method | Path | Role | Body / notes |
|---|---|---|---|
| POST | `/api/uploads` | volunteer (helper) | raw JPEG, PNG or WebP bytes → `{photoId, noPersonSeen?}`. With Rekognition on, explicit or violent images are refused (`422`); `noPersonSeen: true` means the app should ask before sending. `503 photo_store_unavailable` if S3 cannot store it. |
| POST | `/api/requests` | volunteer (helper) | `pickup{lat,lng,accuracy?,at?,source: gps \| gps-adjusted \| manual}, party{men,women,children,special?}, notes?, transport?: self \| help, photoId?, photoConsent?` |
| GET | `/api/requests?scope=` | any | `mine` (reported or driven), `reports` (reported), `trips` (driven), `offers` (helpers who offered rides, administrators: rides needed nearby; never the reporter's own request), `shelter` (operators), `all` (administrators) |
| GET | `/api/requests/{id}` | involved | full, offer or past view depending on the viewer |
| GET | `/api/requests/{id}/photo` | handlers | the reporting helper, assigned driver, current operator, administrators; `410` once deleted |
| GET | `/api/requests/{id}/alert-audio?lang=hi\|en` | the operator being asked, or a notified helper while a ride is needed | MP3 of the spoken alert (Amazon Polly). Fixed text: group size, nearest shelter area, distance; never names, notes or coordinates. `503 audio_unavailable` when Polly is off or fails; the app then beeps. |
| POST | `/api/requests/{id}/decision` | operator | `decision: accept \| reject, reason?: no_beds \| temporarily_unavailable \| other, note?` |
| POST | `/api/requests/{id}/withdraw` | operator | `reason, note?`; withdraw an acceptance, which reroutes |
| POST | `/api/requests/{id}/transport` | creator | `mode: self \| help` |
| POST | `/api/requests/{id}/transport/rebroadcast` | creator | `radiusKm` (0.5–15) |
| POST | `/api/requests/{id}/transport/claim` | notified helper | first claim wins; later ones get `409 already_assigned` |
| POST | `/api/requests/{id}/transport/release` | driver | before the trip starts |
| POST | `/api/requests/{id}/start` | driver | |
| GET | `/api/requests/{id}/directions?mode=bike\|car\|bus\|walk&lat=&lng=&to=pickup\|shelter` | driver | turn-by-turn route from `lat,lng` (or the driver's last known point): `distanceM, durationS, path, steps[{text, maneuver, distanceM, at, startIndex, transit?}], provider, estimate, googleMapsUrl`. By default to the pickup before the trip starts, then to the shelter. |
| POST | `/api/requests/{id}/location` | driver | `lat, lng, accuracy?, at?`; `409 tracking_stopped` once finished |
| POST | `/api/requests/{id}/reroute` | driver | recompute the route from the latest position |
| POST | `/api/requests/{id}/arrived` | driver | only at an accepted shelter |
| POST | `/api/requests/{id}/complete` | operator or administrator | handover confirmed |
| POST | `/api/requests/{id}/cancel` | creator or administrator | `reason: person_declined \| person_left \| duplicate \| other, note?` |
| POST | `/api/requests/{id}/retry` | administrator | escalated only; `shelterId?` (never one that declined) |

## Operator and administrator

| Method | Path | Role |
|---|---|---|
| GET | `/api/operator/shelter` | operator: own shelter, availability, last 7 nights |
| GET | `/api/admin/users?role=` | administrator |
| POST | `/api/admin/operators` | administrator: `shelterId, name, phone` → invite link |
| POST | `/api/admin/admins` | administrator: `name, phone` → invite link |
| GET | `/api/admin/operator-applications?status=pending\|approved\|rejected\|all` | administrator: operator access requests |
| POST | `/api/admin/operator-applications/{id}/approve` | administrator: creates the operator account, bound to the shelter |
| POST | `/api/admin/operator-applications/{id}/reject` | administrator: `note?` (shown to the applicant at sign-in) |
| POST | `/api/admin/users/{id}/reassign` | administrator: `shelterId` |
| POST | `/api/admin/users/{id}/status` | administrator: `status: active \| suspended` |
| POST | `/api/admin/users/{id}/invite` | administrator: new one-time link |
| PATCH | `/api/admin/shelters/{id}` | administrator: `lat, lng` and/or `active` |
| GET | `/api/admin/source` | administrator: DUSIB status and recent reads |
| POST | `/api/admin/source/refresh` | administrator: read the report now |
| GET | `/api/admin/audit` | administrator: last 200 events |

## Live updates

| Method | Path | Notes |
|---|---|---|
| GET | `/api/stream` | Server-Sent Events, signed in. Event data: `{"type":"notification", "notification":{…}}`, `{"type":"request","id","version"}` (refetch it), `{"type":"shelters"}` (availability changed). Keep-alive every 20 s. |
| GET | `/api/notifications?after=` | catch up after being offline |
| POST | `/api/notifications/read` | mark all read |
| POST | `/api/notifications/clear` | delete all of your own notifications; returns `{cleared}` |
| POST | `/api/me/clear-history` | hide finished (handed over or cancelled) rescues from your own lists; rescues in progress stay, nothing is deleted for anyone else; returns `{cleared}` |

## Demo mode only (`DEMO_MODE=true`)

These return 404 unless demo mode is on.

| Method | Path | Body | Returns |
|---|---|---|---|
| POST | `/api/demo/session` | `{"who": "helper1" \| "helper2" \| "operator" \| "operator:<NS code>"}` (anything else, including the old `helper` and `volunteer`, is `400 bad_role`) | `{"token", "userId"}`. A frame sends the token as `X-WarmRoute-Session` (or `?session=` on `/api/stream`). Plain `operator` means the shelter being asked now. |
| POST | `/api/demo/reset` | `{}` | deletes every rescue, notification and photo; keeps the accounts and shelter data |
| GET | `/api/demo/state` | | small, polled by the demo page and frames: `epoch` (goes up on every reset), the pickup, Helper 2's start (`helper2Base`), the shelter being asked, the replayed night and the number of demo operators. No phones or passwords. |
| GET | `/api/demo/cast` | | who is in the story, for the intro (below), and `aws{enabled, features}` |
| GET | `/api/demo/aws-activity` | | the AWS strip: `{enabled, region, reason, fake, calls[{time, service, operation, ms, ok, error, note}]}`, newest first, at most 8. Error codes only, never request contents. |

`GET /api/demo/cast`:

```json
{"replayNight": "2026-12-17", "transportRadiusKm": 3.0,
 "helper1": {"name": "Asha", "place": "Kashmere Gate ISBT, outside gate 2", "lat": 28.6676, "lng": 77.2283},
 "helper2": {"name": "Rahul", "vehicle": "E-rickshaw", "place": "near Tis Hazari", "lat": 28.6585, "lng": 77.224,
               "distanceFromPickupM": 1095},
 "operators": [{"name": "Meena Sharma", "shelterId": "023", "shelterName": "759/1 Chabi Ganj Community center",
                "distanceM": 305, "reportedFree": 269, "freeStatus": "known"}]}
```

`operators` lists every demo operator, nearest to the pickup first (`distanceM` is a straight line). `reportedFree` is the shelter's capacity minus DUSIB's count for the replayed night; it is `null`, never 0, when `freeStatus` is `not_reported` (no count for that shelter) or `unverified` (the report is stale). It can be negative when a shelter was over capacity. Names and places only: no phone numbers or passwords.

`GET /api/config` also carries `demo` (the same as `/api/demo/state`) when demo mode is on, and `source.replay` is true in shelter data.

Pages in demo mode: `/` is a gateway (`start.html`) with "Enter WarmRoute" (`/home`, the landing page) and "Try demo without login" (`/demo`). `/demo` shows an intro built from `/api/demo/cast`; its three app frames get a `src` only on "Start the demo", and "Reset demo" (`POST /api/demo/reset`) unloads them and shows the intro again. With demo mode off, `/` is the landing page and `/demo`, `/start.html` and `/api/demo/*` return 404. `/home` serves the landing page in both modes.
