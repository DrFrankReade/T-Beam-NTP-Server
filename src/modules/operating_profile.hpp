// Profiles are latched once at boot. GPS/PPS uses the same monotonic microsecond
// timer in both profiles; CPU speed changes servicing latency, not UTC units.
static const char *operatingProfileName(bool performance) {
  return performance ? "performance" : "standard";
}

static uint32_t operatingCpuMhz() {
  return activePerformanceMode ? 240 : 80;
}

static uint32_t operatingLoopDelayMs() {
  return activePerformanceMode ? 1 : 10;
}

static void applyBootOperatingProfile() {
  activePerformanceMode = settings.performanceMode;
  bool applied = setCpuFrequencyMhz(operatingCpuMhz());
  Serial.printf("Operating profile: %s; CPU requested=%u actual=%u MHz; loop delay=%u ms%s\n",
                operatingProfileName(activePerformanceMode), operatingCpuMhz(),
                getCpuFrequencyMhz(), operatingLoopDelayMs(), applied ? "" : " (clock change failed)");
}

static const char *wifiPowerSaveName() {
  wifi_ps_type_t mode;
  if (esp_wifi_get_ps(&mode) != ESP_OK) {
    return "unknown";
  }
  return mode == WIFI_PS_NONE ? "none" : mode == WIFI_PS_MIN_MODEM ? "minimum" : "maximum";
}

static void applyOperatingWifiPolicy(bool station) {
  // Modem sleep saves receive power only while connected to another AP. Our
  // standalone AP must keep its radio awake to serve clients in either profile.
  wifi_ps_type_t mode = !activePerformanceMode && station ? WIFI_PS_MIN_MODEM : WIFI_PS_NONE;
  WiFi.setSleep(mode);
  Serial.printf("Operating WiFi policy: requested=%s actual=%s\n",
                mode == WIFI_PS_NONE ? "none" : "minimum", wifiPowerSaveName());
}

static void writeOperatingProfileJson(JsonDocument &doc) {
  JsonObject profile = doc.createNestedObject("performance");
  profile["activeMode"] = operatingProfileName(activePerformanceMode);
  profile["configuredMode"] = operatingProfileName(settings.performanceMode);
  profile["rebootRequired"] = settings.performanceMode != activePerformanceMode;
  profile["requestedCpuMhz"] = operatingCpuMhz();
  profile["cpuMhz"] = getCpuFrequencyMhz();
  profile["wifiPowerSave"] = wifiPowerSaveName();
  profile["loopDelayMs"] = operatingLoopDelayMs();
}
