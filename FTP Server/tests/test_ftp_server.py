"""Тесты FTP-сервера на ESP (python_scripts/ftp_server.py).

Сервер работает поверх нашего двоичного API: файлы лежат на SD-карте ZX и
берутся через link (единственный владелец UART). Здесь link и сокеты подменены
заглушками, поэтому проверяется именно логика FTP, без железа.
"""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path


КОРЕНЬ = Path(__file__).resolve().parents[1]
# MicroPython-эталон хранится в соседнем локальном проекте.
СКРИПТЫ = КОРЕНЬ.parent.parent / "ZiFi Micro Python" / "Firmware" / "python_scripts"


class ЗаглушкаСокета:
    """Минимальный сокет: помнит отправленное, отдаёт заранее заданный вход."""

    def __init__(self, входящее: bytes = b"") -> None:
        self.входящее = bytearray(входящее)
        self.отправлено = bytearray()
        self.закрыт = False
        self.блокировка = None
        self.таймаут = None

    def send(self, данные) -> int:
        self.отправлено.extend(данные)
        return len(данные)

    sendall = send

    def recv(self, размер: int) -> bytes:
        кусок = bytes(self.входящее[:размер])
        del self.входящее[:размер]
        return кусок

    def readinto(self, буфер):
        кусок = self.recv(len(буфер))
        if кусок is None:
            return None
        размер = len(кусок)
        буфер[:размер] = кусок
        return размер

    def close(self) -> None:
        self.закрыт = True

    def setblocking(self, флаг) -> None:
        self.блокировка = флаг

    def settimeout(self, секунд) -> None:
        self.таймаут = секунд

    def connect(self, адрес) -> None:
        pass

    def setsockopt(self, *args) -> None:
        pass

    def bind(self, адрес) -> None:
        pass

    def listen(self, сколько) -> None:
        pass

    @property
    def текст(self) -> str:
        return bytes(self.отправлено).decode("utf-8", "replace")


class ЗаглушкаVfs:
    """Файловая система «на стороне Z80» в виде словаря."""

    def __init__(self) -> None:
        self.файлы = {"/games/demo.tap": b"TAPDATA", "/readme.txt": b"hello"}
        self.каталоги = {"/", "/games"}
        self.открытый = None
        self.позиция = 0
        self.запись = None
        self.удалённые: list[str] = []
        self.ошибка_записи = False
        self.wdt_feeds = 0
        self.wdt = types.SimpleNamespace(feed=self._feed_wdt)
        self.пакеты: list[tuple[int, bytes]] = []
        self.в_записи = False
        self.вызовов_ожидания = 0
        self.закрытия: list[bool] = []

    def _feed_wdt(self):
        self.wdt_feeds += 1

    def send_packet(self, команда, данные=b""):
        self.пакеты.append((команда, bytes(данные)))

    EVT_FTP_CLIENT = 0x60
    EVT_FTP_COMMAND = 0x61

    # --- то, что вызывает ftp_server ---
    def stat(self, путь):
        if путь in self.каталоги:
            return {"is_dir": True, "size": 0}
        if путь in self.файлы:
            return {"is_dir": False, "size": len(self.файлы[путь])}
        return None

    def listdir(self, путь):
        if путь not in self.каталоги:
            return None
        записи = []
        for имя in sorted(self.каталоги):
            if имя != путь and имя.rsplit("/", 1)[0] == путь.rstrip("/"):
                записи.append({"name": имя.rsplit("/", 1)[1], "is_dir": True, "size": 0})
        for имя, данные in sorted(self.файлы.items()):
            if имя.rsplit("/", 1)[0] == (путь.rstrip("/") or ""):
                записи.append(
                    {"name": имя.rsplit("/", 1)[1], "is_dir": False, "size": len(данные)}
                )
        return записи

    # LIST теперь отдаёт записи потоком: opendir открывает перечисление,
    # readdir выдаёт по одной и None в конце. Так же устроен Z80: состояние
    # каталога держит он сам (ADIR/FINDNEXT), а ESP ничего не накапливает.
    def opendir(self, путь):
        записи = self.listdir(путь)
        if записи is None:
            self.поток = None
            return False
        self.поток = list(записи)
        return True

    def readdir(self):
        if not getattr(self, "поток", None):
            return None
        return self.поток.pop(0)

    def open_file(self, путь, режим="r"):
        if "w" in режим:
            self.запись = путь
            self.файлы[путь] = b""
            return True
        if путь not in self.файлы:
            return False
        self.открытый = путь
        self.позиция = 0
        return True

    def read_file(self, сколько):
        if self.открытый is None:
            return None
        данные = self.файлы[self.открытый][self.позиция : self.позиция + сколько]
        self.позиция += len(данные)
        return данные or None

    def write_file(self, данные, wait_hook=None, offset=0, length=None):
        if self.ошибка_записи:
            return False
        self.в_записи = True
        try:
            if wait_hook is not None:
                for _ in range(4):
                    self.вызовов_ожидания += 1
                    wait_hook()
        finally:
            self.в_записи = False
        конец = len(данные) if length is None else offset + length
        self.файлы[self.запись] += bytes(данные[offset:конец])
        return True

    def close_file(self, commit=True):
        self.закрытия.append(bool(commit))
        self.открытый = None
        self.запись = None
        return True

    def remove(self, путь):
        self.удалённые.append(путь)
        return self.файлы.pop(путь, None) is not None

    def mkdir(self, путь):
        родитель = путь.rsplit("/", 1)[0] or "/"
        if путь in self.каталоги or родитель not in self.каталоги:
            return False
        self.каталоги.add(путь)
        return True

    def send_error(self, текст):
        pass


