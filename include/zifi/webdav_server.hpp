#pragma once

#include <ESP8266WiFi.h>

#include <stddef.h>
#include <stdint.h>

#include "zifi/vfs_client.hpp"

namespace zifi {

// Минимальный WebDAV class 1 поверх той же VFS, что использует FTP.
// Сервер совместим с прежним webdav_server.py: OPTIONS, PROPFIND, GET, PUT,
// DELETE и MKCOL. Дополнительно HEAD возвращает корректный размер файла.
class WebDavServer {
 public:
  static constexpr uint16_t kDefaultPort = 80;

  explicit WebDavServer(VfsClient& vfs);

  bool start(uint16_t port, char* error, size_t errorSize);
  void stop();
  void poll();
  bool running() const { return running_; }
  uint16_t port() const { return port_; }

 private:
  static constexpr size_t kHeaderSize = 2048;
  static constexpr size_t kMaxPath = 255;
  static constexpr size_t kIoSize = 512;
  static constexpr size_t kUploadSlotSize = 256;
  static constexpr size_t kUploadSlotCount = 4;

  void acceptClient();
  void receiveHeader();
  void closeClient();
  void processRequest(size_t headerLength, size_t bodyOffset);
  bool discardRequestBody(uint32_t contentLength);

  bool sendText(const char* text);
  bool sendBytes(const uint8_t* data, size_t length,
                 uint32_t idleTimeoutMs = 30000);
  bool sendStatus(uint16_t code, const char* reason,
                  const char* extraHeaders = nullptr,
                  uint32_t contentLength = 0);

  bool decodePath(const char* requestTarget, char output[kMaxPath + 1]) const;
  static const char* findHeader(char* headers, const char* wanted);
  static bool parseContentLength(const char* headers, uint32_t& contentLength,
                                 bool& present);
  static bool equalsNoCase(const char* left, const char* right);

  void handleOptions();
  void handlePropfind(const char* path, const char* depth);
  void handleGet(const char* path, bool headersOnly);
  void handlePut(const char* path, uint32_t contentLength,
                 const uint8_t* initialBody, size_t initialLength);
  void handleDelete(const char* path);
  void handleMkcol(const char* path);
  bool sendProp(const char* path, const VfsEntry& entry);
  bool sendEncodedHref(const char* path);

  // Как и FTP STOR, PUT читает TCP во время ожидания VFS_BLOCK. Иначе на
  // медленной SD окно TCP закрывается и крупная загрузка может оборваться.
  void resetUploadRing();
  bool prefetchUpload();
  static void prefetchUploadThunk(void* context);

  VfsClient& vfs_;
  WiFiServer server_;
  WiFiClient client_;
  bool running_;
  uint16_t port_;
  uint32_t acceptedAtMs_;

  uint8_t header_[kHeaderSize + 1];
  size_t headerLength_;
  uint8_t ioBuffer_[kIoSize];

  uint8_t uploadSlots_[kUploadSlotCount][kUploadSlotSize];
  uint16_t uploadCounts_[kUploadSlotCount];
  uint8_t uploadReadSlot_;
  uint8_t uploadFillSlot_;
  uint8_t uploadQueued_;
  int8_t uploadActiveSlot_;
  bool uploadEof_;
  bool uploadError_;
  uint32_t uploadReadBytes_;
  uint32_t uploadWantedBytes_;
  uint32_t uploadLastProgressMs_;
};

}  // namespace zifi
