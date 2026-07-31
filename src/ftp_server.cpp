#include "zifi/ftp_server.hpp"

#include <Arduino.h>

#include <ctype.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "zifi/diagnostics.hpp"

namespace zifi {
namespace {

constexpr uint32_t kControlIdleTimeoutMs = 300000;
constexpr uint32_t kControlSendTimeoutMs = 5000;
constexpr uint32_t kDataConnectTimeoutMs = 10000;
constexpr uint32_t kDataIdleTimeoutMs = 30000;
constexpr uint32_t kStorIdleTimeoutMs = 60000;

void setExternalError(char* error, size_t errorSize, const char* text) {
  if (error != nullptr && errorSize != 0) {
    snprintf(error, errorSize, "%s", text);
  }
}

bool copyCredential(const uint8_t* payload, uint16_t length, uint16_t& offset,
                    char* output, size_t capacity) {
  size_t used = 0;
  while (offset < length && payload[offset] != 0) {
    if (used + 1 >= capacity) {
      return false;
    }
    output[used++] = static_cast<char>(payload[offset++]);
  }
  output[used] = 0;
  if (offset < length && payload[offset] == 0) {
    ++offset;
  }
  return true;
}

}  // namespace

FtpServer::FtpServer(UartTransport& transport, VfsClient& vfs)
    : transport_(transport),
      vfs_(vfs),
      controlServer_(0),
      passiveServer_(kPassivePort),
      controlClient_(),
      dataClient_(),
      running_(false),
      passiveListening_(false),
      loggedIn_(false),
      userAccepted_(false),
      discardLine_(false),
      activeEndpointSet_(false),
      port_(21),
      activePort_(0),
      activeAddress_(),
      lastControlActivityMs_(0),
      user_{},
      password_{},
      cwd_{},
      line_{},
      lineLength_(0),
      ioBuffer_{},
      storSlots_{},
      storCounts_{},
      storReadSlot_(0),
      storFillSlot_(0),
      storQueued_(0),
      storActiveSlot_(-1),
      storEof_(false),
      storError_(false),
      storReceived_(0),
      storLastProgressMs_(0),
      ramStatCount_(0),
      ramStatAt_{},
      ramStatFree_{} {
  snprintf(user_, sizeof(user_), "zx");
  snprintf(password_, sizeof(password_), "zx");
  snprintf(cwd_, sizeof(cwd_), "/");
}

bool FtpServer::start(const uint8_t* payload, uint16_t length,
                      uint16_t& actualPort, char* error, size_t errorSize) {
  stop();
  port_ = length >= 2 ? readLe16(payload) : 21;
  if (port_ == 0) {
    setExternalError(error, errorSize, "ftp port zero");
    return false;
  }

  snprintf(user_, sizeof(user_), "zx");
  snprintf(password_, sizeof(password_), "zx");
  uint16_t offset = length >= 2 ? 2 : length;
  if (offset < length) {
    char parsedUser[sizeof(user_)] = {};
    if (!copyCredential(payload, length, offset, parsedUser, sizeof(parsedUser))) {
      setExternalError(error, errorSize, "ftp user too long");
      return false;
    }
    if (parsedUser[0] != 0) {
      snprintf(user_, sizeof(user_), "%s", parsedUser);
    }
  }
  if (offset < length) {
    char parsedPassword[sizeof(password_)] = {};
    if (!copyCredential(payload, length, offset,
                        parsedPassword, sizeof(parsedPassword))) {
      setExternalError(error, errorSize, "ftp password too long");
      return false;
    }
    if (parsedPassword[0] != 0) {
      snprintf(password_, sizeof(password_), "%s", parsedPassword);
    }
  }
  if (WiFi.status() != WL_CONNECTED) {
    setExternalError(error, errorSize, "ftp no wifi");
    return false;
  }

  // backlog=1 важен для 1-МБ ESP-01S: очередь из пяти клиентов по умолчанию
  // может занять несколько TCP pbuf ещё до того, как приложение их примет.
  controlServer_.begin(port_, 1);
  controlServer_.setNoDelay(true);
  if (controlServer_.status() != LISTEN) {
    controlServer_.stop();
    setExternalError(error, errorSize, "ftp listen failed");
    return false;
  }
  running_ = true;
  actualPort = port_;
  setExternalError(error, errorSize, "");
  return true;
}

void FtpServer::stop() {
  dropControl();
  closePassive();
  closeData();
  controlServer_.stop();
  running_ = false;
  ramStatCount_ = 0;
}

void FtpServer::sendClientEvent(uint8_t state) {
  // Событие влияет только на индикатор в плагине. Даже если UART занят или
  // кадр потерялся, FTP-сокеты продолжают обслуживаться.
  transport_.send(kEventFtpClient, &state, 1);
}

void FtpServer::sendCommandEvent(const char* command, const char* argument) {
  char shown[31];
  size_t used = 0;
  while (command != nullptr && *command != 0 && used < sizeof(shown) - 1) {
    shown[used++] = *command++;
  }
  // USER/PASS показываем без аргумента: пароль не должен попадать на UART и
  // экран ZX даже в диагностическом событии.
  if (argument != nullptr && *argument != 0 &&
      strcmp(shown, "USER") != 0 && strcmp(shown, "PASS") != 0 &&
      used < sizeof(shown) - 1) {
    shown[used++] = ' ';
    while (*argument != 0 && used < sizeof(shown) - 1) {
      shown[used++] = *argument++;
    }
  }
  shown[used] = 0;
  transport_.send(kEventFtpCommand,
                  reinterpret_cast<const uint8_t*>(shown),
                  static_cast<uint16_t>(used));
}

bool FtpServer::sendAll(WiFiClient& client, const uint8_t* data, size_t length,
                        uint32_t idleTimeoutMs) {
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
        static_cast<uint32_t>(millis() - idleSince) >= idleTimeoutMs) {
      return false;
    }
    delay(2);
  }
  return true;
}

