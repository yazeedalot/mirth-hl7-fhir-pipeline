#!/usr/bin/env python3
"""Bisect why Mirth stores our channel as invalid.

PUTs variants of the channel XML under throwaway IDs, checks whether Mirth
stored each as valid or invalid, then deletes them. Prints one line each.
"""
import copy
import http.cookiejar
import ssl
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
XML = (ROOT / "mirth/channels/hl7-oru-to-fhir-r4.xml").read_text()

_ctx = ssl.create_default_context(); _ctx.check_hostname = False; _ctx.verify_mode = ssl.CERT_NONE
_opener = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=_ctx),
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def req(method, path, body=None, ctype=None, accept="application/xml"):
    headers = {"X-Requested-With": "diag", "Accept": accept}
    data = body.encode() if isinstance(body, str) else body
    if ctype:
        headers["Content-Type"] = ctype
    r = urllib.request.Request("https://localhost:8443" + path, data=data,
                               headers=headers, method=method)
    try:
        with _opener.open(r, timeout=30) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def variant(mutate):
    root = ET.fromstring(XML)
    cid = str(uuid.uuid4())
    root.find("id").text = cid
    root.find("name").text = "diag-" + cid[:8]
    # avoid port clash if a variant somehow deploys (we never deploy)
    mutate(root)
    return cid, ET.tostring(root, encoding="unicode")


def drop(parent_path, tag=None, index=None):
    def f(root):
        parent = root.find(parent_path)
        if parent is None:
            return
        if index is not None:
            del parent[index]
        elif tag:
            for el in parent.findall(tag):
                parent.remove(el)
    return f


def compose(*fns):
    def f(root):
        for fn in fns:
            fn(root)
    return f


def strip_transformer_props(root):
    for tr in root.iter("transformer"):
        for tag in ("inboundProperties", "outboundProperties"):
            el = tr.find(tag)
            if el is not None:
                tr.remove(el)
    for tr in root.iter("responseTransformer"):
        for tag in ("inboundProperties", "outboundProperties"):
            el = tr.find(tag)
            if el is not None:
                tr.remove(el)


def raw_datatypes(root):
    for el in root.iter():
        if el.tag in ("inboundDataType", "outboundDataType"):
            el.text = "RAW"


def strip_props_of(connector):
    for trname in ("transformer", "responseTransformer"):
        tr = connector.find(trname)
        if tr is None:
            continue
        for tag in ("inboundProperties", "outboundProperties"):
            el = tr.find(tag)
            if el is not None:
                tr.remove(el)


def strip_source_props(root):
    strip_props_of(root.find("sourceConnector"))


def strip_dest_props(index):
    def f(root):
        strip_props_of(root.findall("destinationConnectors/connector")[index])
    return f


VARIANTS = [
    ("strip SOURCE transformer props", strip_source_props),
    ("strip DEST1 (HTTP) transformer props", strip_dest_props(0)),
    ("strip DEST2 (File) transformer props", strip_dest_props(1)),
    ("full channel", lambda r: None),
    ("no file writer", drop("destinationConnectors", index=1)),
    ("no JS step", lambda r: r.find("sourceConnector/transformer/elements").clear()),
    ("no exportData", drop(".", tag="exportData")),
    ("no scripts", compose(drop(".", tag="deployScript"), drop(".", tag="undeployScript"),
                           drop(".", tag="preprocessingScript"), drop(".", tag="postprocessingScript"))),
    ("no metaDataColumns", lambda r: r.find("properties/metaDataColumns").clear()),
    ("no transformer properties", strip_transformer_props),
    ("RAW datatypes + no transformer properties", compose(raw_datatypes, strip_transformer_props)),
    ("no transmissionModeProperties",
     lambda r: r.find("sourceConnector/properties").remove(
         r.find("sourceConnector/properties/transmissionModeProperties"))),
    ("no HTTP headers/parameters maps",
     compose(drop("destinationConnectors/connector/properties", tag="headers"),
             drop("destinationConnectors/connector/properties", tag="parameters"))),
    ("minimal: no file writer, no JS, no exportData, no scripts",
     compose(drop("destinationConnectors", index=1),
             lambda r: r.find("sourceConnector/transformer/elements").clear(),
             drop(".", tag="exportData"),
             drop(".", tag="deployScript"), drop(".", tag="undeployScript"),
             drop(".", tag="preprocessingScript"), drop(".", tag="postprocessingScript"))),
]


def main():
    form = urllib.parse.urlencode({"username": "admin", "password": "admin"})
    status, _ = req("POST", "/api/users/_login", form, "application/x-www-form-urlencoded")
    print("login ->", status)
    for name, mutate in VARIANTS:
        cid, xml = variant(mutate)
        status, body = req("PUT", "/api/channels/%s?override=true" % cid, xml,
                           "application/xml", accept="*/*")
        gstatus, gbody = req("GET", "/api/channels/%s" % cid)
        verdict = "INVALID" if "This channel is invalid" in gbody else "VALID"
        print("%-55s PUT %d  -> %s" % (name, status, verdict))
        req("DELETE", "/api/channels/%s" % cid, accept="*/*")
    # Control: a public 4.5.2 channel with same source/destination types.
    try:
        url = ("https://raw.githubusercontent.com/Symbol-Health/hl7v2-to-fhir-bridge"
               "/main/stage1-oie/channels/HL7v2-to-FHIR.xml")
        control = urllib.request.urlopen(url, timeout=30).read().decode()
        root = ET.fromstring(control)
        cid = str(uuid.uuid4())
        root.find("id").text = cid
        root.find("name").text = "diag-control"
        xml = ET.tostring(root, encoding="unicode")
        status, _ = req("PUT", "/api/channels/%s?override=true" % cid, xml,
                        "application/xml", accept="*/*")
        _, gbody = req("GET", "/api/channels/%s" % cid)
        print("%-55s PUT %d  -> %s" % ("CONTROL public channel", status,
              "INVALID" if "This channel is invalid" in gbody else "VALID"))
        req("DELETE", "/api/channels/%s" % cid, accept="*/*")
    except Exception as exc:
        print("control fetch failed:", exc)
    req("POST", "/api/users/_logout", accept="*/*")


if __name__ == "__main__":
    main()
