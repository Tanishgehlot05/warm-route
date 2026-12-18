# Rain Basera · रैन बसेरा

**A winter shelter handoff tool for Delhi outreach volunteers.** It doesn't stop at "nearest night shelter". It gets one group into one shelter that has confirmed it can take them tonight. When the first shelter says no, it moves on by itself.

> Built for WeMakeDevs × AWS **Winter Hacks 2026** (Bharat Builds Tour, Event 03), 17–20 Dec 2026.

## The problem, in one night

It's 11 PM on 16 December near Delhi Gate. A volunteer is standing with a family: a man, a woman and a child. A map app sends them to the nearest night shelter.

That night, DUSIB's own occupancy report shows:

- **NS 054 (Delhi Gate)**: **66 people** slept in a shelter listed for **50**.
- **NS 001 (Delhi Gate)**: the closest building, but it's a drug rehabilitation centre for children and a shelter for persons with disabilities. It isn't for this family.
- **NS 693 (Delhi Gate 1, Asaf Ali Road)**: no report filed that night.
- **20 shelters across Delhi** were over their listed capacity.

So the "nearest shelter" answer can be correct on the map and still useless for the family standing on the pavement.

Source: [DUSIB Night Shelter Occupancy Report](https://www.delhishelterboard.in/occupancy-report/), 1–17 Dec 2026.

## Run it on your computer (no AWS account, no sign-up)

You need only **Python 3.10 or newer**. There are no packages to install ([download](https://www.python.org/downloads/); on Windows tick *Add python.exe to PATH*).

| Your computer | Do this |
|---|---|
| Windows | Double-click **`start.bat`** |
| Mac / Linux | Open a terminal in this folder and run `./start.sh` |

The browser opens at **http://localhost:8080**, and the terminal prints an **"On your phone"** address. Open that on any phone on the same Wi-Fi to use a second screen. Stop it with `Ctrl+C`. Each start is a fresh demo night.

**Try the demo in two minutes**

1. **Coordinator** tab, then **Two volunteers, last spaces**. Two families ask for the last 3 spaces at the same moment.
2. **Shelter operator** tab, pick **114 Jama Masjid-IV**, then **Can receive this group**. Pick **113 Jama Masjid (iii) Family** and accept the other one. One family got the last spaces and the other was sent on automatically.
3. **Volunteer** tab: pick *Delhi Gate*, add 1 man, 1 woman and 1 child, then **Find shelters**. Every suggestion explains itself. Then **Ask shelters to confirm** and answer from the operator tab: try **We are full** and watch it move to the next shelter.

Port 8080 busy? Run `./start.sh --port 8090` (or `start.bat --port 8090`).

**How it runs locally:** the same ranking, API and web app as the AWS version. Instead of DynamoDB, data lives in memory (`backend/rainbasera/memory_store.py`). Every operation DynamoDB does as a transaction runs there under one lock, so the two-volunteer race behaves the same. The test suite runs every scenario against both stores. The Step Functions handoff is mirrored by a small thread runner (`backend/rainbasera/local_orchestrator.py`).

## What it does

1. **The volunteer shares where they are and who is with them.** They give men, women, children and any special need. DUSIB already publishes every shelter's location, capacity, purpose and nightly counts, so the volunteer only adds what the records can't know.
2. **The app ranks shelters and says why.** It shows distance, who the shelter is for, the last report (for example "66/50 on 16 Dec"), and the spaces the operator declared tonight. Unknowns stay visible: *"Purpose not recorded"*, *"No occupancy report on file"*, *"Report is 4 days old"*. Yesterday's count is never shown as a bed tonight.
3. **It holds space and asks the operator.** The best shelter's spaces are held for this group, and its operator answers with one tap. If they say no, or don't answer in time (90 s in the demo), the hold is released and the next shelter is asked.
4. **It follows the group until arrival.** The volunteer gets the confirmed shelter and directions, then taps *We have arrived*. If every option fails, the coordinator is alerted and sees the group in *Need you*.

**The twist:** two volunteers can never be promised the same last bed. Holding spaces is a single DynamoDB transaction, so the shelter's count drops and the request moves to "held" together, or neither happens. An operator's late "yes" can't conflict with a timeout either. Whichever lands first wins, and the other is refused.

## Where AWS fits

| Need | AWS service | What it does here |
|---|---|---|
| Never promise the same space twice | **Amazon DynamoDB** (transactions, conditional writes) | Shelter spaces and request state change together, or not at all |
| Wait for a human, then fall back | **AWS Step Functions** (`waitForTaskToken`, timeouts, `Catch`) | Holds a shelter, waits for its operator, and moves to the next one on decline or timeout |
| Business logic and the web app | **AWS Lambda** + **Amazon API Gateway** (HTTP API) | Ranking, handoff steps, and serving the app from one URL |
| Keep public records fresh | **Amazon EventBridge Scheduler** | Imports the DUSIB report every night at 01:00 IST |
| Trace every number to its source | **Amazon S3** (versioned) | Stores each raw DUSIB page that was imported |
| Tell the operator | **Amazon SNS** | Sends an alert when a group is waiting on their shelter |

Infrastructure is defined in [`template.yaml`](template.yaml) (AWS SAM) and deployed to **ap-south-1 (Mumbai)**, so the import reaches the Indian government site from inside India.

```mermaid
flowchart LR
  V[Volunteer phone] -->|HTTPS| G[API Gateway]
  O[Shelter operator] -->|one tap| G
  C[Coordinator] --> G
  G --> A[Lambda: API + web app]
  A <--> D[(DynamoDB)]
  A -->|start / send task success| S[Step Functions: handoff]
  S --> W[Lambda: hold, wait, release, escalate]
  W <--> D
  W --> N[SNS: operator alert]
  E[EventBridge nightly] --> I[Lambda: DUSIB import]
  I --> R[(S3: raw pages)]
  I --> D
  I -.->|public report| P[delhishelterboard.in]
```

The handoff state machine is in [`backend/statemachine/handoff.asl.json`](backend/statemachine/handoff.asl.json): `TryHold → AwaitOperator (task token, timeout) → Confirmed`, with `decline → TryHold`, `timeout → ReleaseHold → TryHold`, and `no candidates → Escalate`.

## The rules it follows

- **Code decides every ranking and handoff.** No AI chooses where a person sleeps.
- **A missing value stays missing.** "NA" in the DUSIB report never becomes 0.
- **Eligibility comes from DUSIB's own "Purpose" field.** For example, a women's shelter is not suggested for a group with an adult man, and specialised shelters (drug rehabilitation, recovery, disability) are only suggested when the volunteer says someone needs them. A *General* shelter is suggested to women or families only with a warning to confirm.
- **A bed is only a bed when an operator confirms it.** Until then the app says *held, waiting to confirm*.
- **No personal data from the source is kept.** DUSIB detail pages list staff names and phone numbers, and the importer discards them.

## What is built, and what is not

**Built and working:** the DUSIB import (382 shelters, map locations, purposes, nightly counts), explained ranking, the hold/confirm/decline/timeout/escalate workflow, arrival, the volunteer, operator and coordinator screens, replay of 16–17 Dec, and tests for the race and timeout cases.

**Not real yet:**

- Shelter operators are played by our team. Tonight's spaces and every operator reply are marked **demo**. A real rollout needs DUSIB and shelter agencies to take part.
- There is no sign-in. The demo is open, so judges can try it without an account. A real deployment would need operator and coordinator logins (Amazon Cognito).

## Known limits

- DUSIB counts are filed once a night and are sometimes missing ("NA"). Rain Basera shows how old each one is but can't make it fresher.
- Distances are straight-line, not walking routes.
- Shelter locations come from the DUSIB detail pages and haven't been checked on the ground.

## Run it on AWS

You need an AWS account (the Free Tier is enough) and the [SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html).

```bash
sam build
```

```bash
sam deploy
```

```bash
curl -X POST https://<AppUrl>/api/demo/reset
```

The first `demo/reset` loads the bundled DUSIB snapshot (`backend/seed/shelters.json`) into DynamoDB and sets the demo spaces. Open `AppUrl` from the deploy output.

## Refresh the data

```bash
python local/fetch_dusib.py --from 01-12-2026 --to 17-12-2026
```

```bash
python local/build_seed.py
```

## Tests

```bash
pip install -r local/requirements-dev.txt
```

```bash
cd backend && python -m pytest -q
```

Every test runs against both the DynamoDB store (emulated with moto) and the in-memory store. The tests cover the two-volunteer race, decline and fallback, timeout with a late "yes", escalation, and input checks.

## Repository map

```
template.yaml                 AWS SAM: DynamoDB, S3, SNS, Lambda x3, Step Functions, EventBridge, HTTP API
backend/rainbasera/ranking.py shortlist with reasons and warnings (eligibility, report age, capacity)
backend/rainbasera/store.py   DynamoDB items and the transactions that move spaces
backend/rainbasera/dusib.py   parser for the public DUSIB pages (no personal data kept)
backend/statemachine/         Step Functions handoff definition
backend/handlers/             API routes and Lambda entry points
backend/web/                  the web app (plain HTML, CSS, JS, Leaflet map)
backend/seed/                 bundled DUSIB snapshot and demo spaces
local/                        local server, data fetch, seed builder
```

## AI tools used

Claude Code (Anthropic) helped write code and documentation during the event, as the hackathon rules ask us to disclose.

## Data and credits

- Shelter records: Delhi Urban Shelter Improvement Board (DUSIB), public night shelter occupancy report.
- Map tiles: © OpenStreetMap contributors, © CARTO. Map library: Leaflet.
