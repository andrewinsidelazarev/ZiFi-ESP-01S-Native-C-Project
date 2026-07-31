import machine
import network
import uos
import time
import gc

# ВАЖНО: файл держим компактным. ESP8266 компилирует main.py в RAM при импорте.
# Транспорт (UART, упаковка пакетов, разбор, WDT) живёт в link.py — он
# единственный владелец порта, чтобы VFS и главный цикл не крали друг у друга
# байты. Подробности протокола — в python_scripts/API_README.md.

# REPL отвязываем сразу и НИЧЕГО не печатаем: print() на ESP8266 уходит в UART0
# на уровне HAL, а для Z80 это мусор. Задержки тут быть не должно — привязанный
# REPL съедал байты Z80, из-за чего тесты зависали.
uos.dupterm(None, 1)
gc.collect()

import link

uart = link.uart
wdt = link.wdt
send_packet = link.send_packet
send_ack = link.send_ack

CMD_PING = 0x04         # «ты готов?» от Z80
CMD_READY = 0xF0        # ответ о готовности

# FTP-сервер и updater — два раздельных режима. Ни один из них не запускается
# при загрузке; каждый поднимается только своей командой Z80.
ftp = None
updater = None
FW_SLOT = 'A'
FW_GENERATION = 0
FW_NEXT_GENERATION = 1


def configure_slot(slot, generation, next_generation):
    # Стабильный /main.py вызывает это после выбора проверенного A/B-слота.
    global FW_SLOT, FW_GENERATION, FW_NEXT_GENERATION
    FW_SLOT = slot
    FW_GENERATION = generation
    FW_NEXT_GENERATION = next_generation


def enter_repl():
    # Вернуть REPL на UART0 (для заливки файлов и отладки).
    uos.dupterm(uart, 1)


# Хлебные крошки: обработчик отмечает, до какого шага дошёл, а команда 0x05
# возвращает метку. Нужно потому, что молчащий обработчик неотличим от
# зависания: по каналу видно только ACK, а где именно всё встало — нет.
LAST_STEP = 0
LAST_ERR = b''

# Счётчики диагностики держит link (см. пояснение там): импортировать main из
# другого модуля нельзя — он запущен как __main__, и это дало бы вторую
# компиляцию всего файла.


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


# Весь разобранный zifi.ini. Кроме Wi-Fi тут лежат параметры других подсистем
# (например никнейм и пароль мессенджера) — они берут свои ключи сами.
CONFIG = {}


def apply_wifi_ini(data):
    # Z80 читает zifi.ini с SD и присылает как есть. Разбор строк — в wifi_ini,
    # импорт ленивый: так модуль не компилируется в RAM при загрузке.
    # Разбираем ВСЕ пары ключ:значение один раз и сохраняем: Wi-Fi поднимаем
    # здесь, остальное остаётся в CONFIG для других подсистем.
    global TZ_OFFSET, CONFIG
    import wifi_ini
    CONFIG = wifi_ini.parse_all(data)
    ssid = CONFIG.get('ssid')
    if not ssid:
        raise ValueError("no ssid")
    TZ_OFFSET = parse_tz_offset(CONFIG.get('time'))
    return connect_wifi(ssid, CONFIG.get('password', ''))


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


def start_ftp(port, user=None, password=None):
    # Импорт ленивый: модуль сервера компилируется в RAM только по запросу Z80.
    # Поднимать импорт в загрузочную часть main.py НЕЛЬЗЯ — компиляция самого
    # крупного модуля идёт дольше 8 c WDT, плата уходит в boot loop и READY
    # больше не приходит. Откат этого решения проверен на железе 25.07.2026.
    global ftp
    if ftp is not None:
        return True
    if updater is not None:
        raise Exception("update active")
    wlan = network.WLAN(network.STA_IF)
    if not wlan.isconnected():
        raise Exception("no wifi")
    # ftp_server крупный, а после подключения к сети куча фрагментирована.
    # Дефрагментируем перед компиляцией модуля, иначе возможен MemoryError.
    # Модуль разбит на ftp_handlers.py + ftp_server.py, чтобы пик памяти
    # компиляции при import укладывался в доступные ~27 КБ RAM.
    # В FTP-жизненном цикле updater не участвует вообще: нет скрытого закрытия,
    # выгрузки или восстановления порта 8267.
    gc.collect()
    import ftp_server
    # Пик памяти пройден — занимаем буфер приёма, пока куча ещё цела. Ответ на
    # чтение сектора это 513 байт; выделенные позже, они уже не находятся.
    link.reserve_rx(link.VFS_BLOCK_SIZE + 8)
    server = ftp_server.FTPServer(port, user, password)
    server.start()
    ftp = server
    return True


