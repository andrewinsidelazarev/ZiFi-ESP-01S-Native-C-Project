#pragma once

#include <Arduino.h>

#include "zifi/protocol.hpp"

namespace zifi {

// Единственный владелец UART0. Любая печать через Serial запрещена: Z80
// воспримет текст отладки как начало двоичного пакета и потеряет синхронизацию.
class UartTransport {
 public:
  using IdleHook = void (*)(void* context);
  using UnexpectedHandler = void (*)(void* context, const PacketView& packet);

  explicit UartTransport(HardwareSerial& serial);

  void begin();
  bool poll(PacketView& packet);
  bool send(uint8_t command, const uint8_t* data = nullptr, uint16_t length = 0);
  bool sendAck() { return send(kAck); }
  bool sendError(const char* text);
  void flush();

  // Ждёт ответ Z80 на VFS-команду. idleHook нужен STOR: пока Wild Commander
  // пишет SD, ESP продолжает освобождать TCP-окно в заранее выделенное кольцо.
  bool waitFor(uint8_t wanted, uint32_t timeoutMs, PacketView& packet,
               IdleHook idleHook = nullptr, void* idleContext = nullptr,
               UnexpectedHandler unexpected = nullptr,
               void* unexpectedContext = nullptr);

  const FrameParser& parser() const { return parser_; }

 private:
  static bool writerThunk(void* context, const uint8_t* data, size_t length);
  bool writeAll(const uint8_t* data, size_t length);

  HardwareSerial& serial_;
  FrameParser parser_;
};

}  // namespace zifi

