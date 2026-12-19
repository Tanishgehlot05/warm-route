# Architecture

## Modules (`warmroute/`)

| Module | Responsibility |
|---|---|
| `config.py` | Settings from environment variables or `.env` |
| `db.py` | SQLite schema, `BEGIN IMMEDIATE` transactions with after-commit hooks, WAL mode |
| `auth.py` | PBKDF2-SHA256 passwords, hashed session tokens, invite links, login rate limiting |
| `accounts.py` | Helper sign-up (role `volunteer` = helper account), operator and administrator invitations, reassignment, suspension, audit |
| `dusib.py` | Reads and parses the DUSIB occupancy report; records failures |
| `availability.py` | Reported vs committed beds; staleness rules |
| `eligibility.py` | Which shelters fit a group (general, women, family, children, special needs) |
| `routing.py` | A chain of road routers: Amazon Location Service (`CalculateRouteMatrix`, `CalculateRoutes`), then Google Routes (`computeRouteMatrix`, `computeRoutes`), then straight line. Records which one answered. |
| `directions.py` | Turn-by-turn directions: Amazon Location, Google, OSRM (routing.openstreetmap.de), labelled estimate |
| `workflow.py` | The rescue state machine |
| `views.py` | What each viewer may see of a request, and which actions they may take |
| `notify.py` | Stored notifications and the live Server-Sent Events hub |
| `photos.py` | Validated photo storage on disk or in S3, Rekognition check, retention cleanup |
| `awsx.py` | The only module that imports boto3 (lazily): clients with 3 s / 5 s timeouts and one retry, the ring of the last 100 AWS calls for the demo strip, hourly demo budgets, a background worker, Parameter Store at start |
| `alerts.py` | Operations email through SNS (escalation, stale data, routing fallback), opt-in SMS with rate limits and DLT IDs |
| `speech.py` | Spoken alerts: fixed Hindi and English sentences, Polly with a memory and S3 cache |
| `metrics.py` | CloudWatch metrics (Embedded Metric Format, or PutMetricData once a minute) and JSON logs with phone numbers and coordinates masked |
| `api.py` | HTTP routes, roles, CSRF check |
| `server.py` | HTTP server, static files, security headers, event stream |
| `app.py` | Wiring and background jobs (report refresh every 30 min, timeouts and cleanup every 5 s) |

## State model

A request has three independent parts of state. The workflow validates every transition, and the displayed status is derived from them by `derive_status`, so the two can never disagree.

```
phase            OPEN ──start──▶ IN_TRANSIT ──arrive──▶ ARRIVED ──operator confirms──▶ COMPLETED
                   └───────────────cancel────────────────┘                               (or CANCELLED)

shelter_state    SEARCHING ──ask──▶ PENDING ──accept──▶ ACCEPTED
                     ▲                 │ reject / timeout        │ withdraw
                     └─────────────────┴─────────────────────────┘   (shelter added to `excluded`)
                 SEARCHING with no candidate left ──▶ EXHAUSTED (escalated; administrator can widen or pick)

transport_state  UNDECIDED ──▶ SELF
                 UNDECIDED / SELF ──help──▶ REQUIRED ──first claim──▶ ASSIGNED ──release──▶ REQUIRED
```

| Displayed status | Condition |
|---|---|
| REQUEST_CREATED | searching, nothing excluded yet |
| OPERATOR_PENDING | a shelter is being asked, transport not arranged |
| SHELTER_PENDING | a shelter is being asked, transport arranged |
| TRANSPORT_REQUIRED | a driver is being looked for |
| TRANSPORT_ASSIGNED | bed confirmed and a helper is driving |
| SHELTER_ACCEPTED | bed confirmed, a helper driving, trip not started |
| IN_TRANSIT | moving to a confirmed shelter |
| REROUTING | at least one shelter declined and another is being asked |
| ARRIVED / COMPLETED / CANCELLED | phase |
| ESCALATED | no shelter left to ask |

Rules worth knowing:

