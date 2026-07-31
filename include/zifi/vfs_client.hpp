#pragma once

#include <stddef.h>
#include <stdint.h>

#include "zifi/uart_transport.hpp"

namespace zifi {

// Описание файла в виртуальной файловой системе Wild Commander.
// Сама SD-карта к ESP-01S не подключена: все операции ниже превращаются в
// двоичные запросы по UART, а выполняет их Z80-плагин.
struct VfsEntry {
  bool isDirectory = false;
  uint32_t size = 0;
  char name[256] = {};
};

class VfsClient {
 public:
  using IdleHook = UartTransport::IdleHook;

  explicit VfsClient(UartTransport& transport);

  bool stat(const char* path, VfsEntry& entry);
  bool openDirectory(const char* path);
  bool readDirectory(VfsEntry& entry, bool& atEnd);

  bool openFile(const char* path, bool forWrite);
  bool readFile(uint8_t* output, size_t capacity, size_t wanted, size_t& received);
  bool writeFile(const uint8_t* data, size_t length,
                 IdleHook idleHook = nullptr, void* idleContext = nullptr);
  bool closeFile(bool commit = true);

  bool remove(const char* path);
  bool makeDirectory(const char* path);

  const char* lastError() const { return lastError_; }

 private:
  static constexpr size_t kBlockSize = 512;
  static constexpr size_t kFirstData = 248;
  static constexpr size_t kContinueData = 252;

  bool request(uint8_t command, const uint8_t* data, uint16_t length,
               uint32_t timeoutMs, PacketView& response,
               IdleHook idleHook = nullptr, void* idleContext = nullptr);
  bool pathRequest(uint8_t command, const char* path, uint32_t timeoutMs,
                   PacketView& response);
  bool flushWriteBlock(size_t rawLength,
                       IdleHook idleHook = nullptr, void* idleContext = nullptr);
  bool checkBlockAck(const PacketView& response, uint8_t sequence,
                     uint16_t accepted);
  void resetWriteState(bool active);
  void setError(const char* format, ...);
  static void handleUnexpected(void* context, const PacketView& packet);

  UartTransport& transport_;
  char lastError_[64];

  // Буферы принадлежат объекту, а не стеку функции. Это предсказуемые 768
  // байт RAM без временных больших аллокаций и без фрагментации кучи.
  uint8_t writeBuffer_[kBlockSize];
  uint8_t fragment_[256];
  size_t writeCount_;
  uint8_t writeSequence_;
  bool writeActive_;
  bool writeFailed_;
};

}  // namespace zifi
