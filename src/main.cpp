#include <Arduino.h>
#include <ESP8266WiFi.h>

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "zifi/config.hpp"
#include "zifi/config_store.hpp"
#include "zifi/diagnostics.hpp"
#include "zifi/ftp_server.hpp"
#include "zifi/net_client.hpp"
#include "zifi/ntp_client.hpp"
#include "zifi/ota_server.hpp"
#include "zifi/protocol.hpp"
#include "zifi/uart_transport.hpp"
#include "zifi/vfs_client.hpp"
#include "zifi/webdav_server.hpp"

namespace zifi {
namespace {

constexpr uint32_t kWifiTimeoutMs = 10000;

class Application {
 public:
  Application()
      : transport_(Serial),
        config_(),
        configStore_(),
        netClient_(),
        vfs_(transport_),
        ftp_(transport_, vfs_),
        webdav_(vfs_),
        ota_(),
        diagnostics_(),
        lastStep_(0),
        lastError_{},
        lastBadChecksum_(0),
        lastResync_(0),
        configStoreReady_(false),
        activeSsid_{},
        activePassword_{},
        configCache_(),
        response_() {}

  void begin();
  void poll();

 private:
  void handle(const PacketView& packet);
  void clearError();
  void reportError(const char* format, ...);
  void captureDiagnostic(const char* component, const char* message);
  DiagnosticRuntime diagnosticRuntime();
  static void diagnosticHook(void* context, const char* component,
                             const char* message);

  bool connectWifi(const char* ssid, const char* password);
  bool ensureWifi(uint32_t timeoutMs);
  void sendWifiResult(uint8_t responseCommand, bool connected);
  void stopStorageServices();
  void stopAllNetworkServices();

  void handleWifiConnect(const PacketView& packet);
  void handleWifiIni(const PacketView& packet);
  void handleSysInfo();
  void handleFtpStart(const PacketView& packet);
  void handleFtpStop();
  void handleUpdateStart();
  void handleUpdateStop();
  void handleFtpRamStats();
  void handleNetOpen(const PacketView& packet);
  void handleNetSend(const PacketView& packet);
  void handleNetReceive(const PacketView& packet);
  void handleNetClose();
  void handleHttpGet(const PacketView& packet);
  void handleNetProbe(const PacketView& packet);
  void handleIpConfig();
  void handleNtp();
  void handleReset();

  static bool copyString(const uint8_t* data, size_t length, size_t offset,
                         char* output, size_t capacity,
                         size_t& nextOffset, bool requireTerminator);
  static void copyIp(uint8_t* output, const IPAddress& address);

  UartTransport transport_;
  IniConfig config_;
  ConfigStore configStore_;
  NetClient netClient_;
  VfsClient vfs_;
  FtpServer ftp_;
  WebDavServer webdav_;
  OtaServer ota_;
  DiagnosticsServer diagnostics_;

  uint8_t lastStep_;
  char lastError_[49];
  uint32_t lastBadChecksum_;
  uint32_t lastResync_;
  bool configStoreReady_;
  char activeSsid_[33];
  char activePassword_[64];