bool FtpServer::reply(const char* text) {
  if (!controlClient_ || text == nullptr) {
    return false;
  }
  // 4xx — временная/транспортная ошибка. 5xx обычно означает неверную команду,
  // login или отсутствие файла; точную ошибку VFS в таких случаях уже
  // записывает VfsClient, и не надо затирать её общим текстом "550".
  if (text[0] == '4') {
    emitDiagnostic("ftp", text);
  }
  if (!sendAll(controlClient_, reinterpret_cast<const uint8_t*>(text),
               strlen(text), kControlSendTimeoutMs)) {
    emitDiagnostic("ftp", "control send failed");
    dropControl("control send");
    return false;
  }
  return true;
}

bool FtpServer::replyFormat(const char* format, ...) {
  char text[384];
  va_list arguments;
  va_start(arguments, format);
  const int length = vsnprintf(text, sizeof(text), format, arguments);
  va_end(arguments);
  if (length < 0 || static_cast<size_t>(length) >= sizeof(text)) {
    return reply("451 Reply is too long\r\n");
  }
  return reply(text);
}

void FtpServer::closePassive() {
  passiveServer_.stop();
  passiveListening_ = false;
}

void FtpServer::closeData() {
  if (dataClient_) {
    dataClient_.stop();
  }
  dataClient_ = WiFiClient();
}

void FtpServer::dropControl(const char* reason) {
  (void)reason;  // Подробная причина уже фиксируется перед вызовом cleanup.
  const bool hadClient = static_cast<bool>(controlClient_);
  closePassive();
  closeData();
  if (controlClient_) {
    controlClient_.stop();
  }
  controlClient_ = WiFiClient();
  loggedIn_ = false;
  userAccepted_ = false;
  activeEndpointSet_ = false;
  lineLength_ = 0;
  discardLine_ = false;
  snprintf(cwd_, sizeof(cwd_), "/");
  if (hadClient) {
    sendClientEvent(0);
  }
}

