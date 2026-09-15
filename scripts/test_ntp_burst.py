#!/usr/bin/env python3
"""Bounded truncated-packet fairness test; measures latency, not UTC accuracy."""

import argparse
import json
from pathlib import Path
import socket
import struct
import threading
import time

from test_device_modes import (NTP_EPOCH, REPLY_TIMEOUT_SEC, distribution,
                               get_status, profile_errors, status_summary)


CLIENTS = 2
CLIENT_INTERVAL_SEC = 0.1  # Two persistent clients, at most 20 valid requests/s total.


def pace(stop, when, deadline):
    stop.wait(max(0, when - time.perf_counter()))
    return not stop.is_set() and time.perf_counter() < deadline


def malformed_load(host, rate, start, deadline, stop, result):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.25)
            sock.connect((host, 123))
            next_send = start
            while pace(stop, next_send, deadline):
                size = result["sent"] % 48
                packet = bytearray(size)
                if size:
                    packet[0] = (4 << 3) | 3
                # Empty through 47-byte datagrams are too short for NTP.
                sock.send(packet)
                result["sent"] += 1
                result["sizesSent"].add(size)
                next_send = time.perf_counter() + 1 / rate
    except Exception as exc:
        result["errors"].append(f"{type(exc).__name__}: {exc}")


