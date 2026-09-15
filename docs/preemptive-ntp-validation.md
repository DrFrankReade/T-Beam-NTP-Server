# Preemptive NTP validation - v0.1.14

## Delivered behavior

Firmware-only upload to the COM22 T-Beam v1.1/AXP192 succeeded with flash hash verification. LittleFS was not flashed. The final device runs Performance at 240 MHz, with the saved profile active and GPS/PPS locked. Every pre-update settings property was compared after uploading and again after both profile-switch tests; all original values were preserved.

Performance owns UDP/123 in a blocking socket task, priority 3 on core 1. HTTP, OLED, GNSS parsing, and power management remain in the Arduino priority-1 loop on core 1. The installed SDK's WiFi and TCP/IP system tasks keep their higher priorities. Standard retains cooperative WiFiUDP service at 80 MHz. Saving either profile does not start/stop the task until reboot.

The worker owns its socket exclusively and reads a POD clock snapshot protected by a short critical section. Live TinyGPS, settings, UI, I2C, and filesystem objects are not touched by the worker. Each response uses one immutable clock anchor for receive/transmit timestamps. GPS time and location fix freshness are rechecked before transmission; ages over 10 seconds suppress replies. Actual PPS edge age, not publication time, determines PPS metadata.

Receive waits are blocking, with a 250 ms socket timeout; sends have a 50 ms timeout. Every eight datagrams, including truncated and suppressed requests, the task blocks for one scheduler tick to allow lower-priority work and the idle watchdog to run. Fatal socket receive/open errors trigger bounded-delay recovery. Task-allocation failure explicitly falls back to cooperative service. `/api/status` exposes these diagnostics under `ntpService`.

## Benchmarks

All measurements used the same device as a standalone WiFi AP. Valid NTP requests were limited to 20/s with a 750 ms per-request deadline. RTT is milliseconds, not UTC accuracy. Runs were sequential, with uncontrolled radio conditions; these are observations, not guaranteed latency improvements.

| Firmware / mode / load | Valid replies | Median RTT | p95 RTT | p99 RTT |
| --- | ---: | ---: | ---: | ---: |
| v0.1.13 Performance, normal HTTP | 300 / 300 | 4.666 | 15.096 | 33.964 |
| v0.1.14 Performance, normal HTTP | 300 / 300 | 4.042 | 11.369 | 16.167 |
| v0.1.13 Performance, incomplete HTTP | 45 / 100 | 12.288 | 349.463 | 491.528 |
| v0.1.14 Performance, incomplete HTTP, first run | 100 / 100 | 4.493 | 11.664 | 21.565 |
| v0.1.14 Performance, incomplete HTTP, recovery run | 100 / 100 | 4.411 | 14.636 | 42.434 |
| v0.1.14 Standard, normal HTTP | 300 / 300 | 11.865 | 77.156 | 320.494 |
| v0.1.14 Performance, longer normal-HTTP run | 1000 / 1000 | 4.135 | 11.631 | 17.313 |

The normal-HTTP runs completed 24/24 requests on each Performance 300-probe run, 27/27 in Standard, and 81/81 in the longer Performance run. No NTP packets in these v0.1.14 runs were invalid, late, duplicated, or timed out, and no NTP send errors were reported.

The incomplete-HTTP harness holds one partial read-only request for 1.5 seconds, closes it, and repeats after a 250 ms pause. The old firmware's 55 NTP timeouts made that baseline last much longer: 33 HTTP attempts, 13 successful partial requests, and 20 HTTP errors, versus three successful partial requests in each new-firmware run. Both new runs delivered 89/89 probes started during a client's partial-request hold. That overlap flag is not a direct measurement of when the server parser was blocked.

The first slow-HTTP report on each firmware failed its immediate post-test status GET. The bounded-recovery rerun on v0.1.14 recovered after two status timeouts, in 8.045 seconds; none of the measured NTP requests were retried. The existing HTTP parser and its queued/incomplete requests remain slow to recover. GPS checksum failures rose by two during that recovery run, and GPS/PPS health was present afterward. This deliberately adverse test does not show uninterrupted GNSS parsing or absolute timing accuracy.

## Fairness and regression checks