void FtpServer::acceptControl() {
  if (!controlServer_.hasClient()) {
    return;
  }
  WiFiClient guest = controlServer_.accept();
  if (!guest) {
    return;
  }
  if (controlClient_ &&
      (controlClient_.connected() || controlClient_.available() > 0)) {
    static const char busy[] = "421 Only one FTP session is allowed\r\n";
    sendAll(guest, reinterpret_cast<const uint8_t*>(busy),
            sizeof(busy) - 1, kControlSendTimeoutMs);
    guest.stop();
    return;
  }

  if (controlClient_) {
    dropControl("stale");
  }
  controlClient_ = guest;
  controlClient_.setNoDelay(true);
  controlClient_.setTimeout(kControlSendTimeoutMs);
  lineLength_ = 0;
  discardLine_ = false;
  loggedIn_ = false;
  userAccepted_ = false;
  activeEndpointSet_ = false;
  snprintf(cwd_, sizeof(cwd_), "/");
  lastControlActivityMs_ = millis();
  sendClientEvent(1);
  replyFormat("220 ZiFi native FTP ready %s ram=%u\r\n",
              ZIFI_BUILD_VERSION, ESP.getFreeHeap());
}

void FtpServer::receiveControl() {
  if (!controlClient_) {
    return;
  }
  while (controlClient_.available() > 0) {
    const int value = controlClient_.read();
    if (value < 0) {
      break;
    }
    lastControlActivityMs_ = millis();
    const char byte = static_cast<char>(value);
    if (byte == '\n') {
      if (discardLine_) {
        discardLine_ = false;
        lineLength_ = 0;
        reply("500 Line too long\r\n");
        continue;
      }
      while (lineLength_ > 0 &&
             (line_[lineLength_ - 1] == '\r' ||
              line_[lineLength_ - 1] == ' ' ||
              line_[lineLength_ - 1] == '\t')) {
        --lineLength_;
      }
      line_[lineLength_] = 0;
      if (lineLength_ != 0) {
        executeCommand(line_);
      }
      lineLength_ = 0;
      if (!controlClient_) {
        return;
      }
      continue;
    }
    if (discardLine_) {
      continue;
    }
    if (lineLength_ >= kMaxLine) {
      discardLine_ = true;
      lineLength_ = 0;
      continue;
    }
    line_[lineLength_++] = byte;
  }

  // Сначала проверяем остаток входных данных, затем connected(): lwIP может
  // сообщить FIN одновременно с последними байтами команды.
  if (controlClient_.available() == 0 && !controlClient_.connected()) {
    dropControl("closed");
  } else if (static_cast<uint32_t>(millis() - lastControlActivityMs_) >=
             kControlIdleTimeoutMs) {
    reply("421 Control connection timed out\r\n");
    dropControl("idle");
  }
}

void FtpServer::poll() {
  if (!running_) {
    return;
  }
  acceptControl();
  receiveControl();
}

bool FtpServer::normalizePath(const char* argument,
                              char output[kMaxPath + 1]) const {
  if (argument == nullptr || *argument == 0) {
    snprintf(output, kMaxPath + 1, "%s", cwd_);
    return true;
  }
  if (*argument == '/' || *argument == '\\') {
    output[0] = '/';
    output[1] = 0;
  } else {
    snprintf(output, kMaxPath + 1, "%s", cwd_);
  }

  const char* cursor = argument;
  while (*cursor != 0) {
    while (*cursor == '/' || *cursor == '\\') {
      ++cursor;
    }
    if (*cursor == 0) {
      break;
    }
    char component[kMaxPath + 1];
    size_t componentLength = 0;
    while (*cursor != 0 && *cursor != '/' && *cursor != '\\') {
      if (componentLength >= kMaxPath) {
        return false;
      }
      component[componentLength++] = *cursor++;
    }
    component[componentLength] = 0;
    if (strcmp(component, ".") == 0 || componentLength == 0) {
      continue;
    }
    if (strcmp(component, "..") == 0) {
      size_t length = strlen(output);
      while (length > 1 && output[length - 1] != '/') {
        --length;
      }
      if (length > 1) {
        --length;
      }
      output[length] = 0;
      continue;
    }
    size_t length = strlen(output);
    const size_t slash = length > 1 ? 1 : 0;
    if (length + slash + componentLength > kMaxPath) {
      return false;
    }
    if (slash != 0) {
      output[length++] = '/';
    }
    memcpy(output + length, component, componentLength + 1);
  }
  return true;
}

