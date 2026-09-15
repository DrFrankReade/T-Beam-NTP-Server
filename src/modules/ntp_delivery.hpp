// Performance mode owns UDP/123 in a blocking, preemptive task. Standard mode
// uses the same packet/clock logic from the cooperative loop.
static portMUX_TYPE ntpClockMux = portMUX_INITIALIZER_UNLOCKED;
static NtpClockSnapshot publishedNtpClock;
static constexpr UBaseType_t NTP_TASK_PRIORITY = 3;
static constexpr BaseType_t NTP_TASK_CORE = 1;
static TaskHandle_t ntpTaskHandle = nullptr;
static bool ntpWorkerStarted = false; // Written only during setup, before loop.
static bool ntpTaskCreateFailed = false;
static std::atomic<int> ntpLastSocketError{0};
static std::atomic<uint32_t> ntpSocketRetries{0};

static void publishNtpClock() {
  // Only the main task reads TinyGPS and clock globals. Do all work before the
  // lock so neither an ISR nor the NTP task waits on parsing or formatting.
  NtpClockSnapshot clock;
  clock.capturedAtMs = millis();
  clock.anchorUnixUsec = static_cast<uint64_t>(clockAnchorEpoch) * 1000000ULL;
  clock.anchorTimerUsec = clockAnchorUsec;
  clock.ppsTimerUsec = lastPpsUsec;
  clock.valid = clockValid;
  clock.ppsDisciplined = clockPpsDisciplined;
  clock.gpsTimeAgeMs = lastNmeaUpdateMs ? clock.capturedAtMs - lastNmeaUpdateMs : UINT32_MAX;
  clock.gpsFixAgeMs = gps.location.isValid() ? gps.location.age() : UINT32_MAX;
  clock.fixValid = gps.location.isValid() && gps.satellites.isValid() && gps.satellites.value() > 0;
  portENTER_CRITICAL(&ntpClockMux);
  publishedNtpClock = clock;
  portEXIT_CRITICAL(&ntpClockMux);
}

static NtpClockSnapshot captureNtpClock() {
  NtpClockSnapshot clock;
  portENTER_CRITICAL(&ntpClockMux);
  clock = publishedNtpClock;
  portEXIT_CRITICAL(&ntpClockMux);
  return clock;
}

static void encodeNtpTimestamp(uint8_t *out, uint64_t unixUsec) {
  uint64_t seconds = unixUsec / 1000000ULL + UNIX_TO_NTP_SECONDS;
  uint64_t fraction = ((unixUsec % 1000000ULL) << 32) / 1000000ULL;
  uint32_t sec32 = static_cast<uint32_t>(seconds);
  uint32_t frac32 = static_cast<uint32_t>(fraction);
  out[0] = sec32 >> 24;
  out[1] = sec32 >> 16;
  out[2] = sec32 >> 8;
  out[3] = sec32;
  out[4] = frac32 >> 24;
  out[5] = frac32 >> 16;
  out[6] = frac32 >> 8;
  out[7] = frac32;
}

static void encodeNtpShort(uint8_t *out, float seconds) {
  uint32_t value = static_cast<uint32_t>(seconds * 65536.0f + 0.5f);
  out[0] = value >> 24;
  out[1] = value >> 16;
  out[2] = value >> 8;
  out[3] = value;
}

static void buildNtpResponse(const uint8_t *request, uint8_t *response,
                             const NtpClockReading &received) {
  memset(response, 0, NTP_PACKET_SIZE);
  uint8_t version = (request[0] >> 3) & 0x07;
  if (version < 3 || version > 4) version = 4;
  response[0] = (version << 3) | 4;
  response[1] = 1;
  response[2] = request[2] ? request[2] : 6;
  response[3] = static_cast<uint8_t>(received.ppsLocked ? -20 : -10);
  encodeNtpShort(response + 4, 0.0f);
  encodeNtpShort(response + 8, received.ppsLocked ? 0.001f : 0.250f);
  response[12] = 'G';
  response[13] = 'P';
  response[14] = 'S';
  response[15] = received.ppsLocked ? 0x00 : 'N';
  memcpy(response + 24, request + 40, 8);
  encodeNtpTimestamp(response + 16, received.referenceUnixUsec);
  encodeNtpTimestamp(response + 32, received.unixUsec);
}

static bool prepareNtpResponse(const uint8_t *request, uint8_t *response,
                               const NtpClockSnapshot &clock, uint32_t recvMs,
                               uint64_t recvTimerUsec) {
  ntpRequestCount.fetch_add(1);
  NtpClockReading received;
  if (!readNtpClockAt(clock, recvMs, recvTimerUsec, received)) {
    ntpSuppressedCount.fetch_add(1);
    return false;
  }
  buildNtpResponse(request, response, received);
  return true;
}

static bool stampNtpTransmit(uint8_t *response, const NtpClockSnapshot &clock) {
  NtpClockReading transmitted;
  // Reuse the receive snapshot: concurrent publication cannot split the UTC
  // anchor or move transmit time behind receive time within this response.
  if (!readNtpClockAt(clock, millis(), esp_timer_get_time(), transmitted)) {
    ntpSuppressedCount.fetch_add(1);
    return false;
  }
  encodeNtpTimestamp(response + 40, transmitted.unixUsec);
  return true;
}

static void countNtpSend(bool sent) {
  if (sent) ntpResponseCount.fetch_add(1);
  else ntpSendErrorCount.fetch_add(1);
}

