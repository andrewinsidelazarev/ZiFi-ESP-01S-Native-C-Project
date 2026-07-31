"""ЕДИНЫЙ инструмент для ESP8266: заливка, проверка, диагностика.

Запускать НА ПК (не в Thonny!), Thonny должен быть закрыт — он держит COM-порт.
Файлы MicroPython вшиты внутрь, копировать что-то ещё не нужно.

Требуется один раз:  pip install pyserial

Одна команда делает всё: заливает прошивку, проверяет обмен и, если что-то
провалилось, сама выясняет причину на устройстве.

    py esp_tool.py --list          показать COM-порты
    py esp_tool.py --port COM4     залить, проверить, при сбое — диагностировать

Необязательные ключи:
    --ini ПУТЬ      дополнительно проверить разбор zifi.ini и подключение
    --no-install    не заливать, только проверить уже залитое
"""
from __future__ import annotations

import argparse
import base64
import sys
import time

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    print("Нет модуля pyserial. Установите:  pip install pyserial", file=sys.stderr)
    raise SystemExit(2)


# Вшитые файлы: имя на ESP -> содержимое в base64. Подставляется генератором.
ФАЙЛЫ: dict[str, str] = {}  # ВШИТЬ_ЗДЕСЬ

РАЗМЕР_ПОРЦИИ = 192          # сырых байт на одну команду записи

SYNC = 0x5A
CMD_ECHO = 0x00
CMD_SYS_INFO = 0x02
CMD_WIFI_INI = 0x03
CMD_PING = 0x04
CMD_READY = 0xF0
CMD_ACK = 0xFE
CMD_ERROR = 0xEE          # доклад прошивки об исключении
RESP_SYS_INFO = 0x82
RESP_WIFI_INI = 0x83

# ВСЕ пробы выполняются ОДНОЙ командой. Причина принципиальная: ESP8266 не умеет
# выключать watchdog, включённый прошивкой, а в REPL его никто не кормит — через
# ~8 c плата сбрасывается (в логе это мусор boot-ROM). Кормить WDT из REPL
# ненадёжно, поэтому диагностика обязана укладываться в один короткий обмен.
#
# Ключи проб — латиницей: подписи по-русски подставляет уже хост.
КОД_ПРОБ = """
import gc, uos, sys
def _t(k, f):
    try:
        print(k + '|OK|' + str(f()))
    except Exception as e:
        print(k + '|ERR|' + str(e))
gc.collect()
_t('mem', lambda: gc.mem_free())
_t('ver', lambda: sys.version)
_t('files', lambda: uos.listdir())
_t('vfs', lambda: uos.statvfs('/'))
_t('info_new', lambda: b'RAM:' + str(gc.mem_free()).encode() + b'B Flash:'
   + str(uos.statvfs('/')[0] * uos.statvfs('/')[3]).encode() + b'B')
_t('info_fmt', lambda: 'MP:{} RAM:{}B'.format(sys.version.split(' ')[0], gc.mem_free()))
_t('ini_import', lambda: __import__('wifi_ini').SSID_MAX)
_t('ini_parse', lambda: __import__('wifi_ini').find_value(b'SSID: Home', b'SSID:', 32))
_t('wdt_feed', lambda: __import__('machine').WDT().feed())
print('DONE')
"""

# Отдельной командой: неASCII-идентификатор. Если компилятор MicroPython его не
# принимает, падает вся команда — поэтому проба вынесена из общего батча.
КОД_НЕASCII = "def _f():\n    куски = [b'a', b'b']\n    return b''.join(куски)\nprint(_f())"

ПОДПИСИ = {
    "mem": "свободная память",
    "ver": "версия MicroPython",
    "files": "файлы на флеше",
    "vfs": "statvfs('/')",
    "info_new": "сборка ответа SYS_INFO",
    "info_fmt": "сборка через format()",
    "ini_import": "импорт wifi_ini",
    "ini_parse": "вызов разбора ini",
    "wdt_feed": "кормление WDT из REPL",
}


# ---------------------------------------------------------------- низкий уровень

def открыть_порт(имя: str, скорость: int):
    """Открыть COM-порт с понятным сообщением об ошибке."""
    try:
        return serial.Serial(имя, скорость, timeout=0.1)
    except Exception as ошибка:
        print(f"Не удалось открыть {имя}: {ошибка}", file=sys.stderr)
        print("Закрыт ли Thonny? Он держит порт занятым.", file=sys.stderr)
        return None


