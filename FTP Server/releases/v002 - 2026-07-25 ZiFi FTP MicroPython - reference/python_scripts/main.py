import machine
import network
import struct
import uos
import time
import gc

# ВАЖНО: файл держим компактным. ESP8266 компилирует main.py в RAM при импорте,
# и версия на 12 КБ падала с MemoryError. Подробные пояснения к протоколу — в
# python_scripts/API_README.md, здесь только короткие комментарии.

# REPL отвязываем сразу и НИЧЕГО не печатаем: print() на ESP8266 уходит в UART0
# на уровне HAL, а для Z80 это мусор. Задержки тут быть не должно — привязанный
# REPL съедал байты Z80, из-за чего тесты зависали.
uos.dupterm(None, 1)
gc.collect()

uart = machine.UART(0, 115200, rxbuf=1024)

SYNC_BYTE = 0x5A
CMD_ACK = 0xFE
CMD_PING = 0x04         # «ты готов?» от Z80
CMD_READY = 0xF0        # ответ о готовности
CTRL_C = 0x03           # аварийный возврат в REPL

try:
    wdt = machine.WDT(id=0, timeout=8000)
except Exception:
    wdt = machine.WDT()


def enter_repl():
    # Вернуть REPL на UART0 (для заливки файлов и отладки).
    uos.dupterm(uart, 1)


def calc_csum(cmd, data):
    csum = cmd
    for b in data:
        csum ^= b
    return csum


def send_packet(cmd, data):
    length = len(data)
    header = struct.pack('<H', length)
    csum = calc_csum(cmd, header + bytes(data))
    packet = bytearray([SYNC_BYTE, cmd, header[0], header[1]])
    packet.extend(bytes(data))
    packet.append(csum)
    uart.write(packet)
    time.sleep_ms(2)


def send_ack():
    send_packet(CMD_ACK, b'')


# Хлебные крошки: обработчик отмечает, до какого шага дошёл, а команда 0x05
# возвращает метку. Нужно потому, что молчащий обработчик неотличим от
# зависания: по каналу видно только ACK, а где именно всё встало — нет.
LAST_STEP = 0
LAST_ERR = b''


def _step(n):
    global LAST_STEP
    LAST_STEP = n


def send_ready():
    # Только ответ на PING: сам ESP в линию ничего не инициирует.
    send_packet(CMD_READY, b'')


# Смещение от GMT в часах из поля time: в zifi.ini. Разбирает и применяет его
# именно main.py, потому что здесь же обрабатывается NTP.
TZ_OFFSET = 0


def parse_tz_offset(raw):
    # "+1", "-2", "3" -> число часов. Пусто или мусор -> 0 (GMT), время
    # всё равно вернём: сломанное поле не должно лишать Z80 ответа.
    if not raw:
        return 0
    raw = raw.strip()
    sign = 1
    if raw[:1] == '+':
        raw = raw[1:]
    elif raw[:1] == '-':
        sign = -1
        raw = raw[1:]
    digits = ''
    for ch in raw:
        if ch < '0' or ch > '9':
            break
        digits += ch
    if not digits:
        return 0
    hours = int(digits)
    if hours > 14:              # дальше реальных часовых зон не бывает
        return 0
    return sign * hours


def apply_wifi_ini(data):
    # Z80 читает zifi.ini с SD и присылает как есть. Разбор строк — в wifi_ini,
    # импорт ленивый: так модуль не компилируется в RAM при загрузке.
    global TZ_OFFSET
    import wifi_ini
    ssid, password = wifi_ini.parse_credentials(data)
    TZ_OFFSET = parse_tz_offset(wifi_ini.find_time(data))
    return connect_wifi(ssid, password)


def connect_wifi(ssid, password):
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected():
        wlan.connect(ssid, password)
        t0 = time.ticks_ms()
        while not wlan.isconnected():
            wdt.feed()
            time.sleep_ms(100)
            if time.ticks_diff(time.ticks_ms(), t0) > 10000:
                raise Exception("wifi timeout")
    return wlan.ifconfig()[0]


def _send_ip(cmd, ip):
    send_packet(cmd, b'\x01' + bytes(map(int, ip.split('.'))))


