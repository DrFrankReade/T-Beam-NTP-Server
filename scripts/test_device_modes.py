#!/usr/bin/env python3
"""Read-only profile/NTP checks; measures response latency, never UTC accuracy."""

import argparse
import json
from pathlib import Path
import socket
import statistics
import struct
import threading
import time
import urllib.error
import urllib.request


NTP_EPOCH = 2208988800
INTERVAL_SEC = 0.05  # At most 20 requests/second, including during portal load.
REPLY_TIMEOUT_SEC = 0.75
SLOW_HTTP_HOLD_SEC = 1.5


def get_http(host, path, timeout=3, limit=524288):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        f"http://{host}{path}", headers={"Connection": "close"}
    )
    with opener.open(request, timeout=timeout) as response:
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("HTTP response exceeded the bounded read limit")
        return body


def get_status(host):
    status = json.loads(get_http(host, "/api/status"))
    if not isinstance(status, dict):
        raise ValueError("Device status is not a JSON object")
    return status


def pick(source, names):
    return {name: source[name] for name in names if name in source}


def status_summary(status):
    # Explicit allowlists keep coordinates, network credentials, and names out.
    return {
        **pick(status, ("version", "mode")),
        "performance": pick(status.get("performance", {}), (
            "activeMode", "configuredMode", "rebootRequired", "requestedCpuMhz",
            "cpuMhz", "wifiPowerSave", "loopDelayMs",
        )),
        "clock": pick(status.get("clock", {}), (
            "synced", "hasClock", "pps", "lastSyncMs", "lastGpsTimeAgeMs",
            "lastPpsAgeMs",
        )),
        "gps": pick(status.get("gps", {}), (
            "seen", "fix", "sats", "timeValid", "timeAgeMs", "dateValid",
            "dateAgeMs", "passedChecksums", "failedChecksums",
        )),
        "ntpCounters": pick(status, (
            "ntpRequests", "ntpResponses", "ntpSuppressed", "ntpSendErrors",
        )),
        "ntpService": pick(status.get("ntpService", {}), (
            "state", "preemptive", "priority", "core", "stackHighWaterBytes",
        )),
    }


def profile_errors(status, expected):
    if expected is None:
        return []
    profile = status.get("performance", {})
    wanted = {
        "activeMode": expected,
        "configuredMode": expected,
        "cpuMhz": 240 if expected == "performance" else 80,
        "rebootRequired": False,
    }
    return [f"performance.{key}: expected {value!r}, got {profile.get(key)!r}"
            for key, value in wanted.items() if profile.get(key) != value]


def distribution(values):
    if not values:
        return None
    ordered = sorted(values)

    def percentile(percent):
        position = (len(ordered) - 1) * percent / 100
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        return round(ordered[lower] +
                     (ordered[upper] - ordered[lower]) * (position - lower), 4)

    return {"median": round(statistics.median(ordered), 4),
            "p95": percentile(95), "p99": percentile(99)}


