#pragma once

#include <ESP8266WiFi.h>

#include <stddef.h>
#include <stdint.h>

namespace zifi {

// Биты активных подсистем сохраняются дважды: в момент ошибки и в момент,
// когда инженер читает http://IP:8268/. Это сразу показывает, успел ли сервер
// закрыться после сбоя или продолжает работать.
enum DiagnosticService : uint8_t {
  kDiagnosticFtp = 1 << 0,
  kDiagnosticWebDav = 1 << 1,
  kDiagnosticOta = 1 << 2,
  kDiagnosticNetClient = 1 << 3,
};

struct DiagnosticRuntime {
  uint8_t lastCommand = 0;
  uint8_t services = 0;
  uint32_t configChecksum = 0;
  uint32_t uartBadChecksum = 0;
  uint32_t uartResync = 0;
};

// Все модули сообщают ошибку через маленький callback. Глобальный hook не
// выделяет память и не связывает FTP/VFS/OTA с классом Application.
using DiagnosticHook = void (*)(void* context, const char* component,
                                const char* message);

void setDiagnosticHook(DiagnosticHook hook, void* context);
void emitDiagnostic(const char* component, const char* message);

// Диагностический HTTP endpoint. Он не пишет ничего в UART и не меняет старый
// ZiFi-протокол. Ответ — простой text/plain, чтобы его можно было прочитать
// браузером, curl или непосредственно из Codex без отдельной программы.
class DiagnosticsServer {
 public:
  static constexpr uint16_t kPort = 8268;

  DiagnosticsServer();

  // capture() только копирует данные в BSS. Сетевые операции выполняются позже
  // из poll(), поэтому даже ошибка при почти исчерпанной куче не углубляется
  // попыткой немедленно открыть новый сокет.
  void capture(const char* component, const char* message,
               const DiagnosticRuntime& runtime);
  void poll(uint8_t* scratch, size_t capacity,
            const DiagnosticRuntime& runtime);
  void stop();

  bool running() const { return running_; }
  uint32_t sequence() const { return snapshot_.sequence; }

 private:
  struct Snapshot {
    uint32_t sequence;
    uint32_t capturedMs;
    uint32_t freeHeap;
    uint32_t maxFreeBlock;
    uint32_t freeStack;
    uint32_t configChecksum;
    uint32_t uartBadChecksum;
    uint32_t uartResync;
    int32_t rssi;
    uint8_t heapFragmentation;
    uint8_t wifiStatus;
    uint8_t resetReason;
    uint8_t lastCommand;
    uint8_t services;
    uint8_t ip[4];
    char component[16];
    char message[96];
  };

  static void copySafeText(char* output, size_t capacity, const char* input);
  static const char* commandName(uint8_t command);
  static bool sendAll(WiFiClient& client, const uint8_t* data, size_t length);
  size_t formatReport(char* output, size_t capacity,
                      const DiagnosticRuntime& runtime) const;

  WiFiServer server_;
  bool running_;
  bool pending_;
  uint32_t lastBeginAttemptMs_;
  Snapshot snapshot_;
};

}  // namespace zifi
