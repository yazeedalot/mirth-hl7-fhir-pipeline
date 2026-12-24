#!/usr/bin/env python3
"""Bootstrap Mirth Connect: wait for the API, log in, import + deploy the channel.

Uses the Mirth Connect Client REST API (the same API the Administrator uses):
  POST /api/users/_login                      (form: username, password)
  PUT  /api/channels/{channelId}?override=true   (application/xml body)
  POST /api/channels                          (fallback create, if PUT 404s)
  POST /api/channels/{channelId}/_deploy

Every request needs an X-Requested-With header. Mirth serves HTTPS with a
self-signed certificate on 8443, so certificate verification is disabled
for this local/dev bootstrap only.

Credentials come from the environment:
  MIRTH_URL          default https://localhost:8443
  MIRTH_USERNAME     default admin
  MIRTH_PASSWORD     default admin   (factory default -- dev only!)
  MIRTH_NEW_PASSWORD optional; if set and login used the factory default,
                     the script tries to rotate the admin password via
                     PUT /api/users/{id}/password

If anything fails the script exits non-zero and prints the manual import
steps (see README "Manual channel import") instead of failing silently.
"""
import http.cookiejar
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHANNEL_XML = ROOT / "mirth" / "channels" / "hl7-oru-to-fhir-r4.xml"

BASE = os.environ.get("MIRTH_URL", "https://localhost:8443").rstrip("/")
USERNAME = os.environ.get("MIRTH_USERNAME", "admin")
PASSWORD = os.environ.get("MIRTH_PASSWORD", "admin")
NEW_PASSWORD = os.environ.get("MIRTH_NEW_PASSWORD", "")

_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE  # dev only: Mirth ships a self-signed cert
_cookies = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=_ctx),
    urllib.request.HTTPCookieProcessor(_cookies),
)


def request(method, path, body=None, content_type=None, accept="application/xml"):
    url = BASE + path
    headers = {"X-Requested-With": "bootstrap-script", "Accept": accept}
    data = None
    if body is not None:
        data = body.encode("utf-8") if isinstance(body, str) else body
        if content_type:
            headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _opener.open(req, timeout=30) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def wait_for_api(deadline_seconds=300):
    print("Waiting for Mirth API at %s/api ..." % BASE)
    start = time.time()
    while time.time() - start < deadline_seconds:
        try:
            status, body = request("GET", "/api/server/version", accept="text/plain")
            if status == 200:
                print("  Mirth is up (version response: %s)" % body.strip()[:80])
                return True
            print("  ... HTTP %d, retrying" % status)
        except Exception as exc:  # connection refused while booting, etc.
            print("  ... %s" % exc)
        time.sleep(5)
    return False


def login(username, password):
    form = urllib.parse.urlencode({"username": username, "password": password})
    status, body = request("POST", "/api/users/_login", body=form,
                           content_type="application/x-www-form-urlencoded")
    print("Login as %s -> HTTP %d: %s" % (username, status, body.strip()[:200]))
    return status, body


def try_rotate_password():
    """Best-effort admin password rotation away from the factory default."""
    if not NEW_PASSWORD:
        print("NOTE: MIRTH_NEW_PASSWORD not set; admin password left as-is. "
              "Change the factory default before any non-local use.")
        return
    status, body = request("GET", "/api/users")
    if status != 200:
        print("WARNING: could not list users to rotate password (HTTP %d)" % status)
        return
    user_id = None
    try:
        users = json.loads(body)
        if isinstance(users, dict):
            users = users.get("list", {}).get("user", []) or users.get("user", [])
        if isinstance(users, dict):
            users = [users]
        for user in users:
            if user.get("username") == USERNAME:
                user_id = user.get("id")
    except (ValueError, AttributeError):
        # XML response: <list><user><id>1</id><username>admin</username>...
        try:
            root = ET.fromstring(body)
            for user in root.iter("user"):
                if user.findtext("username") == USERNAME:
                    user_id = user.findtext("id")
        except ET.ParseError:
            pass
    if not user_id:
        print("WARNING: admin user id not found; rotate the password manually "
              "in the Administrator (Settings -> Users).")
        return
    status, body = request("PUT", "/api/users/%s/password" % user_id,
                           body=NEW_PASSWORD, content_type="text/plain")
    print("Password rotation -> HTTP %d: %s" % (status, body.strip()[:200]))
    if status in (200, 204):
        print("Admin password rotated. Re-run future bootstraps with "
              "MIRTH_PASSWORD=<new password>.")


