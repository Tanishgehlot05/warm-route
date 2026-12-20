# WarmRoute

**Winter night-shelter rescue and transport coordination for Delhi.**

> Built for WeMakeDevs × AWS **Winter Hacks 2026** (Bharat Builds Tour, Event 03), 17–20 Dec 2026.

Every winter, people sleep on Delhi's pavements while beds in the city's night shelters (run by the Delhi Urban Shelter Improvement Board, DUSIB) stay empty a few kilometres away. A passer-by who wants to help has no way to know which shelter has room, whether it will take this person, or how to get them there.

WarmRoute turns that into one flow:

1. A helper pins the person's location (phone GPS, adjustable; manual fallback), adds the group size, an optional photo with consent, and notes.
2. The nearest suitable shelter **by road** is asked. Shelters are ranked by road distance (Amazon Location Service, or Google Routes as a second choice) using bed availability from the official DUSIB occupancy report.
3. That shelter's **operator** accepts or declines with a reason. A decline never ends the rescue: the next shelter is asked at once, measured from where the person is **now**, so it also works during the trip.
4. The helper takes them, or asks for a ride. Only helpers who offered rides inside a 3 km circle hear about it, never the reporter, and without photos or names. The first to accept is assigned atomically.
5. The driver's location is shared during the trip and stops on arrival. The rescue closes when the operator confirms the handover.

Everything updates live for everyone involved (Server-Sent Events, with polling as backup). On AWS, alerts are also spoken in Hindi (Amazon Polly) and, for people who opt in, sent as SMS.

| Public page with live DUSIB data | Operator answering a request |
|---|---|
| ![Landing page](docs/screenshots/landing.png) | ![Operator view](docs/screenshots/operator-request.png) |

| New rescue on a phone | Rerouting after a decline |
|---|---|
| ![New rescue](docs/screenshots/new-rescue-phone.png) | ![Rerouting](docs/screenshots/rerouting-phone.png) |

| Demo intro | Demo with the AWS activity strip (local run with fake AWS clients, so every call is tagged "fake") |
|---|---|
| ![Demo intro](docs/screenshots/demo-intro.png) | ![AWS activity strip](docs/screenshots/demo-aws-strip.png) |

## Contents

