#include "zifi/ota_server.hpp"

#include <Arduino.h>
#include <Updater.h>

#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "zifi/diagnostics.hpp"

namespace zifi {
namespace {

constexpr uint32_t kBeginTimeoutMs = 10000;
constexpr uint32_t kDataIdleTimeoutMs = 30000;

void setExternalError(char* error, size_t errorSize, const char* text) {
  if (error != nullptr && errorSize != 0) {
    snprintf(error, errorSize, "%s", text);
  }
}

int hexValue(char ch) {
  if (ch >= '0' && ch <= '9') {
    return ch - '0';
  }
  if (ch >= 'a' && ch <= 'f') {
    return ch - 'a' + 10;
  }
  if (ch >= 'A' && ch <= 'F') {
    return ch - 'A' + 10;
  }
  return -1;
}

}  // namespace

OtaServer::OtaServer()
    : server_(kDefaultPort),
      client_(),
      running_(false),
      port_(kDefaultPort),
      acceptedAtMs_(0),
      line_{},
      lineLength_(0),
      chunk_{},
      shaContext_{} {}

bool OtaServer::start(uint16_t port, char* error, size_t errorSize) {
  stop();
  if (port == 0 || WiFi.status() != WL_CONNECTED) {
    setExternalError(error, errorSize,
                     port == 0 ? "ota port zero" : "ota no wifi");
    return false;
  }
  port_ = port;
  server_.begin(port_, 1);
  server_.setNoDelay(true);
  if (server_.status() != LISTEN) {
    server_.stop();
    setExternalError(error, errorSize, "ota listen failed");
    return false;
  }
  running_ = true;
  setExternalError(error, errorSize, "");
  return true;
}

void OtaServer::closeClient() {
  if (client_) {
    client_.stop();
  }
  client_ = WiFiClient();
  lineLength_ = 0;
}

void OtaServer::stop() {
  closeClient();
  server_.stop();
  running_ = false;
}

bool OtaServer::sendText(const char* text) {
  if (!client_ || text == nullptr) {
    return false;
  }
  if (strncmp(text, "ERR ", 4) == 0) {
    emitDiagnostic("ota", text + 4);
  }
  const size_t length = strlen(text);
  size_t offset = 0;
  uint32_t idleSince = millis();
  while (offset < length) {
    const size_t written = client_.write(
        reinterpret_cast<const uint8_t*>(text) + offset, length - offset);
    if (written != 0) {
      offset += written;
      idleSince = millis();
      yield();
      continue;
    }
    if (!client_.connected() ||
        static_cast<uint32_t>(millis() - idleSince) >= 5000) {
      return false;
    }
    delay(2);
  }
  return true;
}

bool OtaServer::sendFormat(const char* format, ...) {
  char text[160];
  va_list arguments;
  va_start(arguments, format);
  const int length = vsnprintf(text, sizeof(text), format, arguments);
  va_end(arguments);
  return length > 0 && static_cast<size_t>(length) < sizeof(text) &&
         sendText(text);
}

void OtaServer::acceptClient() {
  if (!server_.hasClient()) {
    return;
  }
  WiFiClient guest = server_.accept();
  if (!guest) {
    return;
  }
  if (client_ && (client_.connected() || client_.available() > 0)) {
    emitDiagnostic("ota", "busy");
    guest.write(reinterpret_cast<const uint8_t*>("ERR busy\n"), 9);
    guest.stop();
    return;
  }
  closeClient();
  client_ = guest;
  client_.setNoDelay(true);
  client_.setTimeout(kDataIdleTimeoutMs);
  acceptedAtMs_ = millis();
  lineLength_ = 0;
  // max — реальное свободное место между текущим sketch и LittleFS. Сам
  // Update.begin ещё раз проверит выравнивание обоих образов по 4-КБ секторам.
  sendFormat("ZIFI-OTA/1 %s %lu\n", ZIFI_BUILD_VERSION,
             static_cast<unsigned long>(ESP.getFreeSketchSpace()));
}

bool OtaServer::parseSha256(const char* text, uint8_t output[32]) {
  if (text == nullptr || strlen(text) != 64) {
    return false;
  }
  for (size_t i = 0; i < 32; ++i) {
    const int high = hexValue(text[i * 2]);
    const int low = hexValue(text[i * 2 + 1]);
    if (high < 0 || low < 0) {
      return false;
    }
    output[i] = static_cast<uint8_t>((high << 4) | low);
  }
  return true;
}

bool OtaServer::receiveFirmware(uint32_t size,
                                const uint8_t expectedSha[32]) {
  if (size == 0 || size > ESP.getFreeSketchSpace()) {
    sendText("ERR image does not fit\n");
    return false;
  }
  // begin() только выделяет staging-область. До успешного end() bootloader
  // продолжит загружать старый образ даже при reset или пропадании питания.
  if (!Update.begin(size, U_FLASH)) {
    sendFormat("ERR update begin %u\n", Update.getError());
    return false;
  }
  br_sha256_init(&shaContext_);
  if (!sendFormat("READY %u\n", static_cast<unsigned>(kChunkSize))) {
    Update.end(false);  // данных ещё нет: end сбросит внутренний буфер.
    return false;
  }

  uint32_t received = 0;
  uint32_t idleSince = millis();
  while (received < size) {
    const int available = client_.available();
    if (available > 0) {
      const uint32_t remaining = size - received;
      size_t wanted = static_cast<size_t>(available) < sizeof(chunk_)
                          ? static_cast<size_t>(available)
                          : sizeof(chunk_);
      if (wanted > remaining) {
        wanted = static_cast<size_t>(remaining);
      }
      const int count = client_.read(chunk_, wanted);
      if (count <= 0) {
        sendText("ERR socket read\n");
        Update.end(false);
        return false;
      }
      // Сначала пишем staging, затем включаем эти байты в SHA. При короткой
      // записи digest не должен выглядеть как digest полного принятого файла.
      if (Update.write(chunk_, static_cast<size_t>(count)) !=
          static_cast<size_t>(count)) {
        sendFormat("ERR flash write %u\n", Update.getError());
        Update.end(false);
        return false;
      }
      br_sha256_update(&shaContext_, chunk_, static_cast<size_t>(count));
      received += static_cast<uint32_t>(count);
      idleSince = millis();
      yield();
      continue;
    }
    if (!client_.connected()) {
      sendFormat("ERR short image %lu/%lu\n",
                 static_cast<unsigned long>(received),
                 static_cast<unsigned long>(size));
      Update.end(false);
      return false;
    }
    if (static_cast<uint32_t>(millis() - idleSince) >= kDataIdleTimeoutMs) {
      sendFormat("ERR data timeout %lu/%lu\n",
                 static_cast<unsigned long>(received),
                 static_cast<unsigned long>(size));
      Update.end(false);
      return false;
    }
    delay(2);
    yield();
  }

  uint8_t actualSha[32];
  br_sha256_out(&shaContext_, actualSha);
  uint8_t difference = 0;
  for (size_t i = 0; i < sizeof(actualSha); ++i) {
    difference |= actualSha[i] ^ expectedSha[i];
  }
  if (difference != 0) {
    // Полный образ уже в staging, поэтому обычный end(false) активировал бы
    // его. Не вызываем end: сообщаем ошибку и перезапускаемся. Boot-команда не
    // создана, значит останется текущая проверенная прошивка.
    sendText("ERR sha256 mismatch\n");
    client_.flush(1000);
    delay(100);
    ESP.restart();
    return false;  // Для компилятора; после restart сюда не возвращаемся.
  }

  if (!Update.end(false)) {
    sendFormat("ERR update end %u\n", Update.getError());
    return false;
  }
  char digest[65];
  static constexpr char kHex[] = "0123456789abcdef";
  for (size_t i = 0; i < sizeof(actualSha); ++i) {
    digest[i * 2] = kHex[actualSha[i] >> 4];
    digest[i * 2 + 1] = kHex[actualSha[i] & 0x0F];
  }
  digest[64] = 0;
  sendFormat("OK %s\n", digest);
  client_.flush(1000);
  delay(250);
  ESP.restart();
  return true;
}

void OtaServer::processBegin() {
  if (strncmp(line_, "BEGIN ", 6) != 0) {
    sendText("ERR expected BEGIN\n");
    closeClient();
    return;
  }
  char* sizeText = line_ + 6;
  char* space = strchr(sizeText, ' ');
  if (space == nullptr) {
    sendText("ERR bad BEGIN\n");
    closeClient();
    return;
  }
  *space++ = 0;
  char* tail = nullptr;
  const unsigned long parsedSize = strtoul(sizeText, &tail, 10);
  uint8_t expectedSha[32];
  if (tail == sizeText || *tail != 0 || parsedSize == 0 ||
      !parseSha256(space, expectedSha)) {
    sendText("ERR bad BEGIN\n");
    closeClient();
    return;
  }
  receiveFirmware(static_cast<uint32_t>(parsedSize), expectedSha);
  closeClient();
}

void OtaServer::receiveBeginLine() {
  if (!client_) {
    return;
  }
  while (client_.available() > 0) {
    const int value = client_.read();
    if (value < 0) {
      break;
    }
    if (value == '\r') {
      continue;
    }
    if (value == '\n') {
      line_[lineLength_] = 0;
      processBegin();
      return;
    }
    if (lineLength_ >= kLineSize) {
      sendText("ERR line too long\n");
      closeClient();
      return;
    }
    line_[lineLength_++] = static_cast<char>(value);
  }
  if (static_cast<uint32_t>(millis() - acceptedAtMs_) >= kBeginTimeoutMs) {
    sendText("ERR BEGIN timeout\n");
    closeClient();
  } else if (client_.available() == 0 && !client_.connected()) {
    closeClient();
  }
}

void OtaServer::poll() {
  if (!running_) {
    return;
  }
  acceptClient();
  receiveBeginLine();
}

}  // namespace zifi