def manual_steps():
    return """
MANUAL FALLBACK (if the API bootstrap cannot complete):
  1. Open https://localhost:8443 in the browser (accept the self-signed cert).
  2. Launch the Mirth Connect Administrator and log in (admin / admin on a
     fresh install; you will be forced to change the password).
  3. Channels -> Import Channel -> select
     mirth/channels/hl7-oru-to-fhir-r4.xml
  4. Right-click the channel -> Deploy Channel. Confirm the dashboard shows
     it STARTED and listening on 6661.
  5. Then run: python3 scripts/smoke_test.py
"""


def main():
    if not CHANNEL_XML.exists():
        print("Channel XML not found: %s\nRun scripts/build_channel.py first."
              % CHANNEL_XML)
        return 1
    xml_text = CHANNEL_XML.read_text(encoding="utf-8")
    channel_id = ET.fromstring(xml_text).findtext("id")
    print("Channel id: %s" % channel_id)

    if not wait_for_api():
        print("ERROR: Mirth API did not come up in time. Check `docker compose logs mirth`.")
        print(manual_steps())
        return 1

    status, body = login(USERNAME, PASSWORD)
    if status != 200:
        print("ERROR: login failed. On a fresh install the credentials are "
              "admin/admin; after the first Administrator login the password "
              "must be changed -- set MIRTH_PASSWORD to the new one.")
        print(manual_steps())
        return 1
    if "PASSWORD" in body.upper() and "SUCCESS" not in body.upper():
        print("WARNING: login response suggests a password change is required: %s"
              % body.strip()[:200])

    try_rotate_password()
    if NEW_PASSWORD:
        # Session may be invalid after rotation; log in again with the new pw.
        login(USERNAME, NEW_PASSWORD)

    status, body = request("PUT", "/api/channels/%s?override=true" % channel_id,
                           body=xml_text, content_type="application/xml", accept="*/*")
    print("Import channel (PUT) -> HTTP %d: %s" % (status, body.strip()[:200]))
    if status >= 400:
        status, body = request("POST", "/api/channels", body=xml_text,
                               content_type="application/xml", accept="*/*")
        print("Import channel (POST create) -> HTTP %d: %s"
              % (status, body.strip()[:200]))
    if status >= 400:
        print("ERROR: channel import failed.")
        print(manual_steps())
        return 1

    # Mirth stores an unparseable channel as "invalid" and still returns
    # success on import/deploy, so verify what it actually stored.
    status, body = request("GET", "/api/channels/%s" % channel_id)
    if "This channel is invalid" in body:
        print("ERROR: Mirth stored the channel as INVALID; it will not run.")
        print(manual_steps())
        return 1
    print("Stored channel verified valid (GET -> HTTP %d)." % status)

    status, body = request("POST", "/api/channels/%s/_deploy" % channel_id, accept="*/*")
    print("Deploy channel -> HTTP %d: %s" % (status, body.strip()[:200]))
    if status >= 400:
        print("ERROR: channel deploy failed (import may have succeeded).")
        print(manual_steps())
        return 1

    status, body = request("GET", "/api/channels/statuses")
    print("Channel status -> HTTP %d: %s" % (status, body.strip()[:300]))
    print("\nBootstrap complete. MLLP listener should now be on port 6661.")
    print("Next: python3 simulator/device_simulator.py --count 3")
    request("POST", "/api/users/_logout")
    return 0


if __name__ == "__main__":
    sys.exit(main())