  // Оба буфера выделены один раз в BSS. В обработчиках нет 1-КБ массивов на
  // маленьком системном стеке ESP8266 и нет временных heap-аллокаций.
  uint8_t configCache_[ConfigStore::kMaxIniSize];
  uint8_t response_[kMaxPayload];
};

// Жёсткий бюджет не даёт будущей «маленькой» функции незаметно съесть всю
// RAM статическим буфером. Текущий объект содержит все наши постоянные данные;
// Wi-Fi/lwIP и стек получают оставшуюся область отдельно.
static_assert(sizeof(Application) <= 16 * 1024,
              "Application static RAM budget exceeded");

void Application::clearError() {
  lastError_[0] = 0;
}

DiagnosticRuntime Application::diagnosticRuntime() {
  DiagnosticRuntime runtime;
  runtime.lastCommand = lastStep_;
  if (ftp_.running()) {
    runtime.services |= kDiagnosticFtp;
  }
  if (webdav_.running()) {
    runtime.services |= kDiagnosticWebDav;
  }
  if (ota_.running()) {
    runtime.services |= kDiagnosticOta;
  }
  if (netClient_.active()) {
    runtime.services |= kDiagnosticNetClient;
  }
  runtime.configChecksum = configStore_.checksum();
  runtime.uartBadChecksum = transport_.parser().badChecksumCount();
  runtime.uartResync = transport_.parser().resyncCount();
  return runtime;
}

void Application::captureDiagnostic(const char* component,
                                    const char* message) {
  diagnostics_.capture(component, message, diagnosticRuntime());
}

void Application::diagnosticHook(void* context, const char* component,
                                 const char* message) {
  static_cast<Application*>(context)->captureDiagnostic(component, message);
}

void Application::reportError(const char* format, ...) {
  va_list arguments;
  va_start(arguments, format);
  vsnprintf(lastError_, sizeof(lastError_), format, arguments);
  va_end(arguments);
  transport_.sendError(lastError_);
  emitDiagnostic("app", lastError_);
}

void Application::copyIp(uint8_t* output, const IPAddress& address) {
  for (uint8_t i = 0; i < 4; ++i) {
    output[i] = address[i];
  }
}

bool Application::copyString(const uint8_t* data, size_t length, size_t offset,
                             char* output, size_t capacity,
                             size_t& nextOffset, bool requireTerminator) {
  if (data == nullptr || output == nullptr || capacity == 0 || offset > length) {
    return false;
  }
  size_t end = offset;
  while (end < length && data[end] != 0) {
    ++end;
  }
  if ((requireTerminator && end == length) || end - offset >= capacity) {
    return false;
  }
  memcpy(output, data + offset, end - offset);
  output[end - offset] = 0;
  nextOffset = end < length ? end + 1 : end;
  return true;
}

void Application::begin() {
  // UART и режим без debug включаются первыми: ни Wi-Fi SDK, ни файловая
  // система не должны успеть вывести загрузочный текст поверх протокола ZiFi.
  transport_.begin();
  // Core обычно включает software WDT сам. Явно запускаем его ещё раз и
  // нигде в проекте не отключаем; при полном зависании останется hardware WDT.
  ESP.wdtEnable(0);
  clearError();
  setDiagnosticHook(diagnosticHook, this);
  const rst_info* reset = ESP.getResetInfoPtr();
  if (reset != nullptr && reset->reason >= 1 && reset->reason <= 3) {
    char resetError[96];
    snprintf(resetError, sizeof(resetError),
             "abnormal reset reason %u cause %u epc1 %08lX addr %08lX",
             reset->reason, reset->exccause,
             static_cast<unsigned long>(reset->epc1),
             static_cast<unsigned long>(reset->excvaddr));
    captureDiagnostic("reset", resetError);
  } else {
    captureDiagnostic("boot", "none");
  }

  // Учетные данные хранит наш проверяемый zifi.ini. persistent(false) не даёт
  // Wi-Fi SDK дополнительно перезаписывать собственный сектор при каждом boot.
  WiFi.persistent(false);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);

