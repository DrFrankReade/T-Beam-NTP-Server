# Operating Profile Validation — v0.1.12

## Setup

Tested on the COM22 T-Beam v1.1 with AXP192, operating as a standalone WiFi AP. Standard reported 80 MHz CPU / 10 ms loop delay; Performance reported 240 MHz / 1 ms. WiFi power saving read back as `none` in both AP profiles. GPS fix and PPS lock were present before and after each run.

Each row below is one short run of 200 NTP requests, limited to 20 requests per second. HTTP-load runs also fetched portal content concurrently: 18 successful HTTP requests in Standard and 17 in Performance, with no HTTP errors. Runs were sequential, not repeated or interleaved; WiFi conditions were not controlled.

## Observed Round-Trip Time

RTT includes both network directions and device servicing. Values are milliseconds; p95/p99 describe the upper latency tail.

| Firmware / profile | Concurrent HTTP | Median RTT | p95 RTT | p99 RTT | NTP loss |
| --- | --- | ---: | ---: | ---: | ---: |
| Previous device firmware v0.1.10 | No | 3.80 | 8.87 | 13.86 | 0 / 200 |
| v0.1.12 Standard | No | 10.78 | 18.49 | 35.52 | 0 / 200 |
| v0.1.12 Standard | Yes | 10.33 | 43.52 | 352.83 | 0 / 200 |
| v0.1.12 Performance | No | 4.23 | 8.91 | 13.52 | 0 / 200 |
| v0.1.12 Performance | Yes | 4.20 | 11.32 | 18.74 | 0 / 200 |

All 1,000 replies passed the test script's packet checks; none were invalid, late, or duplicated. The v0.1.12 runs recorded no NTP send errors.

Performance had lower median and tail RTT than Standard in these samples, especially with portal traffic. The feature provides a selectable power/response tradeoff and more frequent NTP servicing around portal work. It does **not** demonstrate faster idle service than the old firmware: v0.1.10 measured 3.80 ms median versus 4.23 ms for v0.1.12 Performance. Small differences between separate WiFi runs are not evidence of a repeatable improvement. No v0.1.10 HTTP-load baseline was measured.

## Functional Checks

- v0.1.12 build passed: 1,019,537 bytes of flash usage.
- `node scripts/test_portal_modes.cjs` passed: settings roundtrip, saved/active/reboot states, preservation of unsaved edits during polling, failed saves, and save/status races.
- On hardware, saving Performance while Standard was active retained the 80 MHz running profile and reported a pending reboot. Reboot then activated Performance at 240 MHz.
- The reverse switch also passed: saving Standard retained active Performance at 240 MHz until reboot. The final device state is Standard at 80 MHz, with no pending change and GPS/PPS locked.
- Every original `/api/settings` property was preserved, verified by recursive comparison. The device's served gzip portal decompressed byte-for-byte to the current `data/index.html`.

## Limits

The NTP receive timestamp is a software timestamp taken when the application dequeues the packet. The transmit timestamp is taken just before handing the response to UDP. Their difference excludes earlier receive queuing and later WiFi transmission, and is not an absolute UTC accuracy measurement. No independent UTC reference, PPS phase measurement, current draw, or battery-runtime measurement was made.

STA mode was not tested on hardware. Standard's minimum-modem-sleep policy and Performance's disabled-sleep policy were verified in source. Espressif documents that modem sleep operates in connected STA-only mode and can delay received data until a router wake interval; these AP tests do not measure that tradeoff. See [Espressif's WiFi power-saving documentation](https://docs.espressif.com/projects/esp-idf/en/v4.4.7/esp32/api-guides/wifi.html#esp32-wi-fi-power-saving-mode).

These short tests do not establish long-term reliability, behavior under WiFi scans or arbitrary HTTP/OLED load, or a guaranteed response time, precision, or power saving.

## Local Evidence

Raw reports are retained locally under the Git-ignored `release/device-backup/` directory:

- `baseline-v0.1.10.json`
- `standard-v0.1.12.json`
- `standard-http-v0.1.12.json`
- `performance-v0.1.12.json`
- `performance-http-v0.1.12.json`

Reproduce each v0.1.12 check after saving and rebooting into its matching profile:

```powershell
python scripts/test_device_modes.py --host 192.168.4.1 --expect-mode standard
python scripts/test_device_modes.py --host 192.168.4.1 --expect-mode standard --with-http
python scripts/test_device_modes.py --host 192.168.4.1 --expect-mode performance
python scripts/test_device_modes.py --host 192.168.4.1 --expect-mode performance --with-http
```