def handle_z80_command(cmd, data):
    global LAST_ERR
    if cmd == 0x00:                     # ECHO
        send_packet(0x00, data)

    elif cmd == CMD_PING:               # готовность: ответ мгновенный, без ACK
        send_ready()

    elif cmd == 0x0F:                   # SYS_RESET
        send_ack()
        time.sleep_ms(100)
        machine.reset()

    elif cmd == 0x01:                   # WIFI_CONNECT: ssid\0password\0
        send_ack()
        parts = data.split(b'\x00')
        if len(parts) >= 2:
            try:
                _send_ip(0x81, connect_wifi(parts[0].decode('utf-8'),
                                            parts[1].decode('utf-8')))
            except Exception:
                send_packet(0x81, b'\x00\x00\x00\x00\x00')

    elif cmd == 0x03:                   # WIFI_INI: весь zifi.ini целиком
        send_ack()
        try:
            _send_ip(0x83, apply_wifi_ini(data))
        except Exception:
            send_packet(0x83, b'\x00\x00\x00\x00\x00')

    elif cmd == 0x05:                   # GET_STEP: где встал прошлый обработчик
        send_packet(0x85, bytes([LAST_STEP]) + LAST_ERR)

    elif cmd == 0x02:                   # SYS_INFO
        LAST_ERR = b''
        _step(1)
        send_ack()
        _step(2)
        # ВАЖНО: только ASCII-имена переменных. Русские имена (куски и пр.)
        # оставляем комментариям — идентификаторы держим латиницей, чтобы
        # исключить любые сюрпризы компилятора MicroPython на ESP8266.
        # Ответ собираем по частям: каждый необязательный кусок в своём try,
        # чтобы одна неудача не лишила Z80 ответа целиком.
        try:
            gc.collect()
            _step(3)
            parts = [b'RAM:', str(gc.mem_free()).encode(), b'B']
            _step(4)
            try:
                st = uos.statvfs('/')
                parts.append(b' Flash:')
                parts.append(str(st[0] * st[3]).encode())
                parts.append(b'B')
            except Exception:
                pass
            _step(5)
            try:
                import sys
                parts.append(b' MP:')
                parts.append(sys.version.split(' ')[0].encode())
            except Exception:
                pass
            _step(6)
            payload = b''.join(parts)
            _step(7)
            send_packet(0x82, payload)
            _step(8)
        except Exception as e:
            LAST_ERR = str(e).encode()[:40]
            _step(99)
            # Молчание обработчика выглядит как зависание, поэтому сообщаем
            # текст ошибки; если и это не выйдет — хотя бы короткий литерал.
            try:
                send_packet(0x82, b'ERR:' + str(e).encode()[:48])
            except Exception:
                try:
                    send_packet(0x82, b'ERR')
                except Exception:
                    pass

    elif cmd == 0x22:                   # NET_NTP
        send_ack()
        try:
            import ntptime
            ntptime.settime()           # ставит UTC
            # Применяем смещение из поля time: zifi.ini — Z80 ждёт местное время.
            t = time.localtime(time.time() + TZ_OFFSET * 3600)
            send_packet(0xA2, "{:04d}{:02d}{:02d}{:02d}{:02d}{:02d}".format(
                t[0], t[1], t[2], t[3], t[4], t[5]).encode('utf-8'))
        except Exception:
            send_packet(0xA2, b'00000000000000')

    elif cmd == 0x21:                   # NET_IPCONFIG
        send_ack()
        try:
            wlan = network.WLAN(network.STA_IF)
            if wlan.isconnected():
                payload = bytearray()
                for addr in wlan.ifconfig():
                    payload.extend(bytes(map(int, addr.split('.'))))
                send_packet(0xA0, payload)
            else:
                send_packet(0xA0, b'\x00' * 16)
        except Exception:
            send_packet(0xA0, b'\x00' * 16)


def main():
    state = 0
    cmd = 0
    length = 0
    data = bytearray()
    # Ctrl+C возвращает REPL, пока реального обмена не было. После первого же
    # пакета перехват отключается: рабочую прошивку не должна ронять в консоль
    # ни помеха в линии, ни байт 0x03 внутри данных. Вход в REPL после начала
    # обмена — только через ручной Reset (так и задумано).
    allow_abort = True

    # Внешний try гасит исключения, чтобы traceback не ушёл в UART0 мусором.
    # На флеш не пишем ничего: ресурс перезаписи ограничен.
    try:
        while True:
            # Внутренний try: одиночный сбой сбрасывает разбор, но не роняет приём.
            try:
                wdt.feed()
                if uart.any():
                    chunk = uart.read(1)
                    if not chunk:
                        continue
                    b = chunk[0]
                    if allow_abort and state == 0 and b == CTRL_C:
                        enter_repl()
                        return
                    if state == 0:
                        if b == SYNC_BYTE:
                            allow_abort = False
                            state = 1
                    elif state == 1:
                        cmd = b
                        state = 2
                    elif state == 2:
                        length = b
                        state = 3
                    elif state == 3:
                        length |= (b << 8)
                        state = 4 if length > 0 else 5
                    elif state == 4:
                        data.append(b)
                        if len(data) == length:
                            state = 5
                    elif state == 5:
                        if b == calc_csum(cmd, struct.pack('<H', length) + bytes(data)):
                            handle_z80_command(cmd, bytes(data))
                        state = 0
                        data = bytearray()
            except Exception as e:
                # Молчащий сбой неотличим от зависания, поэтому докладываем
                # текст ошибки пакетом 0xEE и продолжаем принимать.
                state = 0
                data = bytearray()
                try:
                    send_packet(0xEE, str(e).encode()[:48])
                except Exception:
                    pass
    except Exception:
        pass


if __name__ == "__main__":
    main()