bool FtpServer::parsePort(const char* argument, IPAddress& address,
                          uint16_t& port) const {
  unsigned values[6];
  char extra = 0;
  const int count = sscanf(argument, "%u,%u,%u,%u,%u,%u%c",
                           &values[0], &values[1], &values[2],
                           &values[3], &values[4], &values[5], &extra);
  if (count != 6) {
    return false;
  }
  for (unsigned value : values) {
    if (value > 255) {
      return false;
    }
  }
  const uint32_t fullPort = values[4] * 256UL + values[5];
  if (fullPort == 0) {
    return false;
  }
  address = IPAddress(values[0], values[1], values[2], values[3]);
  port = static_cast<uint16_t>(fullPort);
  return true;
}

bool FtpServer::parseEprt(const char* argument, IPAddress& address,
                          uint16_t& port) const {
  if (argument == nullptr || argument[0] == 0) {
    return false;
  }
  const char delimiter = argument[0];
  const char* familyEnd = strchr(argument + 1, delimiter);
  if (familyEnd == nullptr || familyEnd - (argument + 1) != 1 ||
      argument[1] != '1') {
    return false;  // ESP-01S и существующий плагин работают только с IPv4.
  }
  const char* addressBegin = familyEnd + 1;
  const char* addressEnd = strchr(addressBegin, delimiter);
  if (addressEnd == nullptr || addressEnd == addressBegin) {
    return false;
  }
  const char* portBegin = addressEnd + 1;
  const char* portEnd = strchr(portBegin, delimiter);
  if (portEnd == nullptr || portEnd == portBegin || portEnd[1] != 0) {
    return false;
  }
  char addressText[16];
  const size_t addressLength = static_cast<size_t>(addressEnd - addressBegin);
  if (addressLength >= sizeof(addressText)) {
    return false;
  }
  memcpy(addressText, addressBegin, addressLength);
  addressText[addressLength] = 0;
  if (!address.fromString(addressText)) {
    return false;
  }
  char portText[6];
  const size_t portLength = static_cast<size_t>(portEnd - portBegin);
  if (portLength >= sizeof(portText)) {
    return false;
  }
  memcpy(portText, portBegin, portLength);
  portText[portLength] = 0;
  char* tail = nullptr;
  const unsigned long parsed = strtoul(portText, &tail, 10);
  if (tail == portText || *tail != 0 || parsed == 0 || parsed > 65535) {
    return false;
  }
  port = static_cast<uint16_t>(parsed);
  return true;
}

void FtpServer::enterPassive(bool extended) {
  closePassive();
  activeEndpointSet_ = false;
  passiveServer_.begin(kPassivePort, 1);
  passiveServer_.setNoDelay(true);
  if (passiveServer_.status() != LISTEN) {
    passiveServer_.stop();
    reply("425 Cannot enter passive mode\r\n");
    return;
  }
  passiveListening_ = true;
  if (extended) {
    replyFormat("229 Entering Extended Passive Mode (|||%u|)\r\n",
                kPassivePort);
  } else {
    const IPAddress ip = WiFi.localIP();
    replyFormat("227 Entering Passive Mode (%u,%u,%u,%u,%u,%u)\r\n",
                ip[0], ip[1], ip[2], ip[3],
                kPassivePort >> 8, kPassivePort & 0xFF);
  }
}

