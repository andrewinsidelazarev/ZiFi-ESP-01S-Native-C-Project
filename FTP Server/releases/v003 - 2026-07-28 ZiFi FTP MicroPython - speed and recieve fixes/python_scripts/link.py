# Транспорт двоичного протокола Z80 <-> ESP и клиент VFS.
#
# ЕДИНСТВЕННЫЙ владелец UART в прошивке. Раньше упаковка пакетов и приём были
# продублированы в vfs_uart.py со своим объектом machine.UART: два независимых
# читателя на одном порту крали друг у друга байты, поэтому FTP не мог работать
# в принципе. Теперь и главный цикл, и VFS ходят через этот модуль.
#
# Правила протокола (см. API_README.md):
#   [SYNC=0x5A][CMD][LEN_L][LEN_H][DATA][CSUM], CSUM = XOR всего после SYNC.
#   ESP не пишет в UART по своей инициативе, КРОМЕ файловых приказов VFS, и то
#   только пока обслуживает клиента: в простое линия абсолютно тиха.
#   print() запрещён — на ESP8266 stdout уходит в UART0 и станет мусором.

import array
import gc
import machine
import struct
import time

SYNC_BYTE = 0x5A
CMD_ACK = 0xFE
CMD_ERROR = 0xEE
CTRL_C = 0x03

# Файловые приказы ESP -> Z80. Ответ приходит с тем же кодом команды.
CMD_VFS_STAT = 0x40
CMD_VFS_OPENDIR = 0x41
CMD_VFS_READDIR = 0x42
CMD_VFS_OPEN = 0x50
CMD_VFS_READ = 0x51
CMD_VFS_WRITE = 0x52
CMD_VFS_CLOSE = 0x53
CMD_VFS_DELETE = 0x54
CMD_VFS_MKDIR = 0x55
CMD_VFS_BLOCK = 0x56
EVT_FTP_CLIENT = 0x60
EVT_FTP_COMMAND = 0x61

VFS_TIMEOUT_MS = 5000
# Один ACK может включать физический APPEND 16 КиБ. На медленной SD это заметно
# дольше прежнего 30-секундного лимита, поэтому тайм-аут не должен обрывать
# исправную операцию раньше FileZilla с её отключённым тайм-аутом.
VFS_WRITE_TIMEOUT_MS = 180000
# Подтверждение одного фрагмента блока — это приём в буфер Z80, физическая
# запись на SD идёт лишь на закрытии и на полном блоке. Ждать тут 180 секунд
# бессмысленно: молчащий плагин превращал сбой в трёхминутную немоту, за
# которую клиент успевал отвалиться, а причина так и не попадала в баннер.
VFS_FRAGMENT_TIMEOUT_MS = 30000
VFS_MUTATE_TIMEOUT_MS = 60000
UART_WRITE_TIMEOUT_MS = 2000

uart = machine.UART(0, 115200, rxbuf=1024)

try:
    wdt = machine.WDT(id=0, timeout=8000)
except Exception:
    wdt = machine.WDT()

# Ctrl+C возвращает REPL, пока реального обмена не было. После первого пакета
# перехват выключается: помеха в линии не должна ронять рабочую прошивку.
allow_abort = True
abort = False

# Диагностика прошивки. Лежит ЗДЕСЬ, а не в main, намеренно: main.py запущен как
# __main__, и "import main" из другого модуля создал бы ВТОРОЙ модуль с
# повторной компиляцией всего файла — на ESP8266 это MemoryError ровно в момент
# обращения. link же импортирован всеми и компилируется один раз.
BUILD = 'b52-periodic-gc'
LOOPS = 0            # прокруток главного цикла
FTP_POLLS = 0        # опросов FTP-сервера
LAST_STAGE_ERR = 'none'   # этап и текст последней ошибки
LAST_DROP = 'none'        # почему закрылась прошлая сессия FTP
FTP_STAGE = 'none'        # докуда дошёл подъём FTP: socket/bind/listen/ok

LAST_VFS_ERROR = 'none'   # timeout/status последней файловой операции

