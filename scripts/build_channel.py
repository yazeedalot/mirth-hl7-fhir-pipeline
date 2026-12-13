#!/usr/bin/env python3
"""Inject mirth/transformers/oru-to-fhir.js into the channel XML template.

Produces mirth/channels/hl7-oru-to-fhir-r4.xml (the file you import into
Mirth Connect / commit to Git). Run this after editing the transformer JS
or the template so the two can never drift:

    python3 scripts/build_channel.py
    python3 scripts/build_channel.py --check   # CI: fail if XML is stale
"""
import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "mirth" / "channels" / "channel-template.xml"
TRANSFORMER = ROOT / "mirth" / "transformers" / "oru-to-fhir.js"
OUTPUT = ROOT / "mirth" / "channels" / "hl7-oru-to-fhir-r4.xml"
PLACEHOLDER = "__TRANSFORMER_JS__"


def build():
    template = TEMPLATE.read_text(encoding="utf-8")
    if PLACEHOLDER not in template:
        raise SystemExit("placeholder %s not found in %s" % (PLACEHOLDER, TEMPLATE))
    js = TRANSFORMER.read_text(encoding="utf-8")
    xml_text = template.replace(PLACEHOLDER, escape(js))
    # Fail fast if we produced malformed XML.
    ET.fromstring(xml_text)
    return xml_text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if the committed channel XML is out of date")
    args = parser.parse_args()
    xml_text = build()
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
        if current != xml_text:
            print("STALE: %s does not match template + transformer JS.\n"
                  "Run: python3 scripts/build_channel.py" % OUTPUT)
            return 1
        print("OK: channel XML is in sync with transformer JS")
        return 0
    OUTPUT.write_text(xml_text, encoding="utf-8")
    print("wrote %s (%d bytes)" % (OUTPUT, len(xml_text)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