void FtpServer::setActive(const char* argument, bool extended) {
  closePassive();
  activeEndpointSet_ = false;
  IPAddress address;
  uint16_t port = 0;
  const bool valid = extended ? parseEprt(argument, address, port)
                              : parsePort(argument, address, port);
  if (!valid) {
    reply("501 Bad PORT argument\r\n");
    return;
  }
  activeAddress_ = address;
  activePort_ = port;
  activeEndpointSet_ = true;
  reply("200 PORT command successful\r\n");
}

bool FtpServer::openData() {
  closeData();
  if (passiveListening_) {
    const uint32_t started = millis();
    while (static_cast<uint32_t>(millis() - started) < kDataConnectTimeoutMs) {
      if (passiveServer_.hasClient()) {
        dataClient_ = passiveServer_.accept();
        break;
      }
      delay(2);
      yield();
    }
    closePassive();
    if (!dataClient_) {
      reply("425 Passive data connection timed out\r\n");
      return false;
    }
  } else if (activeEndpointSet_) {
    const IPAddress address = activeAddress_;
    const uint16_t port = activePort_;
    activeEndpointSet_ = false;  // PORT/EPRT действует только на один transfer.
    dataClient_.setTimeout(kDataConnectTimeoutMs);
    if (!dataClient_.connect(address, port)) {
      closeData();
      reply("425 Cannot open data connection\r\n");
      return false;
    }
  } else {
    reply("425 Use PASV/EPSV or PORT/EPRT first\r\n");
    return false;
  }
  dataClient_.setNoDelay(true);
  dataClient_.setTimeout(kDataIdleTimeoutMs);
  return true;
}

void FtpServer::changeDirectory(const char* argument) {
  char path[kMaxPath + 1];
  VfsEntry entry;
  if (!normalizePath(argument, path) || !vfs_.stat(path, entry) ||
      !entry.isDirectory) {
    reply("550 Failed to change directory\r\n");
    return;
  }
  snprintf(cwd_, sizeof(cwd_), "%s", path);
  reply("250 Directory changed\r\n");
}

void FtpServer::sendSize(const char* argument) {
  char path[kMaxPath + 1];
  VfsEntry entry;
  if (!normalizePath(argument, path) || !vfs_.stat(path, entry) ||
      entry.isDirectory) {
    reply("550 Could not get file size\r\n");
    return;
  }
  replyFormat("213 %lu\r\n", static_cast<unsigned long>(entry.size));
}

void FtpServer::list(bool namesOnly) {
  if (!vfs_.openDirectory(cwd_)) {
    closePassive();
    reply("550 Cannot list directory\r\n");
    return;
  }
  reply("150 Here comes the directory listing\r\n");
  if (!openData()) {
    return;
  }

  bool failed = false;
  while (!failed) {
    VfsEntry entry;
    bool atEnd = false;
    if (!vfs_.readDirectory(entry, atEnd)) {
      failed = true;
      break;
    }
    if (atEnd) {
      break;
    }
    if (namesOnly) {
      failed = !sendAll(dataClient_,
                        reinterpret_cast<const uint8_t*>(entry.name),
                        strlen(entry.name), kDataIdleTimeoutMs) ||
               !sendAll(dataClient_, reinterpret_cast<const uint8_t*>("\r\n"),
                        2, kDataIdleTimeoutMs);
    } else {
      char listing[384];
      const int length = snprintf(
          listing, sizeof(listing), "%crwxr-xr-x 1 zx zx %lu Jan 01 00:00 %s\r\n",
          entry.isDirectory ? 'd' : '-',
          static_cast<unsigned long>(entry.size), entry.name);
      failed = length < 0 || static_cast<size_t>(length) >= sizeof(listing) ||
               !sendAll(dataClient_, reinterpret_cast<const uint8_t*>(listing),
                        static_cast<size_t>(length), kDataIdleTimeoutMs);
    }
    yield();
  }
  closeData();
  if (failed) {
    replyFormat("426 Transfer aborted (%s)\r\n", vfs_.lastError());
  } else {
    reply("226 Directory send OK\r\n");
  }
}