def показать_порты() -> None:
    print("Доступные COM-порты:")
    порты = list(list_ports.comports())
    for сведения in порты:
        print(f"  {сведения.device}  |  {сведения.description}")
    if not порты:
        print("  (ничего не найдено — проверьте USB-UART адаптер и драйвер)")


# ------------------------------------------------------------------- raw REPL

def _попробовать_raw(порт, таймаут: float = 1.5) -> bool:
    """Одна попытка переключиться в raw REPL."""
    порт.write(b"\r\x01")
    порт.flush()
    предел = time.time() + таймаут
    накоплено = bytearray()
    while time.time() < предел:
        блок = порт.read(256)
        if блок:
            накоплено.extend(блок)
            if b"raw REPL" in накоплено:
                return True
        else:
            time.sleep(0.01)
    return False


def сбросить_линиями(порт) -> None:
    """Попробовать перезагрузить ESP линиями DTR/RTS (если они разведены)."""
    try:
        порт.dtr = False
        порт.rts = True
        time.sleep(0.1)
        порт.rts = False
        time.sleep(0.05)
    except Exception:
        pass


def войти_в_repl(порт, секунды: float = 25.0) -> bool:
    """Прервать прошивку и войти в raw REPL, при нужде дождавшись Reset.

    Новая прошивка отдаёт REPL по Ctrl+C в любой момент простоя. У старой окно
    длилось лишь 2 секунды после загрузки, поэтому есть режим «держим поток
    Ctrl+C, пока пользователь жмёт Reset».
    """
    порт.reset_input_buffer()
    порт.write(b"\r\x03\x03")
    порт.flush()
    time.sleep(0.3)
    for _ in range(3):
        if _попробовать_raw(порт):
            return True
        порт.write(b"\r\x03")
        порт.flush()
        time.sleep(0.3)

    print("  Обычным способом REPL не отдался (старая прошивка?).")
    print("  !!! НАЖМИТЕ RESET НА ESP !!!  (держу поток Ctrl+C)")
    сбросить_линиями(порт)
    предел = time.time() + секунды
    последняя = 0.0
    while time.time() < предел:
        порт.write(b"\x03")
        порт.flush()
        time.sleep(0.02)
        if time.time() - последняя > 0.5:
            последняя = time.time()
            порт.reset_input_buffer()
            if _попробовать_raw(порт, 0.6):
                print("\n  REPL перехвачен.")
                return True
        print(f"\r  осталось {int(предел - time.time()):>3} c ", end="", flush=True)
    print("")
    return False


def выполнить(порт, код: str, таймаут: float = 15.0) -> tuple[bool, str]:
    """Выполнить код в raw REPL. Ответ читается ОДНИМ накопительным проходом.

    Формат ответа: OK <stdout> 0x04 <stderr> 0x04 >
    Два отдельных чтения тут недопустимы: первое проглатывало весь ответ.
    """
    порт.write(код.encode("utf-8") + b"\x04")
    порт.flush()
    накоплено = bytearray()
    предел = time.time() + таймаут
    while time.time() < предел:
        блок = порт.read(256)
        if блок:
            накоплено.extend(блок)
            if накоплено.count(0x04) >= 2:
                break
        else:
            time.sleep(0.005)
    данные = bytes(накоплено)
    if b"OK" not in данные or данные.count(0x04) < 2:
        return False, "нет ответа raw REPL: %r" % данные[:100]
    части = данные.split(b"OK", 1)[1].split(b"\x04")
    вывод = части[0].decode("utf-8", "replace").strip()
    ошибка = части[1].decode("utf-8", "replace").strip()
    if ошибка:
        return False, ошибка
    return True, вывод


# --------------------------------------------------------------- бинарный обмен

def контрольная_сумма(cmd: int, тело: bytes) -> int:
    сумма = cmd
    for байт in тело:
        сумма ^= байт
    return сумма


def собрать(cmd: int, данные: bytes = b"") -> bytes:
    """Сложить пакет [SYNC][CMD][LEN_L][LEN_H][DATA][CSUM]."""
    длина = len(данные)
    тело = bytes([длина & 0xFF, (длина >> 8) & 0xFF]) + данные
    return bytes([SYNC, cmd]) + тело + bytes([контрольная_сумма(cmd, тело)])