- An eight-second malformed-packet test sent 504 truncated datagrams covering every size from 0 through 47 bytes. The cap was 250/s; Windows pacing made the actual rate lower. UDP send completion does not prove every malformed datagram reached the device.
- Two persistent valid clients received 76/76 and 75/75 valid replies, with distinct originate timestamps. All eight HTTP status polls completed during the load, and GPS parsing advanced by 14 valid checksums between the first and last in-load samples. No GPS checksum failures, NTP send errors, or packet-validation errors were recorded in this run.
- The subsequent 1000-request run retained GPS/PPS health, advanced GPS parsing by 100 valid checksums, and added no GPS checksum failures. The worker reported 2876 bytes minimum unused stack; no task allocation failures, socket retries, or socket errors were reported at the final check.
- Saving Standard while Performance was running preserved the priority-3 worker until reboot. Standard then reported 80 MHz/cooperative service and passed its 300-request HTTP-load test. Saving Performance while Standard ran preserved cooperative service until reboot, then restored 240 MHz/priority 3. Original saved settings matched afterward.
- Native C++11 tests of the actual snapshot header passed with `-Wall -Wextra -Werror`: interpolation, reference timestamp, invalid clock/fix, timer-before-anchor, independent 10-second GPS time/fix expiry, invalid-age overflow, stale-fix republishing, millis rollover, actual PPS edge expiry, and packet snapshot consistency.
- Portal state tests passed: defaults, roundtrip, polling, reboot state, failed saves, save races, and legacy settings. Existing tooltip and Operating Profile OLED code remain in place; no new physical-screen visual inspection was performed for this firmware-only change.
- Firmware build, filesystem build, and `git diff --check` passed. Firmware flash usage is 1,022,501 bytes. The v0.1.14 combined release was generated locally but was not flashed over the device's settings.

## Remaining limits

Preemption applies to ordinary task work, not to radio airtime, interrupt-disabled critical sections, flash/cache stalls, or WiFi scans. Priority does not guarantee a response deadline or improve the GPS reference. The receive timestamp is taken at application socket dequeue, and transmit time is sampled before socket send; their difference excludes earlier receive queuing and later radio delivery.

GNSS parsing still belongs to the main loop. The worker extrapolates a previously published clock during short stalls and suppresses responses when its freshness window expires. On recovery from a prolonged stall, the pre-existing GNSS code can consume buffered older NMEA sentences and briefly associate them with the latest PPS before fresh sentences correct the anchor. This change does not redesign that discipline logic. Arbitrarily slow HTTP clients therefore remain unsuitable for an absolute-accuracy guarantee.

STA mode, long-term soak behavior, forced socket-allocation failure, power consumption, and independent UTC/PPS phase accuracy were not measured. No claim of bug-free operation or hard real-time delivery is made.

## Reproduction and local evidence

Run only with the matching profile saved and active after reboot:

```powershell
node scripts/test_portal_modes.cjs
python scripts/test_device_modes.py --expect-mode performance --samples 300 --with-http --require-no-loss
python scripts/test_device_modes.py --expect-mode performance --samples 100 --slow-http --require-no-loss
python scripts/test_ntp_burst.py --expect-mode performance --seconds 8 --require-no-loss
python scripts/test_device_modes.py --expect-mode standard --samples 300 --with-http --require-no-loss
python scripts/test_device_modes.py --expect-mode performance --samples 1000 --with-http --require-no-loss
clang++ -std=c++11 -Wall -Wextra -Werror tests/ntp_clock_snapshot_test.cpp -o release/preemptive-update/ntp_clock_snapshot_test.exe
./release/preemptive-update/ntp_clock_snapshot_test.exe
```

Raw reports and the pre-update source/settings/firmware rollback copies are retained in the Git-ignored `release/preemptive-update/` directory. Reports use explicit status allowlists to exclude coordinates and credentials. The original full-flash backup also remains under `release/device-backup/`.

Combined release: `release/t-beam-ntp-server-v0.1.14-combined.bin`, 4,194,304 bytes. SHA-256: `C631A9A78755C607C3DE703CBDC91CD372BBAD24DFA51C8080EE91BBD3330CA6`. Unlike the firmware-only update used here, a combined-image flash replaces saved settings.