def _подставить_заглушки() -> None:
    """Заменить железо и сокеты, чтобы ftp_server импортировался на ПК."""
    время = types.ModuleType("time")
    время.ticks_ms = lambda: 0
    время.ticks_diff = lambda a, b: a - b
    время.sleep_ms = lambda ms: None
    время.sleep = lambda s: None
    время.time = lambda: 0
    время.localtime = lambda s=0: (2026, 7, 25, 12, 0, 0, 0, 0)
    sys.modules["time"] = время

    class ЗаглушкаUart:
        def __init__(self, *args, **kwargs) -> None:
            self.output = bytearray()

        def any(self) -> int:
            return 0

        def read(self, n: int = 1):
            return None

        def write(self, buf) -> int:
            self.output.extend(buf)
            return len(buf)

    class ЗаглушкаWdt:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def feed(self) -> None:
            pass

    машина = types.ModuleType("machine")
    машина.UART = ЗаглушкаUart
    машина.WDT = ЗаглушкаWdt
    машина.reset = lambda: None
    sys.modules["machine"] = машина

    сокеты = types.ModuleType("socket")
    сокеты.socket = lambda *args: ЗаглушкаСокета()
    сокеты.AF_INET = 2
    сокеты.SOCK_STREAM = 1
    сокеты.SOL_SOCKET = 1
    сокеты.SO_REUSEADDR = 2
    сокеты.getaddrinfo = lambda хост, порт: [(2, 1, 0, "", (хост, порт))]
    sys.modules["socket"] = сокеты

    выбор = types.ModuleType("select")
    выбор.POLLIN = 1
    выбор.POLLERR = 8
    выбор.POLLHUP = 16

    class ЗаглушкаОпроса:
        def __init__(self) -> None:
            self.события: list = []

        def register(self, сокет, маска=0) -> None:
            pass

        def unregister(self, сокет) -> None:
            pass

        def poll(self, таймаут=0):
            события, self.события = self.события, []
            return события

    выбор.poll = ЗаглушкаОпроса
    sys.modules["select"] = выбор

    сеть = types.ModuleType("network")
    сеть.STA_IF = 0
    сеть.WLAN = lambda _kind: types.SimpleNamespace(
        ifconfig=lambda: (
            "192.168.1.102",
            "255.255.255.0",
            "192.168.1.1",
            "192.168.1.1",
        )
    )
    sys.modules["network"] = сеть


_подставить_заглушки()
_ftp_network_stub = sys.modules["network"]
sys.path.insert(0, str(СКРИПТЫ))
import ftp_server  # noqa: E402  (импорт возможен только после заглушек)
# Текущая малопамятная прошивка связывает чистые парсеры и обработчики лениво.
# В host-тесте загружаем их явно: железа здесь нет, а тесты ниже вызывают
# parse_port/parse_eprt/normalize до создания первого FTPServer.
import ftp_handlers as _test_ftp_handlers  # noqa: E402
ftp_server._load_parts()
# На ESP модуль удаляется из sys.modules ради heap, но тесты должны подменять
# глобалы именно того экземпляра, чьи функции уже связаны с ftp_server.
sys.modules["ftp_handlers"] = _test_ftp_handlers


class ТестыРазбораАдреса(unittest.TestCase):
    def test_port(self) -> None:
        self.assertEqual(ftp_server.parse_port("192,168,1,23,7,138"), ("192.168.1.23", 1930))
        for плохое in ("192,168,1,256,7,138", "127,0,0,1,0,0", "1,2,3", "a,b,c,d,e,f"):
            with self.subTest(плохое=плохое), self.assertRaises(ValueError):
                ftp_server.parse_port(плохое)

    def test_eprt(self) -> None:
        self.assertEqual(ftp_server.parse_eprt("|1|192.168.1.23|65535|"), ("192.168.1.23", 65535))
        for плохое in ("|2|192.168.1.23|21|", "|1|999.1.1.1|21|", "|1|1.2.3|21|", "|1|1.2.3.4|65536|", ""):
            with self.subTest(плохое=плохое), self.assertRaises(ValueError):
                ftp_server.parse_eprt(плохое)

    def test_корень_нельзя_покинуть(self) -> None:
        self.assertEqual(ftp_server.normalize("/games/demo", "../../../system"), "/system")
        self.assertEqual(ftp_server.normalize("/games", "/music/./mods"), "/music/mods")
        self.assertEqual(ftp_server.normalize("/games", ".."), "/")
        # Обратные слэши от Windows-клиентов тоже не должны выводить из корня.
        self.assertEqual(ftp_server.normalize("/games", "..\\..\\etc"), "/etc")