class Приёмник:
    """Разбор пакетов как на Z80. Байты вне пакетов копятся в self.мусор.

    Разобранные пакеты складываются в ОЧЕРЕДЬ и ждут, пока их востребуют.
    Это принципиально: ACK и данные приходят подряд и часто попадают в одно
    чтение порта. Прежняя версия возвращала только ACK, а остальные пакеты из
    того же блока молча выбрасывала — ответ на SYS_INFO терялся, и это выглядело
    как «прошивка молчит».
    """

    def __init__(self) -> None:
        self.мусор = bytearray()
        self.очередь: list[tuple[int, bytes]] = []
        self._буфер = bytearray()

    def подать(self, блок: bytes) -> None:
        self._буфер.extend(блок)
        while True:
            начало = self._буфер.find(bytes([SYNC]))
            if начало < 0:
                self.мусор.extend(self._буфер)
                self._буфер.clear()
                return
            if начало > 0:
                self.мусор.extend(self._буфер[:начало])
                del self._буфер[:начало]
            if len(self._буфер) < 5:
                return
            длина = self._буфер[2] | (self._буфер[3] << 8)
            всего = 5 + длина
            if len(self._буфер) < всего:
                return
            cmd = self._буфер[1]
            тело = bytes(self._буфер[2 : 4 + длина])
            if self._буфер[всего - 1] == контрольная_сумма(cmd, тело):
                self.очередь.append((cmd, bytes(self._буфер[4 : 4 + длина])))
                del self._буфер[:всего]
            else:
                self.мусор.append(self._буфер[0])
                del self._буфер[:1]

    def взять(self, команды):
        """Забрать первый подходящий пакет, остальные оставить в очереди."""
        for индекс, (cmd, данные) in enumerate(self.очередь):
            if cmd in команды:
                del self.очередь[индекс]
                return cmd, данные
        return None

    def забрать_ошибки(self) -> list[bytes]:
        """Извлечь доклады об ошибке (0xEE), чтобы напечатать их сразу."""
        ошибки = [д for c, д in self.очередь if c == CMD_ERROR]
        if ошибки:
            self.очередь = [(c, д) for c, д in self.очередь if c != CMD_ERROR]
        return ошибки


def ждать_пакет(порт, приёмник: Приёмник, команды, таймаут: float):
    """Ждать нужный пакет, не теряя пришедшие вместе с ним.

    Очередь проверяется ДО чтения порта: нужный пакет мог прийти в одном блоке
    с предыдущим (так ACK и данные склеиваются почти всегда).
    """
    предел = time.time() + таймаут
    while True:
        if CMD_ERROR not in команды:
            for текст in приёмник.забрать_ошибки():
                print(f"    ОШИБКА НА ESP: {текст.decode('utf-8', 'replace')}")
        готовый = приёмник.взять(команды)
        if готовый is not None:
            return готовый
        if time.time() >= предел:
            return None
        блок = порт.read(256)
        if блок:
            приёмник.подать(блок)
        else:
            time.sleep(0.01)


def показать_мусор(приёмник: Приёмник) -> None:
    """Сообщить о посторонних байтах: их разбор на Z80 самый болезненный."""
    if not приёмник.мусор:
        print("  мусор в потоке: НЕТ (поток чистый)")
        return
    образец = bytes(приёмник.мусор[:120])
    print(f"  мусор в потоке: {len(приёмник.мусор)} байт  <-- ПЛОХО")
    print(f"    hex:   {образец.hex()}")
    print("    текст: " + "".join(chr(b) if 32 <= b < 127 else "." for b in образец))
    приёмник.мусор.clear()


# ------------------------------------------------------------------- заливка

def залить_файл(порт, имя: str, данные: bytes) -> bool:
    """Записать файл на флеш ESP порциями, затем сверить размер."""
    print(f"  {имя}: {len(данные)} байт ", end="", flush=True)
    успех, ошибка = выполнить(порт, "import ubinascii as _b\n_f=open('%s','wb')" % имя)
    if not успех:
        print(f"\n    ОШИБКА открытия: {ошибка}")
        return False
    for смещение in range(0, len(данные), РАЗМЕР_ПОРЦИИ):
        порция = данные[смещение : смещение + РАЗМЕР_ПОРЦИИ]
        кодированная = base64.b64encode(порция).decode("ascii")
        успех, ошибка = выполнить(порт, "_f.write(_b.a2b_base64('%s'))" % кодированная)
        if not успех:
            print(f"\n    ОШИБКА записи: {ошибка}")
            выполнить(порт, "_f.close()")
            return False
        print(".", end="", flush=True)
    успех, ошибка = выполнить(порт, "_f.close()")
    if not успех:
        print(f"\n    ОШИБКА закрытия: {ошибка}")
        return False
    успех, вывод = выполнить(порт, "import uos\nprint(uos.stat('%s')[6])" % имя)
    if not успех:
        print(f"\n    ОШИБКА проверки: {вывод}")
        return False
    try:
        записано = int(вывод.strip().splitlines()[-1])
    except Exception:
        print(f"\n    Не удалось прочитать размер: {вывод!r}")
        return False
    if записано != len(данные):
        print(f"\n    РАЗМЕР НЕ СОВПАЛ: на ESP {записано}, ожидалось {len(данные)}")
        return False
    print(" OK")
    return True


