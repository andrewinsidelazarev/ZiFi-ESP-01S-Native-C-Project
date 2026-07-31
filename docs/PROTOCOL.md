# Контракт ZiFi native

Источник совместимости: `ZiFi Micro Python/API.md` и общий `proto.asm`.

Кадр в обе стороны:

```text
5A CMD LEN_L LEN_H DATA... CSUM
```

`CSUM` — XOR `CMD`, обоих байтов длины и всего payload. `5A` в сумму не
входит. Максимальный payload — 1024 байта. В простое ESP ничего не передаёт.

Основные команды Z80 -> ESP:

| CMD | Назначение | Ответ |
|---:|---|---:|
| `00` | ECHO | `00` |
| `01` | WIFI_CONNECT, `ssid\0password\0` | ACK, `81` |
| `02` | SYS_INFO | ACK, `82` |
| `03` | WIFI_INI, файл целиком | ACK, `83` |
| `04` | PING готовности | `F0` |
| `05` | GET_STEP | `85` |
| `06/07` | FTP_START/FTP_STOP | ACK, `86/87` |
| `08/09` | UPDATE_START/UPDATE_STOP | ACK, `88/89` |
| `0F` | SYS_RESET | ACK, затем reset |
| `10..14` | TCP/HTTP | `90..94` |
| `20` | TCP probe | ACK, `A1` |
| `21` | IPCONFIG | ACK, `A0` |
| `22` | NTP | ACK, `A2` |

VFS ESP -> Z80: `40`, `41`, `42`, `50`, `51`, `53`, `54`, `55`, `56`.
События FTP: `60` (клиент) и `61` (команда). `EE` — текст ошибки, `FE` — ACK.

`FTP_START` принимает `[port LE16][user\0][password\0]`. Пустой payload
означает порт 21 и пару `zx`/`zx`.

У существующего `zifi.spg` нет отдельной команды WebDAV. Поэтому успешный
`FTP_START` одновременно открывает FTP на запрошенном порту и WebDAV на порту
80; `FTP_STOP`, `SYS_RESET` и `UPDATE_START` закрывают оба listener.

`NET_HTTP_GET` принимает `host\0 + port LE16 + path\0`, возвращает
`[status][HTTP code LE16][Content-Length LE32]`; тело затем забирается
`NET_RECV` порциями не больше 1023 байт.

OTA использует тот же UART-контракт (`08/09`), но сетевой протокол нового
проекта передаёт цельный `firmware.bin`, его размер и SHA-256.

```text
ESP -> PC: ZIFI-OTA/1 <build> <max_size>\n
PC  -> ESP: BEGIN <size> <sha256_hex>\n
ESP -> PC: READY 1024\n
PC  -> ESP: ровно <size> бинарных байтов
ESP -> PC: OK <sha256_hex>\n
```

При любой ошибке приходит `ERR <reason>`. `Update.end()` вызывается только
после точного размера и совпадения SHA-256; затем ESP перезагружается.

`SYS_RESET (0x0F)` сначала возвращает ACK и очищает передающую очередь UART,
после чего закрывает сетевые службы и вызывает `ESP.restart()`.

## Постоянный zifi.ini

Команда `WIFI_INI (0x03)` по-прежнему передаёт исходный файл целиком. После
успешного разбора ESP считает CRC-32/ISO-HDLC. Если сохранённые длина и CRC
совпадают, flash не перезаписывается. При изменении файл сохраняется через
`zifi.new -> zifi.cfg` с backup; при boot длина и CRC проверяются до разбора.

## Диагностический порт

Порт TCP `8268` не является частью UART-контракта и не требует изменений в
`zifi.spg`. После ошибки HTTP GET на `http://<IP>:8268/` возвращает последний
аварийный снимок в формате `ZIFI-DIAG/1` (`text/plain`). Listener создаётся
лениво и закрывается после успешного чтения. Большие ответные данные
формируются в уже существующем UART-буфере и не добавляют отдельную
динамическую аллокацию.

Маска `services`: `01` — FTP, `02` — WebDAV, `04` — OTA, `08` — исходящий
TCP/HTTP-клиент. После watchdog или exception reset endpoint создаётся при
следующем подключении Wi-Fi; поле `error` содержит reset reason, cause, EPC1 и
exception address.
