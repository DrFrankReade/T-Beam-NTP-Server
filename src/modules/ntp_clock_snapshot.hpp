#pragma once

#include <stdint.h>

// Plain data only: the UDP task never touches TinyGPS, settings, or UI state.
struct NtpClockSnapshot {
  uint64_t anchorUnixUsec = 0;
  uint64_t anchorTimerUsec = 0;
  uint64_t ppsTimerUsec = 0;
  uint32_t capturedAtMs = 0;
  uint32_t gpsTimeAgeMs = UINT32_MAX;
  uint32_t gpsFixAgeMs = UINT32_MAX;
  bool valid = false;
  bool fixValid = false;
  bool ppsDisciplined = false;
};

struct NtpClockReading {
  uint64_t unixUsec = 0;
  uint64_t referenceUnixUsec = 0;
  bool ppsLocked = false;
};

static bool readNtpClockAt(const NtpClockSnapshot &clock, uint32_t nowMs,
                           uint64_t timerUsec, NtpClockReading &reading) {
  reading = {};
  // Widen before adding ages. A stale fix must not become fresh when the main
  // loop republishes it, or because 32-bit age arithmetic overflows.
  uint64_t elapsedMs = static_cast<uint32_t>(nowMs - clock.capturedAtMs);
  if (!clock.valid || !clock.fixValid || timerUsec < clock.anchorTimerUsec ||
      static_cast<uint64_t>(clock.gpsTimeAgeMs) + elapsedMs > 10000ULL ||
      static_cast<uint64_t>(clock.gpsFixAgeMs) + elapsedMs > 10000ULL) {
    return false;
  }
  reading.unixUsec = clock.anchorUnixUsec + timerUsec - clock.anchorTimerUsec;
  reading.referenceUnixUsec = clock.anchorUnixUsec;
  reading.ppsLocked = clock.ppsDisciplined && clock.ppsTimerUsec != 0 &&
                      timerUsec >= clock.ppsTimerUsec &&
                      timerUsec - clock.ppsTimerUsec <= 2500000ULL;
  return true;
}