# STOR передаёт независимые raw-блоки до 512 байт. Все рабочие буферы
# выделены один раз: объём памяти не зависит от размера загружаемого файла.
VFS_BLOCK_SIZE = 512
VFS_FIRST_DATA = 248
VFS_CONT_DATA = 252
VFS_BLOCK_RAW = 0x00
VFS_BLOCK_LZ4 = 0x01
VFS_BLOCK_CONT = 0x80
PROTO_MAX = 1024

_write_buf = bytearray(VFS_BLOCK_SIZE)
_write_count = 0
_write_seq = 0
_write_active = False
_write_failed = False

# Сжатие блоков на ESP отключено намеренно: компрессор и его буферы занимали
# около 2,5 КБ дефицитной кучи, из-за чего не выделялся даже 513-байтный ответ
# на чтение сектора и любой файл больше сектора читался нулём. Узкое место
# заливки — физическая запись на SD, а не UART, поэтому выигрыш от сжатия был
# мал. Формат протокола не изменился: Z80 по-прежнему принимает и LZ4, и RAW,
# мы всегда посылаем RAW.
_fragment_buf = bytearray(256)
_fragment_view = memoryview(_fragment_buf)
_packet_header = bytearray(4)
_packet_header_view = memoryview(_packet_header)
_packet_tail = bytearray(1)
_packet_tail_view = memoryview(_packet_tail)
_uart_byte = bytearray(1)
_uart_readinto = getattr(uart, 'readinto', None)


def reserve_rx(size):
    # Занять буфер приёма заранее. Вызывается сразу ПОСЛЕ импорта модулей FTP и
    # ДО создания сокетов: раньше нельзя (занятый килобайт разрезал кучу, и
    # ftp_server переставал импортироваться даже при 30 КБ свободных), позже
    # поздно (к первому крупному пакету 512 непрерывных байт уже не находится,
    # и чтение файла больше сектора отдавало ноль — err=retr:uart-rx-memory).
    global _data, _data_view
    if size > len(_data):
        _data = bytearray(size)
        _data_view = memoryview(_data)


def _build_crc_table():
    # Таблица на 256 слов строится один раз при импорте: 2048 итераций разово
    # вместо 4096 на КАЖДЫЙ блок в 512 байт. Побитный расчёт был главным
    # тормозом заливки: чтение шло 7558 Б/с, запись 447 Б/с при одном и том же
    # UART, и вся разница приходилась на этот цикл. Хранится как array('H') —
    # ровно 512 байт против килобайта с лишним у списка целых.
    table = array.array('H', bytearray(512))
    for value in range(256):
        crc = value << 8
        for _bit in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
        table[value] = crc
    return table


_crc_table = _build_crc_table()


def crc16_ccitt_false(data, length=None):
    # CRC-16/CCITT-FALSE: poly 0x1021, init 0xFFFF, без отражений. Значение
    # совпадает с побитной версией байт в байт — его проверяет Z80.
    crc = 0xFFFF
    limit = len(data) if length is None else length
    table = _crc_table
    for index in range(limit):
        crc = ((crc << 8) & 0xFFFF) ^ table[((crc >> 8) ^ data[index]) & 0xFF]
    return crc


def _write_all(data, wait_hook=None, data_len=None):
    # UART.write() вправе записать только часть буфера или вернуть None.
    # Непроверенный короткий WRITE обрывал двоичный пакет посередине, после
    # чего Z80 ждал недостающий хвост, а FTP получал случайный timeout/452.
    view = data if isinstance(data, memoryview) else memoryview(data)
    total = len(view) if data_len is None else data_len
    if total < 0 or total > len(view):
        raise ValueError('uart data length')
    offset = 0
    started = time.ticks_ms()
    while offset < total:
        # ESP8266 UART.write() побайтно наполняет FIFO и внутри C занят ждёт,
        # когда освободится место. Кусок меньше FIFO не оставляет Wi-Fi без
        # обслуживания на всё время передачи 256-байтного VFS-блока.
        end = min(offset + 64, total)
        count = uart.write(view[offset:end])
        if count is None:
            count = 0
        if count < 0 or count > end - offset:
            raise OSError('uart write count')
        if count:
            offset += count
            wdt.feed()
            if wait_hook is not None:
                wait_hook()
            continue
        if time.ticks_diff(time.ticks_ms(), started) >= UART_WRITE_TIMEOUT_MS:
            raise OSError('uart write timeout')
        wdt.feed()
        time.sleep_ms(1)