- [Run it](#run-it)
- [Configuration](#configuration)
- [Roles and first-time setup](#roles-and-first-time-setup)
- [Demo mode](#demo-mode)
- [AWS](#aws)
- [How the official data is used](#how-the-official-data-is-used)
- [Architecture](#architecture)
- [Testing](#testing)
- [Deployment](#deployment)
- [Limitations](#limitations)
- [AI tools used](#ai-tools-used)
- [Credits and licences](#credits-and-licences)

## Run it

The core app needs **Python 3.10 or newer** and nothing else: no packages, no database server, no build step. The optional AWS features also need boto3:

```bash
pip install -r requirements.txt
```

Without boto3, or with `AWS_ENABLED` unset, the app runs exactly as before and the demo says "AWS not configured on this machine".

- **Windows:** double-click `start.bat`
- **Mac / Linux:** `./start.sh`
- **Any system:** `python run.py --open`

The site opens at http://localhost:8080. On the first start, the console prints a one-time link to create the first DUSIB administrator account.

To reach it from a phone on the same Wi-Fi, use the "On your network" address printed at start. Phones only give GPS to **HTTPS** pages, so for real GPS on a phone either deploy behind HTTPS (see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)) or start with a certificate: `python run.py --cert cert.pem --key key.pem`.

## Configuration

Copy `.env.example` to `.env`. The important settings:

| Variable | Default | Purpose |
|---|---|---|
| `ROUTING_PROVIDER` | `auto` | `auto` tries Amazon Location Service (when AWS is on), then Google, then straight-line distance, and labels which one was used. `aws`, `google` or `none` pick one. |
| `GOOGLE_MAPS_API_KEY` | none | Server-side key for the **Routes API** (road distance, ETA, route line, and turn-by-turn directions by bike, car, bus/metro or on foot). With no routing provider, WarmRoute says road routing is unavailable and orders shelters by straight-line distance, clearly labelled. It never draws a made-up route. |
| `AWS_ENABLED` | `false` | Turns on the AWS features in [AWS](#aws). Each one also has its own switch. |
| `DIRECTIONS_OSM_URL` | `https://routing.openstreetmap.de` | Free turn-by-turn directions (bike, car, walking) when there is no Google key. Bus and metro directions need the Google key; without it the panel shows a labelled straight-line estimate and an "Open in Google Maps" link. Set to `off` to send nothing to this service. |
| `PUBLIC_URL` | none | Public https address, used in invite links and for secure cookies. |
| `DATA_DIR` | `./data` | SQLite database and photos. Back this folder up. |
| `DUSIB_REFRESH_MINUTES` | 30 | How often the official occupancy report is read. |
| `STALE_AFTER_HOURS` | 6 | After this long without a successful read, bed numbers are treated as unknown. |
| `OPERATOR_TIMEOUT_SECONDS` | 300 | If an operator doesn't answer in time, the next shelter is asked. |
| `TRANSPORT_RADIUS_KM` | 3 | Radius for "driver needed" alerts to helpers who offered rides (the reporting helper can widen it per request). |
| `TILE_URL` | OpenStreetMap | Map tiles for the browser. Use your own tile service in production. |
| `DEMO_URL` | none | Where "Try the demo" links point, for example a separate demo server's `https://…/demo`. Without it the link shows only on a server in demo mode and goes to its own `/demo`. |

**Google key setup:** in Google Cloud, enable the *Routes API*, create an API key, restrict it to the Routes API, and add an application restriction for your server's IP address. The key is read only by the server and never reaches browsers. The app uses `computeRouteMatrix` (ranking up to 10 candidate shelters per search) and `computeRoutes` (one route line per destination). Matrix results are cached for 5 minutes.

**If Google refuses the key** (HTTP 403 `PERMISSION_DENIED`, "Permission denied on the service"), the key's project is not allowed to use the Routes API. In Google Cloud: open the project the key belongs to, enable **Routes API** under *APIs & Services → Library*, make sure billing is turned on for the project, and if the key has *API restrictions*, add Routes API to the list. Then restart WarmRoute. Until then the app shows a short, plain message instead of Google's error, stops calling Google for 10 minutes, falls back to free OpenStreetMap directions where it can, and writes the fix to the server log once. Removing `GOOGLE_MAPS_API_KEY` from `.env` also works: directions then come from OpenStreetMap only.

## Roles and first-time setup

| Role | Who | Can |
|---|---|---|
| Helper | anyone, self sign-up with a mobile number | report people who need shelter, follow their rescues, take the person to the shelter themselves or ask for a ride. A helper with a vehicle can also **offer rides** (a switch at sign-up and in Profile): they then get alerts for people within 3 km who need a ride, navigate to the pickup and drive them to the confirmed bed. |
| Shelter operator | one per shelter: shelter staff request access and an administrator approves, or an administrator invites them | see and answer requests for **their shelter only**, watch the driver approach, confirm handover |
| Administrator | DUSIB staff only, not in the public sign-in menus: the quiet **DUSIB staff** link in the landing page footer, or `/app#/login/admin` | approve and invite operators, invite administrators, move or suspend accounts, fix shelter map locations, watch the data feed, act on escalated rescues, read the audit log |

1. Open the one-time setup link from the console and create the first administrator account.
2. Shelter staff open **Sign in → Shelter operator → Request operator access**, pick their shelter and choose a password. An administrator sees the request under **Operators → Access requests** and approves or declines it; once approved, the operator signs in with that number and password. A pending request grants nothing and does not hold the shelter.
   Alternatively, in **Operators**, add an operator for a shelter yourself. Each gets a one-time link (valid 72 h) to set a password. An operator stays bound to that shelter until an administrator moves them; the database enforces one operator per shelter.
3. In **Shelters**, set the map location of any shelter that lacks one (183 of the 369 shelters in the shipped list have coordinates, taken from DUSIB's own shelter pages). Only shelters with a location and an operator receive requests.

The public site offers two sign-ins: **Helper** and **Shelter operator**. Giving rides is a per-helper switch, not a separate account; older links to the volunteer sign-in (`#/login/driver`, `#/register/driver`) open the helper pages. Signing in never changes that switch. There are no built-in demo accounts or demo data unless you switch on demo mode.

In the database and API a helper account has the role value `volunteer` (kept to avoid a table rebuild); it means helper account.

## Demo mode

For judges, testers outside Delhi and screen recordings, one computer can play every role:

```
DEMO_MODE=true python run.py
```

(On Windows: `set DEMO_MODE=true` then `python run.py`, or put `DEMO_MODE=true` in `.env`.) Then open http://localhost:8080/.

In demo mode `/` is a gateway with two buttons: **Enter WarmRoute** opens the normal landing page (now at `/home`; `/index.html` and deep links such as `/app#/login/helper` work as before) and **Try demo without login** opens `/demo`. With demo mode off, `/` is the landing page exactly as before and the gateway does not exist.

`/demo` begins with an intro for viewers: who is in the story (Helper 1, Asha, at the pickup; Helper 2, Rahul, who offered rides with his e-rickshaw, and his distance from it; and how many shelter operators there are), a table of the operators nearest the pickup with each shelter's DUSIB bed count, what is real and what is simulated, and the five steps. Nothing signs in until **Start the demo** (Enter works). Start loads the three phones (Helper 1, Helper 2, Shelter operator) side by side and switches sound on:

1. Helper 1 reports a man at Kashmere Gate ISBT and picks "I can't transport them".
2. The shelter operator and Helper 2 (about 1 km away) are alerted at the same moment.
3. The operator declines; WarmRoute asks the next shelter, and the operator phone becomes that shelter's operator.
4. The operator accepts; Helper 2 claims the ride, starts the trip and presses **Simulate the drive** (only Helper 2's phone has it).
5. Helper 2 arrives and the operator confirms the handover.

Under the phones, the **AWS activity** strip shows each AWS call as it happens (see [AWS](#aws)). On a machine without AWS it says "AWS not configured on this machine" and the demo works the same.

**Reset demo** clears every rescue, notification and photo and the AWS strip, unloads the three phones and returns to the intro, so the next run starts from the same place. A reset from another tab, or reloading the page, also returns to the intro.

**Sound:** each kind of update has its own short tone (a new request for an operator, a ride offer for a helper who offered rides, an accepted shelter or found driver, a reroute after a decline, an arrival or handover). The header has a sound on/off switch and **Test sound**. If a browser still blocks audio in a phone, that phone shows "Tap to enable sound". Outside the demo the app plays the same tones after the person's first tap or key press.

What is real and what is simulated:

- **Real:** the shelters, their map locations and DUSIB's own occupancy count. Demo mode replays a saved copy of the official report (`warmroute/demo_data/dusib_snapshot.html`, read from delhishelterboard.in; it holds no staff names or phone numbers) instead of reading it live, and every screen names the night it is from.
- **Simulated:** the people, their phones' GPS and the drive (a straight line, so the drive works without a routing provider). Every demo phone carries a yellow "Demo" ribbon.
- Demo accounts: Helper 1 (Asha) 9000000101 / `demo-helper-1`, Helper 2 (Rahul, offers rides) 9000000102 / `demo-helper-2`, and an operator with a made-up name for every shelter within 4 km of the pickup (password `demo-operator`). The demo pages never show these numbers or passwords. An operator that does not answer is skipped after 90 seconds.

Never switch demo mode on for a real deployment: it lets anyone sign in as the demo accounts, and `/demo` and `/api/demo/*` exist only while it is on.

## AWS

### Verified local demo

| Tool | What was verified |
| --- | --- |
| Finch | WarmRoute ran in a local container and a simulated rescue reached confirmed handover. |
| AWS SAM CLI | The existing Lambda health-check code reported a healthy local WarmRoute target and flagged an intentional HTTP 404. The target was a separate local Python process. |
| LocalStack | WarmRoute uploaded and read back a synthetic rescue photo using emulated S3; an anonymous read was denied and the stored bytes matched. |

[Run and record the local checks](demo/local-aws/README.md) · [Finch setup and optional live checks](docs/FINCH_SERVICE_TESTS.md)

### Cloud integration

The AWS integrations and CloudFormation template are included. CloudFront account verification blocked the full cloud deployment; the results above do not verify live AWS calls from WarmRoute.

Every AWS feature is optional and does a real job. Each call has a 3-second connect timeout, a 5-second read timeout and at most one retry. If anything is missing or a call fails, the rescue carries on the way it does without AWS, and the screen says so.

| Service | What it does | Main site | Demo | If it fails |
|---|---|---|---|---|
| Amazon Location Service (routes) | road distance and time to each candidate shelter, the route line, turn-by-turn directions by car, scooter or on foot | yes | yes | Google (if a key is set), then straight-line distance, labelled; an email alert after 10 minutes on fallback |
| Amazon S3 | private rescue photos (deleted after 8 days), the raw DUSIB report archive, the spoken-alert cache, database backups every 6 hours | yes | photos and archive replay | photos: the request can be sent without one; archive: the bundled snapshot or the last good data |
| Amazon SNS | email alerts to the team (escalated rescue, DUSIB data stale for 3 hours, routing on fallback for 10 minutes); SMS to operators and ride-giving helpers who opt in | yes | demo texts go to the demo topic or your own numbers only | the in-app alert still arrives; texts are never the only alert |
| Amazon Polly | the new-request and ride-needed alerts spoken in Hindi after the chime | yes | yes, 40 an hour | a beep |
| Amazon Rekognition | blocks explicit or violent photos; asks "Send anyway?" if no person is seen | yes | yes | the photo is accepted |
| Amazon CloudWatch | JSON logs, metrics (rescues, accepts, declines, timeouts, reroutes, escalations, time to accept, DUSIB data age, fallbacks, AWS errors), dashboard, alarms | yes | yes | nothing visible changes |
| AWS Lambda + EventBridge Scheduler | a health check from outside every 5 minutes; email on a change of state | yes | yes | the alarm treats a missing check as down |
| Systems Manager | settings in Parameter Store; Session Manager instead of SSH | yes | yes | the app uses its environment variables |
| EC2, EBS, CloudFront, Data Lifecycle Manager | one instance with two containers, SQLite on its own volume, HTTPS, daily snapshots | yes | yes | |

The demo has an **AWS activity** strip under the phones: the last 8 AWS calls, newest first, with the service, the call, the time it took and whether it worked. **Reset demo** clears it. `/api/demo/aws-activity` exists only in demo mode.

Nothing personal goes to an AWS service beyond what its job needs: coordinates to Location, the photo to Rekognition and S3, a fixed alert sentence to Polly, and the phone number of a person who opted in to SNS. Logs and metrics carry no names, phone numbers or coordinates.

Set-up from an empty AWS account: [docs/AWS_SETUP.md](docs/AWS_SETUP.md). The whole stack is one CloudFormation template, [`infra/template.yaml`](infra/template.yaml). To run the app locally with every AWS feature on against fake clients (no account needed): `python scripts/dev_fake_aws.py`.

## How the official data is used

Source: [DUSIB night shelter occupancy report](https://www.delhishelterboard.in/occupancy-report/index-dt.php). The site has no API, so the server POSTs the report form for the last four nights and parses the HTML table with the Python standard library (`warmroute/dusib.py`), every 30 minutes, one request each time.

- `reportedFree` = capacity − people counted last night.
- `committedTonight` = people WarmRoute is asking about or has sent to that shelter tonight.
- `estimatedFree` = `reportedFree` − `committedTonight`. Shelters whose estimate can't fit the group are skipped. A hold is taken atomically while a shelter is being asked.
- **A reported bed is not a reservation.** Only the operator's acceptance confirms a bed.
- The data is **stale** if the last read failed, the newest count is older than last night, or there has been no successful read for 6 hours. Then every shelter shows "unverified", no free-bed numbers appear anywhere, and shelters are asked by distance only. A missing count ("NA") stays missing; it never becomes zero.
- Staff names, phone numbers and emails on DUSIB pages are never copied.

## Architecture

```
 Browser (phone / desk)                 WarmRoute server (Python, stdlib)                     Outside
 ──────────────────────                 ─────────────────────────────────                     ───────
 index.html  public page  ── HTTP ──▶   server.py    ThreadingHTTPServer, static files
 app.html    the app      ── JSON ──▶   api.py       routes, cookie session, CSRF header, roles
   Leaflet map            ◀── SSE ───   notify.py    stored notifications + live event hub
   GPS, photo shrinking                 workflow.py  rescue state machine: holds, reroutes,    ──▶ Amazon Location Service
                                                     atomic claims, timeouts                         or Google Routes API
                                        views.py     what each person may see
                                        dusib.py     occupancy report reader (every 30 min)    ──▶ delhishelterboard.in
                                        db.py        SQLite (WAL), versioned rows, audit log
                                        photos.py    photos on disk or in S3, Rekognition check ──▶ S3, Rekognition
                                        alerts.py    ops email, opt-in SMS                     ──▶ SNS
                                        speech.py    spoken Hindi alerts                       ──▶ Polly
                                        awsx.py      the only boto3 user: timeouts, ring of
                                                     the last 100 calls, Parameter Store
```

Request state has three independent parts, validated on the server, and the displayed status is derived from them:

- `phase`: OPEN → IN_TRANSIT → ARRIVED → COMPLETED, or CANCELLED
- `shelter_state`: SEARCHING → PENDING → ACCEPTED, or EXHAUSTED (escalated)
- `transport_state`: UNDECIDED → SELF or REQUIRED → ASSIGNED

Displayed statuses: REQUEST_CREATED, OPERATOR_PENDING, TRANSPORT_REQUIRED, TRANSPORT_ASSIGNED, SHELTER_PENDING, SHELTER_ACCEPTED, IN_TRANSIT, REROUTING, ARRIVED, COMPLETED, CANCELLED, ESCALATED. Details in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); every endpoint in [docs/API.md](docs/API.md).

## Testing

```bash
python -m unittest discover -s tests -t . -v
```

The suite uses the standard library only (boto3 is not needed). It drives the real application through its API layer with the outside world replaced: a deterministic road router, DUSIB reports written in the site's own markup instead of the live site, and fake AWS clients (`tests/fakeaws.py`) for every AWS feature, including timeouts and refused calls. One test parses a trimmed copy of the real DUSIB page. The twelve required scenarios:

| # | Scenario | Test class |
|---|---|---|
| 1 | Request with GPS and photo reaches the nearest operator; photo stays private | `S01RequestWithPhoto` |
| 2 | Request without photo | `S02RequestWithoutPhoto` |
| 3 | Self transport sends no helper notifications | `S03SelfTransport` |
| 4 | Can't transport: only opted-in helpers inside the radius notified, one assigned | `S04TransportHelpers` |
| 5 | Operator accepts: destination confirmed, route drawn | `S05OperatorAccepts` |
| 6 | Rejection before transport finds an alternative | `S06RejectBeforeTransport` |
| 7 | Rejection in transit reroutes from the latest GPS | `S07RejectInTransit` |
| 8 | Repeated rejections never repeat a shelter; escalation | `S08RepeatedRejections` |
| 9 | GPS denied: manual location | `S09GpsDenied` |
| 10 | DUSIB down or stale: no free-bed claims | `S10SourceDown` |
| 11 | Simultaneous claims: exactly one succeeds | `S11SimultaneousClaims` |
| 12 | Arrival and handover: COMPLETED, tracking stops | `S12ArrivalAndHandover` |

The suite also covers operator timeouts, bed holds, cancellation, roles and permissions, CSRF, login rate limiting, the HTTP server, the live event stream and upload limits. The full flow was also run in Chromium (Playwright, iPhone 13 emulation for the helper giving the ride) against the live DUSIB report.

## Deployment

- On AWS: [docs/AWS_SETUP.md](docs/AWS_SETUP.md), step by step, with [`infra/template.yaml`](infra/template.yaml).
- Anywhere else: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): one server or container behind HTTPS, the `Dockerfile`, `docker-compose.yml` (real on 8080, demo on 8081) and backups.

## Limitations

- **Road routing needs a provider.** Without AWS or a Google key the app falls back to straight-line ordering and says so on every screen; no route line is drawn. The AWS and Google integrations follow the documented APIs and were tested against fakes; neither has been run against a live account by this team yet.
- **The AWS features have not been deployed to a real account yet.** [docs/AWS_SETUP.md](docs/AWS_SETUP.md) step 13 lists what to check on the first deploy (Hindi voice availability, routing coverage in Delhi, metric extraction).
- **Map display uses Leaflet with OpenStreetMap tiles.** The navigate button opens Google Maps.
- **Alerts reach open browsers** (live stream plus system notifications while the tab is open or in the background). There is no push once the browser is closed, so operators should keep the dashboard open during shifts. SMS (opt-in) is a backup: it can arrive late or not at all, and in India it needs DLT registration.
- **Shelter locations:** 186 of the 369 shelters in the shipped list have no coordinates yet; administrators set them in the Shelters screen.
- DUSIB counts are from the previous night and can be wrong; the operator's answer is what counts.
- Single-server design (SQLite). Fine for a city pilot; a large deployment would move to PostgreSQL and a shared event bus.

## AI tools used

An AI coding assistant was used for research, code, tests and documentation. The team reviewed and ran all of it.

## Credits and licences

- Shelter list and occupancy counts: Delhi Urban Shelter Improvement Board (DUSIB), delhishelterboard.in.
- Map: [Leaflet](https://leafletjs.com) (BSD-2-Clause, vendored in `web/vendor/leaflet`); map data © OpenStreetMap contributors.
- Routing: Amazon Location Service; Google Maps Platform Routes API as a second choice.
- Typeface: Anek Latin by Ek Type (SIL Open Font License, `web/fonts/OFL.txt`).
- WarmRoute code: MIT licence (`LICENSE`).

In an emergency call **112**. DUSIB shelter helpline: **14461**.
