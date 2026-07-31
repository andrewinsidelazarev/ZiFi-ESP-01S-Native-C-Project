#pragma once

#include <ESP8266WiFi.h>

#include <stddef.h>
#include <stdint.h>

namespace zifi {

// Один TCP-клиент, как AT+CIPMUX=0 в исходной ZiFi. HTTP-заголовок разбирается
// на ESP, а тело остаётся в TCP и вытягивается Z80 командами NET_RECV.
class NetClient {
 public:
  NetClient();

  bool open(const char* host, uint16_t port, char* error, size_t errorSize);
  bool sendAll(const uint8_t* data, size_t length, char* error, size_t errorSize);
  bool receive(uint8_t* output, size_t limit, size_t& received, bool& eof,
               char* error, size_t errorSize);
  bool httpGet(const char* host, uint16_t port, const char* path,
               uint16_t& statusCode, uint32_t& contentLength,
               char* error, size_t errorSize);
  bool probe(const char* host, uint16_t port, uint16_t& elapsedMs);
  void close();
  // Методы WiFiClient::connected/available в Arduino Core не const, поэтому
  // и эта проверка технически не может быть const, хотя состояние ZiFi она
  // логически не меняет.
  bool active();

 private:
  bool readHttpHeader(uint16_t& statusCode, uint32_t& contentLength,
                      char* error, size_t errorSize);

  WiFiClient client_;
  // HTTP-заголовок не кладём на 4-КБ стек ESP8266. Буфер живёт в BSS и
  // переиспользуется между запросами без heap-аллокаций.
  char httpHeader_[2049];
  uint8_t pending_[256];
  size_t pendingOffset_;
  size_t pendingLength_;
};

}  // namespace zifi
