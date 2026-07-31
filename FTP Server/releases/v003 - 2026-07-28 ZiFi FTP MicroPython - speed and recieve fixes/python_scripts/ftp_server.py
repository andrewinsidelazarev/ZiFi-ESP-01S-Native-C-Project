# FTP-сервер на ESP: сокеты и протокол FTP здесь, а ФАЙЛЫ отдаёт Z80.
#
# Z80 командит «запусти/останови» (0x06/0x07), а затем отвечает на файловые
# запросы VFS (0x40..0x54) через link. Запись у Z80 возможна только как
# «создать пустой файл + дописывать в конец», поэтому STOR идёт блоками
# последовательно, без перезаписи середины.
#
# Устройство:
#   * никаких print() — вывод ушёл бы в UART0 и стал мусором для Z80;
#   * сокеты неблокирующие, poll() вызывается из главного цикла main.py,
#     поэтому команды Z80 продолжают обслуживаться и во время передачи;
#   * пассивный FTP (PASV/EPSV) по умолчанию, PORT/EPRT оставлены fallback;
#   * одна сессия за раз — второму клиенту отвечаем 421 и закрываем.
#
# Парсеры (normalize/parse_port/parse_eprt) и обработчики файловых команд
# (list_/retr/stor/dele) вынесены в ftp_handlers.py: целиком этот модуль не
# компилировался в RAM ESP8266 и падал в MemoryError при import на 27 КБ
# свободной памяти. Два модуля компилируются по отдельности, пиковая память
# импорта делится пополам.

import gc
import socket
import network

import link
from ftp_handlers import (normalize, parse_port, parse_eprt, tx, list_,
                          retr, stor, dele, _exception_detail)

# Учётные данные задаёт Z80 в команде FTP_START. В прошивке они НЕ зашиты:
# сменить логин или пароль можно правкой плагина, без перепрошивки ESP.
# Эти значения — лишь запасной вариант, если Z80 ничего не прислал.
DEFAULT_USER = 'zx'
DEFAULT_PASSWORD = 'zx'
MAX_LINE = 512                  # защита от клиента, не присылающего перевод строки
IDLE_LIMIT_MS = 300000          # 5 минут тишины — сессия считается мёртвой
DATA_CONNECT_TIMEOUT_MS = 10000
CONTROL_TX_TIMEOUT_MS = 5000
PASSIVE_PORT = 2122
LISTENER_RETRY_MS = 1000


def _event(cmd, data):
    # Индикация на ZX не должна влиять на сам FTP: при проблеме UART событие
    # теряется, но control/data-сокеты продолжают обслуживаться.
    try:
        link.send_packet(cmd, data)
    except Exception:
        pass


def _now():
    import time
    try:
        return time.ticks_ms()
    except AttributeError:
        return int(time.monotonic() * 1000)


def _since(t0):
    import time
    try:
        return time.ticks_diff(time.ticks_ms(), t0)
    except AttributeError:
        return int(time.monotonic() * 1000) - t0


def _pause(ms):
    import time
    try:
        time.sleep_ms(ms)
    except AttributeError:
        time.sleep(ms / 1000.0)


def _rx(sock, size):
    # На ESP8266 recv() отдаёт b'' И когда данных нет, И когда соединение
    # закрыто — различить эти случаи невозможно, а settimeout() положения не
    # меняет. Потоковый read() ведёт себя однозначно: None — данных пока нет,
    # b'' — партнёр закрыл соединение. Именно на этом ломались и FTP, и сервер
    # обновления: сессия рвалась в первом же опросе.
    stream_read = getattr(sock, 'read', None)
    if stream_read is not None:
        return stream_read(size)           # MicroPython: None — данных нет
    try:
        return sock.recv(size)        # обычный Python: read() у сокета нет
    except OSError:
        return None                   # EAGAIN на неблокирующем сокете


