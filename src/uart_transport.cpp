#include "zifi/uart_transport.hpp"

#include <string.h>

namespace zifi {

UartTransport::UartTransport(HardwareSerial& serial) : serial_(serial), parser_() {}

void UartTransport::begin() {
  // RX-буфер больше максимального кадра: даже если Wi-Fi на короткое время
  // занял CPU, полный пакет Z80 не должен потеряться посередине.
  serial_.setRxBufferSize(2048);
  serial_.begin(115200, SERIAL_8N1);
  // HardwareSerial принимает этот флаг только после begin(), когда UART уже
  // создан. Иначе SDK может подмешать свои сообщения в двоичный протокол.
  serial_.setDebugOutput(false);
}

bool UartTransport::poll(PacketView& packet) {
  while (serial_.available() > 0) {
    const int value = serial_.read();
    if (value < 0) {
      break;
    }
    if (parser_.feed(static_cast<uint8_t>(value), millis(), packet)) {
      return true;
    }
  }
  if (serial_.available() == 0) {
    parser_.checkTimeout(millis());
  }
  return false;
}

bool UartTransport::writerThunk(void* context, const uint8_t* data, size_t length) {
  return static_cast<UartTransport*>(context)->writeAll(data, length);
}

bool UartTransport::writeAll(const uint8_t* data, size_t length) {
  size_t offset = 0;
  uint32_t idleSince = millis();
  while (offset < length) {
    // 64 байта меньше аппаратного FIFO. Так lwIP получает управление между
    // кусками, а длинный VFS-пакет не блокирует Wi-Fi на весь кадр.
    const size_t remaining = length - offset;
    const size_t part = remaining < 64 ? remaining : 64;
    const size_t written = serial_.write(data + offset, part);
    if (written != 0) {
      offset += written;
      idleSince = millis();
      yield();
      continue;
    }
    if (static_cast<uint32_t>(millis() - idleSince) >= 2000) {
      return false;
    }
    delay(1);
  }
  return true;
}

bool UartTransport::send(uint8_t command, const uint8_t* data, uint16_t length) {
  return writeFrame(writerThunk, this, command, data, length);
}

bool UartTransport::sendError(const char* text) {
  if (text == nullptr) {
    text = "error";
  }
  const size_t textLength = strlen(text);
  const size_t sendLength = textLength < 48 ? textLength : 48;
  return send(kError, reinterpret_cast<const uint8_t*>(text),
              static_cast<uint16_t>(sendLength));
}

void UartTransport::flush() {
  serial_.flush();
}

bool UartTransport::waitFor(uint8_t wanted, uint32_t timeoutMs, PacketView& packet,
                            IdleHook idleHook, void* idleContext,
                            UnexpectedHandler unexpected,
                            void* unexpectedContext) {
  const uint32_t started = millis();
  // Вычитание беззнаковых millis() намеренно: оно корректно переживает
  // переполнение системного счётчика примерно раз в 49 суток.
  while (static_cast<uint32_t>(millis() - started) < timeoutMs) {
    if (idleHook != nullptr) {
      idleHook(idleContext);
    }
    if (poll(packet)) {
      if (packet.command == wanted) {
        return true;
      }
      if (unexpected != nullptr) {
        unexpected(unexpectedContext, packet);
      }
    } else {
      delay(1);
    }
    yield();
  }
  return false;
}

}  // namespace zifi
