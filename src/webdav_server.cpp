#include "zifi/webdav_server.hpp"

#include <Arduino.h>

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "zifi/diagnostics.hpp"

namespace zifi {
namespace {

constexpr uint32_t kHeaderTimeoutMs = 10000;
constexpr uint32_t kRequestBodyIdleTimeoutMs = 10000;
constexpr uint32_t kSendTimeoutMs = 30000;
constexpr uint32_t kPutIdleTimeoutMs = 60000;

void setExternalError(char* error, size_t errorSize, const char* text) {
  if (error != nullptr && errorSize != 0) {
    snprintf(error, errorSize, "%s", text);
  }
}

int hexValue(char ch) {
  if (ch >= '0' && ch <= '9') {
    return ch - '0';
  }
  ch = static_cast<char>(tolower(static_cast<unsigned char>(ch)));
  return ch >= 'a' && ch <= 'f' ? ch - 'a' + 10 : -1;
}

}  // namespace

WebDavServer::WebDavServer(VfsClient& vfs)
    : vfs_(vfs),
      server_(kDefaultPort),
      client_(),
      running_(false),
      port_(kDefaultPort),
      acceptedAtMs_(0),
      header_{},
      headerLength_(0),
      ioBuffer_{},
      uploadSlots_{},
      uploadCounts_{},
      uploadReadSlot_(0),
      uploadFillSlot_(0),
      uploadQueued_(0),
      uploadActiveSlot_(-1),
      uploadEof_(false),
      uploadError_(false),
      uploadReadBytes_(0),
      uploadWantedBytes_(0),
      uploadLastProgressMs_(0) {}

bool WebDavServer::start(uint16_t port, char* error, size_t errorSize) {
  stop();
  if (port == 0 || WiFi.status() != WL_CONNECTED) {
    setExternalError(error, errorSize, port == 0 ? "webdav port zero"
                                                : "webdav no wifi");
    return false;
  }
  port_ = port;
  server_.begin(port_, 1);
  server_.setNoDelay(true);
  if (server_.status() != LISTEN) {
    server_.stop();
    setExternalError(error, errorSize, "webdav listen failed");
    return false;
  }
  running_ = true;
  setExternalError(error, errorSize, "");
  return true;
}

void WebDavServer::stop() {
  closeClient();
  server_.stop();
  running_ = false;
}

void WebDavServer::closeClient() {
  if (client_) {
    client_.stop();
  }
  client_ = WiFiClient();
  headerLength_ = 0;
}

bool WebDavServer::sendBytes(const uint8_t* data, size_t length,
                             uint32_t idleTimeoutMs) {
  if (!client_ || (data == nullptr && length != 0)) {
    return false;
  }
  size_t offset = 0;
  uint32_t idleSince = millis();
  while (offset < length) {
    const size_t written = client_.write(data + offset, length - offset);
    if (written != 0) {
      offset += written;
      idleSince = millis();
      yield();
      continue;
    }
    if (!client_.connected() ||
        static_cast<uint32_t>(millis() - idleSince) >= idleTimeoutMs) {
      emitDiagnostic("webdav", "socket send failed");
      return false;
    }
    delay(2);
  }
  return true;
}

bool WebDavServer::sendText(const char* text) {
  return text != nullptr &&
         sendBytes(reinterpret_cast<const uint8_t*>(text), strlen(text),
                   kSendTimeoutMs);
}

bool WebDavServer::sendStatus(uint16_t code, const char* reason,
                              const char* extraHeaders,
                              uint32_t contentLength) {
  char header[384];
  const int length = snprintf(
      header, sizeof(header),
      "HTTP/1.1 %u %s\r\nConnection: close\r\n"
      "Content-Length: %lu\r\n%s%s\r\n",
      code, reason,
      static_cast<unsigned long>(contentLength),
      extraHeaders == nullptr ? "" : extraHeaders,
      extraHeaders != nullptr && *extraHeaders != 0 &&
              extraHeaders[strlen(extraHeaders) - 1] != '\n'
          ? "\r\n"
          : "");
  return length > 0 && static_cast<size_t>(length) < sizeof(header) &&
         sendBytes(reinterpret_cast<const uint8_t*>(header),
                   static_cast<size_t>(length), kSendTimeoutMs);
}

void WebDavServer::acceptClient() {
  if (!server_.hasClient()) {
    return;
  }
  WiFiClient guest = server_.accept();
  if (!guest) {
    return;
  }
  if (client_ && (client_.connected() || client_.available() > 0)) {
    emitDiagnostic("webdav", "HTTP 503 busy");
    static const char busy[] =
        "HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
        "Content-Length: 0\r\n\r\n";
    size_t offset = 0;
    while (offset < sizeof(busy) - 1) {
      const size_t written = guest.write(
          reinterpret_cast<const uint8_t*>(busy) + offset,
          sizeof(busy) - 1 - offset);
      if (written == 0) {
        break;
      }
      offset += written;
    }
    guest.stop();
    return;
  }
  closeClient();
  client_ = guest;
  client_.setNoDelay(true);
  client_.setTimeout(kSendTimeoutMs);
  acceptedAtMs_ = millis();
  headerLength_ = 0;
}

void WebDavServer::receiveHeader() {
  if (!client_) {
    return;
  }
  while (client_.available() > 0) {
    const int value = client_.read();
    if (value < 0) {
      break;
    }
    if (headerLength_ >= kHeaderSize) {
      emitDiagnostic("webdav", "HTTP header too large");
      sendStatus(431, "Request Header Fields Too Large");
      closeClient();
      return;
    }
    header_[headerLength_++] = static_cast<uint8_t>(value);

    // Останавливаем чтение точно на конце заголовка. Тогда начало PUT-body
    // остаётся в TCP и не требует перемещения внутри двухкилобайтного буфера.
    if (headerLength_ >= 4 &&
        memcmp(header_ + headerLength_ - 4, "\r\n\r\n", 4) == 0) {
      const size_t fullLength = headerLength_;
      processRequest(fullLength - 4, fullLength);
      closeClient();
      return;
    }
    if (headerLength_ >= 2 &&
        header_[headerLength_ - 2] == '\n' &&
        header_[headerLength_ - 1] == '\n') {
      const size_t fullLength = headerLength_;
      processRequest(fullLength - 2, fullLength);
      closeClient();
      return;
    }
  }

  if (static_cast<uint32_t>(millis() - acceptedAtMs_) >= kHeaderTimeoutMs) {
    emitDiagnostic("webdav", "HTTP header timeout");
    sendStatus(408, "Request Timeout");
    closeClient();
  } else if (client_.available() == 0 && !client_.connected()) {
    closeClient();
  }
}

void WebDavServer::poll() {
  if (!running_) {
    return;
  }
  acceptClient();
  receiveHeader();
}

bool WebDavServer::equalsNoCase(const char* left, const char* right) {
  while (*left != 0 && *right != 0) {
    if (tolower(static_cast<unsigned char>(*left++)) !=
        tolower(static_cast<unsigned char>(*right++))) {
      return false;
    }
  }
  return *left == *right;
}

const char* WebDavServer::findHeader(char* headers, const char* wanted) {
  char* line = headers;
  while (line != nullptr && *line != 0) {
    char* end = strstr(line, "\r\n");
    size_t delimiterLength = 2;
    if (end == nullptr) {
      end = strchr(line, '\n');
      delimiterLength = 1;
    }
    size_t lineLength = end == nullptr ? strlen(line)
                                       : static_cast<size_t>(end - line);
    char* colon = static_cast<char*>(memchr(line, ':', lineLength));
    if (colon != nullptr) {
      const size_t nameLength = static_cast<size_t>(colon - line);
      bool same = nameLength == strlen(wanted);
      for (size_t i = 0; same && i < nameLength; ++i) {
        same = tolower(static_cast<unsigned char>(line[i])) ==
               tolower(static_cast<unsigned char>(wanted[i]));
      }
      if (same) {
        char* value = colon + 1;
        while (value < line + lineLength && (*value == ' ' || *value == '\t')) {
          ++value;
        }
        // Значение нужно как C-строка. Нулём заменяем только конец найденной
        // строки; для каждого метода требуется максимум один заголовок.
        line[lineLength] = 0;
        return value;
      }
    }
    line = end == nullptr ? nullptr : end + delimiterLength;
  }
  return nullptr;
}

bool WebDavServer::parseContentLength(const char* headers,
                                      uint32_t& contentLength,
                                      bool& present) {
  static constexpr char kWanted[] = "Content-Length";
  contentLength = 0;
  present = false;

  const char* line = headers;
  while (line != nullptr && *line != 0) {
    const char* end = strstr(line, "\r\n");
    size_t delimiterLength = 2;
    if (end == nullptr) {
      end = strchr(line, '\n');
      delimiterLength = 1;
    }
    const size_t lineLength =
        end == nullptr ? strlen(line) : static_cast<size_t>(end - line);
    if (lineLength == 0) {
      break;
    }

    const char* colon =
        static_cast<const char*>(memchr(line, ':', lineLength));
    if (colon != nullptr) {
      const size_t nameLength = static_cast<size_t>(colon - line);
      bool same = nameLength == sizeof(kWanted) - 1;
      for (size_t i = 0; same && i < nameLength; ++i) {
        same = tolower(static_cast<unsigned char>(line[i])) ==
               tolower(static_cast<unsigned char>(kWanted[i]));
      }
      if (same) {
        // Несколько Content-Length делают границу тела неоднозначной.
        if (present) {
          return false;
        }
        const char* value = colon + 1;
        const char* valueEnd = line + lineLength;
        while (value < valueEnd && (*value == ' ' || *value == '\t')) {
          ++value;
        }
        while (valueEnd > value &&
               (valueEnd[-1] == ' ' || valueEnd[-1] == '\t')) {
          --valueEnd;
        }
        if (value == valueEnd) {
          return false;
        }

        uint32_t parsed = 0;
        for (const char* p = value; p < valueEnd; ++p) {
          if (*p < '0' || *p > '9') {
            return false;
          }
          const uint32_t digit = static_cast<uint32_t>(*p - '0');
          if (parsed > (UINT32_MAX - digit) / 10U) {
            return false;
          }
          parsed = parsed * 10U + digit;
        }
        contentLength = parsed;
        present = true;
      }
    }
    line = end == nullptr ? nullptr : end + delimiterLength;
  }
  return true;
}

bool WebDavServer::discardRequestBody(uint32_t contentLength) {
  uint32_t remaining = contentLength;
  uint32_t idleSince = millis();
  while (remaining != 0) {
    const int available = client_.available();
    if (available > 0) {
      size_t wanted = static_cast<size_t>(available);
      if (wanted > sizeof(ioBuffer_)) {
        wanted = sizeof(ioBuffer_);
      }
      if (wanted > remaining) {
        wanted = static_cast<size_t>(remaining);
      }
      const int received = client_.read(ioBuffer_, wanted);
      if (received > 0) {
        remaining -= static_cast<uint32_t>(received);
        idleSince = millis();
        continue;
      }
    }
    if (!client_.connected() ||
        static_cast<uint32_t>(millis() - idleSince) >=
            kRequestBodyIdleTimeoutMs) {
      emitDiagnostic("webdav", "request body incomplete");
      return false;
    }
    delay(1);
    yield();
  }
  return true;
}

bool WebDavServer::decodePath(const char* requestTarget,
                              char output[kMaxPath + 1]) const {
  if (requestTarget == nullptr) {
    return false;
  }
  if (strcmp(requestTarget, "*") == 0) {
    // Стандартная форма "OPTIONS * HTTP/1.1" относится ко всему серверу.
    output[0] = '/';
    output[1] = 0;
    return true;
  }
  // Некоторые клиенты посылают absolute-form URI. Отбрасываем схему/узел и
  // оставляем только путь; обычный origin-form уже начинается с '/'.
  const char* source = requestTarget;
  const char* scheme = strstr(source, "://");
  if (scheme != nullptr) {
    source = strchr(scheme + 3, '/');
    if (source == nullptr) {
      source = "/";
    }
  }

  char decoded[kMaxPath + 1];
  size_t decodedLength = 0;
  while (*source != 0 && *source != '?' && *source != '#') {
    uint8_t byte = static_cast<uint8_t>(*source++);
    if (byte == '%') {
      const int high = hexValue(source[0]);
      const int low = source[0] != 0 ? hexValue(source[1]) : -1;
      if (high < 0 || low < 0) {
        return false;
      }
      byte = static_cast<uint8_t>((high << 4) | low);
      source += 2;
    }
    if (byte == 0 || byte == '\r' || byte == '\n') {
      return false;
    }
    if (decodedLength >= kMaxPath) {
      return false;
    }
    decoded[decodedLength++] = byte == '\\' ? '/' : static_cast<char>(byte);
  }
  decoded[decodedLength] = 0;
  if (decodedLength == 0 || decoded[0] != '/') {
    return false;
  }

  // Нормализация не даёт URI вида /../../ выйти выше корня VFS.
  output[0] = '/';
  output[1] = 0;
  const char* cursor = decoded;
  while (*cursor != 0) {
    while (*cursor == '/') {
      ++cursor;
    }
    if (*cursor == 0) {
      break;
    }
    const char* end = strchr(cursor, '/');
    const size_t partLength = end == nullptr ? strlen(cursor)
                                             : static_cast<size_t>(end - cursor);
    if (partLength == 1 && cursor[0] == '.') {
      cursor = end == nullptr ? cursor + partLength : end;
      continue;
    }
    if (partLength == 2 && cursor[0] == '.' && cursor[1] == '.') {
      size_t length = strlen(output);
      while (length > 1 && output[length - 1] != '/') {
        --length;
      }
      if (length > 1) {
        --length;
      }
      output[length] = 0;
    } else {
      size_t length = strlen(output);
      const size_t slash = length > 1 ? 1 : 0;
      if (length + slash + partLength > kMaxPath) {
        return false;
      }
      if (slash != 0) {
        output[length++] = '/';
      }
      memcpy(output + length, cursor, partLength);
      output[length + partLength] = 0;
    }
    cursor = end == nullptr ? cursor + partLength : end;
  }
  return true;
}

void WebDavServer::processRequest(size_t headerLength, size_t bodyOffset) {
  header_[headerLength] = 0;
  char* request = reinterpret_cast<char*>(header_);
  char* firstEnd = strstr(request, "\r\n");
  size_t delimiterLength = 2;
  if (firstEnd == nullptr) {
    firstEnd = strchr(request, '\n');
    delimiterLength = 1;
  }
  if (firstEnd == nullptr) {
    sendStatus(400, "Bad Request");
    return;
  }
  *firstEnd = 0;
  char* method = request;
  char* target = strchr(method, ' ');
  if (target == nullptr) {
    sendStatus(400, "Bad Request");
    return;
  }
  *target++ = 0;
  while (*target == ' ') {
    ++target;
  }
  char* version = strchr(target, ' ');
  if (version == nullptr) {
    sendStatus(400, "Bad Request");
    return;
  }
  *version++ = 0;
  if (strncmp(version, "HTTP/1.", 7) != 0) {
    sendStatus(505, "HTTP Version Not Supported");
    return;
  }
  for (char* p = method; *p != 0; ++p) {
    *p = static_cast<char>(toupper(static_cast<unsigned char>(*p)));
  }
  char path[kMaxPath + 1];
  if (!decodePath(target, path)) {
    sendStatus(400, "Bad Path");
    return;
  }
  char* headers = firstEnd + delimiterLength;

  uint32_t contentLength = 0;
  bool hasContentLength = false;
  if (!parseContentLength(headers, contentLength, hasContentLength)) {
    sendStatus(400, "Bad Content-Length");
    return;
  }
  const bool isPut = equalsNoCase(method, "PUT");
  // WinSCP посылает XML-тело с PROPFIND. Если закрыть сокет, не дочитав его,
  // lwIP ответит TCP RST и клиент сочтёт уже разобранный 207 оборванным.
  if (!isPut && hasContentLength && contentLength != 0 &&
      !discardRequestBody(contentLength)) {
    sendStatus(408, "Request Timeout");
    return;
  }

  if (equalsNoCase(method, "OPTIONS")) {
    handleOptions();
  } else if (equalsNoCase(method, "PROPFIND")) {
    const char* depth = findHeader(headers, "Depth");
    handlePropfind(path, depth == nullptr ? "1" : depth);
  } else if (equalsNoCase(method, "GET")) {
    handleGet(path, false);
  } else if (equalsNoCase(method, "HEAD")) {
    handleGet(path, true);
  } else if (isPut) {
    if (!hasContentLength) {
      sendStatus(411, "Length Required");
      return;
    }
    const size_t initialLength = headerLength_ > bodyOffset
                                     ? headerLength_ - bodyOffset
                                     : 0;
    handlePut(path, contentLength, header_ + bodyOffset, initialLength);
  } else if (equalsNoCase(method, "DELETE")) {
    handleDelete(path);
  } else if (equalsNoCase(method, "MKCOL")) {
    handleMkcol(path);
  } else {
    sendStatus(405, "Method Not Allowed",
               "Allow: OPTIONS, PROPFIND, GET, HEAD, PUT, DELETE, MKCOL\r\n");
  }
}

void WebDavServer::handleOptions() {
  sendStatus(200, "OK",
             "Allow: OPTIONS, PROPFIND, GET, HEAD, PUT, DELETE, MKCOL\r\n"
             "DAV: 1\r\n");
}

bool WebDavServer::sendEncodedHref(const char* path) {
  static constexpr char kHex[] = "0123456789ABCDEF";
  if (!sendText("<d:href>")) {
    return false;
  }
  for (const uint8_t* p = reinterpret_cast<const uint8_t*>(path); *p != 0; ++p) {
    const uint8_t byte = *p;
    const bool plain = isalnum(byte) || byte == '/' || byte == '-' ||
                       byte == '_' || byte == '.' || byte == '~';
    if (plain) {
      if (!sendBytes(&byte, 1, kSendTimeoutMs)) {
        return false;
      }
    } else {
      const uint8_t encoded[3] = {
          '%', static_cast<uint8_t>(kHex[byte >> 4]),
          static_cast<uint8_t>(kHex[byte & 0x0F])};
      if (!sendBytes(encoded, sizeof(encoded), kSendTimeoutMs)) {
        return false;
      }
    }
  }
  return sendText("</d:href>\n");
}

bool WebDavServer::sendProp(const char* path, const VfsEntry& entry) {
  if (!sendText("<d:response>\n") || !sendEncodedHref(path) ||
      !sendText("<d:propstat><d:prop>\n")) {
    return false;
  }
  if (entry.isDirectory) {
    if (!sendText("<d:resourcetype><d:collection/></d:resourcetype>\n")) {
      return false;
    }
  } else {
    char sizeLine[80];
    const int length = snprintf(
        sizeLine, sizeof(sizeLine),
        "<d:resourcetype/><d:getcontentlength>%lu</d:getcontentlength>\n",
        static_cast<unsigned long>(entry.size));
    if (length <= 0 || static_cast<size_t>(length) >= sizeof(sizeLine) ||
        !sendBytes(reinterpret_cast<const uint8_t*>(sizeLine),
                   static_cast<size_t>(length), kSendTimeoutMs)) {
      return false;
    }
  }
  return sendText(
      "</d:prop><d:status>HTTP/1.1 200 OK</d:status>"
      "</d:propstat></d:response>\n");
}

void WebDavServer::handlePropfind(const char* path, const char* depth) {
  VfsEntry root;
  if (!vfs_.stat(path, root)) {
    sendStatus(404, "Not Found");
    return;
  }
  if (!sendText("HTTP/1.1 207 Multi-Status\r\n"
                "Content-Type: application/xml; charset=utf-8\r\n"
                "Connection: close\r\n\r\n"
                "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n"
                "<d:multistatus xmlns:d=\"DAV:\">\n") ||
      !sendProp(path, root)) {
    return;
  }

  // Depth: infinity на устройстве с 64 КБ RAM сознательно ограничиваем одним
  // уровнем: ответ идёт потоком, но рекурсивный обход потребовал бы стек путей.
  if (strcmp(depth, "0") != 0 && root.isDirectory &&
      vfs_.openDirectory(path)) {
    while (true) {
      VfsEntry child;
      bool atEnd = false;
      if (!vfs_.readDirectory(child, atEnd) || atEnd) {
        break;
      }
      char childPath[kMaxPath + 1];
      const size_t rootLength = strlen(path);
      const size_t nameLength = strlen(child.name);
      const size_t slash = rootLength > 1 ? 1 : 0;
      if (rootLength + slash + nameLength > kMaxPath) {
        continue;
      }
      memcpy(childPath, path, rootLength);
      size_t offset = rootLength;
      if (slash != 0) {
        childPath[offset++] = '/';
      }
      memcpy(childPath + offset, child.name, nameLength + 1);
      if (!sendProp(childPath, child)) {
        return;
      }
      yield();
    }
  }
  sendText("</d:multistatus>\n");
}

void WebDavServer::handleGet(const char* path, bool headersOnly) {
  VfsEntry entry;
  if (!vfs_.stat(path, entry) || entry.isDirectory) {
    sendStatus(404, "Not Found");
    return;
  }
  if (!headersOnly && !vfs_.openFile(path, false)) {
    sendStatus(404, "Not Found");
    return;
  }
  if (!sendStatus(200, "OK", "Content-Type: application/octet-stream\r\n",
                  entry.size)) {
    if (!headersOnly) {
      vfs_.closeFile();
    }
    return;
  }
  if (headersOnly) {
    return;
  }
  uint32_t sent = 0;
  while (sent < entry.size) {
    const uint32_t remaining = entry.size - sent;
    const size_t wanted = remaining < sizeof(ioBuffer_)
                              ? static_cast<size_t>(remaining)
                              : sizeof(ioBuffer_);
    size_t received = 0;
    if (!vfs_.readFile(ioBuffer_, sizeof(ioBuffer_), wanted, received) ||
        received == 0 || !sendBytes(ioBuffer_, received, kSendTimeoutMs)) {
      break;  // Content-Length позволит клиенту увидеть оборванное тело.
    }
    sent += received;
  }
  vfs_.closeFile();
}

void WebDavServer::resetUploadRing() {
  memset(uploadCounts_, 0, sizeof(uploadCounts_));
  uploadReadSlot_ = 0;
  uploadFillSlot_ = 0;
  uploadQueued_ = 0;
  uploadActiveSlot_ = -1;
  uploadEof_ = uploadReadBytes_ >= uploadWantedBytes_;
  uploadError_ = false;
  uploadLastProgressMs_ = millis();
}

bool WebDavServer::prefetchUpload() {
  if (uploadEof_ || uploadError_) {
    return false;
  }
  if (uploadReadBytes_ >= uploadWantedBytes_) {
    uploadEof_ = true;
    return false;
  }
  if (uploadQueued_ >= kUploadSlotCount ||
      (uploadActiveSlot_ >= 0 && uploadFillSlot_ == uploadActiveSlot_)) {
    return false;
  }
  const int available = client_.available();
  if (available <= 0) {
    if (!client_.connected()) {
      uploadEof_ = true;  // Обработчик ниже отличит ранний EOF по счётчику.
    }
    return false;
  }
  uint32_t remaining = uploadWantedBytes_ - uploadReadBytes_;
  size_t wanted = static_cast<size_t>(available) < kUploadSlotSize
                      ? static_cast<size_t>(available)
                      : kUploadSlotSize;
  if (wanted > remaining) {
    wanted = static_cast<size_t>(remaining);
  }
  const int received = client_.read(uploadSlots_[uploadFillSlot_], wanted);
  if (received <= 0 || received > static_cast<int>(kUploadSlotSize)) {
    uploadError_ = true;
    return false;
  }
  uploadCounts_[uploadFillSlot_] = static_cast<uint16_t>(received);
  uploadFillSlot_ =
      static_cast<uint8_t>((uploadFillSlot_ + 1) % kUploadSlotCount);
  ++uploadQueued_;
  uploadReadBytes_ += static_cast<uint32_t>(received);
  uploadLastProgressMs_ = millis();
  if (uploadReadBytes_ >= uploadWantedBytes_) {
    uploadEof_ = true;
  }
  return true;
}

void WebDavServer::prefetchUploadThunk(void* context) {
  static_cast<WebDavServer*>(context)->prefetchUpload();
}

void WebDavServer::handlePut(const char* path, uint32_t contentLength,
                             const uint8_t* initialBody,
                             size_t initialLength) {
  if (!vfs_.openFile(path, true)) {
    sendStatus(409, "Conflict");
    return;
  }
  uploadWantedBytes_ = contentLength;
  const size_t initial = initialLength < contentLength
                             ? initialLength
                             : static_cast<size_t>(contentLength);
  uploadReadBytes_ = initial;
  resetUploadRing();

  bool failed = initial != 0 && !vfs_.writeFile(initialBody, initial);
  uint32_t stored = initial;
  uint8_t emptyPolls = 0;
  while (!failed && uploadQueued_ < kUploadSlotCount - 1 &&
         !uploadEof_ && !uploadError_ && emptyPolls < 3) {
    if (prefetchUpload()) {
      emptyPolls = 0;
    } else {
      ++emptyPolls;
      delay(1);
    }
  }

  while (!failed && stored < contentLength) {
    if (uploadQueued_ != 0) {
      const uint8_t slot = uploadReadSlot_;
      uploadActiveSlot_ = static_cast<int8_t>(slot);
      const size_t count = uploadCounts_[slot];
      uploadReadSlot_ =
          static_cast<uint8_t>((uploadReadSlot_ + 1) % kUploadSlotCount);
      --uploadQueued_;
      if (!vfs_.writeFile(uploadSlots_[slot], count,
                          prefetchUploadThunk, this)) {
        failed = true;
      }
      stored += count;
      uploadCounts_[slot] = 0;
      uploadActiveSlot_ = -1;
      uploadLastProgressMs_ = millis();
      continue;
    }
    if (uploadError_ || (uploadEof_ && uploadReadBytes_ < contentLength)) {
      failed = true;
      break;
    }
    if (!prefetchUpload()) {
      if (static_cast<uint32_t>(millis() - uploadLastProgressMs_) >=
          kPutIdleTimeoutMs) {
        failed = true;
        break;
      }
      delay(2);
      yield();
    }
  }

  const bool closed = vfs_.closeFile(!failed);
  if (!closed) {
    failed = true;
  }
  if (failed || stored != contentLength) {
    char vfsError[64];
    snprintf(vfsError, sizeof(vfsError), "%s", vfs_.lastError());
    vfs_.remove(path);
    char diagnostic[96];
    snprintf(diagnostic, sizeof(diagnostic),
             "PUT failed stored %lu wanted %lu vfs %.40s",
             static_cast<unsigned long>(stored),
             static_cast<unsigned long>(contentLength), vfsError);
    emitDiagnostic("webdav", diagnostic);
    sendStatus(507, "Insufficient Storage");
  } else {
    sendStatus(201, "Created");
  }
}

void WebDavServer::handleDelete(const char* path) {
  if (vfs_.remove(path)) {
    sendStatus(204, "No Content");
  } else {
    sendStatus(404, "Not Found");
  }
}

void WebDavServer::handleMkcol(const char* path) {
  if (vfs_.makeDirectory(path)) {
    sendStatus(201, "Created");
  } else {
    sendStatus(409, "Conflict");
  }
}

}  // namespace zifi
