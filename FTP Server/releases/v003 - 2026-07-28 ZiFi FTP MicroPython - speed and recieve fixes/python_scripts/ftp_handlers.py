# Вынесенная часть FTP-сервера: чистые парсеры и обработчики файловых команд.
#
# Зачем отдельный модуль: ftp_server.py целиком не компилировался в RAM
# ESP8266 — на 27 КБ свободной памяти import падал в MemoryError, потому что
# компилятор MicroPython держит в куче одновременно исходник, AST и байт-код
# каждого модуля. Разбиение на два модуля делит пиковую память компиляции
# пополам, и каждый файл компилируется отдельно.
#
# Здесь живут:
#   * normalize/parse_port/parse_eprt — чистые функции, не зависят ни от socket,
#     ни от link, ни от состояния FTPServer;
#   * list_/retr/stor/dele — обработчики файловых команд как функции, первым
#     аргументом принимающие server и обращающиеся к server._reply,
#     server._open_data, server._close, server._abs, server.cwd. Поведение
#     дословно повторяет прежние методы FTPServer.

import link
import time

READ_BLOCK = 512                # чтение с SD остаётся посекторным
WRITE_CHUNK = 256               # один подтверждаемый wire-пакет ESP -> Z80
RX_SLOT_COUNT = 4               # 1024 байта, отдельные аллокации по 256 байт
RX_PRIME_SLOTS = RX_SLOT_COUNT - 1
RX_PRIME_EMPTY_POLLS = 3
DATA_IDLE_TIMEOUT_MS = 30000
STOR_SOCKET_TIMEOUT_S = 60.0
STOR_IDLE_TIMEOUT_MS = 60000

# Кольцо приёма STOR выделяется СРАЗУ при импорте модуля и живёт до остановки
# FTP. Раньше оно создавалось лениво, при первой заливке, и это приходилось на
# самый неудачный момент: после миллионов циклов куча ещё велика, но
# фрагментирована, и четыре отдельных буфера по 256 байт уже не находятся.
# На железе это давало «451 Receive preparation failed» с
# err=stor-buffer:MemoryError, причём навсегда — каждая следующая попытка
# падала там же. При импорте память самая свободная, а объём всё равно нужен
# для любой заливки.
_stor_slots = [bytearray(WRITE_CHUNK) for _ in range(RX_SLOT_COUNT)]


def _now():
    return time.ticks_ms()


def _since(t0):
    return time.ticks_diff(time.ticks_ms(), t0)


def _pause(ms):
    time.sleep_ms(ms)


def _rx_into(reader, buffer):
    # readinto() пишет прямо в заранее выделенный слот: на каждый приём больше
    # не создаётся временный bytes и не требуется gc.collect().
    try:
        return reader(buffer)
    except OSError as err:
        code = err.args[0] if err.args else 0
        if code in (11, 110, 10035):
            return None
        raise


def _exception_detail(err):
    name = type(err).__name__
    args = getattr(err, 'args', ())
    if args:
        return name + '-' + str(args[0])
    return name


def tx(sock, data, timeout_ms=DATA_IDLE_TIMEOUT_MS):
    # send() на неблокирующем сокете не обязан принять весь блок. Нулевой,
    # частичный или временно невозможный результат нельзя считать успехом:
    # дописываем остаток, кормим WDT и ограничиваем отсутствие прогресса.
    view = memoryview(data)
    offset = 0
    idle_since = _now()
    while offset < len(view):
        link.wdt.feed()
        try:
            sent = sock.send(view[offset:])
        except OSError as err:
            code = err.args[0] if err.args else 0
            if code not in (11, 110, 10035):
                raise
            sent = None
        if sent is None:
            if _since(idle_since) >= timeout_ms:
                raise OSError(110)
            _pause(2)
            continue
        if sent <= 0:
            raise OSError(104)
        offset += sent
        idle_since = _now()


