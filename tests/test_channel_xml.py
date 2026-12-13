import json
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHANNEL = ROOT / "mirth" / "channels" / "hl7-oru-to-fhir-r4.xml"
TRANSFORMER = ROOT / "mirth" / "transformers" / "oru-to-fhir.js"


class TestChannelXml(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = CHANNEL.read_text(encoding="utf-8")
        cls.root = ET.fromstring(cls.text)  # raises if not well-formed

    def test_well_formed_channel(self):
        self.assertEqual(self.root.tag, "channel")
        self.assertEqual(self.root.get("version"), "4.5.2")
        self.assertTrue(self.root.findtext("id"))
        self.assertEqual(self.root.findtext("name"), "HL7 ORU to FHIR R4")

    def test_source_is_mllp_tcp_listener_6661(self):
        self.assertIn("TcpReceiverProperties", self.text)
        self.assertIn("MLLPModeProperties", self.text)
        self.assertIn("<pluginPointName>MLLP</pluginPointName>", self.text)
        self.assertIn("<startOfMessageBytes>0B</startOfMessageBytes>", self.text)
        self.assertIn("<endOfMessageBytes>1C0D</endOfMessageBytes>", self.text)
        self.assertIn("<port>6661</port>", self.text)
        self.assertIn("<transportName>TCP Listener</transportName>", self.text)
        self.assertIn("<inboundDataType>HL7V2</inboundDataType>", self.text)

    def test_auto_ack_after_source_transformer(self):
        self.assertIn("Auto-generate (After source transformer)", self.text)
        self.assertIn("<successfulACKCode>AA</successfulACKCode>", self.text)
        self.assertIn("<errorACKCode>AE</errorACKCode>", self.text)
        self.assertIn("<rejectedACKCode>AR</rejectedACKCode>", self.text)

    def test_destinations(self):
        self.assertIn("HttpDispatcherProperties", self.text)
        self.assertIn("<transportName>HTTP Sender</transportName>", self.text)
        self.assertIn("http://fhir:8080/fhir/", self.text)
        self.assertIn("application/fhir+json", self.text)
        self.assertIn("FileDispatcherProperties", self.text)
        self.assertIn("<queueEnabled>true</queueEnabled>", self.text)

    def test_transformer_embedded_and_in_sync(self):
        script = self.root.find(
            "./sourceConnector/transformer/elements/"
            "com.mirth.connect.plugins.javascriptstep.JavaScriptStep/script")
        self.assertIsNotNone(script)
        self.assertEqual(script.text.strip(),
                         TRANSFORMER.read_text(encoding="utf-8").strip())

    def test_build_script_check_passes(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "build_channel.py"), "--check"],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_transformer_is_es5_style(self):
        js = TRANSFORMER.read_text(encoding="utf-8")
        for forbidden in ("=>", "`", "const ", "let ", "async ", "..."):
            self.assertNotIn(forbidden, js,
                             "Rhino-unsafe syntax found: %r" % forbidden)


class TestSamplesAndConfig(unittest.TestCase):
    def test_expected_bundle_is_valid_transaction(self):
        bundle = json.loads(
            (ROOT / "samples" / "expected-fhir-bundle.json").read_text())
        self.assertEqual(bundle["resourceType"], "Bundle")
        self.assertEqual(bundle["type"], "transaction")
        types = [e["resource"]["resourceType"] for e in bundle["entry"]]
        self.assertEqual(types.count("Patient"), 1)
        self.assertEqual(types.count("DiagnosticReport"), 1)
        self.assertEqual(types.count("Observation"), 4)
        for entry in bundle["entry"]:
            self.assertEqual(entry["request"]["method"], "PUT")
            self.assertEqual(entry["fullUrl"], entry["request"]["url"])

    def test_devcontainer_json(self):
        data = json.loads((ROOT / ".devcontainer" / "devcontainer.json").read_text())
        for port in (8443, 6661, 8090):
            self.assertIn(port, data["forwardPorts"])

    def test_sample_hl7_shape(self):
        text = (ROOT / "samples" / "sample-oru-r01.hl7").read_text()
        self.assertIn("ORU^R01", text)
        self.assertIn("SYN-100001", text)
        self.assertEqual(text.count("OBX|"), 4)


if __name__ == "__main__":
    unittest.main()
