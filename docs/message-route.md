# Message Route: Device → MLLP → Mirth → FHIR R4

Step-by-step route for one lab result, plus ACK/NAK semantics, the
retry/idempotency design, and what happens in each failure mode.
Synthetic data only throughout.

## The route

```
1. Device simulator builds an ORU^R01 (MSH/PID/PV1/ORC/OBR/OBX…)
2. Simulator opens TCP to Mirth :6661 and sends one MLLP frame:
       0x0B  <HL7 message, CR-separated segments>  0x1C 0x0D
3. Mirth TCP Listener (MLLP transmission mode) receives the frame,
   strips framing, parses HL7v2 into its internal XML form.
4. Source transformer (JavaScript, mirth/transformers/oru-to-fhir.js):
     a. Validate: MSH-9 = ORU^R01; PID present with PID-3 + PID-5;
        OBR present with an order number; at least one usable OBX.
     b. Clean: trim whitespace, title-case names, normalize sex codes
        and units (UCUM), parse HL7 DTM with timezone (default +03:00
        Asia/Riyadh), skip empty/duplicate OBX segments.
     c. Map to a FHIR R4 transaction Bundle:
        Patient + DiagnosticReport + one Observation per OBX,
        deterministic IDs, PUT entries.
     d. On validation failure: set errorMessage and throw.
5. Mirth auto-generates the ACK (response = "Auto-generate (After source
   transformer)") and returns it on the same TCP connection, MLLP-framed:
     - AA  transformer succeeded
     - AE  transformer/validation error (reason in ERR segment)
     - AR  rejected (configured in the HL7v2 response-generation settings)
6. Destinations run (only for messages that passed the transformer):
     - Destination 1 "HAPI FHIR HTTP Sender": POST the Bundle to
       http://fhir:8080/fhir/ as application/fhir+json.
       Queueing enabled: retry every 10 s, 3 retries, then the message
       stays queued for background retry instead of being lost.
     - Destination 2 "Bundle Archive File Writer": writes the exact
       Bundle JSON to /opt/dead-letter/bundle-<messageId>.json
       (./data/dead-letter on the host) for inspection/replay.
7. HAPI FHIR executes the transaction: PUT Patient/pat-<MRN>,
   PUT DiagnosticReport/rpt-<hash>, PUT Observation/obs-<hash> × N.
8. Simulator parses MSA-1. AA = done. AE/AR/timeout/disconnect = retry
   with backoff, identical bytes, same MSH-10.
```

Invalid messages (step 4d) never reach step 6. Mirth stores them with
ERROR status in its database — visible and replayable from the
Administrator message browser. That stored-error queue is the dead-letter
for bad input; the File Writer destination is an archive of accepted
Bundles, because a destination cannot run for a message the source
transformer rejected.

## ACK / NAK semantics

| Code | Meaning here | Device behaviour |
|---|---|---|
| `AA` | Message parsed, validated, transformed, and accepted by Mirth. Destinations may still be queued/retrying — Mirth has taken responsibility. | Stop; move to next message. |
| `AE` | Application error: validation failed (e.g. missing PID, non-numeric NM value) or transformer error. Reason in ERR segment. | Retry will fail the same way; simulator retries to demonstrate, then gives up after `--max-retries`. A real device should alert / hold for correction. |
| `AR` | Application reject: structurally unacceptable message. | Same as AE; fix the sender. |
| *(no ACK)* | Connection dropped, Mirth down, or ACK lost in transit. Sender cannot know if the message was processed. | Retry identical message (same MSH-10). Idempotency makes this safe. |

ACK timing choice: "after source transformer" rather than "after
destinations completed". The device is released as soon as Mirth has
validated and accepted the message; downstream FHIR delivery is covered by
destination queueing. Holding the device until HAPI responds would couple
analyzer throughput to FHIR latency and turn a HAPI outage into device-side
backpressure — usually the wrong trade in a lab interface.

## Retry & idempotency design

Two independent retry loops, each safe to repeat:

1. **Device → Mirth.** Exponential backoff with jitter
   (`base × 2^(attempt-1) + jitter`, default base 1 s, 3 retries).
   Every attempt sends byte-identical content, including MSH-10.
2. **Mirth → HAPI.** Destination queue with 10 s retry interval.

Idempotency is what makes loop 1 safe after a lost ACK (the classic
"did they get it?" problem):

- `Patient` id = `pat-<MRN>`
- `DiagnosticReport` id = `rpt-<hash(MRN | filler order)>`
- `Observation` id = `obs-<hash(MRN | filler order | OBX code)>`
- Bundle entries are `PUT <ResourceType>/<id>`, so re-delivery updates the
  same resources in place. One order = one report + one Observation per
  analyte, no matter how many times the device retries.
- A corrected result (OBX-11 = `C`) for the same order/analyte naturally
  overwrites the earlier Observation with status `corrected`.

Trade-off: two genuinely different results for the same patient, order and
analyte (e.g. a repeat draw under the same filler number) would collide.
Real interfaces usually add a specimen/accession discriminator; the hash
input is the one place to add it.

## Failure matrix

| Failure | What happens | Data loss? | How to see it |
|---|---|---|---|
| Device disconnects before sending (`--fail-mode disconnect`) | Mirth sees a dropped connection, no message stored. Simulator backs off and retries successfully. | No | Simulator log; Mirth dashboard connection stats |
| ACK lost after Mirth processed (`--fail-mode drop-ack`) | Simulator retries identical message; transformer rebuilds identical Bundle; PUTs update same FHIR resources. | No, and no duplicates | Simulator log; FHIR Observation count stays 4 |
| Duplicate delivery (`--fail-mode duplicate`) | Same as lost-ACK retry: second AA, same resource set. | No | `GET /fhir/Observation?patient=pat-SYN-…` |
| Malformed HL7 (`--fail-mode malformed`, PID removed) | Transformer throws, Mirth returns AE with reason, message stored as ERROR, destinations don't run. Simulator retries, gets AE each time, gives up. | No — held in Mirth error store for inspection/replay | Simulator log (MSA-1=AE); Mirth message browser |
| Slow device (`--fail-mode slow`) | 2 s pause before sending; Mirth listener waits (receive timeout 0 = wait). Normal AA. | No | Simulator log timing |
| Mirth down | Simulator connect fails/timeouts, retries with backoff, gives up after max retries and exits non-zero. Messages remain the device's responsibility. | Only if device discards after retries (real devices queue on disk) | Simulator exit code; `docker compose ps` |
| HAPI FHIR down (Mirth up) | Device still gets AA after transformer. HTTP Sender retries every 10 s, then queues. When HAPI returns, queued Bundles deliver. Archive file still written. | No (within queue retention) | Mirth dashboard queued count; `data/dead-letter/` |
| Postgres (Mirth DB) down | Mirth cannot store/process messages; listener effectively unavailable; device retries. Compose healthcheck + `depends_on` prevent Mirth starting before Postgres on boot. | No, device-side retry covers it | `docker compose logs mirth mirth-db` |
| Invalid FHIR (mapping bug) | HAPI returns 4xx; destination errors/queues per retry settings; Bundle archive file preserves exactly what was sent for debugging. | No | Mirth destination response in message browser; archive JSON |
| Codespace stops/restarts | Named volumes keep Mirth DB, appdata and HAPI data. Channel definition is in Git, so even a full rebuild is: compose up → bootstrap → smoke test. | No | `docker compose volume ls` |

## ASTM phase 2 (planned)

The simulator already emits ASTM E1394-style `H/P/O/R/L` records
(`--format astm`). Phase 2 adds a second Mirth channel: raw TCP listener
(with ENQ/ACK handshake handling), ASTM record parsing in the transformer,
then the *same* FHIR mapping and destinations. It is intentionally a
separate channel so HL7 and ASTM interfaces can be deployed, monitored
and retried independently, exactly as they would be on a real engine.