def команда_install(порт, перезапуск: bool = True) -> bool:
    print("Входим в raw REPL...")
    if not войти_в_repl(порт):
        print("Не удалось перехватить REPL. Попробуйте снова и нажмите Reset в отсчёт.")
        return False
    print("Заливаем файлы:")
    for имя, кодированное in ФАЙЛЫ.items():
        if not залить_файл(порт, имя, base64.b64decode(кодированное)):
            return False
    порт.write(b"\x02")
    порт.flush()
    time.sleep(0.2)
    if перезапуск:
        print("Перезапускаем ESP...")
        порт.write(b"\r\x04")
        порт.flush()
        time.sleep(1.0)
        порт.reset_input_buffer()
    return True


# ------------------------------------------------------------------- проверка

def проверка_ready(порт, приёмник: Приёмник, таймаут: float) -> bool:
    запрос = собрать(CMD_PING)
    print(f"[1] PING -> READY: повторяем {запрос.hex()} до {таймаут:.0f} c...")
    предел = time.time() + таймаут
    while time.time() < предел:
        порт.write(запрос)
        порт.flush()
        if ждать_пакет(порт, приёмник, {CMD_READY}, 0.5) is not None:
            print("    READY получен — ESP жив и слушает")
            показать_мусор(приёмник)
            return True
    print("    READY не получен  <-- main.py не запущен?")
    показать_мусор(приёмник)
    return False


def проверка_echo(порт, приёмник: Приёмник) -> bool:
    полезное = b"K"
    print(f"[2] ECHO: отправляем {собрать(CMD_ECHO, полезное).hex()}")
    порт.write(собрать(CMD_ECHO, полезное))
    порт.flush()
    ответ = ждать_пакет(порт, приёмник, {CMD_ECHO}, 5.0)
    if ответ is None:
        print("    ответа нет")
        показать_мусор(приёмник)
        return False
    успех = ответ[1] == полезное
    print(f"    получено: {ответ[1]!r} -> {'OK' if успех else 'НЕ СОВПАЛО'}")
    показать_мусор(приёмник)
    return успех


ШАГИ = {
    0: "обработчик вообще не начинался",
    1: "вошёл в ветку SYS_INFO",
    2: "ACK отправлен",
    3: "gc.collect() выполнен",
    4: "строка RAM собрана",
    5: "Flash добавлен",
    6: "версия MP добавлена",
    7: "payload склеен",
    8: "send_packet вернулся (ответ ушёл!)",
    99: "поймано исключение",
}


def спросить_шаг(порт, приёмник: Приёмник) -> None:
    """Спросить прошивку, до какого шага дошёл сбойный обработчик.

    Канал заведомо рабочий (PING/ECHO проходят), поэтому метку можно получить
    даже когда сам обработчик молчит. Это заменяет догадки фактом.
    """
    порт.write(собрать(0x05))
    порт.flush()
    ответ = ждать_пакет(порт, приёмник, {0x85}, 5.0)
    if ответ is None:
        print("    Метку шага получить не удалось (0x85 не пришёл)")
        return
    данные = ответ[1]
    шаг = данные[0] if данные else 0
    текст = данные[1:].decode("utf-8", "replace")
    print(f"    ГДЕ ВСТАЛ: шаг {шаг} — {ШАГИ.get(шаг, 'неизвестный шаг')}")
    if текст:
        print(f"    ТЕКСТ ОШИБКИ: {текст}")


def проверка_sys_info(порт, приёмник: Приёмник) -> bool:
    print("[3] SYS_INFO: ждём ACK (0xFE), затем данные (0x82)")
    порт.write(собрать(CMD_SYS_INFO))
    порт.flush()
    if ждать_пакет(порт, приёмник, {CMD_ACK}, 5.0) is None:
        print("    ACK не пришёл")
        показать_мусор(приёмник)
        return False
    print("    ACK получен")
    ответ = ждать_пакет(порт, приёмник, {RESP_SYS_INFO}, 10.0)
    if ответ is None:
        print("    Данные не пришли")
        спросить_шаг(порт, приёмник)
        показать_мусор(приёмник)
        return False
    print(f"    инфо: {ответ[1].decode('utf-8', 'replace')}")
    показать_мусор(приёмник)
    return True


