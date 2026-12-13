#!/usr/bin/env python3
"""Showcase dashboard backend for the HL7 v2 -> FHIR R4 pipeline.

Python standard library only -- no pip installs, no frontend build step.

    python3 ui/server.py            # http://localhost:3000
    UI_PORT=3000 MLLP_HOST=localhost MLLP_PORT=6661 \
    FHIR_BASE_URL=http://localhost:8090/fhir python3 ui/server.py

In Docker Compose this runs as the `ui` service with MLLP_HOST=mirth and
FHIR_BASE_URL=http://fhir:8080/fhir (see docker-compose.yml).

Design notes (kept deliberately simple and readable):
- The device simulator is *imported*, not duplicated: message building,
  MLLP framing, ACK parsing and retry/backoff all live in
  simulator/device_simulator.py. It is loaded lazily so this module (and
  its tests) can run even before the rest of the stack exists.
- Honesty rule: if Mirth/HAPI are unreachable the API says so, and sample
  data is always labelled "sample"/"preview" -- never shown as live.
- ASTM is preview-only here: the Mirth ASTM channel is phase 2, so the UI
  generates and displays ASTM records but does not pretend to deliver them.
"""

import importlib.util
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

UI_DIR = Path(__file__).resolve().parent
ROOT = UI_DIR.parent
STATIC_DIR = UI_DIR / "static"
SAMPLES_DIR = ROOT / "samples"

FAIL_MODES = ("none", "disconnect", "drop-ack", "malformed", "duplicate", "slow")
FORMATS = ("hl7", "astm")
MAX_COUNT = 20


class Config:
    """Runtime configuration, all from environment variables."""

    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.ui_port = int(env.get("UI_PORT", "3000"))
        self.mllp_host = env.get("MLLP_HOST", "localhost")
        self.mllp_port = int(env.get("MLLP_PORT", "6661"))
        self.fhir_base_url = env.get(
            "FHIR_BASE_URL", "http://localhost:8090/fhir").rstrip("/")

    def as_dict(self):
        return {
            "mllp_host": self.mllp_host,
            "mllp_port": self.mllp_port,
            "fhir_base_url": self.fhir_base_url,
            "ui_port": self.ui_port,
        }


CONFIG = Config()

# --------------------------------------------------------------------------
# In-memory demo state: counters + a capped event log. This is a showcase
# dashboard, not a monitoring system, so nothing is persisted.
# --------------------------------------------------------------------------
_LOCK = threading.Lock()
STATS = {
    "sent": 0,            # messages handed to the simulator
    "succeeded": 0,       # final ACK = AA
    "failed": 0,          # gave up after retries / NAK
    "retries": 0,         # extra attempts beyond the first, all messages
    "duplicate_deliveries": 0,  # identical re-sends (idempotent PUTs absorb)
    "last_latency_ms": None,
    "last_ack": None,
}
EVENTS = []               # newest last, capped at 200
_MESSAGE_INDEX = [0]      # keeps control IDs / order numbers moving forward


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def add_event(message, level="info"):
    event = {"time": now_iso(), "level": level, "message": message}
    with _LOCK:
        EVENTS.append(event)
        del EVENTS[:-200]
    return event


def stats_snapshot():
    with _LOCK:
        return dict(STATS)


# --------------------------------------------------------------------------
# Simulator import (lazy, cached). Tests monkeypatch load_simulator().
# --------------------------------------------------------------------------
_SIMULATOR = None