def send_packet(cmd, data=b'', wait_hook=None, data_len=None):
    # Не склеивать пакет длиной до 1029 байт во второй временный буфер:
    # на ESP8266 это и лишняя фрагментация кучи, и лишняя копия payload.
    length = len(data) if data_len is None else data_len
    if length < 0 or length > len(data):
        raise ValueError('packet data length')
    low = length & 0xFF
    high = (length >> 8) & 0xFF
    _packet_header[0] = SYNC_BYTE
    _packet_header[1] = cmd
    _packet_header[2] = low
    _packet_header[3] = high
    csum = cmd ^ low ^ high
    index = 0
    while index < length:
        csum ^= data[index]
        index += 1
    _packet_tail[0] = csum
    _write_all(_packet_header_view, wait_hook, 4)
    if length:
        _write_all(data, wait_hook, length)
    _write_all(_packet_tail_view, wait_hook, 1)
    time.sleep_ms(2)


def send_ack():
    send_packet(CMD_ACK, b'')


def send_error(text):
    # Молчание неотличимо от зависания, поэтому о сбое всегда докладываем.
    try:
        send_packet(CMD_ERROR, text.encode()[:48] if isinstance(text, str) else text[:48])
    except Exception:
        pass


# --- разбор входящего потока -------------------------------------------------

_state = 0
_cmd = 0
_len = 0
# Буфер входящего пакета ТОЛЬКО РАСТЁТ и никогда не сжимается. Прежний код
# держал его ровно под длину текущего пакета и переаллокировал при каждой смене
# длины: мелкие ответы чередовались с 513-байтными секторами, куча дробилась, и
# большой кусок переставал находиться. На железе это давало чтение нулевой длины
# у любого файла больше сектора, включая чужие (err=retr:uart-rx-memory).
# Сразу на PROTO_MAX его выделять НЕЛЬЗЯ: килобайт, занятый до импорта
# ftp_server, разрезает кучу, и модуль перестаёт импортироваться даже при 30 КБ
# свободной памяти — проверено на железе.
_data = bytearray(64)
_data_view = memoryview(_data)
_data_pos = 0
_rx_csum = 0


def reset_parser():
    global _state, _data_pos
    _state = 0
    _data_pos = 0


def feed(b):
    # Подать один принятый байт. Вернуть (cmd, data) для готового пакета
    # либо None. Разбор один на всю прошивку, поэтому вызывать можно и из
    # главного цикла, и из ожидания ответа VFS.
    global _state, _cmd, _len, _data, _data_view, _data_pos, _rx_csum
    global allow_abort, abort
    if _state == 0:
        if b == CTRL_C:
            if allow_abort:
                abort = True
            return None
        if b == SYNC_BYTE:
            allow_abort = False
            _state = 1
        return None
    if _state == 1:
        _cmd = b
        _rx_csum = b
        _state = 2
        return None
    if _state == 2:
        _len = b
        _rx_csum ^= b
        _state = 3
        return None
    if _state == 3:
        _len |= (b << 8)
        _rx_csum ^= b
        if _len > PROTO_MAX:
            reset_parser()
            return None
        if _len > len(_data):
            _data = bytearray(_len)
            _data_view = memoryview(_data)
        _data_pos = 0
        _state = 4 if _len > 0 else 5
        return None
    if _state == 4:
        _data[_data_pos] = b
        _data_pos += 1
        _rx_csum ^= b
        if _data_pos == _len:
            _state = 5
        return None
    # _state == 5: контрольная сумма
    done = None
    if b == _rx_csum:
        # Отдаём срез постоянного буфера: копии payload не делаем вовсе.
        done = (_cmd, _data_view[:_len] if _len else b'')
    reset_parser()
    return done


def _read_uart_byte():
    # machine.UART.read(1) создаёт новый bytes на каждый байт ACK. На реальном
    # ESP используем readinto() с постоянным однобайтным буфером; тестовые и
    # старые реализации UART сохраняют совместимый fallback.
    if _uart_readinto is not None:
        count = _uart_readinto(_uart_byte)
        return _uart_byte[0] if count else -1
    chunk = uart.read(1)
    return chunk[0] if chunk else -1


