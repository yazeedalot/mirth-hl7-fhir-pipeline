#!/usr/bin/env python3
"""Synthetic medical-device / lab-analyzer simulator.

Generates HL7 v2 ORU^R01 result messages (or ASTM E1394-style records) with
100% synthetic patients and sends them over TCP using MLLP framing, the way a
real analyzer / LIS interface would talk to Mirth Connect.

Python standard library only -- no pip installs needed.

Examples:
    python3 simulator/device_simulator.py --dry-run
    python3 simulator/device_simulator.py --host localhost --port 6661 --count 5
    python3 simulator/device_simulator.py --fail-mode drop-ack --count 1
    python3 simulator/device_simulator.py --format astm --dry-run
"""

import argparse
import random
import socket
import sys
import time
from datetime import datetime, timedelta, timezone

# --------------------------------------------------------------------------
# Synthetic catalogue. LOINC codes + UCUM units, with reference ranges used
# both to generate values and to compute the OBX-8 abnormal flag.
# --------------------------------------------------------------------------
ANALYTES = [
    # key,        LOINC,   display,              unit (UCUM), low,  high, decimals
    ("glucose",    "2345-7", "Glucose [Mass/volume] in Serum or Plasma", "mg/dL", 70.0, 99.0, 0),
    ("sodium",     "2951-2", "Sodium [Moles/volume] in Serum or Plasma", "mmol/L", 136.0, 145.0, 0),
    ("potassium",  "2823-3", "Potassium [Moles/volume] in Serum or Plasma", "mmol/L", 3.5, 5.1, 1),
    ("creatinine", "14682-9", "Creatinine [Mass/volume] in Serum or Plasma", "mg/dL", 0.7, 1.3, 2),
]

# Clearly synthetic people. MRNs carry a SYN- prefix so nobody can mistake
# them for real identifiers.
PATIENTS = [
    {"mrn": "SYN-100001", "family": "Synthetic", "given": "Sara", "dob": "19900314", "sex": "F"},
    {"mrn": "SYN-100002", "family": "Testpatient", "given": "Omar", "dob": "19850702", "sex": "M"},
    {"mrn": "SYN-100003", "family": "Demodata", "given": "Layla", "dob": "19781125", "sex": "F"},
    {"mrn": "SYN-100004", "family": "Fakeperson", "given": "Khalid", "dob": "20010219", "sex": "M"},
]

RIYADH = timezone(timedelta(hours=3))  # Asia/Riyadh is UTC+03:00 year-round.

MLLP_START = b"\x0b"        # VT
MLLP_END = b"\x1c\x0d"      # FS CR


def hl7_timestamp(dt):
    """Format a datetime as an HL7 DTM with timezone offset, e.g. 20261213234300+0300."""
    return dt.strftime("%Y%m%d%H%M%S") + dt.strftime("%z")


def abnormal_flag(value, low, high):
    if value < low:
        return "L"
    if value > high:
        return "H"
    return "N"


def generate_results(rng):
    """Return a list of result dicts; ~25% of values fall outside range."""
    results = []
    for key, loinc, display, unit, low, high, decimals in ANALYTES:
        span = high - low
        if rng.random() < 0.25:
            # Push outside the reference range to exercise abnormal flags.
            if rng.random() < 0.5:
                value = low - rng.uniform(0.05, 0.35) * span
            else:
                value = high + rng.uniform(0.05, 0.45) * span
        else:
            value = rng.uniform(low, high)
        value = round(value, decimals)
        results.append({
            "key": key, "loinc": loinc, "display": display, "unit": unit,
            "value": value, "low": low, "high": high, "decimals": decimals,
            "flag": abnormal_flag(value, low, high),
        })
    return results


