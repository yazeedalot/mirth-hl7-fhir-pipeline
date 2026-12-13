# Mirth Connect HL7 v2 → FHIR R4 Pipeline

A live medical-integration pipeline built as a coding test:

**Simulated lab analyzer → HL7 v2 `ORU^R01` over TCP/MLLP → Mirth Connect
(validate, clean, transform) → FHIR R4 transaction Bundle → HAPI FHIR server**

Everything runs in the cloud in **GitHub Codespaces** (Docker-in-Docker), and
the Mirth channel is exported to XML and committed to this repo, so the whole
interface is version-controlled like normal code.

> ⚠️ **Synthetic data only.** Every patient here is fake (`SYN-` MRNs).
> Default passwords, a self-signed certificate, and an unauthenticated FHIR
> server make this a dev/test stack. Never point it at real PHI and never
> expose these ports to the internet.

## Architecture

```mermaid
flowchart LR
    SIM["Device simulator<br/>simulator/device_simulator.py<br/>(synthetic ORU^R01 / ASTM)"]
    subgraph MIRTH["Mirth Connect 4.5.2 (Docker)"]
        SRC["TCP Listener<br/>MLLP :6661<br/>HL7v2 inbound"]
        TRX["Source transformer (JavaScript)<br/>validate · clean · map to FHIR"]
        D1["Destination 1<br/>HTTP Sender<br/>queue + retry"]
        D2["Destination 2<br/>File Writer<br/>Bundle archive"]
        SRC --> TRX --> D1
        TRX --> D2
    end
    FHIR["HAPI FHIR R4<br/>hapiproject/hapi<br/>:8090 → :8080/fhir"]
    DB[("Postgres 16<br/>Mirth database")]
    UI["Dashboard UI<br/>ui/server.py + static frontend<br/>:3000 (stdlib only)"]
    UI -- "send / failure injection<br/>(imports the simulator)" --> SIM
    UI -- "reads stored resources" --> FHIR
    SIM -- "MLLP frame 0x0B … 0x1C 0x0D<br/>waits for ACK (AA/AE/AR)" --> SRC
    SRC -- "ACK after source transformer" --> SIM
    D1 -- "POST transaction Bundle<br/>application/fhir+json" --> FHIR
    D2 --> FILES["data/dead-letter/<br/>bundle-&lt;messageId&gt;.json"]
    MIRTH --- DB
```

Message route in detail: [docs/message-route.md](docs/message-route.md).

## Quickstart (GitHub Codespaces)

1. Push this folder to a GitHub repo, then **Code → Codespaces → Create
   codespace on main**. The `.devcontainer` installs Python 3.12,
   Docker-in-Docker and the GitHub CLI, forwards the ports below, and runs
   the unit tests once on creation.
2. In the Codespace terminal:

```bash
docker compose up -d            # Mirth + Postgres + HAPI FHIR + dashboard UI (first pull takes a few minutes)
docker compose ps               # wait until mirth and fhir are healthy/running
python3 scripts/bootstrap_mirth.py   # import + deploy the channel via Mirth REST API
python3 scripts/smoke_test.py        # send one ORU, verify Patient/Observations in FHIR
```

3. Send more traffic and try the failure modes:

```bash
python3 simulator/device_simulator.py --count 5 --interval 1
python3 simulator/device_simulator.py --fail-mode drop-ack    # lost ACK -> device retry, idempotent
python3 simulator/device_simulator.py --fail-mode disconnect  # connection drop -> retry
python3 simulator/device_simulator.py --fail-mode malformed   # no PID -> AE NACK from Mirth
python3 simulator/device_simulator.py --fail-mode duplicate   # same message twice, one resource set
python3 simulator/device_simulator.py --dry-run               # just print a message
python3 simulator/device_simulator.py --format astm --dry-run # ASTM E1394-style records (phase 2)
```