- A rejection excludes that shelter for this request only. It is never asked again for that request, including by a administrator.
- The search origin is the driver's latest GPS position when the trip is under way, otherwise the pickup point.
- Arrival is only possible at a shelter that has accepted. The trip may start before acceptance, with a warning; a later decline reroutes from the driver's position.
- The request closes (COMPLETED) only when the operator or a administrator confirms the handover. Location updates are refused once the request has arrived, completed or been cancelled.

## Choosing a shelter

1. Candidates: active shelters with a map location and an active operator, not excluded, and not ruled out by the group's needs.
2. Availability: shelters reported full, or whose estimated free beds can't fit the group, are skipped. When the data is stale, every shelter counts as "unknown" and none is skipped for availability.
3. Tiers: available and fits, available with unknown fit, unknown availability and fits, then unknown and unknown. Only the best non-empty tier is used.
4. Within 15 km in a straight line, the nearest 10 by straight line go to the route matrix (Amazon Location, or Google). They are sorted by driving time.
5. The first one whose bed hold succeeds is asked. If routing fails, straight-line order is used and the reason is stored and shown.

## Concurrency and consistency

- Every change runs in a `BEGIN IMMEDIATE` transaction and updates the request with `WHERE version = ?`. A stale write fails with HTTP 409 rather than overwriting.
- Bed holds are a conditional increment on `shelter_nights` (`pending + admitted + n <= reportedFree`), so two requests cannot both take the last beds.
- Transport claims run inside one transaction: the first claim sets ASSIGNED, and every later claim gets `409 already_assigned`.
- Notifications are inserted in the same transaction as the change they describe and are pushed only after commit. Browsers refetch through the API, so each viewer sees exactly what their role allows, and everyone sees the same state.

## Database schema

SQLite, schema version 2 (`meta.schema_version`). It is created automatically at first start (`CREATE TABLE IF NOT EXISTS`); a version 1 database is upgraded in place (version 2 adds `users.sms_opt_in`). Tables:

| Table | Purpose |
|---|---|
| `users` | helpers (role `volunteer`), operators (`shelter_id` UNIQUE: one operator per shelter), administrators; ride and text opt-ins, locations |
| `sessions` | SHA-256 hashes of session tokens, with expiry |
| `invites` | one-time setup and reset links (hashed) |
| `shelters` | DUSIB shelter facts and map location; never occupancy |
| `shelter_reports` | DUSIB day and night counts per shelter per night |
| `source_status` | last read, last error, newest night, consecutive failures |
| `shelter_nights` | WarmRoute's own holds (`pending`) and admissions per shelter per night |
| `requests` | one rescue: state, party, pickup, photo link, current destination, excluded shelters, tracker, route |
| `attempts` | every shelter asked: origin, distance, routing used, availability at the time, decision, reason |
| `transport_offers` | which helpers were notified, and the outcome |
| `photos` | photo metadata (files live in `DATA_DIR/photos`, or under `photos/` in the S3 photo bucket) |
| `events` | audit trail for requests and accounts |
| `notifications` | per-user notifications |

## Security

- Passwords: PBKDF2-SHA256 with 260,000 iterations and a per-user salt. Session and invite tokens are stored only as hashes.
- Cookie: `HttpOnly`, `SameSite=Lax`, and `Secure` under HTTPS. State-changing requests must send `X-Requested-With: WarmRoute`.
- Headers: strict Content-Security-Policy with no inline scripts, `nosniff`, `frame-ancestors 'none'`, and a Permissions-Policy limiting geolocation and camera to the site.
- Photos: type checked by magic bytes (JPEG, PNG, WebP), size-limited, re-encoded on the phone (which strips EXIF GPS), served with `Cache-Control: private, no-store` only to the reporting helper, assigned driver, current operator and administrators.
- Login: at most 8 failures per number and per IP every 15 minutes.
- AWS: the instance role allows only the calls the app makes (`docs/aws/instance-role-policy.json`). Only coordinates go to routing services, the photo to Rekognition and S3, a fixed sentence to Polly, and an opted-in person's phone number to SNS. A failed AWS call is logged by its error code only and never stops a rescue.
