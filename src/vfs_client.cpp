#include "zifi/vfs_client.hpp"

#include <Arduino.h>

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "zifi/diagnostics.hpp"

namespace zifi {
namespace {

constexpr uint32_t kNormalTimeoutMs = 5000;
constexpr uint32_t kFragmentTimeoutMs = 30000;
constexpr uint32_t kMutateTimeoutMs = 60000;
constexpr uint32_t kCloseTimeoutMs = 180000;

}  // namespace

VfsClient::VfsClient(UartTransport& transport)
    : transport_(transport),
      lastError_{},
      writeBuffer_{},
      fragment_{},
      writeCount_(0),
      writeSequence_(0),
      writeActive_(false),
      writeFailed_(false) {
  snprintf(lastError_, sizeof(lastError_), "none");
}

void VfsClient::setError(const char* format, ...) {
  va_list arguments;
  va_start(arguments, format);
  vsnprintf(lastError_, sizeof(lastError_), format, arguments);
  va_end(arguments);
  if (strcmp(lastError_, "none") != 0) {
    emitDiagnostic("vfs", lastError_);
  }
}

void VfsClient::handleUnexpected(void* context, const PacketView& packet) {
  auto* self = static_cast<VfsClient*>(context);
  // Во время медленной записи SD плагин может проверить, жива ли плата.
  // Ответ на PING безопасен: он не меняет состояние текущей VFS-операции.
  if (packet.command == kPing) {
    self->transport_.send(kReady);
  } else if (packet.command == kSysReset) {
    // RESET должен оставаться аварийным выходом даже когда FTP ждёт медленную
    // VFS-операцию. Пакет уже принят внутренним waitFor, поэтому выполняем тот
    // же ACK -> flush -> hardware restart прямо здесь.
    self->transport_.sendAck();
    self->transport_.flush();
    delay(100);
    ESP.restart();
  }
  // Остальные команды во время синхронного VFS-запроса не выполняем:
  // повторный вход в FTP/VFS изменил бы буферы, которыми уже идёт обмен.
}

bool VfsClient::request(uint8_t command, const uint8_t* data, uint16_t length,
                        uint32_t timeoutMs, PacketView& response,
                        IdleHook idleHook, void* idleContext) {
  setError("none");
  if (!transport_.send(command, data, length)) {
    setError("uart-send-%02x", command);
    return false;
  }
  if (!transport_.waitFor(command, timeoutMs, response,
                          idleHook, idleContext,
                          handleUnexpected, this)) {
    setError("timeout-%02x", command);
    return false;
  }
  return true;
}

bool VfsClient::pathRequest(uint8_t command, const char* path,
                            uint32_t timeoutMs, PacketView& response) {
  if (path == nullptr) {
    setError("path-null");
    return false;
  }
  const size_t length = strlen(path) + 1;  // Z80 ждёт завершающий ноль.
  if (length > kMaxPayload) {
    setError("path-long");
    return false;
  }
  return request(command, reinterpret_cast<const uint8_t*>(path),
                 static_cast<uint16_t>(length), timeoutMs, response);
}

bool VfsClient::stat(const char* path, VfsEntry& entry) {
  PacketView response;
  if (!pathRequest(kVfsStat, path, kNormalTimeoutMs, response)) {
    return false;
  }
  // Формат: [status][is_dir][size LE32]. Любой ненулевой status означает,
  // что путь не найден либо файловый API Z80 вернул ошибку.
  if (response.length < 6 || response.data[0] != 0) {
    setError("stat-%u", response.length ? response.data[0] : 255);
    return false;
  }
  entry.isDirectory = response.data[1] != 0;
  entry.size = readLe32(response.data + 2);
  entry.name[0] = 0;
  return true;
}

bool VfsClient::openDirectory(const char* path) {
  PacketView response;
  if (!pathRequest(kVfsOpenDir, path, kNormalTimeoutMs, response)) {
    return false;
  }
  if (response.length < 1 || response.data[0] != 0) {
    setError("opendir-%u", response.length ? response.data[0] : 255);
    return false;
  }
  return true;
}

bool VfsClient::readDirectory(VfsEntry& entry, bool& atEnd) {
  atEnd = false;
  PacketView response;
  if (!request(kVfsReadDir, nullptr, 0, kNormalTimeoutMs, response)) {
    return false;
  }
  // Конец каталога в текущем плагине приходит как короткий/ненулевой ответ.
  // Для FTP это не ошибка передачи: LIST просто завершает поток.
  if (response.length < 6 || response.data[0] != 0) {
    atEnd = true;
    return true;
  }
  entry.isDirectory = response.data[1] != 0;
  entry.size = readLe32(response.data + 2);
  size_t nameLength = response.length - 6;
  if (nameLength >= sizeof(entry.name)) {
    nameLength = sizeof(entry.name) - 1;
  }
  memcpy(entry.name, response.data + 6, nameLength);
  entry.name[nameLength] = 0;
  // Z80 обычно включает NUL в payload; удаляем его и возможные лишние нули.
  while (nameLength > 0 && entry.name[nameLength - 1] == 0) {
    entry.name[--nameLength] = 0;
  }
  return true;
}

void VfsClient::resetWriteState(bool active) {
  writeCount_ = 0;
  writeSequence_ = 0;
  writeActive_ = active;
  writeFailed_ = false;
}

bool VfsClient::openFile(const char* path, bool forWrite) {
  if (path == nullptr) {
    setError("open-path-null");
    return false;
  }
  const size_t pathLength = strlen(path) + 1;
  if (pathLength + 1 > sizeof(fragment_)) {
    setError("open-path-long");
    return false;
  }
  if (forWrite) {
    resetWriteState(false);
  }

  // Первый байт: 0 — чтение, 1 — новая запись. Путь идёт сразу следом и
  // завершается нулём, поэтому отдельная динамическая строка не нужна.
  fragment_[0] = forWrite ? 1 : 0;
  memcpy(fragment_ + 1, path, pathLength);
  PacketView response;
  const uint32_t timeout = forWrite ? kMutateTimeoutMs : kNormalTimeoutMs;
  if (!request(kVfsOpen, fragment_, static_cast<uint16_t>(pathLength + 1),
               timeout, response)) {
    return false;
  }
  if (response.length < 1 || response.data[0] != 0) {
    setError("open-%u", response.length ? response.data[0] : 255);
    return false;
  }
  if (forWrite) {
    resetWriteState(true);
  }
  return true;
}

bool VfsClient::readFile(uint8_t* output, size_t capacity, size_t wanted,
                         size_t& received) {
  received = 0;
  if (output == nullptr || capacity == 0) {
    setError("read-range");
    return false;
  }
  if (wanted > capacity) {
    wanted = capacity;
  }
  if (wanted > kBlockSize) {
    wanted = kBlockSize;
  }
  uint8_t payload[2];
  writeLe16(payload, static_cast<uint16_t>(wanted));
  PacketView response;
  if (!request(kVfsRead, payload, sizeof(payload), kNormalTimeoutMs, response)) {
    return false;
  }
  if (response.length < 1 || response.data[0] != 0) {
    setError("read-%u", response.length ? response.data[0] : 255);
    return false;
  }
  received = response.length - 1;
  if (received > capacity) {
    setError("read-overflow");
    received = 0;
    return false;
  }
  if (received != 0) {
    memcpy(output, response.data + 1, received);
  }
  return true;
}

bool VfsClient::checkBlockAck(const PacketView& response, uint8_t sequence,
                              uint16_t accepted) {
  // Z80 подтверждает каждый фрагмент, а не только весь блок. Так повторная
  // отправка или потеря фрагмента обнаруживается до записи неверных байтов.
  if (response.length < 4) {
    setError("block-ack-len");
    return false;
  }
  if (response.data[0] != 0) {
    setError("block-status-%u", response.data[0]);
    return false;
  }
  if (response.data[1] != sequence) {
    setError("block-seq-%u", response.data[1]);
    return false;
  }
  const uint16_t got = readLe16(response.data + 2);
  if (got != accepted) {
    setError("block-accepted-%u", got);
    return false;
  }
  return true;
}

bool VfsClient::flushWriteBlock(size_t rawLength,
                                IdleHook idleHook, void* idleContext) {
  if (rawLength == 0 || rawLength > kBlockSize) {
    setError("block-range");
    return false;
  }
  const uint8_t sequence = writeSequence_;
  const uint16_t crc = crc16CcittFalse(writeBuffer_, rawLength);

  // Первый RAW-фрагмент: kind, seq, исходная/хранимая длина, CRC и до 248
  // байт. Сжатие намеренно не используется: совместимость с Z80 сохранена,
  // а C++-прошивке не нужен ещё один 512-байтный буфер компрессора.
  fragment_[0] = 0x00;
  fragment_[1] = sequence;
  writeLe16(fragment_ + 2, static_cast<uint16_t>(rawLength));
  writeLe16(fragment_ + 4, static_cast<uint16_t>(rawLength));
  writeLe16(fragment_ + 6, crc);
  size_t count = rawLength < kFirstData ? rawLength : kFirstData;
  memcpy(fragment_ + 8, writeBuffer_, count);

  PacketView response;
  uint16_t accepted = static_cast<uint16_t>(count);
  if (!request(kVfsBlock, fragment_, static_cast<uint16_t>(8 + count),
               kFragmentTimeoutMs, response, idleHook, idleContext) ||
      !checkBlockAck(response, sequence, accepted)) {
    return false;
  }

  size_t offset = count;
  while (offset < rawLength) {
    const size_t remaining = rawLength - offset;
    count = remaining < kContinueData ? remaining : kContinueData;
    fragment_[0] = 0x80;
    fragment_[1] = sequence;
    writeLe16(fragment_ + 2, static_cast<uint16_t>(offset));
    memcpy(fragment_ + 4, writeBuffer_ + offset, count);
    accepted = static_cast<uint16_t>(offset + count);
    if (!request(kVfsBlock, fragment_, static_cast<uint16_t>(4 + count),
                 kFragmentTimeoutMs, response, idleHook, idleContext) ||
        !checkBlockAck(response, sequence, accepted)) {
      return false;
    }
    offset += count;
  }
  writeSequence_ = static_cast<uint8_t>(sequence + 1);
  return true;
}

bool VfsClient::writeFile(const uint8_t* data, size_t length,
                          IdleHook idleHook, void* idleContext) {
  if (!writeActive_) {
    setError("write-not-open");
    return false;
  }
  if (writeFailed_) {
    return false;
  }
  if (data == nullptr && length != 0) {
    setError("write-null");
    writeFailed_ = true;
    return false;
  }

  size_t offset = 0;
  while (offset < length) {
    const size_t room = kBlockSize - writeCount_;
    const size_t remaining = length - offset;
    const size_t take = remaining < room ? remaining : room;
    memcpy(writeBuffer_ + writeCount_, data + offset, take);
    writeCount_ += take;
    offset += take;
    if (writeCount_ == kBlockSize) {
      if (!flushWriteBlock(kBlockSize, idleHook, idleContext)) {
        writeFailed_ = true;
        return false;
      }
      writeCount_ = 0;
    }
  }
  return true;
}

bool VfsClient::closeFile(bool commit) {
  const bool wasWrite = writeActive_;

  if (wasWrite && commit && writeFailed_) {
    // Сохраняем первичную причину: abort тоже может не получить ответ, но для
    // диагностики важнее ошибка блока, из-за которой начался откат.
    char saved[sizeof(lastError_)];
    snprintf(saved, sizeof(saved), "%s", lastError_);
    const uint8_t abort = 0;
    PacketView ignored;
    request(kVfsClose, &abort, 1, kCloseTimeoutMs, ignored);
    resetWriteState(false);
    snprintf(lastError_, sizeof(lastError_), "%s", saved);
    return false;
  }

  if (wasWrite && commit && writeCount_ != 0) {
    if (!flushWriteBlock(writeCount_)) {
      char saved[sizeof(lastError_)];
      snprintf(saved, sizeof(saved), "%s", lastError_);
      const uint8_t abort = 0;
      PacketView ignored;
      request(kVfsClose, &abort, 1, kCloseTimeoutMs, ignored);
      resetWriteState(false);
      snprintf(lastError_, sizeof(lastError_), "%s", saved);
      return false;
    }
  }

  const uint8_t abort = 0;
  PacketView response;
  const uint8_t* payload = commit ? nullptr : &abort;
  const uint16_t length = commit ? 0 : 1;
  const bool requested = request(kVfsClose, payload, length,
                                 kCloseTimeoutMs, response);
  bool closed = requested && response.length >= 1 && response.data[0] == 0;
  if (requested && !closed) {
    setError("close-%u", response.length ? response.data[0] : 255);
  }
  if (wasWrite) {
    resetWriteState(false);
  }
  return closed;
}

bool VfsClient::remove(const char* path) {
  PacketView response;
  if (!pathRequest(kVfsDelete, path, kMutateTimeoutMs, response)) {
    return false;
  }
  if (response.length < 1 || response.data[0] != 0) {
    setError("delete-%u", response.length ? response.data[0] : 255);
    return false;
  }
  return true;
}

bool VfsClient::makeDirectory(const char* path) {
  PacketView response;
  if (!pathRequest(kVfsMkdir, path, kMutateTimeoutMs, response)) {
    return false;
  }
  if (response.length < 1 || response.data[0] != 0) {
    setError("mkdir-%u", response.length ? response.data[0] : 255);
    return false;
  }
  return true;
}

}  // namespace zifi