def ntp_probe(host, count, report_latency, slow_http_active=None):
    rtt_ms, processing_ms, invalid = [], [], []
    held_http_rtt_ms = []
    held_http = {"sent": 0, "replies": 0, "validReplies": 0, "timedOut": 0}
    timed_out = 0
    replies = 0
    late_replies = 0
    sent_stamps = set()
    last_stamp = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((host, 123))
        next_send = time.perf_counter()
        for sample in range(count):
            time.sleep(max(0, next_send - time.perf_counter()))
            now_ns = time.time_ns()
            seconds, fraction_ns = divmod(now_ns, 1_000_000_000)
            stamp = (((seconds + NTP_EPOCH) & 0xFFFFFFFF) << 32) | (
                fraction_ns * (1 << 32) // 1_000_000_000)
            stamp = max(stamp, last_stamp + 1)
            last_stamp = stamp
            request = bytearray(48)
            request[0] = (4 << 3) | 3
            struct.pack_into("!Q", request, 40, stamp)
            sent_stamps.add(bytes(request[40:48]))
            # Windows monotonic() may be quantized to the system timer tick.
            # The performance counter retains sub-millisecond RTT resolution.
            started_ns = time.perf_counter_ns()
            started = started_ns / 1_000_000_000
            during_hold = (slow_http_active is not None
                           and slow_http_active.is_set())
            if during_hold:
                held_http["sent"] += 1
            next_send = started + INTERVAL_SEC
            sock.send(request)
            deadline = started + REPLY_TIMEOUT_SEC
            response = None
            while time.perf_counter() < deadline:
                sock.settimeout(max(0.001, deadline - time.perf_counter()))
                try:
                    candidate = sock.recv(2048)
                    received_ns = time.perf_counter_ns()
                except socket.timeout:
                    break
                if (len(candidate) >= 48 and candidate[24:32] in sent_stamps
                        and candidate[24:32] != request[40:48]):
                    # WiFi may deliver an earlier timed-out reply or duplicate.
                    # Never attribute its latency to the current request.
                    late_replies += 1
                    continue
                response = candidate
                break
            if response is None:
                timed_out += 1
                if during_hold:
                    held_http["timedOut"] += 1
                continue
            elapsed_ms = (received_ns - started_ns) / 1_000_000
            replies += 1
            if during_hold:
                held_http["replies"] += 1
            reasons = []
            if len(response) != 48:
                reasons.append(f"expected 48 bytes, received {len(response)}")
            if len(response) >= 48:
                if response[0] & 7 != 4:
                    reasons.append("response mode is not server")
                if (response[0] >> 3) & 7 != 4:
                    reasons.append("response version is not NTPv4")
                if response[1] != 1:
                    reasons.append("response stratum is not 1")
                if response[0] >> 6 == 3:
                    reasons.append("server reports an unsynchronized clock")
                if response[24:32] != request[40:48]:
                    reasons.append("originate timestamp does not match request")
                received, transmitted = struct.unpack_from("!QQ", response, 32)
                if received == 0 or transmitted == 0:
                    reasons.append("zero server timestamp")
                if transmitted < received:
                    reasons.append("transmit timestamp precedes receive timestamp")
            if reasons:
                invalid.append({"sample": sample + 1, "errors": reasons})
            else:
                rtt_ms.append(elapsed_ms)
                processing_ms.append((transmitted - received) * 1000 / (1 << 32))
                if during_hold:
                    held_http["validReplies"] += 1
                    held_http_rtt_ms.append(elapsed_ms)
    result = {
        "sent": count, "replies": replies, "validReplies": len(rtt_ms),
        "timedOut": timed_out, "lossPercent": round(100 * timed_out / count, 2),
        "invalidReplies": len(invalid), "invalidExamples": invalid[:10],
        "lateOrDuplicateReplies": late_replies,
        "maxRequestRateHz": 20,
    }
    if report_latency:
        result["rttMs"] = distribution(rtt_ms)
        result["serverProcessingMs"] = distribution(processing_ms)
        result["timestampMeaning"] = (
            "Server processing is software transmit minus socket-dequeue time; "
            "it excludes earlier receive queuing and later WiFi transmission."
        )
    if slow_http_active is not None:
        held_http["lossPercent"] = (
            round(100 * held_http["timedOut"] / held_http["sent"], 2)
            if held_http["sent"] else None
        )
        if report_latency:
            held_http["rttMs"] = distribution(held_http_rtt_ms)
        held_http["measurementMeaning"] = (
            "Requests started while this client held an incomplete HTTP request. "
            "The server may time out before the client closes; this does not "
            "measure the exact HTTP parser blocking interval."
        )
        result["duringSlowHttpHold"] = held_http
    return result


def portal_load(host, stop, result):
    paths = ("/api/status", "/")
    while not stop.is_set():
        path = paths[result["attempts"] % len(paths)]
        result["attempts"] += 1
        try:
            get_http(host, path, timeout=1)
            result["completed"] += 1
        except Exception as exc:
            result["errors"] += 1
            if "firstError" not in result:
                result["firstError"] = str(exc)
        stop.wait(0.5)


def slow_http_load(host, stop, active, ready, result):
    # One connection at a time, to a read-only route. The partial final header
    # provides bytes for WebServer to start parsing, then waits for its CRLF.
    request = b"GET / HTTP/1.1\r\nHost: ntp-device\r\nX-Read-Delay: "
    while not stop.is_set():
        result["attempts"] += 1
        try:
            with socket.create_connection((host, 80), timeout=1) as sock:
                sock.settimeout(1)
                sock.sendall(request)
                result["partialRequests"] += 1
                active.set()
                ready.set()
                stop.wait(SLOW_HTTP_HOLD_SEC)
            result["closed"] += 1
        except Exception as exc:
            result["errors"] += 1
            if "firstError" not in result:
                result["firstError"] = str(exc)
        finally:
            active.clear()
            ready.set()
        stop.wait(0.25)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="192.168.4.1")
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--expect-mode", choices=("standard", "performance"))
    parser.add_argument("--with-http", action="store_true",
                        help="Alternate bounded GET /api/status and / during probes")
    parser.add_argument("--slow-http", action="store_true",
                        help="Hold one incomplete HTTP request for 1.5 s repeatedly")
    parser.add_argument("--require-no-loss", action="store_true",
                        help="Fail a healthy-clock test if any NTP request times out")
    parser.add_argument("--output", type=Path,
                        help="Also write the JSON report to this file")
    args = parser.parse_args()
    if not 1 <= args.samples <= 2000:
        parser.error("--samples must be between 1 and 2000")
    if any(char in args.host for char in "/:@?#"):
        parser.error("--host must be an IPv4 address or hostname, without URL or port")

    report = {
        "accuracyMeasured": False,
        "limitation": "RTT and server processing are not UTC offset or accuracy measurements.",
        "expectedMode": args.expect_mode,
        "errors": [],
    }
    stop = threading.Event()
    workers = []
    slow_http_active = threading.Event() if args.slow_http else None
    try:
        before = get_status(args.host)
        report["before"] = status_summary(before)
        report["errors"].extend(profile_errors(before, args.expect_mode))
        healthy = before.get("clock", {}).get("synced") is True
        report["test"] = "latency" if healthy else "staleClockSuppression"
        if args.with_http:
            load = {"attempts": 0, "completed": 0, "errors": 0}
            report["portalLoad"] = load
            worker = threading.Thread(target=portal_load,
                                      args=(args.host, stop, load), daemon=True)
            workers.append(worker)
            worker.start()
        if args.slow_http:
            load = {"attempts": 0, "partialRequests": 0, "closed": 0,
                    "errors": 0, "holdSeconds": SLOW_HTTP_HOLD_SEC}
            report["slowHttpLoad"] = load
            ready = threading.Event()
            worker = threading.Thread(
                target=slow_http_load,
                args=(args.host, stop, slow_http_active, ready, load), daemon=True)
            workers.append(worker)
            worker.start()
            ready.wait(timeout=2.25)
        report["ntp"] = ntp_probe(args.host, args.samples if healthy else 3,
                                  healthy, slow_http_active)
        stop.set()
        for worker in workers:
            worker.join(timeout=3)
        if args.slow_http:
            # The existing synchronous HTTP parser can finish several timed
            # reads after the partial client closes. Record bounded recovery
            # separately; never discard or retry the measured NTP requests.
            recovery = {"attempts": 0, "timeouts": 0}
            report["portalRecovery"] = recovery
            started = time.perf_counter()
            for attempt in range(8):
                recovery["attempts"] += 1
                try:
                    after = get_status(args.host)
                    break
                except (TimeoutError, urllib.error.URLError):
                    recovery["timeouts"] += 1
                    if attempt == 7:
                        raise
                    time.sleep(1)
            recovery["elapsedSeconds"] = round(time.perf_counter() - started, 3)
        else:
            after = get_status(args.host)
        report["after"] = status_summary(after)
        report["errors"].extend(profile_errors(after, args.expect_mode))
        counters = ("ntpRequests", "ntpResponses", "ntpSuppressed", "ntpSendErrors")
        report["counterDelta"] = {
            key: (after[key] - before[key]) & 0xFFFFFFFF for key in counters
            if isinstance(before.get(key), int) and isinstance(after.get(key), int)
        }
        ntp = report["ntp"]
        if ntp["invalidReplies"]:
            report["errors"].append("One or more NTP replies failed protocol validation")
        if healthy:
            if after.get("clock", {}).get("synced") is not True:
                report["errors"].append("GPS clock lost health during the latency test")
            if not ntp["validReplies"]:
                report["errors"].append("Healthy-clock test received no valid NTP replies")
            if args.require_no_loss and ntp["timedOut"]:
                report["errors"].append("NTP requests timed out with --require-no-loss")
            if args.slow_http and not ntp["duringSlowHttpHold"]["sent"]:
                report["errors"].append("No NTP requests overlapped an incomplete HTTP request")
        elif after.get("clock", {}).get("synced") is True:
            report["suppressionResult"] = "inconclusive: GPS became healthy during the test"
        elif ntp["replies"]:
            report["suppressionResult"] = "failed: received replies while clock reported unhealthy"
            report["errors"].append(report["suppressionResult"])
        elif report["counterDelta"].get("ntpSuppressed", 0) >= ntp["sent"]:
            report["suppressionResult"] = "passed: requests arrived and were suppressed"
        else:
            report["suppressionResult"] = "inconclusive: silence alone does not prove suppression"
    except Exception as exc:
        report["errors"].append(f"{type(exc).__name__}: {exc}")
    finally:
        stop.set()
        for worker in workers:
            worker.join(timeout=3)
    report["ok"] = not report["errors"]
    if args.output:
        try:
            args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            report["errors"].append(f"Could not write report: {exc}")
            report["ok"] = False
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