def проверка_wifi_ini(порт, приёмник: Приёмник, путь: str) -> bool:
    with open(путь, "rb") as файл:
        содержимое = файл.read()
    print(f"[4] WIFI_INI: отдаём {путь} целиком ({len(содержимое)} байт)")
    if len(содержимое) > 511:
        print("    ВНИМАНИЕ: длиннее 511 байт, ESP получит только начало")
        содержимое = содержимое[:511]
    порт.write(собрать(CMD_WIFI_INI, содержимое))
    порт.flush()
    if ждать_пакет(порт, приёмник, {CMD_ACK}, 5.0) is None:
        print("    ACK не пришёл")
        показать_мусор(приёмник)
        return False
    print("    ACK получен, ждём подключения (до 20 c)...")
    ответ = ждать_пакет(порт, приёмник, {RESP_WIFI_INI}, 20.0)
    показать_мусор(приёмник)
    if ответ is None:
        print("    Ответ не пришёл")
        return False
    данные = ответ[1]
    if данные[:1] == b"\x01" and len(данные) >= 5:
        print("    ПОДКЛЮЧЕНО, IP: " + ".".join(str(b) for b in данные[1:5]))
        return True
    print("    Не удалось подключиться (проверьте SSID/пароль)")
    return False


def команда_test(порт, ini: str | None, таймаут: float) -> bool:
    приёмник = Приёмник()
    итоги = [("READY", проверка_ready(порт, приёмник, таймаут))]
    if итоги[0][1]:
        итоги.append(("ECHO", проверка_echo(порт, приёмник)))
        итоги.append(("SYS_INFO", проверка_sys_info(порт, приёмник)))
        if ini:
            итоги.append(("WIFI_INI", проверка_wifi_ini(порт, приёмник, ini)))
    print("\n=== ИТОГ ПРОВЕРКИ ===")
    for имя, успех in итоги:
        print(f"  {имя:<10} {'OK' if успех else 'ПРОВАЛ'}")
    всё = all(успех for _, успех in итоги)
    print(
        "\nESP исправен — причину ищем в тракте ZiFi/Z80."
        if всё
        else "\nЕсть провалы. Запустите:  py esp_tool.py diag --port <порт>"
    )
    return всё


# ---------------------------------------------------------------- диагностика

def сверить_версии(порт) -> bool:
    """Сравнить размеры файлов на флеше с вшитыми в этот инструмент.

    Без такой сверки легко часами ловить баг, который уже исправлен, но просто
    не залит на устройство: прошивка молчит, а причина — старый файл.
    """
    print("\n  Сверка версий на устройстве:")
    # Одна команда на все файлы: WDT не даёт растягивать работу в REPL.
    строки = "\n".join(
        "_s('%s')" % имя for имя in ФАЙЛЫ
    )
    код = (
        "import uos\n"
        "def _s(n):\n"
        "    try:\n"
        "        print(n + '|' + str(uos.stat(n)[6]))\n"
        "    except Exception as e:\n"
        "        print(n + '|ERR')\n"
    ) + строки
    успех, вывод = выполнить(порт, код)
    if not успех:
        print(f"    не удалось прочитать размеры: {вывод.strip()[:80]}")
        return False

    размеры = {}
    for строка in вывод.splitlines():
        if "|" in строка:
            имя, _, значение = строка.partition("|")
            размеры[имя.strip()] = значение.strip()

    совпало = True
    for имя, кодированное in ФАЙЛЫ.items():
        ожидается = len(base64.b64decode(кодированное))
        значение = размеры.get(имя)
        if значение is None or значение == "ERR":
            print(f"    {имя}: нет на устройстве")
            совпало = False
            continue
        на_флеше = int(значение) if значение.isdigit() else -1
        if на_флеше == ожидается:
            print(f"    {имя}: {на_флеше} — совпадает")
        else:
            совпало = False
            print(
                f"    {имя}: НА ФЛЕШЕ {на_флеше}, а должно быть {ожидается}"
                "  <-- СТАРАЯ ВЕРСИЯ"
            )
    if not совпало:
        print("\n  ВЫВОД: на устройстве лежит НЕ та версия, что вшита в этот файл.")
        print("  Запустите заливку (без ключа --no-install) и повторите.")
    return совпало


