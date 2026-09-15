// Runtime network health monitoring.

static void checkStaHealth() {
  if (networkMode != NetworkMode::Sta) {
    return;
  }
  if (WiFi.status() == WL_CONNECTED) {
    staLostSinceMs = 0;
    return;
  }
  if (staLostSinceMs == 0) {
    staLostSinceMs = millis();
  }
  if (millis() - staLostSinceMs > 60000) {
    // Give transient roaming/driver hiccups a full minute before switching to
    // standalone service. Once AP mode starts, off-grid clients can still get time.
    Serial.println("STA lost for 60 seconds; falling back to AP mode");
    startApMode();
  }
}