def load_simulator():
    global _SIMULATOR
    if _SIMULATOR is None:
        path = ROOT / "simulator" / "device_simulator.py"
        spec = importlib.util.spec_from_file_location("device_simulator", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _SIMULATOR = module
    return _SIMULATOR


# --------------------------------------------------------------------------
# Health probes. Short timeouts: the status endpoint must stay snappy even
# when the stack is down.
# --------------------------------------------------------------------------
def probe_tcp(host, port, timeout=1.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_fhir(base_url, timeout=2.0):
    try:
        request = urllib.request.Request(
            base_url + "/metadata",
            headers={"Accept": "application/fhir+json"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def fhir_get(path, timeout=4.0):
    """GET a FHIR resource/search; returns parsed JSON or raises."""
    request = urllib.request.Request(
        CONFIG.fhir_base_url + path,
        headers={"Accept": "application/fhir+json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def system_status():
    mirth_up = probe_tcp(CONFIG.mllp_host, CONFIG.mllp_port)
    fhir_up = probe_fhir(CONFIG.fhir_base_url)
    return {
        "time": now_iso(),
        "config": CONFIG.as_dict(),
        "mirth_mllp": {
            "reachable": mirth_up,
            "endpoint": "%s:%d" % (CONFIG.mllp_host, CONFIG.mllp_port),
            "note": "TCP connect check on the MLLP listener port. "
                    "Reachable does not prove the channel is deployed.",
        },
        "fhir": {
            "reachable": fhir_up,
            "base_url": CONFIG.fhir_base_url,
        },
        "live": mirth_up and fhir_up,
        "stats": stats_snapshot(),
    }


# --------------------------------------------------------------------------
# Sample / preview payload (clearly labelled; used before the stack is up
# so the layout can be screenshotted honestly).
# --------------------------------------------------------------------------
def preview_payload():
    hl7_path = SAMPLES_DIR / "sample-oru-r01.hl7"
    bundle_path = SAMPLES_DIR / "expected-fhir-bundle.json"
    astm_path = SAMPLES_DIR / "sample-astm.txt"
    payload = {
        "label": "sample",
        "note": "Preview with sample data from samples/ -- not live results. "
                "Start Mirth + HAPI FHIR and send a message for live data.",
        "hl7": None,
        "fhir_bundle": None,
        "astm": None,
    }
    if hl7_path.exists():
        payload["hl7"] = hl7_path.read_text(encoding="utf-8").strip()
    if bundle_path.exists():
        payload["fhir_bundle"] = json.loads(
            bundle_path.read_text(encoding="utf-8"))
    if astm_path.exists():
        payload["astm"] = astm_path.read_text(encoding="utf-8").strip()
    return payload


# --------------------------------------------------------------------------
# Sending. Reuses the simulator's build + send_with_retry; captures its log
# lines as dashboard events so the timeline shows real attempts/backoff.
# --------------------------------------------------------------------------
def validate_send_payload(payload):
    """Return a cleaned dict, or raise ValueError with a friendly message."""
    if not isinstance(payload, dict):
        raise ValueError("JSON object expected")
    fail_mode = payload.get("fail_mode", "none")
    if fail_mode not in FAIL_MODES:
        raise ValueError("fail_mode must be one of: %s" % ", ".join(FAIL_MODES))
    fmt = payload.get("format", "hl7")
    if fmt not in FORMATS:
        raise ValueError("format must be one of: %s" % ", ".join(FORMATS))
    try:
        count = int(payload.get("count", 1))
        seed = int(payload.get("seed", 42))
    except (TypeError, ValueError):
        raise ValueError("count and seed must be integers")
    if not 1 <= count <= MAX_COUNT:
        raise ValueError("count must be between 1 and %d" % MAX_COUNT)
    return {"count": count, "fail_mode": fail_mode, "format": fmt, "seed": seed}


def _control_id_and_mrn(message):
    control_id = mrn = None
    for segment in message.replace("\n", "\r").split("\r"):
        fields = segment.split("|")
        if segment.startswith("MSH|") and len(fields) > 9:
            control_id = fields[9]
        if segment.startswith("PID|") and len(fields) > 3:
            mrn = fields[3].split("^")[0]
    return control_id, mrn


def send_messages(options, simulator=None):
    """Send `count` messages; returns {messages, events, stats}."""
    sim = simulator if simulator is not None else load_simulator()
    run_events = []

    def log(line):
        text = str(line).strip()
        if not text:
            return
        level = "info"
        lowered = text.lower()
        if "ack received" in lowered and "msa-1=aa" in lowered:
            level = "success"
        elif "nak" in lowered or "failure" in lowered or "fail-mode" in lowered:
            level = "warn"
        run_events.append(add_event(text, level))

    messages = []
    for _ in range(options["count"]):
        with _LOCK:
            index = _MESSAGE_INDEX[0]
            _MESSAGE_INDEX[0] += 1

        if options["format"] == "astm":
            # Phase 2: generate + display only. Sending ASTM bytes at the
            # HL7 MLLP listener would just confuse Mirth, so we don't.
            message = sim.build_astm_message(seed=options["seed"], index=index)
            add_event("ASTM message generated (preview only -- Mirth ASTM "
                      "channel is phase 2, nothing was sent)", "warn")
            messages.append({
                "format": "astm", "preview_only": True, "ok": None,
                "ack_code": None, "attempts": 0, "latency_ms": None,
                "error": None, "control_id": None, "mrn": None,
                "raw": message.replace("\r", "\n").strip(),
            })
            continue

        message = sim.build_oru_message(seed=options["seed"], index=index)
        if options["fail_mode"] == "malformed":
            message = sim.corrupt_message(message)
        control_id, mrn = _control_id_and_mrn(message)
        add_event("Sending ORU^R01 %s for %s (fail-mode=%s)"
                  % (control_id, mrn, options["fail_mode"]))

        started = time.monotonic()
        result = sim.send_with_retry(
            CONFIG.mllp_host, CONFIG.mllp_port, message,
            fail_mode=options["fail_mode"], log=log)
        attempts = result.attempts
        duplicate_ok = None
        if result.ok and options["fail_mode"] == "duplicate":
            add_event("Re-sending identical message (duplicate delivery; "
                      "deterministic FHIR IDs + PUT should absorb it)", "warn")
            again = sim.send_with_retry(
                CONFIG.mllp_host, CONFIG.mllp_port, message,
                fail_mode="none", log=log)
            duplicate_ok = again.ok
            attempts += again.attempts
            with _LOCK:
                STATS["duplicate_deliveries"] += 1
        latency_ms = round((time.monotonic() - started) * 1000)

        with _LOCK:
            STATS["sent"] += 1
            STATS["retries"] += max(0, attempts - 1)
            STATS["last_latency_ms"] = latency_ms
            STATS["last_ack"] = result.ack_code
            if result.ok:
                STATS["succeeded"] += 1
            else:
                STATS["failed"] += 1

        add_event(
            "Result %s: %s after %d attempt(s), %d ms"
            % (control_id,
               "AA accepted" if result.ok else "FAILED (%s)" % result.error,
               attempts, latency_ms),
            "success" if result.ok else "error")

        messages.append({
            "format": "hl7", "preview_only": False, "ok": result.ok,
            "ack_code": result.ack_code, "attempts": attempts,
            "latency_ms": latency_ms, "error": result.error,
            "duplicate_ok": duplicate_ok,
            "control_id": control_id, "mrn": mrn,
            "raw": message.replace("\r", "\n").strip(),
        })

    return {"messages": messages, "events": run_events,
            "stats": stats_snapshot()}


def run_demo_sequence(simulator=None):
    """The 30-second LinkedIn demo: normal -> lost-ACK retry -> duplicate."""
    steps = [
        ("1/3 Normal lab result", {"count": 1, "fail_mode": "none",
                                   "format": "hl7", "seed": 42}),
        ("2/3 Lost ACK, device retries", {"count": 1, "fail_mode": "drop-ack",
                                          "format": "hl7", "seed": 42}),
        ("3/3 Duplicate delivery (idempotent)", {"count": 1,
                                                 "fail_mode": "duplicate",
                                                 "format": "hl7", "seed": 42}),
    ]
    all_messages, all_events = [], []
    for label, options in steps:
        all_events.append(add_event("Demo step: " + label))
        outcome = send_messages(options, simulator=simulator)
        for message in outcome["messages"]:
            message["demo_step"] = label
        all_messages.extend(outcome["messages"])
        all_events.extend(outcome["events"])
    return {"messages": all_messages, "events": all_events,
            "stats": stats_snapshot()}


def fhir_latest():
    """Latest stored resources from HAPI, or an honest error object."""
    try:
        result = {"reachable": True, "base_url": CONFIG.fhir_base_url}
        for resource in ("Patient", "DiagnosticReport", "Observation"):
            bundle = fhir_get("/%s?_count=8" % resource)
            entries = bundle.get("entry", []) if isinstance(bundle, dict) else []
            result[resource] = [e.get("resource", e) for e in entries]
            result[resource + "_total"] = bundle.get("total", len(entries))
        return result
    except (OSError, urllib.error.URLError, ValueError) as exc:
        return {"reachable": False, "base_url": CONFIG.fhir_base_url,
                "error": str(exc),
                "note": "HAPI FHIR not reachable; showing no live resources."}


def reset_stats():
    with _LOCK:
        for key in STATS:
            STATS[key] = 0 if key not in ("last_latency_ms", "last_ack") else None
        EVENTS.clear()
    add_event("Dashboard stats reset")
    return stats_snapshot()


# --------------------------------------------------------------------------
# HTTP layer: static files + small JSON API.
# --------------------------------------------------------------------------
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
}


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "MirthFhirDashboard/1.0"

    def log_message(self, fmt, *args):  # keep terminal output readable
        sys.stderr.write("[ui] %s\n" % (fmt % args))

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, relative):
        # Resolve inside STATIC_DIR only -- no path traversal.
        target = (STATIC_DIR / relative).resolve()
        if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
            self._send_json({"error": "not found"}, 404)
            return
        if not target.is_file():
            self._send_json({"error": "not found"}, 404)
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header(
            "Content-Type",
            CONTENT_TYPES.get(target.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send_static("index.html")
        elif path.startswith("/static/"):
            self._send_static(path[len("/static/"):])
        elif path == "/api/status":
            self._send_json(system_status())
        elif path == "/api/preview":
            self._send_json(preview_payload())
        elif path == "/api/fhir/latest":
            self._send_json(fhir_latest())
        elif path == "/api/events":
            with _LOCK:
                self._send_json({"events": list(EVENTS),
                                 "stats": dict(STATS)})
        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if 0 < length <= 65536 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            self._send_json({"error": "invalid JSON body"}, 400)
            return
        try:
            if path == "/api/send":
                options = validate_send_payload(payload)
                self._send_json(send_messages(options))
            elif path == "/api/demo":
                self._send_json(run_demo_sequence())
            elif path == "/api/reset":
                self._send_json({"stats": reset_stats()})
            else:
                self._send_json({"error": "not found"}, 404)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
        except Exception as exc:  # surface, don't crash the dashboard
            add_event("Dashboard error: %s" % exc, "error")
            self._send_json({"error": str(exc)}, 500)


def main():
    server = ThreadingHTTPServer(("0.0.0.0", CONFIG.ui_port), DashboardHandler)
    print("HL7 -> FHIR dashboard: http://localhost:%d" % CONFIG.ui_port)
    print("  MLLP target : %s:%d" % (CONFIG.mllp_host, CONFIG.mllp_port))
    print("  FHIR base   : %s" % CONFIG.fhir_base_url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