void FtpServer::retrieve(const char* argument) {
  char path[kMaxPath + 1];
  VfsEntry entry;
  if (!normalizePath(argument, path) || !vfs_.stat(path, entry) ||
      entry.isDirectory) {
    closePassive();
    reply("550 File not found\r\n");
    return;
  }
  if (!vfs_.openFile(path, false)) {
    closePassive();
    reply("550 Cannot open file\r\n");
    return;
  }
  reply("150 Opening data connection\r\n");
  if (!openData()) {
    vfs_.closeFile();
    return;
  }

  uint32_t sent = 0;
  bool failed = false;
  while (sent < entry.size) {
    const uint32_t remaining = entry.size - sent;
    const size_t wanted = remaining < sizeof(ioBuffer_)
                              ? static_cast<size_t>(remaining)
                              : sizeof(ioBuffer_);
    size_t received = 0;
    if (!vfs_.readFile(ioBuffer_, sizeof(ioBuffer_), wanted, received) ||
        received == 0) {
      failed = true;
      break;
    }
    if (!sendAll(dataClient_, ioBuffer_, received, kDataIdleTimeoutMs)) {
      failed = true;
      break;
    }
    sent += received;
    yield();
  }
  closeData();
  if (!vfs_.closeFile()) {
    failed = true;
  }
  // Ответ 226 выдаётся только после сравнения с размером из VFS_STAT. Так
  // оборванное чтение не маскируется успешным FTP-статусом.
  if (failed || sent != entry.size) {
    replyFormat("426 Transfer aborted (sent=%lu size=%lu %s)\r\n",
                static_cast<unsigned long>(sent),
                static_cast<unsigned long>(entry.size), vfs_.lastError());
  } else {
    reply("226 Transfer complete\r\n");
  }
}

void FtpServer::resetStorRing() {
  memset(storCounts_, 0, sizeof(storCounts_));
  storReadSlot_ = 0;
  storFillSlot_ = 0;
  storQueued_ = 0;
  storActiveSlot_ = -1;
  storEof_ = false;
  storError_ = false;
  storReceived_ = 0;
  storLastProgressMs_ = millis();
}

bool FtpServer::prefetchStor() {
  if (storEof_ || storError_) {
    return false;
  }
  if (storQueued_ >= kStorSlotCount ||
      (storActiveSlot_ >= 0 && storFillSlot_ == storActiveSlot_)) {
    return false;  // Кольцо заполнено; текущий слот ещё читает VFS-код.
  }
  const int available = dataClient_.available();
  if (available <= 0) {
    if (!dataClient_.connected()) {
      storEof_ = true;
    }
    return false;
  }
  const size_t wanted = static_cast<size_t>(available) < kStorSlotSize
                            ? static_cast<size_t>(available)
                            : kStorSlotSize;
  const int received = dataClient_.read(storSlots_[storFillSlot_], wanted);
  if (received <= 0 || received > static_cast<int>(kStorSlotSize)) {
    storError_ = true;
    return false;
  }
  storCounts_[storFillSlot_] = static_cast<uint16_t>(received);
  storFillSlot_ = static_cast<uint8_t>((storFillSlot_ + 1) % kStorSlotCount);
  ++storQueued_;
  storReceived_ += static_cast<uint32_t>(received);
  storLastProgressMs_ = millis();
  return true;
}

void FtpServer::prefetchStorThunk(void* context) {
  static_cast<FtpServer*>(context)->prefetchStor();
}

