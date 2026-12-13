#!/usr/bin/env python3
"""End-to-end smoke test: send one ORU^R01, then verify it landed in FHIR.

  1. Sends a deterministic synthetic message to Mirth over MLLP.
  2. Polls HAPI FHIR for the Patient (by MRN identifier) and Observations.
  3. Prints what it found and exits non-zero on any failure.

Env overrides: MLLP_HOST, MLLP_PORT, FHIR_BASE (default http://localhost:8090/fhir)
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "simulator"))
import device_simulator as sim  # noqa: E402

MLLP_HOST = os.environ.get("MLLP_HOST", "localhost")
MLLP_PORT = int(os.environ.get("MLLP_PORT", "6661"))
FHIR_BASE = os.environ.get("FHIR_BASE", "http://localhost:8090/fhir").rstrip("/")
SEED = 42


def fhir_get(path):
    req = urllib.request.Request(
        FHIR_BASE + path, headers={"Accept": "application/fhir+json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    message = sim.build_oru_message(seed=SEED, index=0)
    # Recover the MRN the deterministic generator picked.
    pid = [ln for ln in message.split("\r") if ln.startswith("PID|")][0]
    mrn = pid.split("|")[3].split("^")[0]
    print("Sending ORU^R01 for synthetic patient %s to %s:%d"
          % (mrn, MLLP_HOST, MLLP_PORT))
    result = sim.send_with_retry(MLLP_HOST, MLLP_PORT, message, max_retries=3)
    print("MLLP result: %s" % result)
    if not result.ok or result.ack_code != "AA":
        print("FAIL: expected AA acknowledgement from Mirth")
        return 1

    query = "/Patient?identifier=%s" % urllib.parse.quote(
        "urn:sim-hospital:mrn|" + mrn)
    patient = None
    for attempt in range(15):
        try:
            bundle = fhir_get(query)
            entries = bundle.get("entry", [])
            if entries:
                patient = entries[0]["resource"]
                break
        except Exception as exc:
            print("  FHIR query attempt %d: %s" % (attempt + 1, exc))
        time.sleep(2)
    if not patient:
        print("FAIL: Patient %s not found in HAPI FHIR at %s" % (mrn, FHIR_BASE))
        print("Check the Mirth dashboard message browser for destination errors.")
        return 1
    print("Found Patient/%s  name=%s gender=%s birthDate=%s" % (
        patient["id"], patient.get("name"), patient.get("gender"),
        patient.get("birthDate")))

    obs_bundle = fhir_get("/Observation?patient=%s&_count=50"
                          % urllib.parse.quote(patient["id"]))
    observations = [e["resource"] for e in obs_bundle.get("entry", [])]
    print("Found %d Observation(s):" % len(observations))
    for obs in observations:
        code = obs["code"]["coding"][0]
        value = obs.get("valueQuantity", {})
        print("  %-10s %-28s %s %s  [%s]" % (
            code["code"], code.get("display", "")[:28],
            value.get("value"), value.get("unit"),
            obs.get("interpretation", [{}])[0].get("coding", [{}])[0].get("code", "")))
    if len(observations) < 1:
        print("FAIL: no Observations stored")
        return 1

    reports = fhir_get("/DiagnosticReport?patient=%s"
                       % urllib.parse.quote(patient["id"]))
    print("Found %d DiagnosticReport(s)" % len(reports.get("entry", [])))
    print("\nSMOKE TEST PASSED: device -> MLLP -> Mirth -> FHIR R4 works end to end.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