def normalize(current, path):
    # Ограничить путь корнем и обработать точки, как это делает плагин.
    if not path:
        return current
    parts = [] if path.startswith('/') else [x for x in current.split('/') if x]
    for part in path.replace('\\', '/').split('/'):
        if part in ('', '.'):
            continue
        if part == '..':
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return '/' + '/'.join(parts)


def parse_port(arg):
    # PORT h1,h2,h3,h4,p1,p2 -> ('a.b.c.d', порт). ValueError при мусоре.
    parts = arg.split(',')
    if len(parts) != 6 or any(not p.strip().isdigit() for p in parts):
        raise ValueError('port')
    nums = [int(p) for p in parts]
    if any(not 0 <= n <= 255 for n in nums):
        raise ValueError('range')
    port = nums[4] * 256 + nums[5]
    if port == 0:
        raise ValueError('zero')
    return '.'.join(str(n) for n in nums[:4]), port


def parse_eprt(arg):
    # EPRT |1|a.b.c.d|порт| — поддерживаем только IPv4.
    if not arg:
        raise ValueError('empty')
    parts = arg.split(arg[0])
    if len(parts) != 5 or parts[0] or parts[4] or parts[1] != '1':
        raise ValueError('ipv4 only')
    octets = parts[2].split('.')
    if len(octets) != 4 or any(not o.isdigit() for o in octets):
        raise ValueError('ipv4')
    if any(not 0 <= int(o) <= 255 for o in octets):
        raise ValueError('octet')
    if not parts[3].isdigit():
        raise ValueError('port')
    port = int(parts[3])
    if not 1 <= port <= 65535:
        raise ValueError('port range')
    return '.'.join(str(int(o)) for o in octets), port


# --- обработчики файловых команд --------------------------------------------
#
# Методы FTPServer._list/_retr/_stor/_dele, вынесенные в функции. Первым
# аргументом принимают server, чтобы дотянуться до его состояния и методов.


def list_(server, names_only):
    # Записи отдаются ПОТОКОМ, по одной. Прежний код сначала собирал их все в
    # список (link.listdir) и только потом слал: на ESP8266 это лишний пик
    # памяти, и MemoryError вылетал ДО try, превращаясь в общий «451 Local
    # error» без причины. Так же устроен проверенный MicroFTPServer: каждая
    # запись сразу уходит в data-сокет.
    if not link.opendir(server.cwd):
        server._close_passive()
        server._reply(b'550 Cannot list directory\r\n')
        return
    server._reply(b'150 Here comes the directory listing\r\n')
    sock = server._open_data()
    if sock is None:
        return
    sent = 0
    try:
        while True:
            entry = link.readdir()
            if not entry:
                break
            if names_only:
                line = entry['name'] + '\r\n'
            else:
                line = '%srwxr-xr-x 1 zx zx %d Jan 01 00:00 %s\r\n' % (
                    'd' if entry['is_dir'] else '-',
                    entry['size'],
                    entry['name'],
                )
            tx(sock, line.encode('utf-8'))
            sent += 1
            # Строка отдана — ссылку не держим, чтобы каталог любого размера
            # не накапливал мусор в куче.
            line = None
            entry = None
        server._reply(b'226 Directory send OK\r\n')
    except Exception as err:
        reason = 'list-tx:%s-%d' % (_exception_detail(err), sent)
        link.LAST_STAGE_ERR = reason
        server._reply(
            ('426 Transfer aborted (%s)\r\n' % reason).encode()
        )
    finally:
        server._close(sock)