class ТестыКомандFtp(unittest.TestCase):
    def setUp(self) -> None:
        self.vfs = ЗаглушкаVfs()
        self._старый_network = sys.modules.get("network")
        # test_wifi_ini подменяет network при discovery всего каталога, а PASV
        # импортирует network динамически. Возвращаем заглушку именно FTP-теста.
        sys.modules["network"] = _ftp_network_stub
        # Заглушка подставляется в ОБА модуля и под ОБА имени. Обработчики
        # файлов живут в ftp_handlers (list_/retr/stor/dele), каркас FTPServer и
        # _command — в ftp_server; пропустишь один — и stor повиснет на
        # настоящем ожидании ответа Z80. Имён тоже два: файловые операции
        # вынесены из link в отдельный модуль vfs ради памяти платы, а счётчики
        # и события остались в link.
        import ftp_handlers
        self._старый_link = ftp_server.link
        self._старый_link_handlers = ftp_handlers.link
        self._старый_vfs = ftp_server.zvfs
        self._старый_vfs_handlers = ftp_handlers.zvfs
        ftp_server.link = self.vfs
        ftp_handlers.link = self.vfs
        ftp_server.zvfs = self.vfs
        ftp_handlers.zvfs = self.vfs
        self.сервер = ftp_server.FTPServer(21)
        self.клиент = ЗаглушкаСокета()
        self.сервер.client = self.клиент
        self.сервер.poller = sys.modules["select"].poll()
        self.сервер.logged_in = True

    def tearDown(self) -> None:
        ftp_server.link = self._старый_link
        ftp_server.zvfs = self._старый_vfs
        import ftp_handlers
        ftp_handlers.link = self._старый_link_handlers
        ftp_handlers.zvfs = self._старый_vfs_handlers
        if self._старый_network is None:
            sys.modules.pop("network", None)
        else:
            sys.modules["network"] = self._старый_network

    def подать(self, строка: str) -> str:
        self.клиент.отправлено.clear()
        self.сервер._command(строка)
        return self.клиент.текст

    def test_вход_обязателен(self) -> None:
        self.сервер.logged_in = False
        self.assertIn("530", self.подать("PWD"))
        self.assertIn("331", self.подать("USER zx"))
        self.assertIn("230", self.подать("PASS zx"))
        self.assertIn("257", self.подать("PWD"))

    def test_события_клиента_и_команд_уходят_на_индикатор(self) -> None:
        self.подать("USER zx")
        self.подать("PASS zx")
        self.подать("PORT 192,168,1,5,7,138")

        self.assertIn((0x61, b"USER"), self.vfs.пакеты)
        self.assertIn((0x61, b"PASS"), self.vfs.пакеты)
        self.assertNotIn(b"zx", [data for _cmd, data in self.vfs.пакеты])
        self.assertIn((0x60, b"\x02"), self.vfs.пакеты)
        self.assertIn(
            (0x61, b"PORT 192,168,1,5,7,138"),
            self.vfs.пакеты,
        )

    def test_pwd_и_cwd(self) -> None:
        self.assertIn('257 "/"', self.подать("PWD"))
        self.assertIn("250", self.подать("CWD /games"))
        self.assertIn('257 "/games"', self.подать("PWD"))
        self.assertIn("550", self.подать("CWD /нет-такого"))
        self.assertIn("250", self.подать("CDUP"))
        self.assertIn('257 "/"', self.подать("PWD"))

    def test_size_и_feat(self) -> None:
        self.assertIn("213 5", self.подать("SIZE /readme.txt"))
        self.assertIn("550", self.подать("SIZE /games"))
        self.assertIn("UTF8", self.подать("FEAT"))

    def test_pasv_и_epsv_открывают_пассивный_listener(self) -> None:
        ответ = self.подать("PASV")
        self.assertEqual(
            ответ,
            "227 Entering Passive Mode (192,168,1,102,8,74)\r\n",
        )
        self.assertIsNotNone(self.сервер.passive_server)

        ответ = self.подать("EPSV")
        self.assertEqual(
            ответ,
            "229 Entering Extended Passive Mode (|||2122|)\r\n",
        )
        self.assertIsNotNone(self.сервер.passive_server)

    def test_passive_data_accept_использует_подключение_клиента(self) -> None:
        data_socket = ЗаглушкаСокета(b"DATA")

        class Listener:
            def __init__(self):
                self.closed = False

            def accept(self):
                return data_socket, ("192.168.1.50", 50000)

            def close(self):
                self.closed = True

        listener = Listener()
        self.сервер.passive_server = listener
        self.assertIs(self.сервер._open_data(), data_socket)
        self.assertTrue(listener.closed)
        self.assertIsNone(self.сервер.passive_server)
        self.assertFalse(data_socket.блокировка)

    def test_port_закрывает_pasv_и_остаётся_fallback(self) -> None:
        self.assertIn("227", self.подать("PASV"))
        listener = self.сервер.passive_server

        ответ = self.подать("PORT 192,168,1,5,7,138")

        self.assertIn("200", ответ)
        self.assertTrue(listener.закрыт)
        self.assertIsNone(self.сервер.passive_server)
        self.assertEqual(self.сервер.data_ip, "192.168.1.5")
        self.assertEqual(self.сервер.data_port, 1930)

    def test_feat_объявляет_epsv(self) -> None:
        self.assertIn(" EPSV\r\n", self.подать("FEAT"))

    def test_данные_без_port_не_открываются(self) -> None:
        ответ = self.подать("LIST")
        self.assertIn("425", ответ)

    def test_list_отдаёт_записи(self) -> None:
        self.assertIn("200", self.подать("PORT 192,168,1,5,7,138"))
        ответ = self.подать("LIST")
        self.assertIn("150", ответ)
        self.assertIn("226", ответ)

    def test_list_отдаёт_записи_потоком(self) -> None:
        """LIST обязан слать записи по одной, не собирая их все в память.

        Прежний код звал link.listdir(), который материализовал весь каталог
        списком словарей. На ESP8266 это лишний пик кучи, и MemoryError
        вылетал ДО try — клиент получал общий «451 Local error» без причины.
        Проверяем по факту: во время отдачи каждая запись уже в сокете.
        """
        отданные = []

        class СокетСоСчётом:
            def send(self, данные):
                отданные.append(bytes(данные))
                # На момент отправки первой строки перечисление ещё идёт:
                # значит сервер не дожидался конца каталога.
                return len(данные)

            def close(self):
                pass

            def setblocking(self, флаг):
                pass

        self.сервер._open_data = lambda: СокетСоСчётом()
        ответ = self.подать("LIST")
        self.assertIn("150", ответ)
        self.assertIn("226", ответ)
        self.assertTrue(отданные, "ни одной записи не отдано")
        # Ни одного вызова listdir(): используется пара opendir/readdir.
        # Комментарии отбрасываем — проверяем именно код, а не пояснения.
        исходник = (СКРИПТЫ / "ftp_handlers.py").read_text(encoding="utf-8")
        тело = исходник.split("def list_", 1)[1].split("def retr", 1)[0]
        код = "\n".join(
            строка.split("#", 1)[0] for строка in тело.splitlines()
        )
        self.assertNotIn("link.listdir(", код, "каталог снова копится в памяти")
        self.assertIn("zvfs.readdir(", код)

    def test_общая_ошибка_команды_называет_причину(self) -> None:
        """451 без причины бесполезен: у MemoryError пустой str().

        На b36 баннер показывал err=none даже после сбоя LIST — обработчик не
        писал LAST_STAGE_ERR и терял имя класса исключения.
        """
        def взрыв(путь):
            raise MemoryError()

        self.vfs.opendir = взрыв
        ответ = self.подать("LIST")
        self.assertIn("451", ответ)
        self.assertIn("MemoryError", ответ)
        self.assertIn("MemoryError", self.vfs.LAST_STAGE_ERR)

    def test_list_сообщает_точную_ошибку_data_socket(self) -> None:
        class СломанныйСокет(ЗаглушкаСокета):
            def send(self, данные):
                raise OSError(104)

        self.сервер._open_data = lambda: СломанныйСокет()

        ответ = self.подать("LIST")

        self.assertIn("150", ответ)
        # К причине добавлен счётчик уже отданных записей: видно, оборвалось
        # ли на первой строке или в середине каталога.
        self.assertIn("426 Transfer aborted (list-tx:OSError-104-0)", ответ)
        self.assertEqual(self.vfs.LAST_STAGE_ERR, "list-tx:OSError-104-0")

    def test_retr_читает_файл(self) -> None:
        self.подать("PORT 192,168,1,5,7,138")
        отправленные: list[ЗаглушкаСокета] = []
        старый = self.сервер._open_data

        def перехват():
            сокет = ЗаглушкаСокета()
            отправленные.append(сокет)
            return сокет

        self.сервер._open_data = перехват
        ответ = self.подать("RETR /readme.txt")
        self.сервер._open_data = старый
        self.assertIn("150", ответ)
        self.assertIn("226", ответ)
        self.assertEqual(bytes(отправленные[0].отправлено), b"hello")

    def test_retr_дописывает_частично_принятые_данные(self) -> None:
        class ЧастичныйСокет(ЗаглушкаСокета):
            def __init__(self):
                super().__init__()
                self.пределы = [2, None, 1, 99]

            def send(self, данные):
                предел = self.пределы.pop(0)
                if предел is None:
                    return None
                кусок = bytes(данные[:предел])
                self.отправлено.extend(кусок)
                return len(кусок)

        data_socket = ЧастичныйСокет()
        self.сервер._open_data = lambda: data_socket

        ответ = self.подать("RETR /readme.txt")

        self.assertIn("226", ответ)
        self.assertEqual(bytes(data_socket.отправлено), b"hello")
        self.assertGreater(self.vfs.wdt_feeds, 0)

    def test_retr_несуществующего(self) -> None:
        self.подать("PORT 192,168,1,5,7,138")
        self.assertIn("550", self.подать("RETR /нет.txt"))

    def test_stor_пишет_файл(self) -> None:
        self.подать("PORT 192,168,1,5,7,138")
        self.сервер._open_data = lambda: ЗаглушкаСокета(b"NEWDATA")
        ответ = self.подать("STOR /upload.bin")
        self.assertIn("226", ответ)
        self.assertEqual(self.vfs.файлы["/upload.bin"], b"NEWDATA")

    def test_stor_готовит_data_и_vfs_до_ответа_150(self) -> None:
        события = []
        data_socket = ЗаглушкаСокета(b"DATA")
        старый_open = self.vfs.open_file
        старый_reply = self.сервер._reply

        def открыть_data():
            события.append("data")
            return data_socket

        def открыть_файл(путь, режим="r"):
            события.append("vfs")
            return старый_open(путь, режим)

        def ответить(данные):
            if данные.startswith(b"150"):
                события.append("150")
            return старый_reply(данные)

        self.сервер._open_data = открыть_data
        self.vfs.open_file = открыть_файл
        self.сервер._reply = ответить

        ответ = self.подать("STOR /ordered.bin")

        self.assertIn("226", ответ)
        self.assertEqual(события[:3], ["data", "vfs", "150"])

    def test_stor_читает_прямо_в_буфер_readinto(self) -> None:
        class ReadIntoСокет(ЗаглушкаСокета):
            def __init__(self):
                super().__init__()
                self.очередь = [None, b"ONE", b"TWO", b""]
                self.вызовы = 0
                self.размеры = []

            def readinto(self, буфер):
                self.вызовы += 1
                self.размеры.append(len(буфер))
                кусок = self.очередь.pop(0)
                if кусок is None:
                    return None
                буфер[:len(кусок)] = кусок
                return len(кусок)

            def read(self, _размер):
                raise AssertionError("read вызывать нельзя")

        data_socket = ReadIntoСокет()
        self.сервер._open_data = lambda: data_socket

        ответ = self.подать("STOR /direct-readinto.bin")

        self.assertIn("226", ответ)
        self.assertEqual(self.vfs.файлы["/direct-readinto.bin"], b"ONETWO")
        self.assertEqual(data_socket.вызовы, 4)
        self.assertEqual(set(data_socket.размеры), {256})

    def test_stor_не_обнуляет_файл_если_data_не_открылось(self) -> None:
        self.vfs.файлы["/upload.bin"] = b"OLD"

        def отказ():
            self.сервер._reply(b"425 Cannot open data connection\r\n")
            return None

        self.сервер._open_data = отказ
        ответ = self.подать("STOR /upload.bin")

        self.assertIn("425", ответ)
        self.assertEqual(self.vfs.файлы["/upload.bin"], b"OLD")

    def test_stor_не_блокирует_wdt_в_ожидании_данных(self) -> None:
        self.подать("PORT 192,168,1,5,7,138")
        data_socket = СокетMicroPython([None, b"NEWDATA", b""])
        self.сервер._open_data = lambda: data_socket

        ответ = self.подать("STOR /paced.bin")

        self.assertIn("226", ответ)
        self.assertEqual(self.vfs.файлы["/paced.bin"], b"NEWDATA")
        self.assertGreaterEqual(self.vfs.wdt_feeds, 3)
        self.assertFalse(data_socket.блокировка)

    def test_stor_socket_timeout_считает_ожиданием(self) -> None:
        class TimeoutСокет(ЗаглушкаСокета):
            def __init__(self):
                super().__init__()
                self.очередь = [OSError(110), b"DATA", b""]

            def recv(self, _размер):
                результат = self.очередь.pop(0)
                if isinstance(результат, OSError):
                    raise результат
                return результат

        data_socket = TimeoutСокет()
        self.сервер._open_data = lambda: data_socket

        ответ = self.подать("STOR /timeout-then-data.bin")

        self.assertIn("226", ответ)
        self.assertEqual(self.vfs.файлы["/timeout-then-data.bin"], b"DATA")
        self.assertFalse(data_socket.блокировка)

    def test_stor_читает_следующее_tcp_окно_во_время_vfs_write(self) -> None:
        vfs = self.vfs
        payload = bytes(range(256)) * 19 + b"TAIL"
        первый_полёт = 2145

        class ОконныйСокет(ЗаглушкаСокета):
            def __init__(self):
                super().__init__()
                self.позиция = 0

            def recv(self, размер):
                if self.позиция >= первый_полёт and not vfs.в_записи:
                    return None
                if self.позиция >= len(payload):
                    return b""
                предел = len(payload)
                if not vfs.в_записи:
                    предел = min(предел, первый_полёт)
                данные = payload[
                    self.позиция:min(self.позиция + размер, предел)
                ]
                self.позиция += len(данные)
                return данные

        data_socket = ОконныйСокет()
        self.сервер._open_data = lambda: data_socket

        ответ = self.подать("STOR /window.bin")

        self.assertIn("226", ответ)
        self.assertEqual(self.vfs.файлы["/window.bin"], payload)
        self.assertGreater(len(payload), 2144)
        self.assertGreater(self.vfs.вызовов_ожидания, 0)

    def test_stor_commit_только_после_успешного_eof(self) -> None:
        self.сервер._open_data = lambda: ЗаглушкаСокета(b"DATA")

        ответ = self.подать("STOR /commit.bin")

        self.assertIn("226", ответ)
        self.assertEqual(self.vfs.закрытия, [True])

    def test_stor_abort_при_ошибке_data_socket(self) -> None:
        class СломанныйСокет(ЗаглушкаСокета):
            def recv(self, _сколько):
                raise OSError(104)

        self.сервер._open_data = lambda: СломанныйСокет()

        ответ = self.подать("STOR /abort.bin")

        self.assertIn("426", ответ)
        self.assertEqual(self.vfs.закрытия, [False])
        self.assertIsNone(self.сервер.client)
        self.assertTrue(self.клиент.закрыт)
        self.assertEqual(self.vfs.LAST_DROP, "stor-recv:os-104")

    def test_stor_не_выдаёт_226_если_остаток_не_зафиксирован(self) -> None:
        def отказ_закрытия(commit=True):
            self.vfs.закрытия.append(bool(commit))
            return False

        self.vfs.close_file = отказ_закрытия
        self.сервер._open_data = lambda: ЗаглушкаСокета(b"DATA")

        ответ = self.подать("STOR /close-failed.bin")

        self.assertNotIn("226", ответ)
        self.assertIn("452", ответ)
        self.assertIn("/close-failed.bin", self.vfs.удалённые)

    def test_stor_timeout_сообщает_число_принятых_байт(self) -> None:
        import ftp_handlers

        class МедленныйСокет(ЗаглушкаСокета):
            def __init__(self):
                super().__init__()
                self.очередь = [b"ABC", None]

            def recv(self, _размер):
                return self.очередь.pop(0) if self.очередь else None

        data_socket = МедленныйСокет()
        self.сервер._open_data = lambda: data_socket
        старая_дельта = ftp_handlers._since
        ftp_handlers._since = lambda _начало: ftp_handlers.STOR_IDLE_TIMEOUT_MS
        try:
            ответ = self.подать("STOR /timeout.bin")
        finally:
            ftp_handlers._since = старая_дельта

        self.assertIn("426", ответ)
        self.assertIn("(timeout-3)", ответ)
        self.assertIn("/timeout.bin", self.vfs.удалённые)

    def test_stor_после_долгого_append_даёт_tcp_новый_idle_interval(self) -> None:
        import ftp_handlers

        class СокетПослеAppend(ЗаглушкаСокета):
            def __init__(self):
                super().__init__()
                self.очередь = [
                    b"A" * 64,
                    b"A" * 64,
                    b"A" * 64,
                    b"A" * 64,
                    None,
                    None,
                    None,
                    None,
                    b"TAIL",
                    b"",
                ]

            def recv(self, _размер):
                return self.очередь.pop(0)

        часы = [0]
        старый_now = ftp_handlers._now
        старая_since = ftp_handlers._since
        старая_запись = self.vfs.write_file

        def долгая_запись(данные, wait_hook=None, offset=0, length=None):
            конец = len(данные) if length is None else offset + length
            self.vfs.файлы[self.vfs.запись] += bytes(данные[offset:конец])
            if часы[0] == 0:
                часы[0] = ftp_handlers.STOR_IDLE_TIMEOUT_MS
            return True

        ftp_handlers._now = lambda: часы[0]
        ftp_handlers._since = lambda начало: часы[0] - начало
        self.vfs.write_file = долгая_запись
        self.сервер._open_data = lambda: СокетПослеAppend()
        try:
            ответ = self.подать("STOR /after-append.bin")
        finally:
            self.vfs.write_file = старая_запись
            ftp_handlers._since = старая_since
            ftp_handlers._now = старый_now

        self.assertIn("226", ответ)
        self.assertEqual(self.vfs.файлы["/after-append.bin"], b"A" * 256 + b"TAIL")

    def test_stor_при_ошибке_записи_удаляет_частичное(self) -> None:
        self.подать("PORT 192,168,1,5,7,138")
        self.vfs.ошибка_записи = True
        self.сервер._open_data = lambda: ЗаглушкаСокета(b"DATA")
        ответ = self.подать("STOR /broken.bin")
        self.assertIn("452", ответ)
        self.assertIn("Storage write failed", ответ)
        self.assertIn("/broken.bin", self.vfs.удалённые)

    def test_stor_memoryerror_vfs_не_маскируется_как_recv(self) -> None:
        def нет_памяти(_данные, wait_hook=None, offset=0, length=None):
            raise MemoryError

        self.vfs.write_file = нет_памяти
        self.сервер._open_data = lambda: ЗаглушкаСокета(b"DATA")

        ответ = self.подать("STOR /memory.bin")

        self.assertIn("452", ответ)
        self.assertNotIn("Data receive failed", ответ)
        self.assertIn("/memory.bin", self.vfs.удалённые)

    def test_stor_отличает_ошибку_data_socket_от_vfs(self) -> None:
        class СломанныйСокет(ЗаглушкаСокета):
            def recv(self, _сколько):
                raise OSError(104)

        self.подать("PORT 192,168,1,5,7,138")
        self.сервер._open_data = lambda: СломанныйСокет()
        ответ = self.подать("STOR /network.bin")
        self.assertIn("426", ответ)
        self.assertIn("Data receive failed", ответ)
        self.assertIn("(os-104)", ответ)
        self.assertIn("/network.bin", self.vfs.удалённые)

    def test_dele(self) -> None:
        self.assertIn("250", self.подать("DELE /readme.txt"))
        self.assertIn("550", self.подать("DELE /readme.txt"))

    def test_mkd_и_xmkd_создают_каталог(self) -> None:
        self.assertIn("257", self.подать("MKD /new"))
        self.assertIn("/new", self.vfs.каталоги)
        self.assertIn("257", self.подать("XMKD /new/child"))
        self.assertIn("/new/child", self.vfs.каталоги)
        self.assertIn("550", self.подать("MKD /new"))

    def test_неизвестная_команда(self) -> None:
        self.assertIn("502", self.подать("BLAH"))

    def test_quit_закрывает_сессию(self) -> None:
        ответ = self.подать("QUIT")
        self.assertIn("221", ответ)
        self.assertIsNone(self.сервер.client)

    def test_сбой_vfs_не_роняет_сессию(self) -> None:
        def взрыв(путь):
            raise OSError(28)

        self.vfs.stat = взрыв
        self.assertIn("451", self.подать("SIZE /readme.txt"))
        self.assertIsNotNone(self.сервер.client)