static void processNtp() {
  if (ntpWorkerStarted || !ntpOnline.load()) return;
  for (uint8_t handled = 0; handled < 8; ++handled) {
    if (ntpUdp.parsePacket() <= 0) return;
    uint64_t recvTimerUsec = esp_timer_get_time();
    uint32_t recvMs = millis();
    NtpClockSnapshot clock = captureNtpClock();
    uint8_t request[NTP_PACKET_SIZE];
    int len = ntpUdp.read(request, sizeof(request));
    while (ntpUdp.available()) ntpUdp.read();
    if (len < static_cast<int>(NTP_PACKET_SIZE)) continue;
    uint8_t response[NTP_PACKET_SIZE];
    if (!prepareNtpResponse(request, response, clock, recvMs, recvTimerUsec)) continue;
    if (!ntpUdp.beginPacket(ntpUdp.remoteIP(), ntpUdp.remotePort())) {
      countNtpSend(false);
      continue;
    }
    if (!stampNtpTransmit(response, clock)) continue;
    size_t written = ntpUdp.write(response, sizeof(response));
    bool sent = ntpUdp.endPacket() == 1;
    countNtpSend(written == sizeof(response) && sent);
  }
}

static int openNtpSocket() {
  int fd = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
  if (fd < 0) {
    ntpLastSocketError.store(errno);
    return -1;
  }
  timeval receiveTimeout = {0, 250000};
  timeval sendTimeout = {0, 50000};
  sockaddr_in local = {};
  local.sin_family = AF_INET;
  local.sin_port = htons(NTP_PORT);
  local.sin_addr.s_addr = htonl(INADDR_ANY);
  if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &receiveTimeout, sizeof(receiveTimeout)) != 0 ||
      setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &sendTimeout, sizeof(sendTimeout)) != 0 ||
      bind(fd, reinterpret_cast<sockaddr *>(&local), sizeof(local)) != 0) {
    ntpLastSocketError.store(errno);
    close(fd);
    return -1;
  }
  ntpLastSocketError.store(0);
  return fd;
}

static void ntpDeliveryTask(void *) {
  for (;;) {
    int fd = openNtpSocket();
    if (fd < 0) {
      ntpSocketRetries.fetch_add(1);
      vTaskDelay(pdMS_TO_TICKS(1000));
      continue;
    }
    ntpOnline.store(true);
    uint8_t batch = 0;
    for (;;) {
      uint8_t request[NTP_PACKET_SIZE];
      sockaddr_in peer = {};
      socklen_t peerSize = sizeof(peer);
      // Sleep until lwIP delivers a packet; no millisecond polling or busy loop.
      int len = recvfrom(fd, request, sizeof(request), 0,
                         reinterpret_cast<sockaddr *>(&peer), &peerSize);
      if (len < 0) {
        int error = errno;
        if (error == EAGAIN || error == EWOULDBLOCK || error == EINTR) continue;
        ntpLastSocketError.store(error);
        break;
      }
      uint64_t recvTimerUsec = esp_timer_get_time();
      uint32_t recvMs = millis();
      if (len >= static_cast<int>(NTP_PACKET_SIZE)) {
        NtpClockSnapshot clock = captureNtpClock();
        uint8_t response[NTP_PACKET_SIZE];
        if (prepareNtpResponse(request, response, clock, recvMs, recvTimerUsec) &&
            stampNtpTransmit(response, clock)) {
          int sent = sendto(fd, response, sizeof(response), 0,
                            reinterpret_cast<const sockaddr *>(&peer), peerSize);
          countNtpSend(sent == static_cast<int>(sizeof(response)));
          if (sent < 0) ntpLastSocketError.store(errno);
        }
      }
      // Include malformed and suppressed datagrams: even a flood must allow
      // GPS parsing, power protection, the UI, and the idle watchdog to run.
      if (++batch == 8) {
        batch = 0;
        vTaskDelay(1);
      }
    }
    ntpOnline.store(false);
    close(fd); // Only this task creates, receives on, sends on, or closes fd.
    ntpSocketRetries.fetch_add(1);
    vTaskDelay(pdMS_TO_TICKS(1000));
  }
}

static void startNtp() {
  publishNtpClock();
  if (activePerformanceMode) {
    ntpWorkerStarted = xTaskCreatePinnedToCore(ntpDeliveryTask, "ntpDelivery", 4096,
        nullptr, NTP_TASK_PRIORITY, &ntpTaskHandle, NTP_TASK_CORE) == pdPASS;
    if (ntpWorkerStarted) {
      Serial.println("NTP preemptive worker started: core 1, priority 3");
      return;
    }
    ntpTaskCreateFailed = true;
    Serial.println("NTP task allocation failed; retaining cooperative NTP service");
  }
  ntpOnline.store(ntpUdp.begin(NTP_PORT));
  Serial.printf("NTP cooperative server %s on UDP/%u\n",
                ntpOnline.load() ? "started" : "failed", NTP_PORT);
}

static void writeNtpServiceJson(JsonDocument &doc) {
  JsonObject service = doc.createNestedObject("ntpService");
  service["state"] = ntpOnline.load() ? "listening" : "retrying-or-offline";
  service["preemptive"] = ntpWorkerStarted;
  service["priority"] = ntpWorkerStarted ? NTP_TASK_PRIORITY : 1;
  service["core"] = ntpWorkerStarted ? NTP_TASK_CORE : ARDUINO_RUNNING_CORE;
  service["stackHighWaterBytes"] = ntpWorkerStarted ? uxTaskGetStackHighWaterMark(ntpTaskHandle) : 0;
  service["taskCreateFailed"] = ntpTaskCreateFailed;
  service["socketRetries"] = ntpSocketRetries.load();
  service["lastSocketError"] = ntpLastSocketError.load();
}
