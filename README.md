# ZiFi ESP-01S

Нативная прошивка C++ для ESP-01S/ESP8266. Она заменяет MicroPython, но
сохраняет двоичный UART-протокол ZiFi без изменений со стороны Z80.

## Возможности

- пакеты `[5A][CMD][LEN LE16][DATA][XOR]`, payload до 1024 байт;
- разбор всего `zifi.ini` на ESP, включая BOM, CR/LF, кавычки и комментарии;
- кэш полного `zifi.ini` в LittleFS: запись только при изменении длины/CRC-32,
  проверка CRC при каждом boot и восстановление после незавершённого rename;
- Wi-Fi, `SYS_INFO`, `GET_STEP`, `IPCONFIG`, NTP;
- TCP/HTTP-клиент с вытягиванием тела командами `NET_RECV`;
- FTP server: passive `PASV/EPSV`, active `PORT/EPRT`, `LIST`, `RETR`, `STOR`,
  `SIZE`, `DELE`, `MKD` и файловый VFS на стороне Wild Commander;
- WebDAV class 1 на порту 80: `OPTIONS`, `PROPFIND`, `GET`, `HEAD`, `PUT`,
  `DELETE`, `MKCOL`; он использует тот же VFS и запускается вместе с FTP;
- диагностический HTTP endpoint `http://<IP ESP>:8268/`: последний снимок
  ошибки, команда, heap/фрагментация, стек, Wi-Fi, службы, CRC и ошибки UART;
- явный OTA-режим: `SYS_RESET` -> `UPDATE_START`, TCP-порт 8267 и штатный
  `tools/esp_tool.py` с SHA-256 образа до и после передачи;
- штатный `SYS_RESET (0x0F)`: ACK полностью уходит в UART, затем выполняется
  `ESP.restart()`; software/hardware watchdog не отключаются.

Пошаговая установка плагина, обновление ESP и настройка WinSCP для новичка
описаны в [`WebDAV Server/README.md`](WebDAV%20Server/README.md).

## Зафиксированный SDK

Сборка использует последние стабильные релизы для ESP8266:

- [PlatformIO Core 6.1.19](https://github.com/platformio/platformio-core/releases/tag/v6.1.19);
- [PlatformIO Espressif 8266 platform 4.2.1](https://github.com/platformio/platform-espressif8266/releases/tag/v4.2.1);
- [Arduino Core for ESP8266 3.1.2](https://github.com/esp8266/Arduino/releases/tag/3.1.2)
  (пакет платформы `~3.30102.0`, внутри NONOS SDK 3.0.5).

Версии закреплены в `platformio.ini`; будущий `latest` не сможет незаметно
изменить бинарник.

## Сборка

```powershell
python -m platformio run
```

Выходной файл: `.pio/build/esp01_1m/firmware.bin`.

Host-тест чистого C++-ядра (кадры, CRC, INI) собирается установленным MSVC;
сетевой тест updater запускается обычным Python:

```powershell
powershell -ExecutionPolicy Bypass -File tests\run_tests.ps1
```

## Прошивка ESP-01S

Первая установка нативной прошивки требует UART-программатора и официального
[Espressif esptool](https://docs.espressif.com/projects/esptool/en/latest/esp8266/installation.html).
В переносимой папке `firmware` уже лежат проверенный `firmware.bin`, его
SHA-256 и наш безопасный Python-скрипт, который вызывает `esptool`.

```powershell
cd firmware
py -m pip install --upgrade esptool
py flash_esp01s.py --list-ports
py flash_esp01s.py --port COM5 --erase-all
```

Для проверки комплекта без подключения и без изменения flash:

```powershell
py flash_esp01s.py --port COM5 --erase-all --dry-run
```

Подробная схема подключения, режим загрузчика и восстановление после проблем
описаны в [`firmware/README_RU.md`](firmware/README_RU.md).

Последующие версии ставятся по Wi-Fi после запуска `firmware/update.sna` и
перехода ESP в режим обновления на TCP-порту 8267:

```powershell
python -u tools\esp_tool.py --net 192.168.1.102 --bin firmware\firmware.bin
```

Updater принимает только цельный бинарник, заранее объявленные размер и
SHA-256. До полного совпадения SHA загрузочная запись не создаётся, поэтому
обрыв питания оставляет текущую прошивку загрузочной.

## Где искать код

- `src/main.cpp` — команды Z80, жизненный цикл Wi-Fi/FTP/WebDAV/OTA и reset;
- `src/protocol.cpp` — кадр UART, XOR, CRC-16 блоков и CRC-32 `zifi.ini`;
- `src/config.cpp`, `src/config_store.cpp` — разбор INI и flash-кэш;
- `src/vfs_client.cpp` — запросы к файловому API Wild Commander;
- `src/ftp_server.cpp`, `src/webdav_server.cpp` — файловые серверы;
- `src/net_client.cpp`, `src/ntp_client.cpp` — исходящий HTTP/TCP и NTP;
- `src/ota_server.cpp`, `tools/esp_tool.py` — Wi-Fi update.

В C++ оставлены русские комментарии у форматов пакетов, больших буферов,
таймаутов и участков, где ошибка может повредить файл или обновление.

## Удалённая диагностика

При ошибке снимок системы сохраняется в статической памяти, а ESP лениво
открывает TCP-порт `8268`. До ошибки listener не занимает heap. Снимок можно
прочитать обычным HTTP-запросом:

```powershell
Invoke-WebRequest http://192.168.1.102:8268/ | Select-Object -Expand Content
```

Ответ `ZIFI-DIAG/1` содержит состояние в момент ошибки (`captured_*`) и на
момент чтения (`current_*`). Пароль Wi-Fi и содержимое файлов в него не входят.
Если возникнет аппаратная ошибка, достаточно сообщить IP ESP — диагностический
порт можно прочитать напрямую, отдельный listener на хосте не нужен. После
успешной выдачи отчёта endpoint закрывается и освобождает сетевые ресурсы;
следующая ошибка откроет его снова.

## Политика памяти

Большие UART/TCP/VFS-буферы входят в один статический объект (сборка проверяет
его лимитом 16 КиБ), поэтому они не фрагментируют heap. Динамические ресурсы
библиотек имеют явную границу жизни: клиентские и серверные сокеты закрываются
при смене режима, каждый `File` закрывается, LittleFS размонтируется сразу
после load/save, а `Update` освобождает буфер при ошибке либо перезагружает ESP
после успеха. В проектном коде нет собственных `new`/`malloc`.

## Граница проверки

Сборка и host-тесты не являются доказательством работы на ESP-01S. Аппаратное
подтверждение требует отдельно проверить UART, Wi-Fi, NTP, HTTP, FTP, WebDAV,
reset/watchdog и OTA. Для FTP/WebDAV целостность доказывается новым соединением
и обратным `RETR`/`GET`: совпадением размера, SHA-256 и всех байтов после
каждого `STOR`/`PUT`.