class СокетMicroPython:
    """Сокет с семантикой MicroPython: read() отдаёт None, когда данных нет.

    Именно этим ESP8266 отличается от обычного Python, и именно на этом
    ломался приём команд. Заглушка воспроизводит поведение точно:
      None — данных пока нет (соединение живо);
      b''  — партнёр закрыл соединение.
    """

    def __init__(self, очередь=None) -> None:
        self.очередь = list(очередь or [])
        self.отправлено = bytearray()
        self.закрыт = False
        self.блокировка = None
        self.таймаут = None

    def read(self, размер):
        if not self.очередь:
            return None                      # данных нет — НЕ разрыв
        return self.очередь.pop(0)

    def readinto(self, буфер):
        кусок = self.read(len(буфер))
        if кусок is None:
            return None
        размер = len(кусок)
        буфер[:размер] = кусок
        return размер

    def send(self, данные):
        self.отправлено.extend(данные)
        return len(данные)

    def setblocking(self, флаг):
        self.блокировка = флаг

    def settimeout(self, секунд):
        self.таймаут = секунд

    def close(self):
        self.закрыт = True


class ТестыСквозногоПути(unittest.TestCase):
    """poll -> accept -> баннер -> read -> ответ, без сети и железа.

    Раньше тесты дёргали _command напрямую и весь этот путь не покрывали —
    поэтому ошибки приёма ловились только на устройстве.
    """

    def setUp(self) -> None:
        self.сервер = ftp_server.FTPServer(21, "zx", "zx")
        self.гость = None

        класс = type(
            "Слушающий",
            (),
            {
                "accept": lambda _: self._отдать_гостя(),
                "close": lambda _: None,
                "setblocking": lambda _, ф: None,
            },
        )
        self.сервер.server = класс()

    def _отдать_гостя(self):
        if self.гость is None:
            raise OSError("EAGAIN")          # никто не стучится
        гость, self.гость = self.гость, None
        return гость, ("192.168.1.50", 5000)

    def test_подключение_и_команда_обслуживаются(self) -> None:
        # Клиент подключается и сразу шлёт USER, как это делает FileZilla.
        клиент = СокетMicroPython([b"USER zx\r\n", b"PASS zx\r\n"])
        self.гость = клиент

        self.сервер.poll()                   # accept + баннер
        self.assertIn(b"220", bytes(клиент.отправлено))
        self.assertIsNotNone(self.сервер.client)

        self.сервер.poll()                   # чтение USER
        self.assertIn(b"331", bytes(клиент.отправлено))

        self.сервер.poll()                   # чтение PASS
        self.assertIn(b"230", bytes(клиент.отправлено))
        self.assertTrue(self.сервер.logged_in)

    def test_пауза_клиента_не_рвёт_сессию(self) -> None:
        # Клиент подключился и молчит: read() возвращает None много раз подряд.
        клиент = СокетMicroPython([])
        self.гость = клиент
        self.сервер.poll()
        for _ in range(50):
            self.сервер.poll()
        self.assertIsNotNone(self.сервер.client, "сессию сняли, хотя клиент жив")
        self.assertFalse(клиент.закрыт)

    def test_закрытие_клиентом_снимает_сессию(self) -> None:
        клиент = СокетMicroPython([b""])     # b'' = партнёр закрыл
        self.гость = клиент
        self.сервер.poll()
        self.сервер.poll()
        self.assertIsNone(self.сервер.client)

    def test_после_закрытия_клиента_listener_принимает_следующего(self) -> None:
        первый = СокетMicroPython([b""])
        self.гость = первый
        self.сервер.poll()                    # accept первого
        self.сервер.poll()                    # EOF первого
        self.assertIsNone(self.сервер.client)

        второй = СокетMicroPython([])
        self.гость = второй
        self.сервер.poll()                    # тот же listener принимает второго

        self.assertIs(self.сервер.client, второй)
        self.assertIn(b"220", bytes(второй.отправлено))

    def test_фатальная_ошибка_accept_перезапускает_listener(self) -> None:
        class СломанныйListener:
            def __init__(self) -> None:
                self.закрыт = False

            def accept(self):
                raise OSError(9)

            def close(self) -> None:
                self.закрыт = True

        старый = СломанныйListener()
        новый = object()
        перезапуски = []
        self.сервер.server = старый

        def перезапустить() -> None:
            перезапуски.append(True)
            self.сервер.server = новый
            self.сервер.listener_retry_since = 0

        self.сервер.start = перезапустить
        self.сервер._accept()

        self.assertTrue(старый.закрыт)
        self.assertEqual(перезапуски, [True])
        self.assertIs(self.сервер.server, новый)
        self.assertIn(
            "ftp-listener-recovered:accept-9",
            ftp_server.link.LAST_STAGE_ERR,
        )

    def test_eagain_accept_не_перезапускает_listener(self) -> None:
        listener = self.сервер.server
        перезапуски = []
        self.сервер.start = lambda: перезапуски.append(True)

        self.сервер._accept()

        self.assertEqual(перезапуски, [])
        self.assertIs(self.сервер.server, listener)

    def test_вторая_сессия_отклоняется(self) -> None:
        первый = СокетMicroPython([])
        self.гость = первый
        self.сервер.poll()
        второй = СокетMicroPython([])
        self.гость = второй
        self.сервер.poll()
        self.assertIn(b"421", bytes(второй.отправлено))
        self.assertTrue(второй.закрыт)
        self.assertIsNotNone(self.сервер.client, "первая сессия должна жить")


