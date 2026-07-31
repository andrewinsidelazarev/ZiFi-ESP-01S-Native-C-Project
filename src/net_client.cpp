#include "zifi/net_client.hpp"

#include <ctype.h>
#include <stdio.h>
#include <string.h>

namespace zifi {
namespace {

void setError(char* error, size_t size, const char* text) {
  if (error != nullptr && size != 0) {
    snprintf(error, size, "%s", text == nullptr ? "error" : text);
  }
}

}  // namespace

NetClient::NetClient()
    : client_(), httpHeader_{}, pending_{}, pendingOffset_(0), pendingLength_(0) {}

bool NetClient::active() {
  return client_.connected() || client_.available() > 0 || pendingLength_ > pendingOffset_;
}

void NetClient::close() {
  client_.stop();
  pendingOffset_ = 0;
  pendingLength_ = 0;
}

bool NetClient::open(const char* host, uint16_t port, char* error, size_t errorSize) {
  close();
  if (host == nullptr || *host == 0) {
    setError(error, errorSize, "no host");
    return false;
  }
  client_.setTimeout(8000);
  client_.setNoDelay(true);
  // Таймаут обязателен: синхронный connect без него может надолго оставить
  // Z80 без ответа при недоступном адресе.
  if (!client_.connect(host, port)) {
    close();
    setError(error, errorSize, "connect failed");
    return false;
  }
  setError(error, errorSize, "");
  return true;
}

bool NetClient::sendAll(const uint8_t* data, size_t length,
                        char* error, size_t errorSize) {
  if (!active()) {
    setError(error, errorSize, "not open");
    return false;
  }
  size_t offset = 0;
  uint32_t idleSince = millis();
  while (offset < length) {
    const size_t written = client_.write(data + offset, length - offset);
    if (written != 0) {
      offset += written;
      idleSince = millis();
      yield();
      continue;
    }
    if (!client_.connected() || static_cast<uint32_t>(millis() - idleSince) >= 8000) {
      setError(error, errorSize, "short send");
      return false;
    }
    delay(2);
  }
  setError(error, errorSize, "");
  return true;
}

bool NetClient::receive(uint8_t* output, size_t limit, size_t& received, bool& eof,
                        char* error, size_t errorSize) {
  received = 0;
  eof = false;
  if (output == nullptr || limit == 0) {
    setError(error, errorSize, "receive range");
    return false;
  }

  if (pendingOffset_ < pendingLength_) {
    const size_t pending = pendingLength_ - pendingOffset_;
    received = limit < pending ? limit : pending;
    memcpy(output, pending_ + pendingOffset_, received);
    pendingOffset_ += received;
    if (pendingOffset_ == pendingLength_) {
      pendingOffset_ = pendingLength_ = 0;
    }
    setError(error, errorSize, "");
    return true;
  }

  const int available = client_.available();
  if (available > 0) {
    const size_t have = static_cast<size_t>(available);
    const size_t wanted = limit < have ? limit : have;
    const int count = client_.read(output, wanted);
    if (count < 0) {
      setError(error, errorSize, "recv failed");
      return false;
    }
    received = static_cast<size_t>(count);
    setError(error, errorSize, "");
    return true;
  }

  // connected()==false при пустом входном буфере означает настоящий EOF.
  // Ноль байт при живом сокете — только пауза; Z80 должен спросить ещё раз.
  eof = !client_.connected();
  if (eof) {
    close();
  }
  setError(error, errorSize, "");
  return true;
}

bool NetClient::readHttpHeader(uint16_t& statusCode, uint32_t& contentLength,
                               char* error, size_t errorSize) {
  char* header = httpHeader_;
  size_t used = 0;
  const uint32_t started = millis();
  int bodyAt = -1;

  while (static_cast<uint32_t>(millis() - started) < 10000) {
    while (client_.available() > 0 && used < sizeof(httpHeader_) - 1) {
      const int value = client_.read();
      if (value < 0) {
        break;
      }
      header[used++] = static_cast<char>(value);
      if (used >= 4 && memcmp(header + used - 4, "\r\n\r\n", 4) == 0) {
        bodyAt = static_cast<int>(used);
        break;
      }
    }
    if (bodyAt >= 0) {
      break;
    }
    if (!client_.connected() && client_.available() == 0) {
      setError(error, errorSize, "closed in header");
      return false;
    }
    if (used == sizeof(httpHeader_) - 1) {
      setError(error, errorSize, "header too long");
      return false;
    }
    delay(2);
    yield();
  }
  if (bodyAt < 0) {
    setError(error, errorSize, "header timeout");
    return false;
  }

  header[used] = 0;
  statusCode = 0;
  contentLength = 0;
  const char* firstSpace = strchr(header, ' ');
  if (firstSpace != nullptr) {
    statusCode = static_cast<uint16_t>(strtoul(firstSpace + 1, nullptr, 10));
  }
  const char* line = header;
  while (line < header + bodyAt) {
    const char* next = strstr(line, "\r\n");
    if (next == nullptr) {
      break;
    }
    constexpr char kName[] = "content-length:";
    bool match = static_cast<size_t>(next - line) >= sizeof(kName) - 1;
    for (size_t i = 0; match && i < sizeof(kName) - 1; ++i) {
      match = static_cast<char>(tolower(static_cast<unsigned char>(line[i]))) == kName[i];
    }
    if (match) {
      contentLength = strtoul(line + sizeof(kName) - 1, nullptr, 10);
      break;
    }
    line = next + 2;
  }

  // Заголовок читается по байту, поэтому тело обычно ещё в сокете. Но если
  // стек уже отдал хвост тем же чтением в будущей версии, место для него есть.
  pendingOffset_ = 0;
  pendingLength_ = 0;
  setError(error, errorSize, "");
  return true;
}

bool NetClient::httpGet(const char* host, uint16_t port, const char* path,
                        uint16_t& statusCode, uint32_t& contentLength,
                        char* error, size_t errorSize) {
  if (!open(host, port, error, errorSize)) {
    return false;
  }
  if (path == nullptr || *path == 0) {
    path = "/";
  }
  char request[512];
  const int length = snprintf(request, sizeof(request),
                              "GET %s HTTP/1.0\r\nHost: %s\r\n"
                              "User-Agent: ZiFi (ZX Evo)\r\nAccept: */*\r\n"
                              "Connection: close\r\n\r\n",
                              path, host);
  if (length < 0 || static_cast<size_t>(length) >= sizeof(request)) {
    close();
    setError(error, errorSize, "request too long");
    return false;
  }
  if (!sendAll(reinterpret_cast<const uint8_t*>(request), length, error, errorSize) ||
      !readHttpHeader(statusCode, contentLength, error, errorSize)) {
    close();
    return false;
  }
  return true;
}

bool NetClient::probe(const char* host, uint16_t port, uint16_t& elapsedMs) {
  WiFiClient probe;
  probe.setTimeout(3000);
  const uint32_t started = millis();
  const bool connected = probe.connect(host, port);
  const uint32_t elapsed = millis() - started;
  probe.stop();
  elapsedMs = static_cast<uint16_t>(elapsed < 0xFFFFUL ? elapsed : 0xFFFFUL);
  return connected;
}

}  // namespace zifi