def retr(server, arg):
    path = server._abs(arg)
    info = link.stat(path)
    if not info or info['is_dir']:
        server._close_passive()
        server._reply(b'550 File not found\r\n')
        return
    if not link.open_file(path, 'r'):
        server._close_passive()
        server._reply(b'550 Cannot open file\r\n')
        return
    server._reply(b'150 Opening data connection\r\n')
    sock = server._open_data()
    if sock is None:
        link.close_file()
        return
    sent = 0
    try:
        while True:
            chunk = link.read_file(READ_BLOCK)
            if not chunk:
                break
            tx(sock, chunk)
            sent += len(chunk)
        # Оборванное чтение НЕЛЬЗЯ выдавать за успех. Проверено на железе:
        # файлы больше сектора отдавали ноль байт и при этом 226, из-за чего
        # порча выглядела как исправная передача пустого файла. Причину даёт
        # LAST_VFS_ERROR: например timeout-51 — Z80 не ответил на чтение.
        if sent < info['size']:
            reason = 'retr:' + link.LAST_VFS_ERROR
            link.LAST_STAGE_ERR = reason
            server._reply(('426 Transfer aborted (%s)\r\n' % reason).encode())
        else:
            server._reply(b'226 Transfer complete\r\n')
    except Exception:
        server._reply(b'426 Transfer aborted\r\n')
    finally:
        server._close(sock)
        link.close_file()