class ТестыАрхитектуры(unittest.TestCase):
    """Защита от возврата бага, из-за которого FTP не мог работать."""

    def test_uart_создаётся_ровно_один_раз(self) -> None:
        # Два объекта UART = два читателя, крадущих друг у друга байты.
        всего = 0
        for путь in sorted(СКРИПТЫ.glob("*.py")):
            текст = путь.read_text(encoding="utf-8")
            for строка in текст.splitlines():
                код = строка.split("#", 1)[0]
                всего += код.count("machine.UART(")
        self.assertEqual(всего, 1, "UART должен создаваться только в link.py")

    def test_вся_прошивка_без_print(self) -> None:
        for путь in sorted(СКРИПТЫ.glob("*.py")):
            for номер, строка in enumerate(
                путь.read_text(encoding="utf-8").splitlines(), 1
            ):
                код = строка.split("#", 1)[0]
                self.assertNotIn(
                    "print(", код, f"{путь.name}:{номер}: print() уйдёт в UART0"
                )

    def test_серверы_не_используют_устаревшие_имена_модулей(self) -> None:
        for имя in ("ftp_server.py", "ftp_handlers.py"):
            текст = (СКРИПТЫ / имя).read_text(encoding="utf-8")
            self.assertNotIn("import usocket", текст)
            self.assertNotIn("import uselect", текст)

    def test_stor_rx_ring_сегментирован_по_256_байт(self) -> None:
        текст = (СКРИПТЫ / "ftp_handlers.py").read_text(encoding="utf-8")
        self.assertIn("STOR_SOCKET_TIMEOUT_S = 60.0", текст)
        self.assertIn("RX_SLOT_COUNT = 4", текст)
        self.assertIn("getattr(sock, 'readinto', None)", текст)
        self.assertIn(
            "[bytearray(WRITE_CHUNK) for _ in range(RX_SLOT_COUNT)]",
            текст,
        )
        self.assertIn(
            "ahead_slots = _stor_slots",
            текст,
            "STOR обязан переиспользовать заранее выделенное кольцо",
        )
        self.assertNotIn(
            "bytearray(WRITE_CHUNK * RX_SLOT_COUNT)",
            текст,
            "непрерывная аллокация кольца снова даст 451 на ESP8266",
        )

    def test_stor_кольцо_готово_сразу_при_импорте(self) -> None:
        # Кольцо обязано существовать ДО первой заливки. Ленивое выделение
        # приходилось на фрагментированную кучу после долгой работы платы и
        # давало «451 Receive preparation failed» навсегда — проверено на
        # железе, err=stor-buffer:MemoryError.
        import ftp_handlers

        кольцо = ftp_handlers._stor_slots
        self.assertEqual(len(кольцо), ftp_handlers.RX_SLOT_COUNT)
        self.assertTrue(
            all(len(слот) == ftp_handlers.WRITE_CHUNK for слот in кольцо)
        )
        self.assertTrue(
            all(isinstance(слот, bytearray) for слот in кольцо),
            "слоты должны быть заранее выделенными буферами",
        )
        текст = (СКРИПТЫ / "ftp_handlers.py").read_text(encoding="utf-8")
        self.assertNotIn(
            "if _stor_slots is None",
            текст,
            "ленивое выделение кольца возвращает отказ на фрагментированной куче",
        )

    def test_ftp_импортируется_лениво(self) -> None:
        # Модуль сервера не должен компилироваться в RAM до запроса Z80.
        # Более того, ранний импорт в загрузочной части main.py УБИВАЕТ плату:
        # компиляция самого крупного модуля идёт дольше 8 c WDT без кормления, и
        # ESP уходит в вечный boot loop — READY больше не приходит.
        текст = (СКРИПТЫ / "main.py").read_text(encoding="utf-8")
        for строка in текст.splitlines():
            self.assertFalse(
                строка.startswith("import ftp_server"),
                "ftp_server обязан импортироваться внутри start_ftp",
            )
        обработчик = текст.split("def start_ftp", 1)[1].split("def ", 1)[0]
        self.assertIn("import ftp_server", обработчик)

    def test_updater_отделён_от_загрузки_и_ftp(self) -> None:
        """Порт 8267 поднимается только отдельной командой update.sna."""
        import ast

        main_text = (СКРИПТЫ / "main.py").read_text(encoding="utf-8")
        main_tree = ast.parse(main_text)
        top_imports = {
            alias.name
            for node in main_tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        self.assertNotIn("netupd", top_imports, "netupd нельзя импортировать при загрузке")

        ftp_body = main_text.split("def start_ftp", 1)[1].split("def ", 1)[0]
        for forbidden in ("netupd", "_release_updater", "_restore_updater"):
            self.assertNotIn(forbidden, ftp_body, "FTP-жизненный цикл трогает updater")

        # Сам подъём listener'а живёт в upd_cmds (диспетчер держать его в куче
        # постоянно не должен), но лениво импортироваться обязаны оба: и он,
        # и netupd внутри него.
        update_body = main_text.split("def start_updater", 1)[1].split("def ", 1)[0]
        self.assertIn("import upd_cmds", update_body, "updater обязан импортироваться лениво")
        self.assertIn("if ftp is not None", update_body, "режимы должны исключать друг друга")

        upd_text = (СКРИПТЫ / "upd_cmds.py").read_text(encoding="utf-8")
        upd_tree = ast.parse(upd_text)
        upd_top_imports = {
            alias.name
            for node in upd_tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        self.assertNotIn("netupd", upd_top_imports, "netupd нельзя импортировать при загрузке")
        self.assertIn("import netupd", upd_text, "updater обязан импортироваться лениво")
        self.assertIn("elif cmd == 0x08", main_text)
        self.assertIn("elif cmd == 0x09", main_text)

        boot_tree = ast.parse((СКРИПТЫ / "boot.py").read_text(encoding="utf-8"))
        boot_imports = {
            alias.name
            for node in ast.walk(boot_tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        self.assertNotIn("netupd", boot_imports)
        self.assertFalse(
            any(isinstance(node, ast.Call) for node in ast.walk(boot_tree)),
            "boot.py не должен запускать сеть или listener",
        )

    def test_прошивка_не_вызывает_bytes_partition(self) -> None:
        """MicroPython v1.28.0 не реализует bytes.partition()."""
        import ast

        for путь in sorted(СКРИПТЫ.glob("*.py")):
            дерево = ast.parse(путь.read_text(encoding="utf-8"))
            for узел in ast.walk(дерево):
                if not isinstance(узел, ast.Call):
                    continue
                функция = узел.func
                self.assertFalse(
                    isinstance(функция, ast.Attribute) and функция.attr == "partition",
                    f"{путь.name}:{узел.lineno}: partition() несовместим с MicroPython",
                )

    def test_модули_не_импортируют_main(self) -> None:
        """main.py запущен как __main__ — импортировать его нельзя.

        MicroPython создаст ВТОРОЙ модуль и заново скомпилирует весь файл.
        На ESP8266 это MemoryError ровно в момент вызова — например при
        подключении FTP-клиента, если такой импорт стоит в обработчике.
        Общие данные держим в link: он импортирован всеми и компилируется раз.
        """
        for путь in sorted(СКРИПТЫ.glob("*.py")):
            if путь.name == "main.py":
                continue
            for номер, строка in enumerate(
                путь.read_text(encoding="utf-8").splitlines(), 1
            ):
                код = строка.split("#", 1)[0].strip()
                self.assertFalse(
                    код == "import main" or код.startswith("from main "),
                    f"{путь.name}:{номер}: импорт main вызовет вторую компиляцию",
                )

    def test_этапы_главного_цикла_изолированы(self) -> None:
        """Сбой одного этапа не должен отменять остальные в той же итерации.

        Общий try на весь цикл означал, что ошибка разбора UART пропускала
        опрос FTP: сервер слушал порт, но клиента не обслуживал никогда.
        """
        строки = (СКРИПТЫ / "main.py").read_text(encoding="utf-8").splitlines()
        начало_цикла = next(
            i for i, s in enumerate(строки) if s.strip() == "while True:"
        )
        цикл = строки[начало_цикла:]
        for этап in ("link.poll(handle_z80_command)", "ftp.poll()"):
            место = next(i for i, s in enumerate(цикл) if этап in s)
            # try: должен стоять в двух строках перед вызовом.
            рядом = [s.strip() for s in цикл[max(0, место - 2):место]]
            self.assertIn("try:", рядом, f"{этап} не обёрнут собственным try")

    def test_метаданные_прошивки_только_ascii(self) -> None:
        """Кириллица разрешена только в комментариях MicroPython-исходников."""
        import io
        import tokenize

        for путь in sorted(СКРИПТЫ.glob("*.py")):
            текст = путь.read_text(encoding="utf-8")
            for токен in tokenize.generate_tokens(io.StringIO(текст).readline):
                if токен.type not in (tokenize.NAME, tokenize.STRING):
                    continue
                self.assertTrue(
                    токен.string.isascii(),
                    f"{путь.name}:{токен.start[0]}: неASCII-метаданные",
                )


if __name__ == "__main__":
    unittest.main()