void FtpServer::store(const char* argument) {
  char path[kMaxPath + 1];
  if (!normalizePath(argument, path)) {
    closePassive();
    reply("550 Bad file name\r\n");
    return;
  }

  // FileZilla соединяет passive data-сокет до STOR. Принимаем его до создания
  // файла, иначе клиент успеет заполнить маленькое TCP-окно, пока Z80 меняет
  // FAT-каталог.
  if (!openData()) {
    return;
  }
  ramStatCount_ = 1;
  ramStatAt_[0] = 0;
  ramStatFree_[0] = ESP.getFreeHeap();
  if (!vfs_.openFile(path, true)) {
    closeData();
    reply("550 Cannot create file\r\n");
    return;
  }
  reply("150 Opening data connection\r\n");
  resetStorRing();

  // Быстро забираем первый TCP-полёт в три слота. Четвёртый оставляем hook-у,
  // чтобы принять данные, пока первый 512-байтный блок подтверждает Z80.
  uint8_t emptyPolls = 0;
  while (storQueued_ < kStorSlotCount - 1 && !storEof_ && !storError_ &&
         emptyPolls < 3) {
    if (prefetchStor()) {
      emptyPolls = 0;
    } else {
      ++emptyPolls;
      delay(1);
    }
  }

  bool failed = false;
  const char* failureKind = "recv";
  while (!failed) {
    if (storQueued_ != 0) {
      const uint8_t slot = storReadSlot_;
      storActiveSlot_ = static_cast<int8_t>(slot);
      const size_t count = storCounts_[slot];
      storReadSlot_ = static_cast<uint8_t>((storReadSlot_ + 1) % kStorSlotCount);
      --storQueued_;
      if (!vfs_.writeFile(storSlots_[slot], count,
                          prefetchStorThunk, this)) {
        failed = true;
        failureKind = "zvfs";
      }
      storCounts_[slot] = 0;
      storActiveSlot_ = -1;
      // Медленный APPEND мог занять почти весь сетевой таймаут, но TCP в это
      // время честно стоял на нашем zero-window. После освобождения слота даём
      // клиенту новый полный интервал, как в проверенной MicroPython-версии.
      storLastProgressMs_ = millis();
      continue;
    }
    if (storError_) {
      failed = true;
      failureKind = "recv";
      break;
    }
    if (storEof_) {
      break;
    }
    if (!prefetchStor()) {
      if (static_cast<uint32_t>(millis() - storLastProgressMs_) >=
          kStorIdleTimeoutMs) {
        failed = true;
        failureKind = "recv-timeout";
        break;
      }
      delay(2);
      yield();
    }
  }
  if (!failed && storReceived_ == 0) {
    // Сохраняем защиту прежней прошивки: ноль байт чаще означал потерянный
    // data-канал, который раньше ошибочно завершался 226 и портил файл.
    failed = true;
    failureKind = "recv-empty";
  }

  closeData();
  const bool closed = vfs_.closeFile(!failed);
  if (!closed && !failed) {
    failed = true;
    failureKind = "zvfs-close";
  }
  ramStatAt_[1] = storReceived_;
  ramStatFree_[1] = ESP.getFreeHeap();
  ramStatCount_ = 2;

  if (failed) {
    // Abort откатывает неопубликованный 16-КБ остаток, DELETE убирает уже
    // созданную запись. Ошибка остаётся явной — 226 здесь недопустим.
    vfs_.remove(path);
    replyFormat("426 Transfer aborted (%s:%s bytes=%lu)\r\n",
                failureKind, vfs_.lastError(),
                static_cast<unsigned long>(storReceived_));
    dropControl("stor failed");
  } else {
    reply("226 Transfer complete\r\n");
  }
}

void FtpServer::deleteFile(const char* argument) {
  char path[kMaxPath + 1];
  if (normalizePath(argument, path) && vfs_.remove(path)) {
    reply("250 File deleted\r\n");
  } else {
    reply("550 Delete failed\r\n");
  }
}

void FtpServer::makeDirectory(const char* argument) {
  char path[kMaxPath + 1];
  if (argument == nullptr || *argument == 0) {
    reply("501 Missing directory name\r\n");
    return;
  }
  if (normalizePath(argument, path) && vfs_.makeDirectory(path)) {
    replyFormat("257 \"%s\" created\r\n", path);
  } else {
    reply("550 Cannot create directory\r\n");
  }
}

