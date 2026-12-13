"""Tests for the dashboard UI backend (ui/server.py).

The simulator and network probes are faked/monkeypatched, so these run
anywhere -- no Mirth, no HAPI, no Docker needed. The live behaviour is
verified in Codespaces, same as the rest of the pipeline.
"""

import importlib.util
import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_server_module():
    spec = importlib.util.spec_from_file_location(
        "ui_server", ROOT / "ui" / "server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ui = load_server_module()


class FakeResult:
    def __init__(self, ok=True, ack_code="AA", attempts=1, error=None):
        self.ok = ok
        self.ack_code = ack_code
        self.attempts = attempts
        self.error = error


class FakeSimulator:
    """Stand-in with the same surface ui/server.py uses."""

    def build_oru_message(self, seed=42, index=0):
        return ("MSH|^~\\&|SIM|LAB|MIRTH|GW|20261213120000+0300||"
                "ORU^R01^ORU_R01|SIM000042-%04d|P|2.5.1\r"
                "PID|1||SYN-100001^^^SIMHOSP^MR||SYNTHETIC^SARA\r" % index)

    def build_astm_message(self, seed=42, index=0):
        return "H|\\^&|||SIM-ANALYZER\rL|1|N\r"

    def corrupt_message(self, message):
        return "\r".join(
            ln for ln in message.split("\r") if not ln.startswith("PID|"))

    def send_with_retry(self, host, port, message, fail_mode="none", log=print):
        log("  attempt 1/4 -> %s:%d" % (host, port))
        if fail_mode == "malformed":
            log("    ACK received: MSA-1=AE MSA-2=x validation failed")
            return FakeResult(ok=False, ack_code="AE", attempts=4,
                              error="NAK AE")
        if fail_mode == "drop-ack":
            log("    transport failure: simulated lost ACK")
            log("    ACK received: MSA-1=AA MSA-2=x")
            return FakeResult(ok=True, ack_code="AA", attempts=2)
        log("    ACK received: MSA-1=AA MSA-2=x")
        return FakeResult(ok=True, ack_code="AA", attempts=1)


class ValidatePayloadTest(unittest.TestCase):
    def test_defaults(self):
        options = ui.validate_send_payload({})
        self.assertEqual(options, {"count": 1, "fail_mode": "none",
                                   "format": "hl7", "seed": 42})

    def test_bad_fail_mode_rejected(self):
        with self.assertRaises(ValueError):
            ui.validate_send_payload({"fail_mode": "explode"})

    def test_bad_format_rejected(self):
        with self.assertRaises(ValueError):
            ui.validate_send_payload({"format": "dicom"})

    def test_count_bounds(self):
        with self.assertRaises(ValueError):
            ui.validate_send_payload({"count": 0})
        with self.assertRaises(ValueError):
            ui.validate_send_payload({"count": 999})


class StatusAndPreviewTest(unittest.TestCase):
    def setUp(self):
        self._probe_tcp = ui.probe_tcp
        self._probe_fhir = ui.probe_fhir

    def tearDown(self):
        ui.probe_tcp = self._probe_tcp
        ui.probe_fhir = self._probe_fhir

    def test_status_shape_when_stack_down(self):
        ui.probe_tcp = lambda host, port, timeout=1.5: False
        ui.probe_fhir = lambda base, timeout=2.0: False
        status = ui.system_status()
        self.assertFalse(status["live"])
        self.assertFalse(status["mirth_mllp"]["reachable"])
        self.assertFalse(status["fhir"]["reachable"])
        self.assertIn("stats", status)
        self.assertIn("config", status)

    def test_status_live_when_stack_up(self):
        ui.probe_tcp = lambda host, port, timeout=1.5: True
        ui.probe_fhir = lambda base, timeout=2.0: True
        self.assertTrue(ui.system_status()["live"])

    def test_preview_is_labelled_sample_and_loads(self):
        preview = ui.preview_payload()
        self.assertEqual(preview["label"], "sample")
        self.assertIn("not live", preview["note"])
        self.assertIn("ORU^R01", preview["hl7"])
        self.assertEqual(preview["fhir_bundle"]["resourceType"], "Bundle")

    def test_fhir_latest_graceful_error(self):
        original = ui.fhir_get

        def boom(path, timeout=4.0):
            raise OSError("connection refused")

        ui.fhir_get = boom
        try:
            result = ui.fhir_latest()
        finally:
            ui.fhir_get = original
        self.assertFalse(result["reachable"])
        self.assertIn("error", result)


class SendTest(unittest.TestCase):
    def setUp(self):
        ui.reset_stats()

    def test_send_success_updates_stats_and_events(self):
        outcome = ui.send_messages(
            {"count": 2, "fail_mode": "none", "format": "hl7", "seed": 42},
            simulator=FakeSimulator())
        self.assertEqual(len(outcome["messages"]), 2)
        self.assertTrue(all(m["ok"] for m in outcome["messages"]))
        self.assertEqual(outcome["messages"][0]["mrn"], "SYN-100001")
        self.assertEqual(outcome["stats"]["sent"], 2)
        self.assertEqual(outcome["stats"]["succeeded"], 2)
        self.assertTrue(outcome["events"])

    def test_drop_ack_counts_retry(self):
        outcome = ui.send_messages(
            {"count": 1, "fail_mode": "drop-ack", "format": "hl7", "seed": 42},
            simulator=FakeSimulator())
        self.assertTrue(outcome["messages"][0]["ok"])
        self.assertEqual(outcome["stats"]["retries"], 1)

    def test_malformed_counts_failure(self):
        outcome = ui.send_messages(
            {"count": 1, "fail_mode": "malformed", "format": "hl7", "seed": 42},
            simulator=FakeSimulator())
        self.assertFalse(outcome["messages"][0]["ok"])
        self.assertEqual(outcome["messages"][0]["ack_code"], "AE")
        self.assertNotIn("PID|", outcome["messages"][0]["raw"])
        self.assertEqual(outcome["stats"]["failed"], 1)

    def test_astm_is_preview_only(self):
        outcome = ui.send_messages(
            {"count": 1, "fail_mode": "none", "format": "astm", "seed": 42},
            simulator=FakeSimulator())
        message = outcome["messages"][0]
        self.assertTrue(message["preview_only"])
        self.assertIsNone(message["ok"])
        self.assertEqual(outcome["stats"]["sent"], 0)  # nothing was sent

    def test_demo_sequence_runs_three_steps(self):
        outcome = ui.run_demo_sequence(simulator=FakeSimulator())
        self.assertEqual(len(outcome["messages"]), 3)
        self.assertEqual(outcome["stats"]["succeeded"], 3)
        self.assertEqual(outcome["stats"]["duplicate_deliveries"], 1)


class HttpLayerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), ui.DashboardHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def get(self, path):
        with urllib.request.urlopen(
                "http://127.0.0.1:%d%s" % (self.port, path), timeout=5) as r:
            return r.status, r.read().decode("utf-8")

    def test_index_served(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("HL7 v2", body)
        self.assertIn("FHIR R4", body)

    def test_static_assets_served(self):
        for path in ("/static/styles.css", "/static/app.js"):
            status, _ = self.get(path)
            self.assertEqual(status, 200, path)

    def test_preview_endpoint_json(self):
        status, body = self.get("/api/preview")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["label"], "sample")

    def test_send_validation_error_is_400(self):
        request = urllib.request.Request(
            "http://127.0.0.1:%d/api/send" % self.port,
            data=json.dumps({"fail_mode": "nope"}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

    def test_path_traversal_blocked(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get("/static/../server.py")
        self.assertEqual(ctx.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