def stor(server, arg):
    path = server._abs(arg)
    # PC-клиент устанавливает PASV-соединение ДО команды STOR. Принимаем его
    # сначала, затем готовим VFS и только после этого отвечаем 150. Иначе
    # FileZilla начинала заливать весь файл, пока Z80 ещё создавал запись FAT:
    # маленькое входное окно ESP могло переполниться и сбросить data-сокет.
    sock = server._open_data()
    if sock is None:
        return
    try:
        import gc
        # Извлечение bound-method тоже требует памяти. Делаем его один раз до
        # кольца, а не на каждом неблокирующем опросе data-сокета.
        data_reader = getattr(sock, 'readinto', None)
        if data_reader is None:
            raise RuntimeError('socket-readinto')
        gc.collect()
        # Один непрерывный bytearray 2560 байт не помещался во фрагментированной
        # куче ESP8266. Четыре независимых слота требуют не больше 256
        # непрерывных байт каждый. Три заполняем заранее, четвёртый принимает
        # TCP во время UART/FAT через wait_hook.
        ahead_slots = _stor_slots
        ahead_count = [0] * RX_SLOT_COUNT
    except Exception as err:
        server._close(sock)
        link.LAST_STAGE_ERR = 'stor-buffer:' + type(err).__name__
        server._reply(b'451 Receive preparation failed\r\n')
        return
    if not link.open_file(path, 'w'):
        server._close(sock)
        server._reply(b'550 Cannot create file\r\n')
        return
    server._reply(b'150 Opening data connection\r\n')
    failed = ''
    detail = ''
    received = 0
    read_slot = 0
    fill_slot = 0
    queued = 0
    active_slot = -1
    data_eof = False
    prefetch_error = ''
    idle_since = _now()

    def prefetch():
        nonlocal data_eof, prefetch_error, received, idle_since
        nonlocal fill_slot, queued
        if data_eof or prefetch_error:
            return False
        # active_slot ещё читается UART-кодом. Когда кольцо замкнулось на него,
        # свободного места нет до завершения текущего VFS_WRITE.
        if fill_slot == active_slot:
            return False
        slot = ahead_slots[fill_slot]
        try:
            size = _rx_into(data_reader, slot)
        except OSError as err:
            prefetch_error = 'os-%s' % (
                err.args[0] if err.args else '?'
            )
            return False
        except MemoryError:
            gc.collect()
            prefetch_error = 'memory-rx-%d' % received
            return False
        except Exception as err:
            prefetch_error = type(err).__name__
            return False
        if size is None:
            return False
        if size <= 0:
            data_eof = True
            return False
        if size > WRITE_CHUNK:
            prefetch_error = 'readinto-%d' % size
            return False
        ahead_count[fill_slot] = size
        received += size
        idle_since = _now()
        queued += 1
        fill_slot = (fill_slot + 1) % RX_SLOT_COUNT
        return True

    try:
        # VFS_WRITE синхронный и на реальной SD занимает секунды. Сначала без
        # записи в FAT быстро осушаем первый TCP-полёт. Три пустых опроса дают
        # стеку обработать соседние pbuf; частичный последний слот после этого
        # готов к записи.
        sock.setblocking(False)
        empty_polls = 0
        while queued < RX_PRIME_SLOTS and not data_eof and not prefetch_error:
            link.wdt.feed()
            if prefetch():
                empty_polls = 0
                continue
            empty_polls += 1
            if empty_polls >= RX_PRIME_EMPTY_POLLS:
                break
            _pause(1)

        while True:
            link.wdt.feed()
            if queued:
                active_slot = read_slot
                count = ahead_count[active_slot]
                read_slot = (read_slot + 1) % RX_SLOT_COUNT
                queued -= 1
            elif prefetch_error:
                failed = 'recv'
                detail = prefetch_error
                break
            elif data_eof:
                break
            else:
                # Основное ожидание новой порции — обычный блокирующий
                # readinto() с тайм-аутом 60 секунд. На время UART/APPEND ниже
                # сокет снова неблокирующий, чтобы wait_hook никогда не завис.
                sock.settimeout(STOR_SOCKET_TIMEOUT_S)
                try:
                    prefetched = prefetch()
                finally:
                    sock.setblocking(False)
                if prefetched:
                    continue
                if _since(idle_since) >= STOR_IDLE_TIMEOUT_MS:
                    failed = 'recv'
                    detail = 'timeout-%d' % received
                    break
                _pause(2)
                continue
            try:
                written = link.write_file(
                    ahead_slots[active_slot],
                    wait_hook=prefetch,
                    length=count,
                )
            except MemoryError:
                failed = 'vfs'
                detail = 'memory-%d' % received
                break
            except Exception as err:
                failed = 'vfs'
                detail = '%s-%d' % (type(err).__name__, received)
                break
            if not written:
                failed = 'vfs'
                detail = '%s-%d' % (
                    getattr(link, 'LAST_VFS_ERROR', 'write'),
                    received,
                )
                break
            # VFS_WRITE может включать физический APPEND 16 КиБ и почти целиком
            # израсходовать STOR_IDLE_TIMEOUT_MS. Пока Z80 пишет SD, закрытое
            # TCP-окно означает backpressure сервера, а не молчание клиента.
            # После успешного освобождения слота даём TCP новый полный интервал
            # на window update / zero-window probe и продолжение потока.
            idle_since = _now()
            ahead_count[active_slot] = 0
            active_slot = -1
        # Ноль принятых байт — это не пустой файл, а потерянный data-канал:
        # проверено на железе, клиент отдавал 512 байт и получал 226, а на
        # карте оставался файл нулевой длины. Молчаливая потеря данных хуже
        # явной ошибки, поэтому докладываем отказ.
        if not failed and received == 0:
            failed = 'recv'
            detail = 'empty'
    except OSError as err:
        failed = 'recv'
        detail = 'os-%s' % (err.args[0] if err.args else '?')
    except Exception as err:
        failed = 'recv'
        detail = type(err).__name__
    finally:
        server._close(sock)
        try:
            closed = link.close_file(commit=not bool(failed))
        except Exception as err:
            closed = False
            close_detail = type(err).__name__
        else:
            close_detail = getattr(link, 'LAST_VFS_ERROR', 'close')
        if not failed and not closed:
            failed = 'vfs'
            detail = close_detail
    if failed:
        # Как и плагин: частичную замену пытаемся удалить.
        link.remove(path)
        reason = 'stor-' + failed + ':' + detail
        link.LAST_STAGE_ERR = reason
        if failed == 'recv':
            server._reply(
                ('426 Data receive failed (%s)\r\n' % detail).encode()
            )
        else:
            server._reply(
                ('452 Storage write failed (%s)\r\n' % detail).encode()
            )
        # FileZilla после сорванного STOR открывает новую control-сессию.
        # Оставленный старый клиент занимал единственный слот до idle timeout,
        # поэтому повторное подключение получало 421 либо зависало в backlog.
        server.drop_client(reason)
    else:
        link.LAST_STAGE_ERR = 'none'
        server._reply(b'226 Transfer complete\r\n')


def dele(server, arg):
    if link.remove(server._abs(arg)):
        server._reply(b'250 File deleted\r\n')
    else:
        server._reply(b'550 Delete failed\r\n')