def _pump():
    # Взять из UART всё, что можно, и вернуть готовый пакет либо None.
    #
    # Тело пакета читается ПАЧКОЙ прямо в буфер приёма. Побайтный разбор держал
    # чтение около 1890 Б/с при пропускной способности линии 11520 Б/с, причём
    # скорость не зависела от размера файла — верный признак платы за каждый
    # байт, а не за транзакцию: на байт приходились вызов readinto в однобайтный
    # буфер и полный проход конечного автомата. Заголовок и контрольная сумма
    # так и разбираются побайтно: их всего пять на пакет.
    global _state, _data_pos, _rx_csum
    if _state == 4 and _uart_readinto is not None:
        got = _uart_readinto(_data_view[_data_pos:_len])
        if got:
            # XOR по принятому куску. Локальные имена вместо глобальных: на
            # ESP8266 это заметно дешевле внутри горячего цикла.
            acc = _rx_csum
            buf = _data
            end = _data_pos + got
            for i in range(_data_pos, end):
                acc ^= buf[i]
            _rx_csum = acc
            _data_pos = end
            if _data_pos == _len:
                _state = 5
        return None
    value = _read_uart_byte()
    if value < 0:
        return None
    return feed(value)


def poll(handler):
    # Разобрать всё, что уже пришло, и отдать готовые пакеты обработчику.
    while uart.any():
        packet = _pump()
        if packet is None:
            continue
        handler(packet[0], bytes(packet[1]))


def request(cmd, data, want, timeout_ms=VFS_TIMEOUT_MS, handler=None,
            wait_hook=None, data_len=None):
    # ESP -> Z80: отправить приказ и дождаться ответа с командой want.
    # Пакеты Z80, пришедшие в это время, не теряются: их отдаём handler.
    # Возвращает payload ответа либо None при тайм-ауте.
    global LAST_VFS_ERROR
    LAST_VFS_ERROR = 'none'
    try:
        send_packet(cmd, data, wait_hook=wait_hook, data_len=data_len)
    except Exception as err:
        LAST_VFS_ERROR = 'uart-' + type(err).__name__
        return None
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < timeout_ms:
        wdt.feed()
        # Во время медленного FAT APPEND нельзя переставать читать TCP:
        # входная очередь ESP8266 мала и после одного окна может замереть.
        # Hook только забирает следующий блок в заранее выделенный буфер;
        # новых VFS-команд из него не посылаем.
        if wait_hook is not None:
            wait_hook()
        if not uart.any():
            # Отдать управление Wi-Fi стеку, пока Z80 выполняет FAT-операцию.
            # Пустой busy-loop кормил WDT, но задерживал обработку TCP.
            time.sleep_ms(1)
            continue
        try:
            packet = _pump()
        except MemoryError:
            reset_parser()
            # Два числа сразу: размер буфера приёма и свободная память. Без них
            # «нет памяти» не отличить от «буфер мал»: 513-байтный пакет обязан
            # помещаться в заранее занятые 520 байт, и если он всё равно не
            # проходит, дело не в буфере.
            gc.collect()
            LAST_VFS_ERROR = 'uart-rx-mem-buf%d-free%d' % (
                len(_data), gc.mem_free())
            return None
        except Exception as err:
            reset_parser()
            LAST_VFS_ERROR = 'uart-rx-' + type(err).__name__
            return None
        if packet is None:
            continue
        if packet[0] == want:
            return packet[1]
        if handler is not None:
            handler(packet[0], bytes(packet[1]))
    LAST_VFS_ERROR = 'timeout-%02x' % cmd
    return None


# --- клиент VFS: файловые операции выполняет Z80 ----------------------------
#
# Путь передаётся в UTF-8 с завершающим нулём; в кодировку имён Wild Commander
# его переводит Z80 (Utf8_ToOemInPlace), как и в AT-версии плагина.


def _path_packet(cmd, path, timeout_ms=VFS_TIMEOUT_MS):
    return request(
        cmd,
        path.encode('utf-8') + b'\x00',
        cmd,
        timeout_ms=timeout_ms,
    )