def valid_client(host, client, start, deadline, stop, result):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(REPLY_TIMEOUT_SEC)
            sock.connect((host, 123))
            next_send = start
            last_stamp = 0
            while pace(stop, next_send, deadline):
                seconds, fraction_ns = divmod(time.time_ns(), 1_000_000_000)
                stamp = (((seconds + NTP_EPOCH) & 0xFFFFFFFF) << 32) | (
                    fraction_ns * (1 << 32) // 1_000_000_000)
                # The low bit separates clients; increasing by two guarantees
                # unique origins within each client even if the PC clock steps.
                stamp = max((stamp & ~1) | client, last_stamp + 2)
                last_stamp = stamp
                request = bytearray(48)
                request[0] = (4 << 3) | 3
                struct.pack_into("!Q", request, 40, stamp)
                origin = bytes(request[40:48])
                started_ns = time.perf_counter_ns()
                next_send = started_ns / 1_000_000_000 + CLIENT_INTERVAL_SEC
                sock.send(request)
                result["origins"].add(origin)
                result["sent"] += 1
                response = None
                # Stop sending at the load deadline, but allow the final reply
                # its normal timeout instead of manufacturing end-of-test loss.
                reply_deadline = started_ns / 1_000_000_000 + REPLY_TIMEOUT_SEC
                while time.perf_counter() < reply_deadline:
                    sock.settimeout(max(0.001, reply_deadline - time.perf_counter()))
                    try:
                        candidate = sock.recv(2048)
                        received_ns = time.perf_counter_ns()
                    except socket.timeout:
                        break
                    if (len(candidate) >= 48 and candidate[24:32] in result["origins"]
                            and candidate[24:32] != origin):
                        result["lateOrDuplicateReplies"] += 1
                        continue
                    response = candidate
                    break
                if response is None:
                    result["timedOut"] += 1
                    continue
                result["replies"] += 1
                errors = []
                if len(response) != 48:
                    errors.append(f"expected 48 bytes, received {len(response)}")
                if len(response) >= 48:
                    if response[0] & 7 != 4:
                        errors.append("response mode is not server")
                    if (response[0] >> 3) & 7 != 4:
                        errors.append("response version is not NTPv4")
                    if response[1] != 1 or response[0] >> 6 == 3:
                        errors.append("response is not synchronized stratum 1")
                    if response[24:32] != origin:
                        errors.append("originate timestamp does not match this client request")
                    reference = struct.unpack_from("!Q", response, 16)[0]
                    received, transmitted = struct.unpack_from("!QQ", response, 32)
                    if not reference or not received or not transmitted:
                        errors.append("zero reference, receive, or transmit timestamp")
                    if transmitted < received:
                        errors.append("transmit timestamp precedes receive timestamp")
                if errors:
                    result["invalidReplies"] += 1
                    if len(result["invalidExamples"]) < 5:
                        result["invalidExamples"].append(errors)
                else:
                    result["validReplies"] += 1
                    result["rtt"].append((received_ns - started_ns) / 1_000_000)
                    result["processing"].append((transmitted - received) * 1000 / (1 << 32))
    except Exception as exc:
        result["errors"].append(f"{type(exc).__name__}: {exc}")


def status_load(host, start, deadline, stop, result):
    next_poll = start
    while pace(stop, next_poll, deadline):
        result["attempts"] += 1
        try:
            status = get_status(host)
            result["successes"] += 1
            sample = status_summary(status)
            sample["completedDuringLoad"] = time.perf_counter() < deadline
            sample["elapsedMs"] = round((time.perf_counter() - start) * 1000, 1)
            if sample["completedDuringLoad"]:
                result["successesDuringLoad"] += 1
            result["samples"].append(sample)
        except Exception as exc:
            result["errors"].append(f"{type(exc).__name__}: {exc}")
        next_poll = time.perf_counter() + 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="192.168.4.1")
    parser.add_argument("--seconds", type=float, default=8,
                        help="Load duration, between 5 and 10 seconds")
    parser.add_argument("--malformed-rate", type=int, default=250,
                        help="Maximum malformed datagrams/s, between 1 and 250")
    parser.add_argument("--expect-mode", choices=("standard", "performance"))
    parser.add_argument("--require-no-loss", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 5 <= args.seconds <= 10 or not 1 <= args.malformed_rate <= 250:
        parser.error("--seconds must be 5..10 and --malformed-rate must be 1..250")
    if any(char in args.host for char in "/:@?#"):
        parser.error("--host must be an IPv4 address or hostname without URL or port")

    report = {"accuracyMeasured": False, "durationSeconds": args.seconds,
              "maxMalformedRateHz": args.malformed_rate, "maxValidRateHz": 20,
              "limitation": "UDP send success does not prove malformed packet delivery. "
                            "RTT is not UTC accuracy; HTTP before/after checks add time.",
              "errors": []}
    malformed = {"sent": 0, "sizesSent": set(), "errors": []}
    clients = [{"client": n + 1, "sent": 0, "replies": 0, "validReplies": 0,
                "timedOut": 0, "invalidReplies": 0, "invalidExamples": [],
                "lateOrDuplicateReplies": 0, "origins": set(), "rtt": [],
                "processing": [], "errors": []} for n in range(CLIENTS)]
    http = {"attempts": 0, "successes": 0, "successesDuringLoad": 0,
            "errors": [], "samples": []}
    stop = threading.Event()
    workers = []
    try:
        before = get_status(args.host)
        report["before"] = status_summary(before)
        report["errors"].extend(profile_errors(before, args.expect_mode))
        if before.get("clock", {}).get("synced") is not True:
            raise ValueError("A synchronized GPS clock is required for the fairness test")
        start = time.perf_counter() + 0.1
        deadline = start + args.seconds
        jobs = [(malformed_load, (args.host, args.malformed_rate, start, deadline,
                                  stop, malformed)),
                (status_load, (args.host, start, deadline, stop, http))]
        jobs.extend((valid_client, (args.host, n, start, deadline, stop, result))
                    for n, result in enumerate(clients))
        for target, arguments in jobs:
            worker = threading.Thread(target=target, args=arguments, daemon=True)
            workers.append(worker)
            worker.start()
        stop.wait(max(0, deadline - time.perf_counter()))
        stop.set()
        for worker in workers:
            worker.join(timeout=4)
        if any(worker.is_alive() for worker in workers):
            raise RuntimeError("A bounded load worker did not finish")
        after = get_status(args.host)
        report["after"] = status_summary(after)
        report["errors"].extend(profile_errors(after, args.expect_mode))
        report["counterDelta"] = {
            key: (after[key] - before[key]) & 0xFFFFFFFF for key in
            ("ntpRequests", "ntpResponses", "ntpSuppressed", "ntpSendErrors")
            if isinstance(before.get(key), int) and isinstance(after.get(key), int)}
        if after.get("clock", {}).get("synced") is not True:
            report["errors"].append("GPS clock is not healthy after the test")
        old_checksums = before.get("gps", {}).get("passedChecksums")
        new_checksums = after.get("gps", {}).get("passedChecksums")
        if isinstance(old_checksums, int) and isinstance(new_checksums, int):
            report["gpsPassedChecksumDelta"] = (new_checksums - old_checksums) & 0xFFFFFFFF
            if not report["gpsPassedChecksumDelta"]:
                report["errors"].append("GPS parsing did not advance during the test")
        if any(s.get("clock", {}).get("synced") is not True for s in http["samples"]):
            report["errors"].append("GPS clock lost health during HTTP polling")
        during = [s for s in http["samples"] if s["completedDuringLoad"]]
        if len(during) < 2:
            report["errors"].append("Fewer than two HTTP status responses completed during load")
        else:
            first = during[0].get("gps", {}).get("passedChecksums")
            last = during[-1].get("gps", {}).get("passedChecksums")
            if isinstance(first, int) and isinstance(last, int):
                report["gpsPassedChecksumDeltaDuringLoad"] = (last - first) & 0xFFFFFFFF
                if not report["gpsPassedChecksumDeltaDuringLoad"]:
                    report["errors"].append("GPS parsing did not advance between in-load HTTP polls")
        if malformed["errors"] or not malformed["sent"]:
            report["errors"].append("Malformed-packet load did not complete cleanly")
        for result in clients:
            if result["errors"] or result["invalidReplies"] or not result["validReplies"]:
                report["errors"].append(f"Client {result['client']} failed NTP validation")
            if args.require_no_loss and result["timedOut"]:
                report["errors"].append(f"Client {result['client']} lost replies with --require-no-loss")
    except Exception as exc:
        report["errors"].append(f"{type(exc).__name__}: {exc}")
    finally:
        stop.set()
        for worker in workers:
            worker.join(timeout=4)

    origins = set().union(*(result["origins"] for result in clients))
    report["uniqueOriginsSent"] = len(origins)
    if len(origins) != sum(result["sent"] for result in clients):
        report["errors"].append("NTP originate tokens were not unique")
    for result in clients:
        result["uniqueOriginsSent"] = len(result.pop("origins"))
        rtt = result.pop("rtt")
        result["rttMs"] = distribution(rtt)
        result["maxRttMs"] = round(max(rtt), 4) if rtt else None
        result["serverProcessingMs"] = distribution(result.pop("processing"))
        result["lossPercent"] = (round(100 * result["timedOut"] / result["sent"], 2)
                                 if result["sent"] else None)
    malformed["sizesSent"] = sorted(malformed["sizesSent"])
    report.update(malformedLoad=malformed, clients=clients, httpStatus=http)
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