def команда_diag(порт) -> bool:
    print("Входим в raw REPL...")
    if not войти_в_repl(порт):
        print("REPL не получен — диагностика невозможна.")
        return False
    версии_совпали = сверить_версии(порт)
    print("\nВыполняем пробы на устройстве (одной командой, до сброса WDT):\n")
    провалов = 0

    успех, ответ = выполнить(порт, КОД_ПРОБ, 20.0)
    if not успех or "DONE" not in ответ:
        краткий = ответ.replace("\r\n", " | ").strip()[:160]
        print(f"  Батч проб не выполнился: {краткий}")
        if "chksum" in ответ or "csum" in ответ or "boot" in ответ:
            print("  Видны сообщения boot-ROM: плату сбросил watchdog.")
            print("  ESP8266 не позволяет его выключить — это не баг прошивки.")
        провалов += 1
    else:
        for строка in ответ.splitlines():
            if "|" not in строка:
                continue
            ключ, _, остаток = строка.partition("|")
            состояние, _, значение = остаток.partition("|")
            подпись = ПОДПИСИ.get(ключ.strip(), ключ.strip())
            if состояние.strip() == "OK":
                print(f"  [ OK ] {подпись}: {значение.strip()}")
            else:
                провалов += 1
                print(f"  [ОШИБ] {подпись}: {значение.strip()}")

    успех, ответ = выполнить(порт, КОД_НЕASCII, 10.0)
    if успех:
        print(f"  [ OK ] неASCII-имена переменных: {ответ.strip()}")
    else:
        провалов += 1
        краткий = ответ.replace("\r\n", " | ").strip()[:120]
        print(f"  [ОШИБ] неASCII-имена переменных: {краткий}")
        print("         ^ вот это и ломало обработчики с русскими именами")
    порт.write(b"\x02")
    порт.flush()
    print("\n=== ИТОГ ДИАГНОСТИКИ ===")
    if провалов:
        print(f"  Проб с ошибкой: {провалов}. Текст ошибки выше — это и есть причина.")
    elif not версии_совпали:
        print("  Пробы прошли, но НА УСТРОЙСТВЕ СТАРАЯ ВЕРСИЯ ФАЙЛОВ (см. сверку).")
        print("  Скорее всего вы ищете баг, который уже исправлен — просто залейте.")
    else:
        print("  Все пробы прошли и версии совпадают: устройство в порядке.")
        print("  Значит причина в обмене, а не в самом коде прошивки.")
    print("  ESP осталась в REPL. Нажмите Reset, чтобы вернуть main.py.")
    return провалов == 0 and версии_совпали


# ------------------------------------------------------------------------ main

def main() -> int:
    разборщик = argparse.ArgumentParser(
        description="ESP8266: залить, проверить, при сбое диагностировать",
    )
    разборщик.add_argument("--port", help="COM-порт, например COM4")
    разборщик.add_argument("--baud", type=int, default=115200)
    разборщик.add_argument("--ini", help="дополнительно проверить разбор zifi.ini")
    разборщик.add_argument("--list", action="store_true", help="показать COM-порты")
    разборщик.add_argument(
        "--no-install",
        action="store_true",
        help="не заливать, только проверить уже залитое",
    )
    разборщик.add_argument("--ready-timeout", type=float, default=15.0)
    аргументы = разборщик.parse_args()

    if аргументы.list or not аргументы.port:
        показать_порты()
        if not аргументы.list:
            print("\nУкажите порт:  py esp_tool.py --port COM4")
            return 2
        return 0

    print(f"Открываем {аргументы.port} на {аргументы.baud} бод...")
    print("Thonny должен быть ЗАКРЫТ, иначе порт занят.\n")
    порт = открыть_порт(аргументы.port, аргументы.baud)
    if порт is None:
        return 2

    try:
        # Шаг 1: заливка (если не отключена).
        if not аргументы.no_install:
            if not команда_install(порт, True):
                print("\nЗаливка не удалась — дальше идти нет смысла.")
                return 1
            print("")

        # Шаг 2: проверка обмена.
        if команда_test(порт, аргументы.ini, аргументы.ready_timeout):
            return 0

        # Шаг 3: при провале сами выясняем причину на устройстве.
        print("\nПроверка провалилась — выясняю причину на устройстве:\n")
        команда_diag(порт)
        return 1
    finally:
        порт.close()


if __name__ == "__main__":
    raise SystemExit(main())