4. Inspect the results:
   - **HAPI FHIR:** `http://localhost:8090/fhir/Patient`,
     `http://localhost:8090/fhir/Observation`,
     `http://localhost:8090/fhir/metadata`
   - **Mirth:** `https://localhost:8443` (self-signed cert — accept the
     browser warning). Fresh install login is `admin` / `admin` and you will
     be forced to change it; then set `MIRTH_PASSWORD` for the bootstrap
     script. Open the Administrator from the launcher to see the channel,
     dashboard statistics, and the message browser (raw HL7, transformed
     Bundle, destination responses, errors).
   - **Bundle archive:** `data/dead-letter/bundle-<messageId>.json`

> **First live run note:** the channel XML
> (`mirth/channels/hl7-oru-to-fhir-r4.xml`) was authored against the real
> Mirth Connect exported-channel structure (4.5.2 element/property layout,
> based on public exported channels) and generated from a template, but it
> has **not yet been imported into a live Mirth server** — that first import
> in Codespaces is the verification step. If Mirth rejects a property or
> upgrades the XML on import, fix it in
> `mirth/channels/channel-template.xml`, re-run
> `python3 scripts/build_channel.py`, and ideally re-export the channel from
> the Administrator and commit that export. Same for the REST bootstrap: if
> the API calls fail, the script prints the manual import steps below.

### Manual channel import (fallback)

1. Open `https://localhost:8443`, launch the Administrator, log in.
2. **Channels → Import Channel** → `mirth/channels/hl7-oru-to-fhir-r4.xml`.
3. Right-click the channel → **Deploy Channel**. Confirm it shows STARTED.
4. `python3 scripts/smoke_test.py`

### Running locally instead

Any machine with Docker + Python 3 works the same way — the Codespaces
devcontainer is just a convenience. No pip packages are required anywhere
(simulator, scripts and tests are Python standard library only).

## Dashboard UI

A showcase dashboard for driving the demo without the terminal — dark,
screenshot-friendly, and honest about what is live vs sample data.

```bash
docker compose up -d     # includes the ui service
# open http://localhost:3000  (Codespaces forwards port 3000 automatically)

# …or run it standalone against a stack that's already up:
python3 ui/server.py     # env: UI_PORT=3000 MLLP_HOST=localhost
                         #      MLLP_PORT=6661 FHIR_BASE_URL=http://localhost:8090/fhir
```

What you get:

- **Device control panel** — send lab results, choose a failure mode
  (disconnect, lost ACK, malformed, duplicate, slow), HL7/ASTM toggle
  (ASTM is preview-only until the phase-2 channel exists), and a
  **Run demo sequence** button: normal → lost-ACK retry → duplicate.
- **Live message route** — Device → MLLP → Mirth → Transformer → HAPI,
  with per-stage status driven by the real ACK/result, not animation.
- **HL7 vs FHIR side by side** — the actual message sent (segments
  highlighted, LOINC/UCUM/abnormal flags badged) next to the resources
  read back from HAPI FHIR. If the stack is down, both panels show the
  committed sample data, clearly labelled **sample preview** — never
  dressed up as live results.
- **Stats + event timeline** — sent / AA / retries / failed / duplicates
  absorbed / last latency, and every attempt, ACK and backoff with
  timestamps.
- **System status** — Mirth MLLP and HAPI reachability with links to the
  Mirth Administrator (8443) and FHIR search (8090); links are built from
  the current host, so Codespaces port forwarding just works.

Backend is `ui/server.py` (Python stdlib `http.server`, imports the
simulator instead of duplicating it); frontend is plain HTML/CSS/JS in
`ui/static/` — no build step, no CDN, works offline. JSON API:
`GET /api/status`, `GET /api/preview`, `GET /api/fhir/latest`,
`GET /api/events`, `POST /api/send`, `POST /api/demo`, `POST /api/reset`.

### 30-second demo script (LinkedIn / screenshots)

1. `docker compose up -d`, bootstrap the channel, open port **3000**.
   Wait for both status dots to go green.
2. Click **▶ Send lab result** — route lights up stage by stage, ACK AA,
   HL7 appears left, live FHIR resources right. *Screenshot 1.*
3. Click **★ Run demo sequence** — watch the lost-ACK retry and the
   duplicate delivery land without duplicating resources; stats and the
   event timeline tell the story. *Screenshot 2 / screen-record this.*
4. Set failure mode to **Malformed**, send once — AE NACK, Mirth stage
   goes red, nothing reaches FHIR. That's the validation story.