def stat(path):
    # Вернуть {'is_dir': bool, 'size': int} либо None, если файла нет.
    res = _path_packet(CMD_VFS_STAT, path)
    if not res or res[0] != 0 or len(res) < 6:
        return None
    return {'is_dir': bool(res[1]), 'size': struct.unpack('<I', res[2:6])[0]}


def opendir(path):
    res = _path_packet(CMD_VFS_OPENDIR, path)
    return bool(res) and res[0] == 0


def readdir():
    # Следующая запись открытого каталога либо None в конце.
    res = request(CMD_VFS_READDIR, b'', CMD_VFS_READDIR)
    if not res or res[0] != 0 or len(res) < 6:
        return None
    return {
        # payload теперь срез постоянного буфера: у memoryview нет decode,
        # поэтому имя (единственное короткое поле) копируем в bytes.
        'name': bytes(res[6:]).decode('utf-8').rstrip('\x00'),
        'is_dir': bool(res[1]),
        'size': struct.unpack('<I', res[2:6])[0],
    }


def listdir(path):
    if not opendir(path):
        return None
    entries = []
    while True:
        entry = readdir()
        if not entry:
            break
        entries.append(entry)
    return entries


def open_file(path, mode='r'):
    global LAST_VFS_ERROR
    flag = 1 if 'w' in mode else 0
    if flag:
        _reset_write_state(False)
    res = request(
        CMD_VFS_OPEN,
        bytes([flag]) + path.encode('utf-8') + b'\x00',
        CMD_VFS_OPEN,
        timeout_ms=VFS_MUTATE_TIMEOUT_MS if flag else VFS_TIMEOUT_MS,
    )
    if res and res[0] != 0:
        LAST_VFS_ERROR = 'open-%d' % res[0]
    opened = bool(res) and res[0] == 0
    if flag and opened:
        _reset_write_state(True)
    return opened


def read_file(size):
    # Кусок открытого файла либо None (конец или ошибка).
    res = request(CMD_VFS_READ, struct.pack('<H', size), CMD_VFS_READ)
    if not res or res[0] != 0:
        return None
    return res[1:]


def _reset_write_state(active):
    global _write_count, _write_seq, _write_active, _write_failed
    _write_count = 0
    _write_seq = 0
    _write_active = active
    _write_failed = False


def _block_ack(payload, seq, accepted):
    global LAST_VFS_ERROR
    if payload is None:
        return False
    if len(payload) < 4:
        LAST_VFS_ERROR = 'block-ack-len'
        return False
    if payload[0] != 0:
        LAST_VFS_ERROR = 'block-status-%d' % payload[0]
        return False
    if payload[1] != seq:
        LAST_VFS_ERROR = 'block-seq-%d' % payload[1]
        return False
    got = payload[2] | (payload[3] << 8)
    if got != accepted:
        LAST_VFS_ERROR = 'block-accepted-%d' % got
        return False
    return True


def _send_block(raw_len, wait_hook=None):
    global LAST_VFS_ERROR, _write_seq
    kind = VFS_BLOCK_RAW
    stored = _write_buf
    stored_len = raw_len

    crc = crc16_ccitt_false(_write_buf, raw_len)
    seq = _write_seq
    _fragment_buf[0] = kind
    _fragment_buf[1] = seq
    _fragment_buf[2] = raw_len & 0xFF
    _fragment_buf[3] = (raw_len >> 8) & 0xFF
    _fragment_buf[4] = stored_len & 0xFF
    _fragment_buf[5] = (stored_len >> 8) & 0xFF
    _fragment_buf[6] = crc & 0xFF
    _fragment_buf[7] = (crc >> 8) & 0xFF

    count = stored_len if stored_len < VFS_FIRST_DATA else VFS_FIRST_DATA
    _fragment_buf[8:8 + count] = memoryview(stored)[:count]
    accepted = count
    res = request(
        CMD_VFS_BLOCK,
        _fragment_view,
        CMD_VFS_BLOCK,
        timeout_ms=VFS_FRAGMENT_TIMEOUT_MS,
        wait_hook=wait_hook,
        data_len=8 + count,
    )
    if not _block_ack(res, seq, accepted):
        return False

    offset = count
    while offset < stored_len:
        count = stored_len - offset
        if count > VFS_CONT_DATA:
            count = VFS_CONT_DATA
        _fragment_buf[0] = VFS_BLOCK_CONT
        _fragment_buf[1] = seq
        _fragment_buf[2] = offset & 0xFF
        _fragment_buf[3] = (offset >> 8) & 0xFF
        _fragment_buf[4:4 + count] = memoryview(stored)[offset:offset + count]
        accepted = offset + count
        res = request(
            CMD_VFS_BLOCK,
            _fragment_view,
            CMD_VFS_BLOCK,
            timeout_ms=VFS_FRAGMENT_TIMEOUT_MS,
            wait_hook=wait_hook,
            data_len=4 + count,
        )
        if not _block_ack(res, seq, accepted):
            return False
        offset = accepted

    _write_seq = (seq + 1) & 0xFF
    return True


