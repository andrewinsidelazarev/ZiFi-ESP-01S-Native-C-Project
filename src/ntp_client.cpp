#include "zifi/ntp_client.hpp"

#include <ESP8266WiFi.h>
#include <WiFiUdp.h>

#include <stdio.h>
#include <string.h>
#include <time.h>

namespace zifi {
namespace {

void setError(char* error, size_t errorSize, const char* text) {
  if (error != nullptr && errorSize != 0) {
    snprintf(error, errorSize, "%s", text);
  }
}

void putTwoDigits(char* output, int value) {
  output[0] = static_cast<char>('0' + (value / 10) % 10);
  output[1] = static_cast<char>('0' + value % 10);
}

}  // namespace

bool queryNtp(int8_t timezoneHours, char output[15],
              char* error, size_t errorSize) {
  if (output == nullptr) {
    return false;
  }
  memcpy(output, "00000000000000", 15);
  if (WiFi.status() != WL_CONNECTED) {
    setError(error, errorSize, "no wifi");
    return false;
  }

  IPAddress address;
  if (WiFi.hostByName("pool.ntp.org", address, 3000) != 1) {
    setError(error, errorSize, "ntp dns");
    return false;
  }

  WiFiUDP udp;
  if (!udp.begin(0)) {
    setError(error, errorSize, "ntp udp");
    return false;
  }
  uint8_t request[48] = {};
  request[0] = 0x1B;  // LI=0, version=3, client mode.
  if (!udp.beginPacket(address, 123) || udp.write(request, sizeof(request)) != sizeof(request) ||
      !udp.endPacket()) {
    udp.stop();
    setError(error, errorSize, "ntp send");
    return false;
  }

  const uint32_t started = millis();
  while (udp.parsePacket() < 48) {
    if (static_cast<uint32_t>(millis() - started) >= 3000) {
      udp.stop();
      setError(error, errorSize, "ntp timeout");
      return false;
    }
    delay(2);
    yield();
  }
  uint8_t response[48];
  if (udp.read(response, sizeof(response)) != sizeof(response)) {
    udp.stop();
    setError(error, errorSize, "ntp short");
    return false;
  }
  udp.stop();

  const uint32_t ntpSeconds = (static_cast<uint32_t>(response[40]) << 24) |
                              (static_cast<uint32_t>(response[41]) << 16) |
                              (static_cast<uint32_t>(response[42]) << 8) |
                              response[43];
  constexpr uint32_t kUnixEpochAt1900 = 2208988800UL;
  time_t local = static_cast<time_t>(ntpSeconds - kUnixEpochAt1900) +
                 static_cast<int32_t>(timezoneHours) * 3600;
  struct tm brokenDown {};
  gmtime_r(&local, &brokenDown);
  // Пишем поле фиксированной длины вручную. snprintf здесь порождает крупный
  // форматтер и предупреждает о теоретических значениях tm за пределами даты.
  int year = brokenDown.tm_year + 1900;
  if (year < 0 || year > 9999) {
    setError(error, errorSize, "ntp year");
    return false;
  }
  output[0] = static_cast<char>('0' + (year / 1000) % 10);
  output[1] = static_cast<char>('0' + (year / 100) % 10);
  output[2] = static_cast<char>('0' + (year / 10) % 10);
  output[3] = static_cast<char>('0' + year % 10);
  putTwoDigits(output + 4, brokenDown.tm_mon + 1);
  putTwoDigits(output + 6, brokenDown.tm_mday);
  putTwoDigits(output + 8, brokenDown.tm_hour);
  putTwoDigits(output + 10, brokenDown.tm_min);
  putTwoDigits(output + 12, brokenDown.tm_sec);
  output[14] = 0;
  setError(error, errorSize, "");
  return true;
}

}  // namespace zifi
