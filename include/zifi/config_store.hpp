#pragma once

#include <stddef.h>
#include <stdint.h>

namespace zifi {

// Результат saveIfChanged позволяет отличить нормальный cache hit от записи.
enum class ConfigSaveResult : uint8_t {
  kUnchanged,
  kWritten,
  kError,
};

// Постоянный кэш исходного zifi.ini в 64-КБ разделе LittleFS.
// Во flash хранится именно весь файл, а не только Wi-Fi: будущие подсистемы
// смогут получать name/token и новые ключи из того же проверенного снимка.
class ConfigStore {
 public:
  static constexpr size_t kMaxIniSize = 512;

  ConfigStore();

  bool begin(char* error, size_t errorSize);
  bool load(uint8_t* output, size_t capacity, size_t& length,
            char* error, size_t errorSize);
  ConfigSaveResult saveIfChanged(const uint8_t* data, size_t length,
                                 char* error, size_t errorSize);

  bool hasValidConfig() const { return valid_; }
  uint32_t checksum() const { return checksum_; }
  uint16_t storedLength() const { return length_; }

  static uint32_t crc32(const uint8_t* data, size_t length);

 private:
  bool loadPath(const char* path, uint8_t* output, size_t capacity,
                size_t& length, uint32_t& checksum);
  bool writeNewFile(const uint8_t* data, size_t length, uint32_t checksum,
                    char* error, size_t errorSize);

  // Флаг означает, что раздел однажды успешно проверен. Сам LittleFS между
  // операциями размонтирован и не держит heap-буферы.
  bool available_;
  bool valid_;
  uint32_t checksum_;
  uint16_t length_;
};

}  // namespace zifi
