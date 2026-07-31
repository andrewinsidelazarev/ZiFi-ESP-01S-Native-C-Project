#pragma once

#include <ESP8266WiFi.h>

#include <stddef.h>
#include <stdint.h>

#include "zifi/uart_transport.hpp"
#include "zifi/vfs_client.hpp"

namespace zifi {

// Односессионный FTP-сервер. Файлы физически лежат на SD-карте ZX Evolution,
// поэтому каждое действие с каталогом или файлом выполняется через VfsClient.
// Класс не применяет String/new во время передачи: на ESP-01S важны не только
// свободные байты, но и отсутствие фрагментации кучи после долгой работы.
class FtpServer {
 public:
  static constexpr uint16_t kPassivePort = 2122;

  FtpServer(UartTransport& transport, VfsClient& vfs);

  // payload совместим с zifi.spg:
  // [port LE16][user\0][password\0], хвост необязателен.
  bool start(const uint8_t* payload, uint16_t length,
             uint16_t& actualPort, char* error, size_t errorSize);
  void stop();
  void poll();

  bool running() const { return running_; }
  uint16_t port() const { return port_; }

  // Ответ для UART-команды FTP_RAM_STATS (0x0A).
  size_t makeRamStats(uint8_t* output, size_t capacity) const;

 private:
  static constexpr size_t kMaxLine = 512;
  static constexpr size_t kMaxPath = 255;
  static constexpr size_t kDataChunk = 512;
  static constexpr size_t kStorSlotSize = 256;
  static constexpr size_t kStorSlotCount = 4;

  void acceptControl();
  void receiveControl();
  void executeCommand(char* line);
  void dropControl(const char* reason = nullptr);
  void sendClientEvent(uint8_t state);
  void sendCommandEvent(const char* command, const char* argument);

  bool reply(const char* text);
  bool replyFormat(const char* format, ...);
  static bool sendAll(WiFiClient& client, const uint8_t* data, size_t length,
                      uint32_t idleTimeoutMs);

  bool normalizePath(const char* argument, char output[kMaxPath + 1]) const;
  bool parsePort(const char* argument, IPAddress& address, uint16_t& port) const;
  bool parseEprt(const char* argument, IPAddress& address, uint16_t& port) const;

  void closePassive();
  void closeData();
  bool openData();
  void enterPassive(bool extended);
  void setActive(const char* argument, bool extended);

  void changeDirectory(const char* argument);
  void sendSize(const char* argument);
  void list(bool namesOnly);
  void retrieve(const char* argument);
  void store(const char* argument);
  void deleteFile(const char* argument);
  void makeDirectory(const char* argument);

  // STOR использует четыре слота по 256 байт. Пока Z80 медленно пишет сектор,
  // idle-hook продолжает читать TCP и не даёт окну ESP8266 схлопнуться.
  void resetStorRing();
  bool prefetchStor();
  static void prefetchStorThunk(void* context);

  UartTransport& transport_;
  VfsClient& vfs_;
  WiFiServer controlServer_;
  WiFiServer passiveServer_;
  WiFiClient controlClient_;
  WiFiClient dataClient_;

  bool running_;
  bool passiveListening_;
  bool loggedIn_;
  bool userAccepted_;
  bool discardLine_;
  bool activeEndpointSet_;
  uint16_t port_;
  uint16_t activePort_;
  IPAddress activeAddress_;
  uint32_t lastControlActivityMs_;

  char user_[33];
  char password_[65];
  char cwd_[kMaxPath + 1];
  char line_[kMaxLine + 1];
  size_t lineLength_;

  uint8_t ioBuffer_[kDataChunk];
  uint8_t storSlots_[kStorSlotCount][kStorSlotSize];
  uint16_t storCounts_[kStorSlotCount];
  uint8_t storReadSlot_;
  uint8_t storFillSlot_;
  uint8_t storQueued_;
  int8_t storActiveSlot_;
  bool storEof_;
  bool storError_;
  uint32_t storReceived_;
  uint32_t storLastProgressMs_;

  uint8_t ramStatCount_;
  uint32_t ramStatAt_[2];
  uint32_t ramStatFree_[2];
};

}  // namespace zifi