def build_oru_message(seed=42, index=0, control_id=None, when=None, patient=None):
    """Build one deterministic (per seed+index) ORU^R01 message as a string.

    Segments are joined with CR (\\r), the HL7 segment terminator.
    The same seed/index/control_id always produces the same message, which
    is what makes device retries idempotent end-to-end.
    """
    rng = random.Random("oru-%s-%s" % (seed, index))
    if patient is None:
        patient = PATIENTS[rng.randrange(len(PATIENTS))]
    if when is None:
        when = datetime.now(RIYADH)
    if control_id is None:
        control_id = "SIM%06d-%04d" % (seed % 1000000, index)
    results = generate_results(rng)
    filler = "LAB%06d-%04d" % (seed % 1000000, index)   # OBR-3 filler order number
    placer = "ORD%06d-%04d" % (seed % 1000000, index)   # OBR-2 placer order number
    ts = hl7_timestamp(when)

    segments = [
        "MSH|^~\\&|SIM-ANALYZER|SIM-LAB|MIRTH|FHIR-GATEWAY|%s||ORU^R01^ORU_R01|%s|P|2.5.1"
        % (ts, control_id),
        "PID|1||%s^^^SIMHOSP^MR||%s^%s||%s|%s"
        % (patient["mrn"], patient["family"].upper(), patient["given"].upper(),
           patient["dob"], patient["sex"]),
        "PV1|1|O",
        "ORC|RE|%s|%s" % (placer, filler),
        "OBR|1|%s|%s|24331-1^Lipid and chemistry panel^LN|||%s||||||||||||||||||F"
        % (placer, filler, ts),
    ]
    for i, r in enumerate(results, start=1):
        fmt = "%." + str(r["decimals"]) + "f"
        segments.append(
            "OBX|%d|NM|%s^%s^LN||%s|%s^%s^UCUM|%s-%s|%s|||F|||%s"
            % (i, r["loinc"], r["display"], fmt % r["value"], r["unit"], r["unit"],
               fmt % r["low"], fmt % r["high"], r["flag"], ts)
        )
    return "\r".join(segments) + "\r"


def build_astm_message(seed=42, index=0, when=None, patient=None):
    """Build an ASTM E1394-style message (H/P/O/R/L records).

    Phase-2 format: the Mirth channel in this repo consumes HL7 v2. ASTM
    usually arrives over serial/TCP with ENQ/ACK handshaking and framed
    records; here we emit the record layer so it can be inspected or sent
    raw to a future ASTM channel.
    """
    rng = random.Random("oru-%s-%s" % (seed, index))
    if patient is None:
        patient = PATIENTS[rng.randrange(len(PATIENTS))]
    if when is None:
        when = datetime.now(RIYADH)
    results = generate_results(rng)
    ts = when.strftime("%Y%m%d%H%M%S")
    records = [
        "H|\\^&|||SIM-ANALYZER^1.0|||||SIM-LAB||P|E1394-97|%s" % ts,
        "P|1||%s||%s^%s||%s|%s" % (patient["mrn"], patient["family"].upper(),
                                    patient["given"].upper(), patient["dob"], patient["sex"]),
        "O|1|LAB%06d-%04d||^^^CHEM^Chemistry panel|R|%s" % (seed % 1000000, index, ts),
    ]
    for i, r in enumerate(results, start=1):
        fmt = "%." + str(r["decimals"]) + "f"
        records.append(
            "R|%d|^^^%s^%s|%s|%s|%s-%s|%s||F||||%s"
            % (i, r["loinc"], r["key"], fmt % r["value"], r["unit"],
               fmt % r["low"], fmt % r["high"], r["flag"], ts)
        )
    records.append("L|1|N")
    return "\r".join(records) + "\r"


def corrupt_message(message):
    """Malformed mode: drop the PID segment and truncate an OBX value."""
    lines = [ln for ln in message.split("\r") if ln and not ln.startswith("PID|")]
    return "\r".join(lines) + "\r"


