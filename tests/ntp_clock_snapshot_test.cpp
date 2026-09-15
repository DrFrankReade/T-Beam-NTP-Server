#include "../src/modules/ntp_clock_snapshot.hpp"

#include <cstdio>
#include <cstdlib>
#include <initializer_list>

static void check(bool condition, const char *message) {
  if (!condition) {
    std::fprintf(stderr, "FAIL: %s\n", message);
    std::exit(1);
  }
}

static NtpClockSnapshot freshClock() {
  NtpClockSnapshot clock;
  clock.anchorUnixUsec = 1750000000123456ULL;
  clock.anchorTimerUsec = 10000000ULL;
  clock.ppsTimerUsec = clock.anchorTimerUsec;
  clock.capturedAtMs = 1000;
  clock.gpsTimeAgeMs = clock.gpsFixAgeMs = 0;
  clock.valid = clock.fixValid = clock.ppsDisciplined = true;
  return clock;
}

static void reject(const NtpClockSnapshot &clock, uint32_t ms, uint64_t us,
                   const char *message) {
  NtpClockReading reading;
  reading.unixUsec = reading.referenceUnixUsec = 123;
  reading.ppsLocked = true;
  check(!readNtpClockAt(clock, ms, us, reading), message);
  check(reading.unixUsec == 0 && reading.referenceUnixUsec == 0 &&
            !reading.ppsLocked, "rejection clears all output fields");
}

int main() {
  NtpClockSnapshot clock = freshClock();
  NtpClockReading reading;
  check(readNtpClockAt(clock, 2234, 11234567, reading), "fresh clock reads");
  check(reading.unixUsec == 1750000001358023ULL &&
            reading.referenceUnixUsec == 1750000000123456ULL,
        "microsecond interpolation preserves the anchor reference");
  clock.valid = false;
  reject(clock, 1000, 10000000, "invalid clock rejected");
  clock = freshClock();
  clock.fixValid = false;
  reject(clock, 1000, 10000000, "missing fix rejected");
  clock = freshClock();
  reject(clock, 1000, 9999999, "timer before anchor rejected");

  // Each health input independently expires strictly after ten seconds.
  for (bool checkFix : {false, true}) {
    clock = freshClock();
    (checkFix ? clock.gpsFixAgeMs : clock.gpsTimeAgeMs) = 9000;
    check(readNtpClockAt(clock, 2000, 11000000, reading),
          "GPS age at exactly ten seconds accepted");
    reject(clock, 2001, 11001000, "GPS age beyond ten seconds rejected");
    (checkFix ? clock.gpsFixAgeMs : clock.gpsTimeAgeMs) = UINT32_MAX;
    reject(clock, 1001, 10001000, "unknown GPS age cannot wrap into freshness");
  }
  clock = freshClock();
  clock.gpsFixAgeMs = 9000;
  reject(clock, 2001, 11001000, "fix ages out before republishing");
  clock.capturedAtMs = 2001;
  clock.gpsFixAgeMs = 10001;
  reject(clock, 2001, 11001000, "republishing stale fix cannot refresh it");

  clock = freshClock();
  clock.capturedAtMs = UINT32_MAX - 100;
  clock.gpsTimeAgeMs = clock.gpsFixAgeMs = 9849;
  check(readNtpClockAt(clock, 50, 10151000, reading),
        "millis wrap preserves elapsed age at freshness boundary");
  check(reading.unixUsec == clock.anchorUnixUsec + 151000,
        "millis wrap preserves timer interpolation");
  reject(clock, 51, 10152000, "GPS expires across millis wrap");

  clock = freshClock();
  clock.ppsTimerUsec = 8000000;
  check(readNtpClockAt(clock, 1500, 10500000, reading) && reading.ppsLocked,
        "PPS edge age exactly 2.5 seconds remains locked");
  check(readNtpClockAt(clock, 1500, 10500001, reading) && !reading.ppsLocked,
        "PPS age uses actual edge, not fresh anchor or publication time");
  clock.ppsTimerUsec = 10000001;
  check(readNtpClockAt(clock, 1000, 10000000, reading) && !reading.ppsLocked,
        "future PPS edge cannot claim lock");
  clock.ppsTimerUsec = 0;
  check(readNtpClockAt(clock, 1000, 10000000, reading) && !reading.ppsLocked,
        "missing PPS edge cannot claim lock");

  NtpClockSnapshot published = freshClock();
  const NtpClockSnapshot packetClock = published;
  NtpClockReading received, transmitted;
  check(readNtpClockAt(packetClock, 1001, 10001000, received), "receive reads copy");
  published.anchorUnixUsec += 5000000;
  published.valid = false;
  check(readNtpClockAt(packetClock, 1002, 10002000, transmitted),
        "transmit uses same copy despite publisher replacement");
  check(transmitted.unixUsec - received.unixUsec == 1000 &&
            transmitted.referenceUnixUsec == received.referenceUnixUsec,
        "one packet has consistent receive, transmit, and reference timestamps");
  reject(published, 1002, 10002000, "replacement state differs from saved copy");
  std::puts("PASS: NTP snapshot interpolation, health expiry, wrap, PPS age, and packet consistency");
  return 0;
}
