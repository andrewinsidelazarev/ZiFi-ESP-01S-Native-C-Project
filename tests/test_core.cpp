#include <assert.h>
#include <stdint.h>
#include <string.h>

#include <vector>

#include "zifi/config.hpp"
#include "zifi/protocol.hpp"

namespace {

bool appendBytes(void* context, const uint8_t* data, size_t length) {
  auto* output = static_cast<std::vector<uint8_t>*>(context);
  output->insert(output->end(), data, data + length);
  return true;
}

void testFrameRoundTrip() {
  const uint8_t payload[] = {1, 2, 3};
  std::vector<uint8_t> wire;
  assert(zifi::writeFrame(appendBytes, &wire, zifi::kEcho,
                          payload, sizeof(payload)));
  const uint8_t expected[] = {0x5A, 0x00, 0x03, 0x00, 1, 2, 3, 0x03};
  assert(wire.size() == sizeof(expected));
  assert(memcmp(wire.data(), expected, sizeof(expected)) == 0);

  zifi::FrameParser parser;
  zifi::PacketView packet;
  bool complete = false;
  for (size_t i = 0; i < wire.size(); ++i) {
    complete = parser.feed(wire[i], static_cast<uint32_t>(i), packet);
  }
  assert(complete);
  assert(packet.command == zifi::kEcho);
  assert(packet.length == sizeof(payload));
  assert(memcmp(packet.data, payload, sizeof(payload)) == 0);
}

void testBadChecksumAndTimeout() {
  const uint8_t bytes[] = {0x5A, 0x04, 0x00, 0x00, 0x05};
  zifi::FrameParser parser;
  zifi::PacketView packet;
  for (size_t i = 0; i < sizeof(bytes); ++i) {
    assert(!parser.feed(bytes[i], static_cast<uint32_t>(i), packet));
  }
  assert(parser.badChecksumCount() == 1);

  assert(!parser.feed(0x5A, 100, packet));
  assert(!parser.feed(0x00, 101, packet));
  assert(parser.checkTimeout(1000));
  assert(parser.resyncCount() == 1);
}

void testCrcVectors() {
  const uint8_t vector[] = {'1', '2', '3', '4', '5', '6', '7', '8', '9'};
  assert(zifi::crc16CcittFalse(vector, sizeof(vector)) == 0x29B1);
  assert(zifi::crc32IsoHdlc(vector, sizeof(vector)) == 0xCBF43926UL);
}

void testIniParser() {
  const uint8_t ini[] = {
      0xEF, 0xBB, 0xBF,
      'S','S','I','D',':',' ','"','M','y',' ','W','i','F','i','"','\r','\n',
      ';','c','o','m','m','e','n','t','\r',
      'P','a','S','s','W','o','R','d',':',' ','s','e','c','r','e','t','\n',
      't','i','m','e',':',' ','-','2',' ',';',' ','n','o','t','e','\n',
      'n','a','m','e',':',' ','A','n','d','r','e','w','\n',
      'n','a','m','e',':',' ','L','a','z','a','r','e','v','\n'};
  zifi::IniConfig config;
  char error[64];
  assert(config.parse(ini, sizeof(ini), error, sizeof(error)));
  assert(strcmp(config.ssid(), "My WiFi") == 0);
  assert(strcmp(config.password(), "secret") == 0);
  assert(strcmp(config.get("NAME", ""), "Lazarev") == 0);
  assert(config.timezoneHours() == -2);

  uint8_t longLine[180];
  memset(longLine, 'x', sizeof(longLine));
  longLine[0] = 's';
  longLine[1] = ':';
  assert(!config.parse(longLine, sizeof(longLine), error, sizeof(error)));
  assert(strcmp(error, "ini line too long") == 0);
}

}  // namespace

int main() {
  testFrameRoundTrip();
  testBadChecksumAndTimeout();
  testCrcVectors();
  testIniParser();
  return 0;
}