def _unload_ftp():
    # Закрытых сокетов недостаточно: загруженные FTP-модули продолжают держать
    # кучу, и следующий ленивый import netupd падает с MemoryError.
    import sys
    for name in ('ftp_server', 'ftp_handlers'):
        if name in sys.modules:
            del sys.modules[name]
    gc.collect()


def stop_ftp():
    global ftp
    if ftp is not None:
        ftp.stop()
        ftp = None
    _unload_ftp()


def _wait_saved_wifi(timeout_ms=20000):
    # update.sna не содержит пароль. ESP использует сохранённые MicroPython
    # параметры сети; обычно соединение уже поднято предыдущим запуском FTP.
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    t0 = time.ticks_ms()
    while not wlan.isconnected():
        wdt.feed()
        time.sleep_ms(100)
        if time.ticks_diff(time.ticks_ms(), t0) > timeout_ms:
            raise Exception("no saved wifi")
    return wlan.ifconfig()[0]


def start_updater():
    # Единственная точка входа в сетевое обновление. Импорт ленивый и никогда
    # не выполняется из boot.py или FTP-жизненного цикла.
    global updater
    if updater is not None:
        wlan = network.WLAN(network.STA_IF)
        return wlan.ifconfig()[0], updater.port
    if ftp is not None:
        raise Exception("ftp active")
    ip = _wait_saved_wifi()
    gc.collect()
    server = None
    try:
        import netupd
        server = netupd.Updater(
            feed=wdt.feed,
            active_slot=FW_SLOT,
            generation=FW_GENERATION,
            next_generation=FW_NEXT_GENERATION,
        )
        server.start()
        updater = server
        return ip, server.port
    except Exception:
        if server is not None:
            server.stop()
        _unload_updater()
        raise


def _unload_updater():
    import sys
    if 'netupd' in sys.modules:
        del sys.modules['netupd']
    gc.collect()


def stop_updater():
    global updater
    if updater is not None:
        updater.stop()
        updater = None
    # После выхода из отдельного режима вернуть память. Это часть жизненного
    # цикла updater; FTP сам этот модуль не трогает.
    _unload_updater()


def handle_z80_command(cmd, data):
    global LAST_ERR
    if cmd == 0x00:                     # ECHO
        send_packet(0x00, data)

    elif cmd == 0x06:                   # FTP_START: [порт LE16] либо пусто = 21
        send_ack()
        try:
            # Формат: [порт LE16][логин]\x00[пароль]\x00 — учётные данные задаёт
            # плагин, чтобы менять их без перепрошивки ESP. Хвост необязателен.
            port = (data[0] | (data[1] << 8)) if len(data) >= 2 else 21
            user = None
            password = None
            if len(data) > 2:
                parts = data[2:].split(b'\x00')
                if parts and parts[0]:
                    user = parts[0].decode('utf-8')
                if len(parts) > 1 and parts[1]:
                    password = parts[1].decode('utf-8')
            start_ftp(port, user, password)
            send_packet(0x86, b'\x01' + bytes([port & 0xFF, (port >> 8) & 0xFF]))
        except Exception as e:
            # Доложить причину. str(e) у MemoryError/OSError бывает ПУСТЫМ, и тогда
            # в 0xEE уходит буквально "ftp:" без текста — причину не разобрать.
            # Поэтому всегда прицепляем имя класса исключения: оно никогда не пустое.
            msg = str(e) or type(e).__name__
            gc.collect()
            LAST_ERR = ('ftp:%s %s ram=%d'
                        % (link.FTP_STAGE, msg, gc.mem_free())).encode()[:44]
            link.send_error(LAST_ERR)
            send_packet(0x86, b'\x00\x00\x00')

    elif cmd == 0x07:                   # FTP_STOP
        send_ack()
        try:
            stop_ftp()
            send_packet(0x87, b'\x01')
        except Exception as e:
            LAST_ERR = str(e).encode()[:40]
            send_packet(0x87, b'\x00')

    elif cmd == 0x08:                   # UPDATE_START: только для update.sna
        send_ack()
        try:
            ip, port = start_updater()
            payload = (b'\x01' + bytes(map(int, ip.split('.'))) +
                       bytes([port & 0xFF, (port >> 8) & 0xFF]))
            send_packet(0x88, payload)
        except Exception as e:
            msg = str(e) or type(e).__name__
            LAST_ERR = ('update: ' + msg).encode()[:44]
            link.send_error(LAST_ERR)
            send_packet(0x88, b'\x00' * 7)

    elif cmd == 0x09:                   # UPDATE_STOP
        send_ack()
        try:
            stop_updater()
            send_packet(0x89, b'\x01')
        except Exception as e:
            LAST_ERR = ('update stop: ' + (str(e) or type(e).__name__)).encode()[:44]
            link.send_error(LAST_ERR)
            send_packet(0x89, b'\x00')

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
        except Exception as e:
            # Молчащий отказ неотличим от «нет сети». Докладываем причину: что
            # именно разобрали (ssid) и на чём упали. Виден в esp_tool и в 0x85.
            ssid = CONFIG.get('ssid') if isinstance(CONFIG, dict) else None
            LAST_ERR = ('ini ssid=%r: %s' % (ssid, e)).encode()[:44]
            link.send_error(LAST_ERR)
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
                # Человекочитаемая версия прошивки: "MicroPython vX.Y.Z".
                # sys.version дал бы "3.4.0;" (совместимость с Python), а нужна
                # версия самого MicroPython — она в sys.implementation.version.
                v = sys.implementation.version
                parts.append(b' FW:MicroPython v')
                parts.append(('%d.%d.%d' % (v[0], v[1], v[2])).encode())
                # Версия формата байт-кода: по ней видно, примет ли прошивка
                # наши .mpy, собранные mpy-cross на ПК.
                mpy_ver = getattr(sys.implementation, '_mpy', None)
                if mpy_ver:
                    parts.append((' mpy=%d.%d' % (mpy_ver & 0xFF, (mpy_ver >> 8) & 3)).encode())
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