5. Caption angle: “Built a live HL7 v2 → FHIR R4 integration pipeline with
   Mirth Connect — MLLP device simulation, failure injection, retry with
   idempotent delivery — running entirely in GitHub Codespaces.
   Synthetic data only.” Link the repo.

## Ports

| Port | Service | Notes |
|---|---|---|
| 3000 | Dashboard UI | Showcase/control panel; stdlib Python + static frontend |
| 6661 | Mirth MLLP listener | HL7 v2 ORU^R01 in, ACK out (TCP, not HTTP) |
| 8443 | Mirth Administrator / REST API | HTTPS, self-signed certificate |
| 8080 | Mirth launcher page | HTTP |
| 8090 | HAPI FHIR | host 8090 → container 8080; API base `http://localhost:8090/fhir` |
| — | Postgres | internal to the compose network only |

Inside the compose network the channel POSTs to `http://fhir:8080/fhir/`.

## HL7 → FHIR mapping

| HL7 v2 | FHIR R4 |
|---|---|
| PID-3 (MRN) | `Patient.identifier` (`urn:sim-hospital:mrn`), id `pat-<MRN>` |
| PID-5 family/given | `Patient.name` (title-cased during cleaning) |
| PID-7 / PID-8 | `Patient.birthDate` / `Patient.gender` (`M→male`, `F→female`, …) |
| OBR-2 / OBR-3 order numbers | `DiagnosticReport.identifier`, deterministic report id |
| OBR-4 panel code | `DiagnosticReport.code` (LOINC) |
| OBR-7 / MSH-7 | `DiagnosticReport.effectiveDateTime` / `issued`, Bundle `timestamp` |
| OBR-25 | `DiagnosticReport.status` (`F→final`, `P→preliminary`, …) |
| OBX-3 code (`^LN`) | `Observation.code` (LOINC `http://loinc.org`) |
| OBX-2 `NM` + OBX-5 + OBX-6 | `Observation.valueQuantity` (UCUM `http://unitsofmeasure.org`) |
| OBX-2 `ST` etc. + OBX-5 | `Observation.valueString` |
| OBX-7 reference range | `Observation.referenceRange` low/high + text |
| OBX-8 abnormal flag | `Observation.interpretation` (`H/L/HH/LL/N/A`) |
| OBX-11 | `Observation.status` |
| OBX-14 (fallback OBR-7) | `Observation.effectiveDateTime` |