void FtpServer::executeCommand(char* line) {
  while (*line == ' ' || *line == '\t') {
    ++line;
  }
  char* argument = line;
  while (*argument != 0 && *argument != ' ' && *argument != '\t') {
    *argument = static_cast<char>(toupper(static_cast<unsigned char>(*argument)));
    ++argument;
  }
  if (*argument != 0) {
    *argument++ = 0;
    while (*argument == ' ' || *argument == '\t') {
      ++argument;
    }
  }
  sendCommandEvent(line, argument);

  if (strcmp(line, "USER") == 0) {
    loggedIn_ = false;
    userAccepted_ = strcmp(argument, user_) == 0;
    reply("331 Please specify the password\r\n");
    return;
  }
  if (strcmp(line, "PASS") == 0) {
    if (userAccepted_ && strcmp(argument, password_) == 0) {
      loggedIn_ = true;
      sendClientEvent(2);
      reply("230 Login successful\r\n");
    } else {
      reply("530 Login incorrect\r\n");
    }
    return;
  }
  if (!loggedIn_) {
    reply("530 Please login first\r\n");
    return;
  }

  if (strcmp(line, "SYST") == 0) {
    reply("215 ZX Spectrum\r\n");
  } else if (strcmp(line, "FEAT") == 0) {
    reply("211-Features:\r\n EPSV\r\n UTF8\r\n SIZE\r\n211 End\r\n");
  } else if (strcmp(line, "OPTS") == 0 || strcmp(line, "NOOP") == 0) {
    reply("200 OK\r\n");
  } else if (strcmp(line, "TYPE") == 0) {
    reply("200 Switching to Binary mode\r\n");
  } else if (strcmp(line, "PWD") == 0 || strcmp(line, "XPWD") == 0) {
    replyFormat("257 \"%s\"\r\n", cwd_);
  } else if (strcmp(line, "CWD") == 0 || strcmp(line, "XCWD") == 0) {
    changeDirectory(argument);
  } else if (strcmp(line, "CDUP") == 0) {
    changeDirectory("..");
  } else if (strcmp(line, "PORT") == 0) {
    setActive(argument, false);
  } else if (strcmp(line, "EPRT") == 0) {
    setActive(argument, true);
  } else if (strcmp(line, "PASV") == 0) {
    enterPassive(false);
  } else if (strcmp(line, "EPSV") == 0) {
    enterPassive(true);
  } else if (strcmp(line, "SIZE") == 0) {
    sendSize(argument);
  } else if (strcmp(line, "LIST") == 0) {
    list(false);
  } else if (strcmp(line, "NLST") == 0) {
    list(true);
  } else if (strcmp(line, "RETR") == 0) {
    retrieve(argument);
  } else if (strcmp(line, "STOR") == 0) {
    store(argument);
  } else if (strcmp(line, "DELE") == 0) {
    deleteFile(argument);
  } else if (strcmp(line, "MKD") == 0 || strcmp(line, "XMKD") == 0) {
    makeDirectory(argument);
  } else if (strcmp(line, "QUIT") == 0) {
    reply("221 Goodbye\r\n");
    dropControl("quit");
  } else {
    reply("502 Command not implemented\r\n");
  }
}

size_t FtpServer::makeRamStats(uint8_t* output, size_t capacity) const {
  if (ramStatCount_ == 0) {
    return 0;
  }
  const size_t required = 1 + static_cast<size_t>(ramStatCount_) * 8;
  if (output == nullptr || capacity < required) {
    return 0;
  }
  output[0] = ramStatCount_;
  size_t offset = 1;
  for (uint8_t index = 0; index < ramStatCount_; ++index) {
    writeLe32(output + offset, ramStatAt_[index]);
    offset += 4;
    writeLe32(output + offset, ramStatFree_[index]);
    offset += 4;
  }
  return required;
}

}  // namespace zifi