# Периодический сбор мусора. MicroPython на ESP8266 собирает сам ТОЛЬКО когда
# аллокация уже не удалась — то есть в момент, когда куча максимально
# раздроблена и спасать поздно. За долгую сессию это выглядело как деградация:
# после миллиона опросов FTP появлялись rx:MemoryError, падали чтение, заливка
# и листинг каталога, а сервер умирал, хотя свободной памяти оставалось много.
# Две секунды выбраны с запасом: сбор занимает единицы миллисекунд, а на фоне
# передачи это незаметно.
GC_PERIOD_MS = 2000


def main():
    # Каждый этап в СВОЁМ try. Раньше один общий try на всю итерацию означал,
    # что исключение в разборе UART отменяло опрос FTP до конца итерации — и
    # при повторяющемся сбое сервер не обслуживался никогда, хотя слушал порт.
    # Счётчики и текст последней ошибки уходят в баннер FTP: это единственный
    # способ увидеть происходящее внутри ESP, не имея к ней консоли.
    last_gc = time.ticks_ms()
    while True:
        # CTRL-C — единственный штатный выход из прошивки в REPL. Проверяем его
        # вне аварийного барьера, чтобы ошибка stop_ftp() не маскировалась как
        # обычная ошибка итерации.
        if link.abort:
            stop_ftp()
            stop_updater()
            enter_repl()
            return
        try:
            link.LOOPS += 1
            wdt.feed()

            now = time.ticks_ms()
            if time.ticks_diff(now, last_gc) >= GC_PERIOD_MS:
                last_gc = now
                gc.collect()

            try:
                link.poll(handle_z80_command)
            except Exception as e:
                link.LAST_STAGE_ERR = 'link:' + (str(e) or type(e).__name__)
                link.reset_parser()

            if link.abort:
                continue

            if ftp is not None:
                try:
                    link.FTP_POLLS += 1
                    ftp.poll()
                except Exception as e:
                    link.LAST_STAGE_ERR = 'ftp:' + (str(e) or type(e).__name__)

            if updater is not None:
                try:
                    updater.poll()
                except Exception as e:
                    link.LAST_STAGE_ERR = 'upd:' + (str(e) or type(e).__name__)
        except Exception as e:
            # Непредвиденная ошибка не должна молча уничтожать listener.
            # Раньше внешний "except: pass" завершал main(), после чего порт 21
            # отвечал Connection refused до повторного запуска плагина.
            text = str(e)
            link.LAST_STAGE_ERR = (
                'main:' + type(e).__name__ + ((':' + text) if text else '')
            )
            try:
                link.reset_parser()
            except Exception:
                pass


if __name__ == "__main__":
    main()