Cleaning/validation in the transformer
([mirth/transformers/oru-to-fhir.js](mirth/transformers/oru-to-fhir.js),
ES5-style for Mirth's Rhino engine): message must be `ORU^R01` with PID
(PID-3 + PID-5 required), OBR, and ≥1 usable OBX; whitespace trimmed; name
casing and sex codes normalized; units mapped to UCUM spellings; HL7 DTM
parsed with timezone (missing offset defaults to `+03:00`, Asia/Riyadh);
empty and duplicate OBX segments skipped. Validation failure throws, so
Mirth returns an **AE NACK** (with the reason in the ERR segment via
`${errorMessage}`) and stores the message as ERROR — the engine-side dead
letter. Success returns **AA** after the source transformer.

Sample input/output: [samples/sample-oru-r01.hl7](samples/sample-oru-r01.hl7)
→ [samples/expected-fhir-bundle.json](samples/expected-fhir-bundle.json)
(the `.hl7` file uses LF for readability; on the wire segments end with CR
inside MLLP framing).

## Failure & retry behaviour

- **Device side (simulator):** waits for the ACK, parses MSA-1, and retries
  on disconnect/timeout/AE/AR with exponential backoff + jitter, re-sending
  the *identical* bytes — same MSH-10 control ID — like a real analyzer's
  retry queue. `--max-retries` and `--timeout` are configurable.
- **Idempotency:** FHIR resource IDs are deterministic
  (MRN + filler order + OBX code) and the transaction Bundle uses `PUT`, so
  a retry or duplicate delivery updates the same Patient / DiagnosticReport
  / Observations instead of creating copies.
- **Mirth → FHIR:** the HTTP Sender destination has queueing enabled
  (retry every 10s, 3 retries, then queued for background retry), so a HAPI
  outage doesn't lose messages that already got an AA.
- **Invalid messages** never reach the destinations; they are NACKed (AE)
  and visible in Mirth's message browser with the validation error.
- Full matrix: [docs/message-route.md](docs/message-route.md#failure-matrix).

## Repository layout

```
.devcontainer/          Codespaces environment (Python, Docker-in-Docker, gh)
docker-compose.yml      Mirth 4.5.2 + Postgres 16 + HAPI FHIR R4
mirth/
  channels/             channel-template.xml -> hl7-oru-to-fhir-r4.xml (importable export)
  transformers/         oru-to-fhir.js (source of truth for the transformer)
simulator/              device_simulator.py (HL7 + ASTM, MLLP, failure modes)
ui/                     server.py (stdlib API) + static/ dashboard + Dockerfile
scripts/                build_channel.py, bootstrap_mirth.py, smoke_test.py
samples/                sample ORU, expected FHIR Bundle, sample ASTM
tests/                  unittest suite (mock MLLP server, channel XML checks)
docs/message-route.md   step-by-step route, ACK semantics, failure matrix
data/dead-letter/       File Writer archive output (gitignored)
```

Editing the transformer: change `mirth/transformers/oru-to-fhir.js` (or the
channel template), then `python3 scripts/build_channel.py` regenerates the
channel XML. `python3 scripts/build_channel.py --check` fails if they drift.

## Tests

```bash
python3 -m unittest discover -s tests -v
node --check mirth/transformers/oru-to-fhir.js   # syntax check (optional)
```

Tests cover MLLP framing, ACK parsing, retry-after-disconnect / lost-ACK /
NAK against a mock MLLP server, deterministic seeding, malformed mode, ASTM
record shape, channel XML well-formedness and connector markers,
transformer/XML sync, and the dashboard API (status shape with the stack
down, send validation, sample preview, static serving, path-traversal
guard) with the simulator faked. They do **not** replace the live Codespaces run —
Mirth import, MLLP ACKs from the real engine, and HAPI storage can only be
verified there.

## ASTM (phase 2)

The simulator can already generate ASTM E1394-style `H/P/O/R/L` records
(`--format astm`, see [samples/sample-astm.txt](samples/sample-astm.txt)).
A second Mirth channel (raw TCP listener + ASTM parsing → same FHIR mapping)
is the planned phase 2; it was deliberately not bolted on here so the HL7
channel stays clean and verifiable first.

## Troubleshooting

- **`docker compose up` is slow / Mirth unhealthy:** first boot pulls images
  and initializes the Postgres schema; give it a few minutes and check
  `docker compose logs -f mirth`.
- **Bootstrap login fails:** after the first Administrator login the admin
  password is no longer `admin`. Set `MIRTH_PASSWORD=<new password>` (and
  optionally `MIRTH_NEW_PASSWORD` on a fresh install to rotate it via API).
- **Channel import rejected:** read the error, compare with a channel
  exported from your Mirth version, fix `channel-template.xml`, rebuild.
  Manual import steps are above.
- **Simulator gets no ACK:** is the channel deployed/STARTED? Is anything
  else on 6661? `docker compose ps` and the Mirth dashboard show listener
  state; `python3 simulator/device_simulator.py --fail-mode malformed`
  should still get an AE, which proves the listener is alive.
- **AA received but nothing in FHIR:** check the destination response in
  Mirth's message browser — the HTTP Sender queues and retries, so look for
  queued/errored destination messages and `docker compose logs fhir`.
- **Codespaces port forwarding:** 6661 is raw TCP; the simulator runs inside
  the Codespace against `localhost:6661`, so no public port exposure is
  needed (keep forwarded ports private).

## Versions & licensing notes

- Mirth Connect **4.5.2** (`nextgenhealthcare/connect:4.5.2`) — the last
  open-source (MPL-2.0) release; 4.6+ is commercial. Fine for this test,
  worth knowing before any real deployment.
- HAPI FHIR JPA starter (`hapiproject/hapi:latest`), FHIR R4, embedded H2.
- This repo's own code: MIT (see [LICENSE](LICENSE)).