# --------------------------------------------------------------------------
# MLLP transport
# --------------------------------------------------------------------------
def mllp_frame(payload):
    """Wrap an HL7 message string in MLLP framing bytes."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return MLLP_START + payload + MLLP_END


def parse_ack(raw):
    """Parse an MLLP-framed (or bare) HL7 ACK. Returns (code, control_id, text).

    code is the MSA-1 value: AA (accept), AE (error) or AR (reject),
    or None if the bytes are not a recognisable ACK.
    """
    if raw is None:
        return (None, None, None)
    text = raw.decode("utf-8", errors="replace")
    text = text.strip("\x0b\x1c\r\n ")
    for segment in text.replace("\n", "\r").split("\r"):
        if segment.startswith("MSA|"):
            fields = segment.split("|")
            code = fields[1] if len(fields) > 1 else None
            control = fields[2] if len(fields) > 2 else None
            note = fields[3] if len(fields) > 3 else ""
            return (code, control, note)
    return (None, None, None)


def _recv_mllp(sock, timeout):
    sock.settimeout(timeout)
    buf = b""
    while not buf.endswith(MLLP_END):
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
        if len(buf) > 1024 * 1024:
            break
    return buf


class SendResult:
    def __init__(self, ok, ack_code=None, attempts=0, error=None):
        self.ok = ok
        self.ack_code = ack_code
        self.attempts = attempts
        self.error = error

    def __repr__(self):
        return "SendResult(ok=%r, ack_code=%r, attempts=%r, error=%r)" % (
            self.ok, self.ack_code, self.attempts, self.error)


def send_once(host, port, message, timeout=10.0, fail_mode="none", attempt=1, log=print):
    """One physical send attempt. Returns the ACK code string or raises."""
    if fail_mode == "disconnect" and attempt == 1:
        # Mimic a device that connects then drops before sending anything.
        log("    [fail-mode] connecting then dropping the connection (no data sent)")
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.close()
        raise ConnectionResetError("simulated disconnect before send")

    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        if fail_mode == "slow":
            log("    [fail-mode] slow device: waiting 2s before sending")
            time.sleep(2)
        sock.sendall(mllp_frame(message))
        if fail_mode == "drop-ack" and attempt == 1:
            # Message reached Mirth but the device never saw the ACK, so it
            # will retry with the same MSH-10 -> duplicate delivery test.
            log("    [fail-mode] sent, closing without reading the ACK")
            raise TimeoutError("simulated lost ACK")
        raw = _recv_mllp(sock, timeout)
        if not raw:
            raise ConnectionResetError("connection closed with no ACK")
        code, control, note = parse_ack(raw)
        log("    ACK received: MSA-1=%s MSA-2=%s %s" % (code, control, note or ""))
        return code
    finally:
        try:
            sock.close()
        except OSError:
            pass


def send_with_retry(host, port, message, max_retries=3, timeout=10.0,
                    fail_mode="none", base_delay=1.0, rng=None, log=print,
                    sleep=time.sleep, send_fn=None):
    """Send with exponential backoff + jitter, like a real device retry queue.

    The identical message bytes (therefore the same MSH-10 control ID) are
    re-sent on every attempt, so the receiving side can deduplicate.
    Retries happen on disconnect/timeout and on AE/AR NAKs.
    """
    if rng is None:
        rng = random.Random()
    if send_fn is None:
        send_fn = send_once
    last_error = None
    last_code = None
    for attempt in range(1, max_retries + 2):  # first try + max_retries
        try:
            log("  attempt %d/%d -> %s:%d" % (attempt, max_retries + 1, host, port))
            code = send_fn(host, port, message, timeout=timeout,
                           fail_mode=fail_mode, attempt=attempt, log=log)
            last_code = code
            if code == "AA":
                return SendResult(True, ack_code=code, attempts=attempt)
            last_error = "NAK %s" % code
            log("    NAK (%s) -- will retry" % code)
        except (OSError, TimeoutError) as exc:
            last_error = str(exc)
            log("    transport failure: %s" % exc)
        if attempt <= max_retries:
            delay = base_delay * (2 ** (attempt - 1)) + rng.uniform(0, 0.5)
            log("    backing off %.2fs before retry (same MSH-10)" % delay)
            sleep(delay)
    return SendResult(False, ack_code=last_code, attempts=max_retries + 1,
                      error=last_error)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=6661)
    parser.add_argument("--count", type=int, default=1)
    parser.add_argument("--interval", type=float, default=1.0,
                        help="seconds between messages")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--format", choices=["hl7", "astm"], default="hl7")
    parser.add_argument("--fail-mode",
                        choices=["none", "disconnect", "drop-ack", "malformed",
                                 "slow", "duplicate"],
                        default="none")
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the message(s) and exit without sending")
    args = parser.parse_args(argv)

    failures = 0
    for index in range(args.count):
        if args.format == "astm":
            message = build_astm_message(seed=args.seed, index=index)
        else:
            message = build_oru_message(seed=args.seed, index=index)
        if args.fail_mode == "malformed" and args.format == "hl7":
            message = corrupt_message(message)

        print("=== message %d/%d (%s, fail-mode=%s) ==="
              % (index + 1, args.count, args.format, args.fail_mode))
        if args.dry_run:
            print(message.replace("\r", "\n"))
            continue

        if args.format == "astm":
            # Raw TCP send; the ASTM Mirth channel is phase 2 (see README).
            try:
                with socket.create_connection((args.host, args.port),
                                              timeout=args.timeout) as sock:
                    sock.sendall(message.encode("utf-8"))
                    print("  sent %d ASTM bytes (no ACK expected in phase 1)"
                          % len(message))
            except OSError as exc:
                print("  ASTM send failed: %s" % exc)
                failures += 1
        else:
            result = send_with_retry(args.host, args.port, message,
                                     max_retries=args.max_retries,
                                     timeout=args.timeout,
                                     fail_mode=args.fail_mode)
            print("  result: %s" % result)
            if not result.ok:
                failures += 1
            elif args.fail_mode == "duplicate":
                print("  [fail-mode] re-sending identical message (duplicate delivery)")
                again = send_with_retry(args.host, args.port, message,
                                        max_retries=args.max_retries,
                                        timeout=args.timeout, fail_mode="none")
                print("  duplicate result: %s" % again)
                if not again.ok:
                    failures += 1
        if index + 1 < args.count and args.interval > 0:
            time.sleep(args.interval)

    if failures:
        print("DONE with %d failure(s)" % failures)
        return 1
    print("DONE ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