class FTPServer:
    def __init__(self, port=21, user=None, password=None):
        self.port = port
        self.user = user or DEFAULT_USER
        self.password = password or DEFAULT_PASSWORD
        self.server = None
        self.client = None
        self.buffer = b''
        self.cwd = '/'
        self.data_ip = None
        self.data_port = None
        self.passive_server = None
        self.logged_in = False
        self.user_ok = False
        self.idle_since = 0
        self.listener_retry_since = 0

    # --- жизненный цикл ----------------------------------------------------

    def start(self):
        # Метки этапов: при отказе Z80 получит не просто «не вышло», а место.
        link.FTP_STAGE = 'socket'
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        link.FTP_STAGE = 'opts'
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        link.FTP_STAGE = 'bind'
        self.server.bind(('', self.port))
        link.FTP_STAGE = 'listen'
        self.server.listen(1)
        self.server.setblocking(False)
        self.listener_retry_since = 0
        link.FTP_STAGE = 'ok'

    def stop(self):
        self.drop_client()
        self._close_passive()
        if self.server is not None:
            try:
                self.server.close()
            except Exception:
                pass
            self.server = None

    def drop_client(self, reason='?'):
        self._close_passive()
        if self.client is None:
            return
        # Причина уходит в баннер следующей сессии: иначе не отличить
        # закрытие клиентом от нашей ошибки отправки.
        link.LAST_DROP = reason
        try:
            self.client.close()
        except Exception:
            pass
        self.client = None
        self.buffer = b''
        self.cwd = '/'
        self.logged_in = False
        self.data_ip = None
        self.data_port = None
        _event(link.EVT_FTP_CLIENT, b'\x00')

    # --- опрос из главного цикла -------------------------------------------

    def poll(self):
        # Опрашиваем сокеты НАПРЯМУЮ, без select.poll(): в портах MicroPython он
        # ведёт себя по-разному, и события клиентского сокета до нас не доходили
        # (TCP соединялся, баннер уходил, а на USER ответа уже не было).
        # Неблокирующие accept/recv дают предсказуемый результат везде.
        if self.server is None:
            if (not self.listener_retry_since or
                    _since(self.listener_retry_since) >= LISTENER_RETRY_MS):
                self._recover_listener('missing')
            return
        self._accept()
        if self.client is not None:
            self._receive()

    def _recover_listener(self, reason):
        listener = self.server
        self.server = None
        if listener is not None:
            try:
                listener.close()
            except Exception:
                pass
        self.listener_retry_since = _now()
        try:
            # Без сбора мусора пересоздание сокета повторяет ту же нехватку
            # памяти, что убила слушатель: порт 21 остаётся закрытым, ESP при
            # этом отвечает на ping. Наблюдалось на железе после листинга /bin.
            gc.collect()
            self.start()
        except Exception as err:
            # start() мог успеть создать сокет и упасть на bind/listen.
            listener = self.server
            self.server = None
            if listener is not None:
                try:
                    listener.close()
                except Exception:
                    pass
            link.LAST_STAGE_ERR = (
                'ftp-listener:%s:%s' % (reason, type(err).__name__)
            )
        else:
            link.LAST_STAGE_ERR = 'ftp-listener-recovered:' + reason

    def _accept(self):
        try:
            guest, _ = self.server.accept()
        except OSError as err:
            code = err.args[0] if err.args else 0
            # Обычное состояние неблокирующего listener: новых клиентов нет.
            if code in (11, 110, 10035, 'EAGAIN'):
                return
            self._recover_listener('accept-%s' % code)
            return
        except Exception as err:
            self._recover_listener('accept-' + type(err).__name__)
            return
        if self.client is not None:
            # Одна сессия за раз — как в AT-версии плагина.
            try:
                guest.send(b'421 Only one FTP session is allowed\r\n')
                guest.close()
            except Exception:
                pass
            return
        # Неблокирующий режим плюс потоковый read() в _receive: только так
        # «данных нет» отличимо от «соединение закрыто» (см. _rx).
        guest.setblocking(False)
        self.client = guest
        self.buffer = b''
        self.cwd = '/'
        self.logged_in = False
        self.user_ok = False
        self.idle_since = _now()
        _event(link.EVT_FTP_CLIENT, b'\x01')
        # В баннер кладём состояние прошивки: сборку, счётчики главного цикла и
        # текст последней ошибки. Консоли к ESP нет, а баннер читается по сети —
        # это единственный канал, по которому видно, что происходит внутри.
        # Данные берём из link, а НЕ из main: main.py запущен как __main__, и
        # "import main" здесь создал бы второй модуль с повторной компиляцией
        # всего файла — на ESP8266 это MemoryError ровно в момент подключения
        # клиента. link уже импортирован и компилируется один раз.
        try:
            # Причину сбоя несёт err= через LAST_VFS_ERROR: например
            # timeout-56 значит, что Z80 не подтвердил блок записи. Отдельного
            # поля с причиной сброса платы тут нет намеренно — на ESP8266 даже
            # сотня лишних байт в этом модуле срывает import ftp_server.
            banner = ('220 ZiFi FTP ready %s loops=%d ftp=%d err=%s drop=%s\r\n'
                      % (link.BUILD, link.LOOPS, link.FTP_POLLS,
                         link.LAST_STAGE_ERR, link.LAST_DROP)).encode()
        except Exception:
            banner = b'220 ZiFi FTP ready\r\n'
        self._reply(banner)

    def _receive(self):
        try:
            data = _rx(self.client, 256)
        except OSError as e:
            # Отличаем «данных нет» от мёртвого сокета. Раньше ЛЮБОЕ исключение
            # молча проглатывалось, поэтому оборванная сессия (RST от клиента)
            # висела вечно, и все следующие клиенты получали 421.
            code = e.args[0] if e.args else 0
            if code in (11, 110, 10035): # EAGAIN / ETIMEDOUT — просто ждём
                return
            self.drop_client('rx:%d' % code)
            return
        except Exception as e:
            self.drop_client('rx:' + type(e).__name__)
            return
        if data is None:
            # Данных пока нет — это норма, соединение живо. Но если тишина
            # затянулась, сессию снимаем: иначе одна зависшая связь навсегда
            # закрывает сервер для всех остальных (ответ 421).
            if _since(self.idle_since) > IDLE_LIMIT_MS:
                self.drop_client('idle')
            return
        if not data:
            # Пустые байты от read() означают именно закрытие партнёром.
            self.drop_client('recv-empty')
            return
        self.idle_since = _now()
        self.buffer += data
        if len(self.buffer) > MAX_LINE:
            self.buffer = b''
            self._reply(b'500 Line too long\r\n')
            return
        while b'\n' in self.buffer:
            # У bytes в MicroPython v1.28.0 нет partition(). split() есть и
            # даёт тот же результат при maxsplit=1.
            line, self.buffer = self.buffer.split(b'\n', 1)
            try:
                text = line.decode('utf-8').strip()
            except Exception:
                self._reply(b'501 Bad encoding\r\n')
                continue
            if text:
                self._command(text)
            if self.client is None:       # QUIT закрыл сессию
                return

    # --- отправка ----------------------------------------------------------

    def _reply(self, data):
        if self.client is None:
            return
        try:
            tx(self.client, data, CONTROL_TX_TIMEOUT_MS)
        except Exception as e:
            self.drop_client('send:' + type(e).__name__)

    def _open_data(self):
        if self.passive_server is not None:
            listener = self.passive_server
            self.passive_server = None
            started = _now()
            try:
                while _since(started) < DATA_CONNECT_TIMEOUT_MS:
                    link.wdt.feed()
                    try:
                        guest, _address = listener.accept()
                        guest.setblocking(False)
                        return guest
                    except OSError as err:
                        code = err.args[0] if err.args else 0
                        if code not in (11, 110, 10035):
                            break
                    _pause(2)
            finally:
                try:
                    listener.close()
                except Exception:
                    pass
            self._reply(b'425 Passive data connection timed out\r\n')
            return None

        # Запасной активный режим: соединяемся к адресу из PORT/EPRT.
        if self.data_ip is None:
            self._reply(b'425 Use PASV/EPSV or PORT/EPRT first\r\n')
            return None
        data_ip = self.data_ip
        data_port = self.data_port
        self.data_ip = None
        self.data_port = None
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            addr = socket.getaddrinfo(data_ip, data_port)[0][-1]
            sock.connect(addr)
            sock.setblocking(False)
            return sock
        except Exception:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            self._reply(b'425 Cannot open data connection\r\n')
            return None

    def _close_passive(self):
        if self.passive_server is None:
            return
        try:
            self.passive_server.close()
        except Exception:
            pass
        self.passive_server = None

    def _pasv(self, extended):
        self._close_passive()
        listener = None
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(('', PASSIVE_PORT))
            listener.listen(1)
            listener.setblocking(False)
            self.passive_server = listener
            self.data_ip = None
            self.data_port = None
            if extended:
                reply = '229 Entering Extended Passive Mode (|||%d|)\r\n' % PASSIVE_PORT
            else:
                ip = network.WLAN(network.STA_IF).ifconfig()[0].replace('.', ',')
                reply = '227 Entering Passive Mode (%s,%d,%d)\r\n' % (
                    ip,
                    PASSIVE_PORT >> 8,
                    PASSIVE_PORT & 0xFF,
                )
            self._reply(reply.encode())
        except Exception:
            if listener is not None:
                try:
                    listener.close()
                except Exception:
                    pass
            self.passive_server = None
            self._reply(b'425 Cannot enter passive mode\r\n')

    def _abs(self, arg):
        return normalize(self.cwd, arg) if arg else self.cwd

    def _close(self, sock):
        try:
            sock.close()
        except Exception:
            pass

    # --- команды -----------------------------------------------------------

    def _command(self, line):
        parts = line.split(' ', 1)
        cmd = parts[0].upper()
        arg = parts[1].strip() if len(parts) > 1 else ''
        shown = cmd
        if arg and cmd not in ('USER', 'PASS'):
            shown += ' ' + arg
        _event(link.EVT_FTP_COMMAND, shown.encode('utf-8')[:30])

        try:
            if cmd == 'USER':
                # Логин и пароль присланы плагином в FTP_START, а не зашиты
                # в прошивку: их можно менять без перепрошивки ESP.
                self.logged_in = False
                self.user_ok = (arg == self.user)
                self._reply(b'331 Please specify the password\r\n')
            elif cmd == 'PASS':
                if self.user_ok and arg == self.password:
                    self.logged_in = True
                    _event(link.EVT_FTP_CLIENT, b'\x02')
                    self._reply(b'230 Login successful\r\n')
                else:
                    self._reply(b'530 Login incorrect\r\n')
            elif not self.logged_in:
                self._reply(b'530 Please login first\r\n')
            elif cmd == 'SYST':
                self._reply(b'215 ZX Spectrum\r\n')
            elif cmd == 'FEAT':
                self._reply(b'211-Features:\r\n EPSV\r\n UTF8\r\n211 End\r\n')
            elif cmd == 'OPTS':
                self._reply(b'200 OK\r\n')
            elif cmd == 'NOOP':
                self._reply(b'200 OK\r\n')
            elif cmd == 'TYPE':
                self._reply(b'200 Switching to Binary mode\r\n')
            elif cmd == 'PWD' or cmd == 'XPWD':
                self._reply(('257 "%s"\r\n' % self.cwd).encode('utf-8'))
            elif cmd == 'CWD' or cmd == 'XCWD':
                self._cwd(arg)
            elif cmd == 'CDUP':
                self._cwd('..')
            elif cmd == 'PORT':
                self._port(arg, parse_port)
            elif cmd == 'EPRT':
                self._port(arg, parse_eprt)
            elif cmd == 'PASV':
                self._pasv(False)
            elif cmd == 'EPSV':
                self._pasv(True)
            elif cmd == 'SIZE':
                self._size(arg)
            elif cmd == 'LIST' or cmd == 'NLST':
                list_(self, cmd == 'NLST')
            elif cmd == 'RETR':
                retr(self, arg)
            elif cmd == 'STOR':
                stor(self, arg)
            elif cmd == 'DELE':
                dele(self, arg)
            elif cmd == 'MKD' or cmd == 'XMKD':
                self._mkd(arg)
            elif cmd == 'QUIT':
                self._reply(b'221 Goodbye\r\n')
                self.drop_client()
            else:
                self._reply(b'502 Command not implemented\r\n')
        except Exception as err:
            # str(MemoryError) ПУСТ: прежний доклад превращался в «ftp:» без
            # причины, а LAST_STAGE_ERR не писался вовсе — поэтому баннер
            # показывал err=none даже после сбоя команды (проверено на b36).
            # Теперь причина всегда содержит имя класса, попадает в баннер и
            # видна самому клиенту в тексте ответа.
            reason = 'cmd-%s:%s' % (cmd.lower(), _exception_detail(err))
            link.LAST_STAGE_ERR = reason
            # Мусор упавшей команды освобождаем сразу. Проверено на железе:
            # после отказа листинга большого каталога куча остаётся занятой, и
            # следующая же команда падает там же. Сбор до ответа клиенту.
            gc.collect()
            link.send_error(reason)
            self._reply(('451 Local error (%s)\r\n' % reason).encode())

    def _cwd(self, arg):
        path = self._abs(arg)
        info = link.stat(path)
        if info and info['is_dir']:
            self.cwd = path
            self._reply(b'250 Directory changed\r\n')
        else:
            self._reply(b'550 Failed to change directory\r\n')

    def _port(self, arg, parser):
        self._close_passive()
        self.data_ip = None
        self.data_port = None
        try:
            self.data_ip, self.data_port = parser(arg)
        except ValueError:
            self._reply(b'501 Bad PORT argument\r\n')
            return
        self._reply(b'200 PORT command successful\r\n')

    def _size(self, arg):
        info = link.stat(self._abs(arg))
        if info and not info['is_dir']:
            self._reply(('213 %d\r\n' % info['size']).encode())
        else:
            self._reply(b'550 Could not get file size\r\n')

    def _mkd(self, arg):
        if not arg:
            self._reply(b'501 Missing directory name\r\n')
            return
        path = self._abs(arg)
        if link.mkdir(path):
            self._reply(('257 "%s" created\r\n' % path).encode('utf-8'))
        else:
            self._reply(b'550 Cannot create directory\r\n')
