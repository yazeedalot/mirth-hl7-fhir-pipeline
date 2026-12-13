import socket
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "simulator"))
import device_simulator as sim  # noqa: E402

FIXED_WHEN = datetime(2026, 12, 13, 12, 0, 0,
                      tzinfo=timezone(timedelta(hours=3)))


def ack_bytes(code="AA", control="SIM000042-0000"):
    msg = ("MSH|^~\\&|MIRTH|FHIR-GATEWAY|SIM-ANALYZER|SIM-LAB|"
           "20261213120001+0300||ACK^R01|ACK1|P|2.5.1\r"
           "MSA|%s|%s\r" % (code, control))
    return sim.mllp_frame(msg)


class MockMllpServer(threading.Thread):
    """Tiny MLLP server: behaviour per accepted connection is scripted.

    actions: list of 'ack' | 'nak' | 'drop' (close without ACK) | 'close'
    (accept then immediately close, simulating a dead listener mid-retry).
    """

    def __init__(self, actions):
        super().__init__(daemon=True)
        self.actions = actions
        self.received = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]

    def run(self):
        for action in self.actions:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                if action == "close":
                    continue
                data = b""
                conn.settimeout(5)
                while not data.endswith(sim.MLLP_END):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                self.received.append(data)
                if action == "ack":
                    conn.sendall(ack_bytes("AA"))
                elif action == "nak":
                    conn.sendall(ack_bytes("AE"))
                elif action == "drop":
                    pass  # close without ACK: lost-acknowledgement scenario
        self.sock.close()


class TestMessageGeneration(unittest.TestCase):
    def test_deterministic_seed(self):
        a = sim.build_oru_message(seed=42, index=0, when=FIXED_WHEN)
        b = sim.build_oru_message(seed=42, index=0, when=FIXED_WHEN)
        self.assertEqual(a, b)

    def test_different_index_differs(self):
        a = sim.build_oru_message(seed=42, index=0, when=FIXED_WHEN)
        b = sim.build_oru_message(seed=42, index=1, when=FIXED_WHEN)
        self.assertNotEqual(a, b)

    def test_oru_structure(self):
        msg = sim.build_oru_message(seed=42, index=0, when=FIXED_WHEN)
        segments = [s for s in msg.split("\r") if s]
        self.assertTrue(segments[0].startswith("MSH|"))
        self.assertIn("ORU^R01", segments[0])
        self.assertTrue(any(s.startswith("PID|") for s in segments))
        self.assertTrue(any(s.startswith("OBR|") for s in segments))
        obx = [s for s in segments if s.startswith("OBX|")]
        self.assertEqual(len(obx), 4)
        for line in obx:
            fields = line.split("|")
            self.assertIn(fields[3].split("^")[0],
                          {"2345-7", "2951-2", "2823-3", "14682-9"})
            self.assertIn(fields[8], {"N", "H", "L"})

    def test_synthetic_mrn_only(self):
        for index in range(10):
            msg = sim.build_oru_message(seed=7, index=index, when=FIXED_WHEN)
            pid = [s for s in msg.split("\r") if s.startswith("PID|")][0]
            self.assertTrue(pid.split("|")[3].startswith("SYN-"))

    def test_astm_records(self):
        msg = sim.build_astm_message(seed=42, index=0, when=FIXED_WHEN)
        records = [r for r in msg.split("\r") if r]
        self.assertTrue(records[0].startswith("H|"))
        self.assertTrue(records[1].startswith("P|"))
        self.assertTrue(records[2].startswith("O|"))
        self.assertEqual(len([r for r in records if r.startswith("R|")]), 4)
        self.assertTrue(records[-1].startswith("L|"))

    def test_malformed_removes_pid(self):
        msg = sim.build_oru_message(seed=42, index=0, when=FIXED_WHEN)
        bad = sim.corrupt_message(msg)
        self.assertNotIn("PID|", bad)
        self.assertIn("MSH|", bad)


class TestMllpFramingAndAck(unittest.TestCase):
    def test_frame_bytes(self):
        framed = sim.mllp_frame("MSH|test\r")
        self.assertEqual(framed[0:1], b"\x0b")
        self.assertEqual(framed[-2:], b"\x1c\x0d")
        self.assertIn(b"MSH|test", framed)

    def test_parse_ack_aa(self):
        code, control, _ = sim.parse_ack(ack_bytes("AA", "CTRL-9"))
        self.assertEqual(code, "AA")
        self.assertEqual(control, "CTRL-9")

    def test_parse_ack_ae_ar(self):
        self.assertEqual(sim.parse_ack(ack_bytes("AE"))[0], "AE")
        self.assertEqual(sim.parse_ack(ack_bytes("AR"))[0], "AR")

    def test_parse_ack_garbage(self):
        self.assertEqual(sim.parse_ack(b"not hl7 at all")[0], None)
        self.assertEqual(sim.parse_ack(b"")[0], None)


class TestRetryBehaviour(unittest.TestCase):
    def _send(self, server, **kwargs):
        kwargs.setdefault("base_delay", 0.01)
        kwargs.setdefault("sleep", lambda s: None)
        kwargs.setdefault("log", lambda *a: None)
        message = sim.build_oru_message(seed=42, index=0, when=FIXED_WHEN)
        return sim.send_with_retry("127.0.0.1", server.port, message, **kwargs)

    def test_success_first_try(self):
        server = MockMllpServer(["ack"])
        server.start()
        result = self._send(server)
        server.join(timeout=5)
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(len(server.received), 1)
        self.assertTrue(server.received[0].startswith(b"\x0b"))

    def test_retry_after_disconnect_then_success(self):
        server = MockMllpServer(["close", "ack"])
        server.start()
        result = self._send(server, max_retries=3)
        server.join(timeout=5)
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 2)

    def test_retry_after_lost_ack_same_control_id(self):
        server = MockMllpServer(["drop", "ack"])
        server.start()
        result = self._send(server, max_retries=3)
        server.join(timeout=5)
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 2)
        # Identical bytes re-sent -> same MSH-10 -> idempotent downstream.
        self.assertEqual(server.received[0], server.received[1])

    def test_retry_after_nak_then_success(self):
        server = MockMllpServer(["nak", "ack"])
        server.start()
        result = self._send(server, max_retries=3)
        server.join(timeout=5)
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 2)

    def test_gives_up_after_max_retries(self):
        server = MockMllpServer(["nak", "nak", "nak"])
        server.start()
        result = self._send(server, max_retries=2)
        server.join(timeout=5)
        self.assertFalse(result.ok)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(result.ack_code, "AE")


if __name__ == "__main__":
    unittest.main()
