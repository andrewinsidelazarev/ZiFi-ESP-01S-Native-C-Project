#include "zifi/diagnostics.hpp"

#include <Arduino.h>

#include <stdio.h>
#include <string.h>

#include "zifi/protocol.hpp"

namespace zifi {
namespace {

DiagnosticHook diagnosticHook = nullptr;
void* diagnosticContext = nullptr;

}  // namespace

void setDiagnosticHook(DiagnosticHook hook, void* context) {
  diagnosticHook = hook;
  diagnosticContext = context;
}

void emitDiagnostic(const char* component, const char* message) {
  if (diagnosticHook != nullptr) {
    diagnosticHook(diagnosticContext, component, message);
  }
}

DiagnosticsServer::DiagnosticsServer()
    : server_(kPort),
      running_(false),
      pending_(false),
      lastBeginAttemptMs_(0),
      snapshot_{} {
  copySafeText(snapshot_.component, sizeof(snapshot_.component), "boot");
  copySafeText(snapshot_.message, sizeof(snapshot_.message), "none");
}

void DiagnosticsServer::copySafeText(char* output, size_t capacity,
                                     const char* input) {
  if (output == nullptr || capacity == 0) {
    return;
  }
  size_t used = 0;
  if (input != nullptr) {
    while (*input != 0 && used + 1 < capacity) {
      const uint8_t byte = static_cast<uint8_t>(*input++);
      // Каждое поле занимает одну строку key=value. Управляющие символы и '='
      // заменяем, чтобы повреждённая внешняя строка не подделала другое поле.
      output[used++] = byte >= 32 && byte <= 126 && byte != '='
                           ? static_cast<char>(byte)
                           : ' ';
    }
  }
  output[used] = 0;
}

const char* DiagnosticsServer::commandName(uint8_t command) {
  switch (command) {
    case kEcho: return "ECHO";
    case kWifiConnect: return "WIFI_CONNECT";
    case kSysInfo: return "SYS_INFO";
    case kWifiIni: return "WIFI_INI";
    case kPing: return "PING";
    case kGetStep: return "GET_STEP";
    case kFtpStart: return "FTP_START";
    case kFtpStop: return "FTP_STOP";
    case kUpdateStart: return "UPDATE_START";
    case kUpdateStop: return "UPDATE_STOP";
    case kFtpRamStats: return "FTP_RAM_STATS";
    case kSysReset: return "SYS_RESET";
    case kNetOpen: return "NET_OPEN";
    case kNetSend: return "NET_SEND";
    case kNetRecv: return "NET_RECV";
    case kNetClose: return "NET_CLOSE";
    case kNetHttpGet: return "NET_HTTP_GET";
    case kNetPing: return "NET_PING";
    case kNetIpConfig: return "IPCONFIG";
    case kNetNtp: return "NTP";
    case kVfsStat: return "VFS_STAT";
    case kVfsOpenDir: return "VFS_OPENDIR";
    case kVfsReadDir: return "VFS_READDIR";
    case kVfsOpen: return "VFS_OPEN";
    case kVfsRead: return "VFS_READ";
    case kVfsWriteLegacy: return "VFS_WRITE";
    case kVfsClose: return "VFS_CLOSE";
    case kVfsDelete: return "VFS_DELETE";
    case kVfsMkdir: return "VFS_MKDIR";
    case kVfsBlock: return "VFS_BLOCK";
    default: return "UNKNOWN";
  }
}

void DiagnosticsServer::capture(const char* component, const char* message,
                                const DiagnosticRuntime& runtime) {
  ++snapshot_.sequence;
  snapshot_.capturedMs = millis();
  snapshot_.freeHeap = ESP.getFreeHeap();
  snapshot_.maxFreeBlock = ESP.getMaxFreeBlockSize();
  snapshot_.heapFragmentation = ESP.getHeapFragmentation();
  snapshot_.freeStack = ESP.getFreeContStack();
  snapshot_.wifiStatus = static_cast<uint8_t>(WiFi.status());
  snapshot_.rssi = WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0;
  const rst_info* reset = ESP.getResetInfoPtr();
  snapshot_.resetReason = reset == nullptr ? 0xFF : reset->reason;
  snapshot_.lastCommand = runtime.lastCommand;
  snapshot_.services = runtime.services;
  snapshot_.configChecksum = runtime.configChecksum;
  snapshot_.uartBadChecksum = runtime.uartBadChecksum;
  snapshot_.uartResync = runtime.uartResync;

  const IPAddress ip = WiFi.localIP();
  for (uint8_t index = 0; index < 4; ++index) {
    snapshot_.ip[index] = ip[index];
  }
  copySafeText(snapshot_.component, sizeof(snapshot_.component), component);
  copySafeText(snapshot_.message, sizeof(snapshot_.message), message);
  // Снимок boot/none доступен как начальное состояние, но listener ради него
  // не держим. Реальный сокет появляется лениво только после ошибки.
  if (message != nullptr && strcmp(message, "none") != 0) {
    if (!pending_) {
      lastBeginAttemptMs_ = 0;
    }
    pending_ = true;
  }
}

bool DiagnosticsServer::sendAll(WiFiClient& client, const uint8_t* data,
                                size_t length) {
  size_t offset = 0;
  uint32_t idleSince = millis();
  while (offset < length) {
    const size_t written = client.write(data + offset, length - offset);
    if (written != 0) {
      offset += written;
      idleSince = millis();
      yield();
      continue;
    }
    if (!client.connected() ||
        static_cast<uint32_t>(millis() - idleSince) >= 2000) {
      return false;
    }
    delay(1);
  }
  return true;
}

size_t DiagnosticsServer::formatReport(
    char* output, size_t capacity, const DiagnosticRuntime& runtime) const {
  if (output == nullptr || capacity == 0) {
    return 0;
  }
  const IPAddress currentIp = WiFi.localIP();
  const int32_t currentRssi = WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0;
  const int length = snprintf(
      output, capacity,
      "ZIFI-DIAG/1\n"
      "build=%s\n"
      "sequence=%lu\n"
      "component=%s\n"
      "error=%s\n"
      "command=0x%02X\n"
      "command_name=%s\n"
      "captured_uptime_ms=%lu\n"
      "captured_heap_free=%lu\n"
      "captured_heap_max_block=%lu\n"
      "captured_heap_fragmentation_pct=%u\n"
      "captured_stack_free=%lu\n"
      "captured_wifi_status=%u\n"
      "captured_ip=%u.%u.%u.%u\n"
      "captured_rssi_dbm=%ld\n"
      "captured_reset_reason=%u\n"
      "captured_services=0x%02X\n"
      "captured_config_crc=%08lX\n"
      "captured_uart_bad_checksum=%lu\n"
      "captured_uart_resync=%lu\n"
      "current_uptime_ms=%lu\n"
      "current_heap_free=%lu\n"
      "current_heap_max_block=%lu\n"
      "current_heap_fragmentation_pct=%u\n"
      "current_stack_free=%lu\n"
      "current_wifi_status=%u\n"
      "current_ip=%u.%u.%u.%u\n"
      "current_rssi_dbm=%ld\n"
      "current_services=0x%02X\n"
      "current_config_crc=%08lX\n"
      "current_uart_bad_checksum=%lu\n"
      "current_uart_resync=%lu\n",
      ZIFI_BUILD_VERSION,
      static_cast<unsigned long>(snapshot_.sequence),
      snapshot_.component, snapshot_.message,
      snapshot_.lastCommand, commandName(snapshot_.lastCommand),
      static_cast<unsigned long>(snapshot_.capturedMs),
      static_cast<unsigned long>(snapshot_.freeHeap),
      static_cast<unsigned long>(snapshot_.maxFreeBlock),
      snapshot_.heapFragmentation,
      static_cast<unsigned long>(snapshot_.freeStack),
      snapshot_.wifiStatus,
      snapshot_.ip[0], snapshot_.ip[1], snapshot_.ip[2], snapshot_.ip[3],
      static_cast<long>(snapshot_.rssi), snapshot_.resetReason,
      snapshot_.services,
      static_cast<unsigned long>(snapshot_.configChecksum),
      static_cast<unsigned long>(snapshot_.uartBadChecksum),
      static_cast<unsigned long>(snapshot_.uartResync),
      static_cast<unsigned long>(millis()),
      static_cast<unsigned long>(ESP.getFreeHeap()),
      static_cast<unsigned long>(ESP.getMaxFreeBlockSize()),
      ESP.getHeapFragmentation(),
      static_cast<unsigned long>(ESP.getFreeContStack()),
      static_cast<unsigned>(WiFi.status()),
      currentIp[0], currentIp[1], currentIp[2], currentIp[3],
      static_cast<long>(currentRssi), runtime.services,
      static_cast<unsigned long>(runtime.configChecksum),
      static_cast<unsigned long>(runtime.uartBadChecksum),
      static_cast<unsigned long>(runtime.uartResync));
  if (length <= 0 || static_cast<size_t>(length) >= capacity) {
    output[0] = 0;
    return 0;
  }
  return static_cast<size_t>(length);
}

void DiagnosticsServer::poll(uint8_t* scratch, size_t capacity,
                             const DiagnosticRuntime& runtime) {
  if (WiFi.status() != WL_CONNECTED) {
    stop();
    return;
  }
  if (!pending_) {
    stop();
    return;
  }
  if (!running_) {
    const uint32_t now = millis();
    if (lastBeginAttemptMs_ != 0 &&
        static_cast<uint32_t>(now - lastBeginAttemptMs_) < 5000) {
      return;
    }
    lastBeginAttemptMs_ = now;
    server_.begin(kPort, 1);
    server_.setNoDelay(true);
    running_ = server_.status() == LISTEN;
    if (!running_) {
      server_.stop();
      return;
    }
  }
  if (!server_.hasClient()) {
    return;
  }

  WiFiClient client = server_.accept();
  if (!client) {
    return;
  }
  client.setNoDelay(true);
  const size_t bodyLength = formatReport(
      reinterpret_cast<char*>(scratch), capacity, runtime);
  char header[160];
  const int headerLength = snprintf(
      header, sizeof(header),
      "HTTP/1.1 %s\r\n"
      "Content-Type: text/plain; charset=utf-8\r\n"
      "Content-Length: %u\r\n"
      "Cache-Control: no-store\r\n"
      "Connection: close\r\n\r\n",
      bodyLength == 0 ? "500 Report Overflow" : "200 OK",
      static_cast<unsigned>(bodyLength));
  bool sent = false;
  if (headerLength > 0 && static_cast<size_t>(headerLength) < sizeof(header)) {
    sent = sendAll(client, reinterpret_cast<const uint8_t*>(header),
                   static_cast<size_t>(headerLength));
    if (bodyLength != 0) {
      sent = sent && sendAll(client, scratch, bodyLength);
    }
  }
  client.flush(250);
  client.stop();
  if (sent && bodyLength != 0) {
    // Endpoint одноразовый: после успешного чтения закрываем listener и
    // возвращаем его lwIP-ресурсы heap. Следующая ошибка откроет его снова.
    pending_ = false;
    stop();
  }
}

void DiagnosticsServer::stop() {
  if (running_) {
    server_.stop();
  }
  running_ = false;
}

}  // namespace zifi