def write_file(data, wait_hook=None, offset=0, length=None):
    global LAST_VFS_ERROR, _write_count, _write_failed
    if not _write_active:
        LAST_VFS_ERROR = 'write-not-open'
        return False
    if _write_failed:
        return False

    end = len(data) if length is None else offset + length
    if offset < 0 or end < offset or end > len(data):
        LAST_VFS_ERROR = 'write-range'
        return False

    # Копируем срезами: побайтный цикл на Python стоил около 3000 операций
    # интерпретатора на каждый блок в 512 байт — столько же, сколько прежний
    # побитный CRC. Присваивание среза выполняется на уровне C.
    source = data if isinstance(data, memoryview) else memoryview(data)
    while offset < end:
        take = VFS_BLOCK_SIZE - _write_count
        if take > end - offset:
            take = end - offset
        _write_buf[_write_count:_write_count + take] = source[offset:offset + take]
        _write_count += take
        offset += take
        if _write_count == VFS_BLOCK_SIZE:
            if not _send_block(VFS_BLOCK_SIZE, wait_hook):
                _write_failed = True
                return False
            _write_count = 0
    return True


def close_file(commit=True):
    global LAST_VFS_ERROR, _write_count
    was_write = _write_active
    if was_write and commit and _write_failed:
        saved_error = LAST_VFS_ERROR
        request(
            CMD_VFS_CLOSE,
            b'\x00',
            CMD_VFS_CLOSE,
            timeout_ms=VFS_WRITE_TIMEOUT_MS,
        )
        _reset_write_state(False)
        LAST_VFS_ERROR = saved_error
        return False
    if was_write and commit and _write_count and not _write_failed:
        if not _send_block(_write_count):
            saved_error = LAST_VFS_ERROR
            request(
                CMD_VFS_CLOSE,
                b'\x00',
                CMD_VFS_CLOSE,
                timeout_ms=VFS_WRITE_TIMEOUT_MS,
            )
            _reset_write_state(False)
            LAST_VFS_ERROR = saved_error
            return False

    # Commit закрывает уже подтверждённые блоки. Abort отбрасывает локальный
    # остаток и приказывает Z80 отменить ещё не опубликованные данные.
    payload = b'' if commit else b'\x00'
    _write_count = 0
    res = request(
        CMD_VFS_CLOSE,
        payload,
        CMD_VFS_CLOSE,
        timeout_ms=VFS_WRITE_TIMEOUT_MS,
    )
    if res and res[0] != 0:
        LAST_VFS_ERROR = 'close-%d' % res[0]
    closed = bool(res) and res[0] == 0
    if was_write:
        _reset_write_state(False)
    return closed


def remove(path):
    global LAST_VFS_ERROR
    res = _path_packet(
        CMD_VFS_DELETE,
        path,
        timeout_ms=VFS_MUTATE_TIMEOUT_MS,
    )
    if res and res[0] != 0:
        LAST_VFS_ERROR = 'delete-%d' % res[0]
    return bool(res) and res[0] == 0


def mkdir(path):
    global LAST_VFS_ERROR
    # WC MKDIR создаёт "."/".." и зануляет хвост всего кластера. На медленной
    # SD это дольше обычного запроса, поэтому 5 секунд давали ложный отказ.
    res = _path_packet(
        CMD_VFS_MKDIR,
        path,
        timeout_ms=VFS_MUTATE_TIMEOUT_MS,
    )
    if res and res[0] != 0:
        LAST_VFS_ERROR = 'mkdir-%d' % res[0]
    return bool(res) and res[0] == 0