  char error[64];
  configStoreReady_ = configStore_.begin(error, sizeof(error));
  if (configStoreReady_) {
    size_t savedLength = 0;
    const bool loaded = configStore_.load(
        configCache_, sizeof(configCache_), savedLength, error, sizeof(error));
    const bool parsed = loaded &&
        config_.parse(configCache_, savedLength, error, sizeof(error));
    if (parsed) {
      // Подключение асинхронное: setup быстро заканчивается, PING от Z80 уже
      // получает READY, а UPDATE_START при необходимости дождётся адреса.
      WiFi.begin(config_.ssid(), config_.password());
      snprintf(activeSsid_, sizeof(activeSsid_), "%s", config_.ssid());
      snprintf(activePassword_, sizeof(activePassword_), "%s", config_.password());
    } else {
      // На первой установке кэша ещё нет. WIFI_INI от обычного zifi.spg
      // заполнит его; до этого старые SDK-credentials можно использовать как
      // мягкий путь миграции с MicroPython.
      if (error[0] != 0 && strcmp(error, "no saved config") != 0) {
        emitDiagnostic("config", error);
      }
      WiFi.begin();
    }
  } else {
    // Ошибка flash-кэша не должна лишать плату UART и временного Wi-Fi.
    emitDiagnostic("config", error);
    WiFi.begin();
  }
}

bool Application::ensureWifi(uint32_t timeoutMs) {
  if (WiFi.status() == WL_CONNECTED) {
    return true;
  }
  if (config_.ssid()[0] != 0) {
    WiFi.begin(config_.ssid(), config_.password());
  } else {
    WiFi.begin();
  }
  const uint32_t started = millis();
  while (WiFi.status() != WL_CONNECTED &&
         static_cast<uint32_t>(millis() - started) < timeoutMs) {
    delay(50);
    yield();
  }
  if (WiFi.status() == WL_CONNECTED && config_.ssid()[0] != 0) {
    snprintf(activeSsid_, sizeof(activeSsid_), "%s", config_.ssid());
    snprintf(activePassword_, sizeof(activePassword_), "%s", config_.password());
  }
  return WiFi.status() == WL_CONNECTED;
}

bool Application::connectWifi(const char* ssid, const char* password) {
  if (ssid == nullptr || *ssid == 0) {
    return false;
  }
  // Если тот же SSID уже подключён, не рвём рабочие сокеты без причины.
  if (WiFi.status() == WL_CONNECTED && strcmp(activeSsid_, ssid) == 0 &&
      strcmp(activePassword_, password == nullptr ? "" : password) == 0) {
    return true;
  }
  stopAllNetworkServices();
  WiFi.disconnect(false);
  WiFi.begin(ssid, password == nullptr ? "" : password);
  const bool connected = ensureWifi(kWifiTimeoutMs);
  if (connected) {
    snprintf(activeSsid_, sizeof(activeSsid_), "%s", ssid);
    snprintf(activePassword_, sizeof(activePassword_), "%s",
             password == nullptr ? "" : password);
  }
  return connected;
}

void Application::sendWifiResult(uint8_t responseCommand, bool connected) {
  memset(response_, 0, 5);
  if (connected) {
    response_[0] = 1;
    copyIp(response_ + 1, WiFi.localIP());
  }
  transport_.send(responseCommand, response_, 5);
}

void Application::stopStorageServices() {
  ftp_.stop();
  webdav_.stop();
}

void Application::stopAllNetworkServices() {
  stopStorageServices();
  ota_.stop();
  netClient_.close();
  diagnostics_.stop();
}

void Application::handleWifiConnect(const PacketView& packet) {
  transport_.sendAck();
  char ssid[33];
  char password[64];
  size_t next = 0;
  size_t ignored = 0;
  if (!copyString(packet.data, packet.length, 0, ssid, sizeof(ssid), next, true) ||
      !copyString(packet.data, packet.length, next, password, sizeof(password),
                  ignored, false)) {
    reportError("wifi payload");
    sendWifiResult(kRespWifiConnect, false);
    return;
  }
  const bool connected = connectWifi(ssid, password);
  if (!connected) {
    reportError("wifi timeout");
  } else {
    clearError();
  }
  sendWifiResult(kRespWifiConnect, connected);
}

void Application::handleWifiIni(const PacketView& packet) {
  transport_.sendAck();
  char error[64];
  if (packet.length == 0 || packet.length > ConfigStore::kMaxIniSize ||
      !config_.parse(packet.data, packet.length, error, sizeof(error))) {
    reportError("ini:%s", error[0] == 0 ? "invalid" : error);
    sendWifiResult(kRespWifiIni, false);
    return;
  }

  bool cacheFailed = false;
  if (configStoreReady_) {
    const ConfigSaveResult saved = configStore_.saveIfChanged(
        packet.data, packet.length, error, sizeof(error));
    cacheFailed = saved == ConfigSaveResult::kError;
  } else {
    cacheFailed = true;
    snprintf(error, sizeof(error), "store unavailable");
  }
  const bool connected = connectWifi(config_.ssid(), config_.password());
  if (!connected) {
    reportError("wifi timeout");
  } else if (cacheFailed) {
    reportError("ini flash:%s", error);
  } else {
    clearError();
  }
  sendWifiResult(kRespWifiIni, connected);
}

void Application::handleSysInfo() {
  transport_.sendAck();
  const int length = snprintf(
      reinterpret_cast<char*>(response_), sizeof(response_),
      "RAM:%uB Flash:%uB Sketch:%uB OTA:%uB CFG:%08lX "
      "RST:%u FW:Native C++ %s",
      ESP.getFreeHeap(), ESP.getFlashChipRealSize(), ESP.getSketchSize(),
      ESP.getFreeSketchSpace(),
      static_cast<unsigned long>(configStore_.checksum()),
      ESP.getResetInfoPtr()->reason,
      ZIFI_BUILD_VERSION);
  if (length > 0) {
    const size_t used = static_cast<size_t>(length) < sizeof(response_)
                            ? static_cast<size_t>(length)
                            : sizeof(response_) - 1;
    transport_.send(kRespSysInfo, response_, static_cast<uint16_t>(used));
    lastStep_ = 8;
    clearError();
  } else {
    reportError("sysinfo format");
    transport_.send(kRespSysInfo);
  }
}

void Application::handleFtpStart(const PacketView& packet) {
  transport_.sendAck();
  if (ota_.running()) {
    reportError("ftp:update active");
    const uint8_t failed[3] = {};
    transport_.send(kRespFtpStart, failed, sizeof(failed));
    return;
  }
  netClient_.close();
  stopStorageServices();
  char error[64];
  uint16_t port = 0;
  bool started = ftp_.start(packet.data, packet.length, port, error, sizeof(error));
  if (started) {
    // Старый webdav_server.py слушал 80. Отдельной команды в zifi.spg нет,
    // поэтому нативная версия поднимает/останавливает WebDAV вместе с FTP.
    started = webdav_.start(WebDavServer::kDefaultPort, error, sizeof(error));
  }
  if (!started) {
    stopStorageServices();
    reportError("ftp/webdav:%s", error);
    const uint8_t failed[3] = {};
    transport_.send(kRespFtpStart, failed, sizeof(failed));
    return;
  }
  response_[0] = 1;
  writeLe16(response_ + 1, port);
  transport_.send(kRespFtpStart, response_, 3);
  clearError();
}

void Application::handleFtpStop() {
  transport_.sendAck();
  stopStorageServices();
  const uint8_t status = 1;
  transport_.send(kRespFtpStop, &status, 1);
  clearError();
}

void Application::handleUpdateStart() {
  transport_.sendAck();
  stopStorageServices();
  netClient_.close();
  ota_.stop();
  char error[64];
  bool started = ensureWifi(kWifiTimeoutMs) &&
                 ota_.start(OtaServer::kDefaultPort, error, sizeof(error));
  memset(response_, 0, 7);
  if (started) {
    response_[0] = 1;
    copyIp(response_ + 1, WiFi.localIP());
    writeLe16(response_ + 5, OtaServer::kDefaultPort);
    clearError();
  } else {
    if (WiFi.status() != WL_CONNECTED) {
      snprintf(error, sizeof(error), "no wifi");
    }
    reportError("update:%s", error);
  }
  transport_.send(kRespUpdateStart, response_, 7);
}

void Application::handleUpdateStop() {
  transport_.sendAck();
  ota_.stop();
  const uint8_t status = 1;
  transport_.send(kRespUpdateStop, &status, 1);
  clearError();
}

void Application::handleFtpRamStats() {
  transport_.sendAck();
  const size_t length = ftp_.makeRamStats(response_, sizeof(response_));
  transport_.send(kRespFtpRamStats, response_, static_cast<uint16_t>(length));
}

void Application::handleNetOpen(const PacketView& packet) {
  transport_.sendAck();
  char host[254];
  size_t next = 0;
  if (!copyString(packet.data, packet.length, 0, host, sizeof(host), next, false) ||
      host[0] == 0) {
    reportError("open:no host");
    response_[0] = 0;
    transport_.send(kRespNetOpen, response_, 1);
    return;
  }
  uint16_t port = 80;
  if (next + 2 <= packet.length) {
    port = readLe16(packet.data + next);
  }
  stopStorageServices();
  char error[64] = {};
  bool opened = false;
  if (WiFi.status() != WL_CONNECTED) {
    snprintf(error, sizeof(error), "no wifi");
  } else if (ota_.running()) {
    snprintf(error, sizeof(error), "update active");
  } else {
    opened = netClient_.open(host, port, error, sizeof(error));
  }
  response_[0] = opened ? 1 : 0;
  if (!opened) {
    reportError("open:%s", error);
  } else {
    clearError();
  }
  transport_.send(kRespNetOpen, response_, 1);
}

void Application::handleNetSend(const PacketView& packet) {
  transport_.sendAck();
  char error[64];
  const bool sent = netClient_.sendAll(packet.data, packet.length,
                                       error, sizeof(error));
  response_[0] = sent ? 1 : 0;
  if (!sent) {
    reportError("send:%s", error);
  } else {
    clearError();
  }
  transport_.send(kRespNetSend, response_, 1);
}

void Application::handleNetReceive(const PacketView& packet) {
  size_t limit = kMaxPayload - 1;
  if (packet.length >= 2) {
    limit = readLe16(packet.data);
    if (limit < 1) {
      limit = 1;
    }
    if (limit > kMaxPayload - 1) {
      limit = kMaxPayload - 1;
    }
  }
  size_t received = 0;
  bool eof = false;
  char error[64];
  if (!netClient_.receive(response_ + 1, limit, received, eof,
                          error, sizeof(error))) {
    reportError("recv:%s", error);
    response_[0] = 1;
    transport_.send(kRespNetRecv, response_, 1);
    return;
  }
  response_[0] = eof ? 1 : 0;
  transport_.send(kRespNetRecv, response_,
                  static_cast<uint16_t>(received + 1));
  clearError();
}

void Application::handleNetClose() {
  transport_.sendAck();
  netClient_.close();
  response_[0] = 1;
  transport_.send(kRespNetClose, response_, 1);
  clearError();
}

void Application::handleHttpGet(const PacketView& packet) {
  transport_.sendAck();
  char host[254];
  char path[384];
  size_t next = 0;
  size_t afterPath = 0;
  bool valid = copyString(packet.data, packet.length, 0,
                          host, sizeof(host), next, true) &&
               host[0] != 0 && next + 2 <= packet.length;
  uint16_t port = 80;
  if (valid) {
    port = readLe16(packet.data + next);
    next += 2;
    valid = copyString(packet.data, packet.length, next, path, sizeof(path),
                       afterPath, false);
  }
  if (!valid) {
    reportError("get:bad payload");
    memset(response_, 0, 7);
    transport_.send(kRespNetHttpGet, response_, 7);
    return;
  }
  if (path[0] == 0) {
    snprintf(path, sizeof(path), "/");
  }
  stopStorageServices();
  uint16_t statusCode = 0;
  uint32_t contentLength = 0;
  char error[64] = {};
  bool ok = false;
  if (WiFi.status() != WL_CONNECTED) {
    snprintf(error, sizeof(error), "no wifi");
  } else if (ota_.running()) {
    snprintf(error, sizeof(error), "update active");
  } else {
    ok = netClient_.httpGet(host, port, path,
                            statusCode, contentLength,
                            error, sizeof(error));
  }
  memset(response_, 0, 7);
  if (ok) {
    response_[0] = 1;
    writeLe16(response_ + 1, statusCode);
    writeLe32(response_ + 3, contentLength);
    clearError();
  } else {
    reportError("get:%s", error);
  }
  transport_.send(kRespNetHttpGet, response_, 7);
}

void Application::handleNetProbe(const PacketView& packet) {
  transport_.sendAck();
  char host[254];
  size_t next = 0;
  if (!copyString(packet.data, packet.length, 0,
                  host, sizeof(host), next, false) || host[0] == 0) {
    reportError("ping:no host");
    memset(response_, 0, 3);
    transport_.send(kRespNetPing, response_, 3);
    return;
  }
  stopStorageServices();
  uint16_t elapsed = 0;
  const bool connected = WiFi.status() == WL_CONNECTED && !ota_.running() &&
                         netClient_.probe(host, 80, elapsed);
  response_[0] = connected ? 1 : 0;
  writeLe16(response_ + 1, connected ? elapsed : 0);
  transport_.send(kRespNetPing, response_, 3);
  clearError();  // TCP timeout — нормальный отрицательный результат probe.
}

void Application::handleIpConfig() {
  transport_.sendAck();
  memset(response_, 0, 16);
  if (WiFi.status() == WL_CONNECTED) {
    copyIp(response_, WiFi.localIP());
    copyIp(response_ + 4, WiFi.subnetMask());
    copyIp(response_ + 8, WiFi.gatewayIP());
    copyIp(response_ + 12, WiFi.dnsIP(0));
  }
  transport_.send(kRespNetIpConfig, response_, 16);
  clearError();
}

void Application::handleNtp() {
  transport_.sendAck();
  char result[15];
  char error[64];
  const bool ok = queryNtp(config_.timezoneHours(), result,
                           error, sizeof(error));
  if (!ok) {
    reportError("ntp:%s", error);
  } else {
    clearError();
  }
  transport_.send(kRespNetNtp,
                  reinterpret_cast<const uint8_t*>(result), 14);
}

void Application::handleReset() {
  // Это именно запрошенный аппаратный Reset ESP8266: ACK полностью уходит в
  // UART до остановки сокетов и ESP.restart(). На линии не появляется текст.
  transport_.sendAck();
  transport_.flush();
  stopAllNetworkServices();
  delay(100);
  ESP.restart();
}

void Application::handle(const PacketView& packet) {
  // GET_STEP не перезаписывает хлебную крошку — иначе он всегда показывал бы
  // только самого себя, а не команду, на которой возникла проблема.
  if (packet.command != kGetStep) {
    lastStep_ = packet.command;
  }

  switch (packet.command) {
    case kEcho:
      transport_.send(kEcho, packet.data, packet.length);
      clearError();
      break;
    case kWifiConnect:
      handleWifiConnect(packet);
      break;
    case kSysInfo:
      handleSysInfo();
      break;
    case kWifiIni:
      handleWifiIni(packet);
      break;
    case kPing:
      transport_.send(kReady);
      break;
    case kGetStep: {
      response_[0] = lastStep_;
      const size_t errorLength = strlen(lastError_);
      memcpy(response_ + 1, lastError_, errorLength);
      transport_.send(kRespGetStep, response_,
                      static_cast<uint16_t>(errorLength + 1));
      break;
    }
    case kFtpStart:
      handleFtpStart(packet);
      break;
    case kFtpStop:
      handleFtpStop();
      break;
    case kUpdateStart:
      handleUpdateStart();
      break;
    case kUpdateStop:
      handleUpdateStop();
      break;
    case kFtpRamStats:
      handleFtpRamStats();
      break;
    case kSysReset:
      handleReset();
      break;
    case kNetOpen:
      handleNetOpen(packet);
      break;
    case kNetSend:
      handleNetSend(packet);
      break;
    case kNetRecv:
      handleNetReceive(packet);  // По контракту без ACK.
      break;
    case kNetClose:
      handleNetClose();
      break;
    case kNetHttpGet:
      handleHttpGet(packet);
      break;
    case kNetPing:
      handleNetProbe(packet);
      break;
    case kNetIpConfig:
      handleIpConfig();
      break;
    case kNetNtp:
      handleNtp();
      break;
    default:
      reportError("unknown cmd %02X", packet.command);
      break;
  }
}

void Application::poll() {
  // yield() ниже тоже кормит WDT, а явная точка делает это условие видимым в
  // коде и защищает от будущего изменения порядка сетевых poll-функций.
  ESP.wdtFeed();
  PacketView packet;
  if (transport_.poll(packet)) {
    handle(packet);
  }

  // Повреждённый кадр не создаёт PacketView, поэтому фиксируем изменение
  // счётчиков отдельно. Иначе проблема UART выглядела бы как обычный timeout.
  const uint32_t badChecksum = transport_.parser().badChecksumCount();
  const uint32_t resync = transport_.parser().resyncCount();
  if (badChecksum != lastBadChecksum_) {
    char error[48];
    snprintf(error, sizeof(error), "bad checksum count %lu",
             static_cast<unsigned long>(badChecksum));
    lastBadChecksum_ = badChecksum;
    emitDiagnostic("uart", error);
  }
  if (resync != lastResync_) {
    char error[48];
    snprintf(error, sizeof(error), "resync count %lu",
             static_cast<unsigned long>(resync));
    lastResync_ = resync;
    emitDiagnostic("uart", error);
  }

  // Ответ использует общий 1024-байтный BSS-буфер. После возврата poll() он
  // снова свободен для UART/HTTP; отдельный диагностический KB не выделяется.
  diagnostics_.poll(response_, sizeof(response_), diagnosticRuntime());

  // OTA и файловые серверы взаимоисключаются. FTP/WebDAV оба используют одну
  // синхронную VFS, поэтому poll выполняет только один обработчик за раз.
  if (ota_.running()) {
    ota_.poll();
  } else {
    ftp_.poll();
    webdav_.poll();
  }
  yield();
}

Application application;

}  // namespace
}  // namespace zifi

void setup() {
  zifi::application.begin();
}

void loop() {
  zifi::application.poll();
}
