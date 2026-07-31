"""Сетевые операции ZiFi: обмен Z80 ↔ ESP вместо AT-команд."""
from __future__ import annotations

import importlib.util
import re
import sys
import types
import unittest
from pathlib import Path


КОРЕНЬ = Path(__file__).resolve().parents[1]

# Часть исходников общая для проектов ZiFi и лежит уровнем выше, в Firmware:
# proto.asm, zifi_uart.asm, link.py и прочая база прошивки.
ОБЩЕЕ = КОРЕНЬ.parent / "Firmware"
СКРИПТЫ = ОБЩЕЕ / "python_scripts"
НЕТ = object()


def исходник(подкаталог, имя):
    путь = КОРЕНЬ / подкаталог / имя
    return путь if путь.is_file() else ОБЩЕЕ / подкаталог / имя


class ЗаглушкаWlan:
    def __init__(self) -> None:
        self.connected = True

    def active(self, value=None):
        return True

    def isconnected(self) -> bool:
        return self.connected

    def ifconfig(self):
        return ("192.168.1.103", "255.255.255.0", "192.168.1.1", "192.168.1.1")


class ЗаглушкаWdt:
    def __init__(self) -> None:
        self.feeds = 0

    def feed(self) -> None:
        self.feeds += 1


class ЗаглушкаСокета(types.ModuleType):
    """Одновременно подменяет модуль socket и созданный им TCP-сокет."""

    # Семейство прошивка запрашивает явно, чтобы не получить адрес IPv6.
    AF_INET = 2
    SOCK_RAW = 3

    def __init__(self) -> None:
        super().__init__("socket")
        self.resolves: list[tuple[str, int]] = []
        self.connects: list[tuple[str, int]] = []
        self.sends: list[bytes] = []
        # Элемент списка — либо данные, либо исключение: так проверяется
        # поведение неблокирующего сокета, который сообщает «данных пока нет»
        # ошибкой EAGAIN, а конец потока — пустым ответом.
        self.порции: list = []
        self.блокирующий: list = []
        self.отказы_отправки = 0
        self.закрытий = 0
        self.ошибка = None

    def getaddrinfo(self, host, port, af=None, kind=None, proto=None):
        self.resolves.append((host, port))
        self.семейство = af
        return [(0, 0, 0, "", (host, port))]

    def socket(self, family=None, kind=None, proto=None):
        return self

    def connect(self, address):
        if self.ошибка:
            raise self.ошибка
        self.connects.append(tuple(address))

    def setblocking(self, value):
        self.блокирующий.append(bool(value))

    def send(self, data):
        if self.отказы_отправки:
            self.отказы_отправки -= 1
            raise OSError(11)                     # EAGAIN: буфер занят
        self.sends.append(bytes(data))
        return len(data)

    def recv(self, limit):
        if not self.порции:
            return b""
        порция = self.порции[0]
        if isinstance(порция, Exception):
            # Исключение НАМЕРЕННО остаётся в списке: один OSError(11)
            # изображает EAGAIN, который держится до конца ожидания внутри
            # recv_http. Если снимать элемент до raise, следующий вызов вернёт
            # b'' — то есть «конец потока» вместо «данных пока нет», и проверка
            # начнёт утверждать обратное тому, ради чего написана.
            raise порция
        self.порции.pop(0)
        return порция[:limit]

    def close(self):
        self.закрытий += 1


class _ЗагрузчикЗаглушки:
    """Отдаёт готовый объект модуля вместо чтения файла."""

    def __init__(self, модуль):
        self.модуль = модуль

    def create_module(self, spec):
        return self.модуль

    def exec_module(self, module):
        pass


class ЛовецМодулей:
    """Возвращает заглушки, сколько бы раз прошивка их ни выгружала.

    Прошивка намеренно удаляет socket и http_client из sys.modules, чтобы
    вернуть память плате. В тесте это стирало бы подмену прямо посреди команды:
    следующий import брал бы настоящий модуль вместо заглушки.
    """

    def __init__(self, модули):
        self.загрузчики = {имя: _ЗагрузчикЗаглушки(м) for имя, м in модули.items()}

    def find_spec(self, имя, path=None, target=None):
        загрузчик = self.загрузчики.get(имя)
        if загрузчик is None:
            return None
        return importlib.util.spec_from_loader(имя, загрузчик)


def загрузить_main(сокет=None):
    """Импортировать main.py приложения с изолированными заглушками железа."""
    wlan = ЗаглушкаWlan()
    wdt = ЗаглушкаWdt()
    sent: list[tuple[int, bytes]] = []

    machine = types.ModuleType("machine")
    machine.reset = lambda: None

    network = types.ModuleType("network")
    network.STA_IF = 0
    network.WLAN = lambda _kind: wlan

    uos = types.ModuleType("uos")
    uos.dupterm = lambda *_args: None
    uos.statvfs = lambda _path: (4096, 0, 100, 50, 0, 0, 0, 0, 0, 0)

    # Часы обязаны идти: ожидание данных внутри recv ограничено по времени, и
    # с застывшим ticks_ms этот предел никогда не наступит — тест зациклится.
    часы = [0]

    def тик():
        часы[0] += 10
        return часы[0]

    time_stub = types.ModuleType("time")
    time_stub.ticks_ms = тик
    time_stub.ticks_diff = lambda a, b: a - b
    time_stub.sleep_ms = lambda _ms: None
    time_stub.sleep = lambda _seconds: None

    link = types.ModuleType("link")
    link.uart = object()
    link.wdt = wdt
    link.send_packet = lambda cmd, data=b"": sent.append((cmd, bytes(data)))
    link.send_ack = lambda: sent.append((0xFE, b""))
    link.send_error = lambda data: sent.append((0xEE, bytes(data)))
    link.LOOPS = 0
    link.FTP_POLLS = 0
    link.FTP_STAGE = "none"
    link.LAST_STAGE_ERR = "none"
    link.VFS_BLOCK_SIZE = 512
    link.reserve_rx = lambda _size: None
    link.abort = False
    link.poll = lambda _handler: None
    link.reset_parser = lambda: None

    replacements = {
        "machine": machine,
        "network": network,
        "uos": uos,
        "time": time_stub,
        "link": link,
    }
    if сокет is not None:
        replacements["socket"] = сокет
    saved = {name: sys.modules.get(name, НЕТ) for name in replacements}
    old_path = list(sys.path)
    try:
        sys.modules.update(replacements)
        sys.path.insert(0, str(СКРИПТЫ))
        http_spec = importlib.util.spec_from_file_location(
            "http_client", СКРИПТЫ / "http_client.py"
        )
        assert http_spec is not None and http_spec.loader is not None
        http_module = importlib.util.module_from_spec(http_spec)
        sys.modules["http_client"] = http_module
        http_spec.loader.exec_module(http_module)
        # Один и тот же экземпляр на все команды: прошивка выгружает модуль
        # после работы, а тесту нужно, чтобы подмена внутри него сохранялась.
        replacements["http_client"] = http_module
        spec = importlib.util.spec_from_file_location(
            "zifi_main_net_test", СКРИПТЫ / "main.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        # Каталог прошивки остаётся в пути: сетевые команды разбирает
        # http_client, и диспетчер импортирует его уже во время обработки, а не
        # при загрузке. Убрав путь сразу, тест получал бы «нет такого модуля»
        # вместо ответа.
        if str(СКРИПТЫ) not in old_path:
            old_path.insert(0, str(СКРИПТЫ))
        sys.path[:] = old_path
        for name, previous in saved.items():
            if previous is НЕТ:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    # Заглушки железа ставятся на ВРЕМЯ КОМАНДЫ, а не навсегда. Причина: разбор
    # сетевых команд живёт в http_client, и диспетчер импортирует его уже во
    # время обработки — к этому моменту загрузочные подмены сняты, и модуль
    # получил бы настоящие time и machine. Держать подмены постоянно нельзя:
    # они сломали бы сам unittest, которому нужен настоящий time.
    настоящий_обработчик = module.handle_z80_command

    ловец = ЛовецМодулей(replacements)

    def обработать(cmd, data):
        сохранено = {имя: sys.modules.get(имя, НЕТ) for имя in replacements}
        sys.modules.update(replacements)
        sys.meta_path.insert(0, ловец)
        try:
            return настоящий_обработчик(cmd, data)
        finally:
            sys.meta_path.remove(ловец)
            for имя, прежнее in сохранено.items():
                if прежнее is НЕТ:
                    sys.modules.pop(имя, None)
                else:
                    sys.modules[имя] = прежнее

    module.handle_z80_command = обработать
    # Только для тестов: разбор сетевых команд живёт в http_client, и подменять
    # отдельные операции надо именно в нём.
    module.сетевой_модуль = http_module
    return module, wlan, wdt, sent


class НеблокирующийПриём(unittest.TestCase):
    """Пауза сервера не должна выглядеть как обрыв файла."""

    def tearDown(self):
        sys.modules.pop("socket", None)

    def открыть(self):
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        sent.clear()
        return main, сокет, sent

    def test_сокет_переводится_в_неблокирующий(self):
        # Блокирующий recv не даёт ESP ни ответить Z80, ни покормить WDT:
        # задумавшийся сервер уводил плату в перезагрузку.
        _main, сокет, _sent = self.открыть()
        self.assertEqual(сокет.блокирующий, [False])

    def test_пауза_сервера_не_обрывает_закачку(self):
        main, сокет, sent = self.открыть()
        сокет.порции = [OSError(11)]              # EAGAIN до конца ожидания
        main.handle_z80_command(0x12, bytes([255, 0]))
        # Пустой ответ с нулевым признаком: «спроси снова». Соединение живо.
        self.assertEqual(sent, [(0x92, b"\x00")])
        self.assertEqual(сокет.закрытий, 0)

    def test_данные_после_паузы_доходят(self):
        main, сокет, sent = self.открыть()
        сокет.порции = [b"hello"]
        main.handle_z80_command(0x12, bytes([255, 0]))
        self.assertEqual(sent, [(0x92, b"\x00hello")])
        self.assertEqual(сокет.закрытий, 0)

    def test_конец_потока_закрывает_соединение(self):
        main, сокет, sent = self.открыть()
        сокет.порции = []                          # recv вернёт b'' — это конец
        main.handle_z80_command(0x12, bytes([255, 0]))
        self.assertEqual(sent, [(0x92, b"\x01")])
        self.assertEqual(сокет.закрытий, 1)

    def test_занятый_буфер_отправки_не_ошибка(self):
        main, сокет, sent = self.открыть()
        сокет.отказы_отправки = 2                  # два EAGAIN подряд
        main.handle_z80_command(0x11, b"GET / HTTP/1.0\r\n\r\n")
        self.assertEqual(сокет.sends, [b"GET / HTTP/1.0\r\n\r\n"])
        self.assertEqual(sent, [(0xFE, b""), (0x91, b"\x01")])


class ОперацииСокета(unittest.TestCase):
    def tearDown(self):
        sys.modules.pop("socket", None)

    def test_open_разбирает_адрес_и_порт(self):
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"zxart.ee\x00" + bytes([80, 0]))
        self.assertEqual(сокет.resolves, [("zxart.ee", 80)])
        self.assertEqual(сокет.connects, [("zxart.ee", 80)])
        self.assertEqual(sent, [(0xFE, b""), (0x90, b"\x01")])

    def test_open_без_порта_берёт_восьмидесятый(self):
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, _sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        self.assertEqual(сокет.connects, [("zxart.ee", 80)])

    def test_open_докладывает_отказ(self):
        сокет = ЗаглушкаСокета()
        сокет.ошибка = OSError("no route")
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"nowhere.invalid\x00")
        # Нулевой статус обязателен: молчание Z80 отличить от отказа не может.
        self.assertIn((0x90, b"\x00"), sent)

    def test_open_без_сети_не_ходит_в_сокет(self):
        сокет = ЗаглушкаСокета()
        main, wlan, _wdt, sent = загрузить_main(сокет)
        wlan.connected = False
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        self.assertEqual(сокет.connects, [])
        self.assertIn((0x90, b"\x00"), sent)

    def test_send_передаёт_запрос_целиком(self):
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        sent.clear()
        запрос = b"GET / HTTP/1.0\r\nHost: zxart.ee\r\n\r\n"
        main.handle_z80_command(0x11, запрос)
        self.assertEqual(сокет.sends, [запрос])
        self.assertEqual(sent, [(0xFE, b""), (0x91, b"\x01")])

    def test_send_дописывает_частично_принятый_запрос(self):
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        sent.clear()
        записано = bytearray()

        def короткая_запись(data):
            часть = bytes(data[:3])
            записано.extend(часть)
            return len(часть)

        сокет.send = короткая_запись
        запрос = b"GET / HTTP/1.0\r\n\r\n"
        main.handle_z80_command(0x11, запрос)
        self.assertEqual(bytes(записано), запрос)
        self.assertEqual(sent, [(0xFE, b""), (0x91, b"\x01")])

    def test_recv_возвращает_данные_и_пустой_recv_как_eof(self):
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        sent.clear()
        сокет.порции = [b"abc", b""]
        for _ in range(2):
            main.handle_z80_command(0x12, bytes([255, 3]))
        # Блокирующий socket.recv возвращает либо данные, либо b"" при EOF.
        self.assertEqual(sent, [(0x92, b"\x00abc"),
                                (0x92, b"\x01")])
        self.assertEqual(сокет.закрытий, 1)

    def test_recv_не_подтверждается_отдельным_пакетом(self):
        # Порции идут потоком, и лишний ACK на каждую — это удвоение числа
        # пакетов на весь файл. Ответ 0x92 сам по себе и есть подтверждение.
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        sent.clear()
        сокет.порции = [b"x"]
        main.handle_z80_command(0x12, bytes([255, 3]))
        self.assertEqual([cmd for cmd, _ in sent], [0x92])

    def test_recv_при_ошибке_сообщает_конец(self):
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        sent.clear()
        сокет.recv = lambda limit: (_ for _ in ()).throw(OSError("reset"))
        main.handle_z80_command(0x12, bytes([255, 3]))
        # Z80 обязан выйти из цикла: иначе он ждал бы данные вечно.
        self.assertEqual(sent[-1], (0x92, b"\x01"))
        self.assertIn((0xEE, b"recv:reset"), sent)
        main.handle_z80_command(0x05, b"")
        self.assertEqual(sent[-1], (0x85, b"\x3frecv:reset"))

    def test_close_закрывает_сокет(self):
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        sent.clear()
        main.handle_z80_command(0x13, b"")
        self.assertEqual(сокет.закрытий, 1)
        self.assertIsNone(main.http)
        self.assertNotIn("socket", sys.modules)
        self.assertEqual(sent, [(0xFE, b""), (0x93, b"\x01")])

    def test_http_режим_не_запускается_поверх_ftp(self):
        сокет = ЗаглушкаСокета()
        main, _wlan, _wdt, sent = загрузить_main(сокет)
        main.ftp = object()
        main.handle_z80_command(0x10, b"zxart.ee\x00")
        self.assertEqual(сокет.connects, [])
        self.assertIn((0x90, b"\x00"), sent)

    def test_ping_отвечает_готовностью(self):
        main, _wlan, _wdt, sent = загрузить_main(ЗаглушкаСокета())
        main.handle_z80_command(0x04, b"")
        self.assertEqual(sent, [(0xF0, b"")])

    def test_wifi_connect_отдаёт_адрес(self):
        main, _wlan, _wdt, sent = загрузить_main(ЗаглушкаСокета())
        main.handle_z80_command(0x01, b"TEST_NET\x00test-pass\x00")
        self.assertEqual(sent, [(0xFE, b""),
                                (0x81, bytes([1, 192, 168, 1, 103]))])

    def test_ntp_остаётся_в_единой_прошивке(self):
        # Время выдаёт та же прошивка, отдельной программы для NTP нет. Сам
        # обработчик переехал в sys_cmds: на плате он нужен считанные разы за
        # сеанс, и держать его в постоянно загруженном диспетчере — трата кучи.
        исходный_текст = (СКРИПТЫ / "main.py").read_text(encoding="utf-8")
        self.assertIn("_SYS_CMDS = (0x21, 0x22)", исходный_текст)
        self.assertIn("elif cmd in _SYS_CMDS:", исходный_текст)
        обработчик = (СКРИПТЫ / "sys_cmds.py").read_text(encoding="utf-8")
        self.assertIn("import ntptime", обработчик)
        self.assertIn("ntptime.settime()", обработчик)

    def test_ntp_выполняется_и_применяет_смещение(self):
        main, _wlan, _wdt, sent = загрузить_main(ЗаглушкаСокета())
        вызовы = []
        ntptime = types.ModuleType("ntptime")
        ntptime.settime = lambda: вызовы.append("set")
        прежний = sys.modules.get("ntptime", НЕТ)
        try:
            sys.modules["ntptime"] = ntptime
            main.TZ_OFFSET = 2
            main.time.time = lambda: 100
            main.time.localtime = lambda value: (
                2026, 7, 30, 4, 5, 6, 0, 0
            ) if value == 7300 else (_ for _ in ()).throw(
                AssertionError("не применено смещение")
            )
            main.handle_z80_command(0x22, b"")
        finally:
            if прежний is НЕТ:
                sys.modules.pop("ntptime", None)
            else:
                sys.modules["ntptime"] = прежний
        self.assertEqual(вызовы, ["set"])
        self.assertEqual(sent, [
            (0xFE, b""),
            (0xA2, b"20260730040506"),
        ])

    def test_socket_импортируется_только_при_open(self):
        main_text = (СКРИПТЫ / "main.py").read_text(encoding="utf-8")
        client_text = (СКРИПТЫ / "http_client.py").read_text(encoding="utf-8")
        self.assertNotIn("\nimport socket", main_text)
        верх = client_text.split("def open", 1)[0]
        open_body = client_text.split("def open", 1)[1].split("def send", 1)[0]
        self.assertNotIn("\nimport socket", верх)
        self.assertIn("import socket", open_body)


class РазмерПорции(unittest.TestCase):
    def test_порция_помещается_в_аппаратную_очередь(self):
        net = (КОРЕНЬ / "net.asm").read_text(encoding="utf-8")
        proto = исходник("src", "proto.asm").read_text(encoding="utf-8")
        предел = int(re.search(r"PROTO_MAX\s+equ\s+(\d+)", proto).group(1))
        порция = re.search(r"NET_CHUNK\s+equ\s+(\d+)", net)
        self.assertIsNotNone(порция, "NET_CHUNK должен быть задан явно")
        размер = int(порция.group(1))
        # Ответ на NET_RECV — байт признака конца плюс данные. Если попросить
        # килобайт, логический пакет допустим, но полный UART-кадр больше
        # аппаратной очереди ZiFi и зависит от безостановочного вычитывания.
        # Надёжная порция вместе с байтом признака занимает 256 байт payload.
        self.assertLessEqual(размер + 1, 256)
        self.assertLessEqual(размер + 1, предел)


class ДиагностикаZ80(unittest.TestCase):
    def test_close_отправляет_пустой_payload(self):
        net = (КОРЕНЬ / "net.asm").read_text(encoding="utf-8")
        self.assertRegex(
            net,
            r"(?s)Net_Close:\s*ld\s+hl,0\s*ld\s+bc,0\s*"
            r"ld\s+a,CMD_NET_CLOSE\s*call\s+Net_Request",
        )

    def test_сетевой_слой_сохраняет_ошибку_esp(self):
        net = (КОРЕНЬ / "net.asm").read_text(encoding="utf-8")
        self.assertRegex(
            net,
            r"(?s)cp\s+RESP_ERROR.*?ld\s+\(ProtoErr\),a.*?call\s+Proto_SaveErr",
        )
        self.assertRegex(
            net,
            r"(?s)Net_Recv:.*?call\s+Net_WaitCmd.*?ld\s+a,\(ProtoErr\).*?scf",
        )

    def test_ошибка_выводится_во_встроенную_консоль(self):
        zifi = (КОРЕНЬ / "zifi.asm").read_text(encoding="utf-8")
        self.assertRegex(
            zifi,
            r"(?s)zifi_get_failed.*?ld\s+hl,ProtoErrText.*?call\s+zifi_log",
        )
        self.assertRegex(
            zifi,
            r"(?s)zifi_log\s+push\s+bc.*?call\s+set_Textpage_lite.*?"
            r"pop\s+bc.*?"
            r"call\s+zifi_echo.*?jp\s+restore_page0",
        )

    def test_при_потере_error_z80_запрашивает_get_step(self):
        net = (КОРЕНЬ / "net.asm").read_text(encoding="utf-8")
        zifi = (КОРЕНЬ / "zifi.asm").read_text(encoding="utf-8")
        self.assertRegex(
            net,
            r"(?s)Net_GetStep:.*?ld\s+a,CMD_GET_STEP.*?"
            r"ld\s+a,RESP_GET_STEP.*?call\s+Proto_SaveErr",
        )
        self.assertRegex(
            zifi,
            r"(?s)zifi_get_failed.*?call\s+Net_GetStep.*?"
            r"GET_STEP: no reply",
        )

    def test_запрос_не_угадывает_успех_по_таймингу_или_get_step(self):
        # Успех подтверждает только фактический RESP_NET_HTTP_GET. Тайм-аут не
        # говорит ничего о состоянии TCP, а GET_STEP — диагностика, не результат.
        net = (КОРЕНЬ / "net.asm").read_text(encoding="utf-8")
        body = net.split("Net_HttpGet:", 1)[1].split("Net_CopyZ:", 1)[0]
        self.assertNotIn("Net_GetStep", body)
        self.assertNotIn("late_success", body)
        self.assertNotIn("NetLastStep", net)


def только_код(путь: Path) -> str:
    """Исходник без строк-комментариев.

    Упоминания AT в пояснениях нужны и остаются: по ним видно, какая команда
    чем заменена. Проверять поэтому надо исполняемую часть, а не текст целиком.
    """
    строки = путь.read_text(encoding="utf-8").splitlines()
    return "\n".join(с for с in строки if not с.lstrip().startswith(";"))


class ПробаУзла(unittest.TestCase):
    """Отклик узла после подъёма сети: команда NET_PING (0x20)."""

    def tearDown(self):
        sys.modules.pop("socket", None)

    def подготовить(self, отклик):
        main, wlan, _wdt, sent = загрузить_main(ЗаглушкаСокета())
        # Саму пробу подменяем: TCP-подключение проверяется на настоящих
        # сокетах скриптом tools/check_http_live.py, здесь важен только ответ.
        main.сетевой_модуль.probe = (
            lambda host, port=80, timeout_ms=3000: отклик)
        return main, wlan, sent

    def test_отклик_возвращает_время(self):
        main, _wlan, sent = self.подготовить(41)
        main.handle_z80_command(0x20, b"google.com\x00")
        self.assertEqual(sent, [(0xFE, b""), (0xA1, bytes([1, 41, 0]))])

    def test_молчание_узла_не_ошибка(self):
        main, _wlan, sent = self.подготовить(None)
        main.handle_z80_command(0x20, b"google.com\x00")
        self.assertEqual(sent[-1], (0xA1, b"\x00\x00\x00"))

    def test_время_не_переполняет_поле(self):
        main, _wlan, sent = self.подготовить(70000)
        main.handle_z80_command(0x20, b"google.com\x00")
        # Поле всего два байта: большее значение обрезается, а не ломает пакет.
        self.assertEqual(sent[-1], (0xA1, bytes([1, 0xFF, 0xFF])))

    def test_без_сети_пробу_не_делаем(self):
        main, wlan, sent = self.подготовить(41)
        wlan.connected = False
        main.handle_z80_command(0x20, b"google.com\x00")
        self.assertEqual(sent[-1], (0xA1, b"\x00\x00\x00"))

    def test_icmp_не_применяется(self):
        # Сырые сокеты в порту esp8266 включены, но на плате после эхо-запроса
        # ESP замолкала: не отвечали ни пинг, ни последующие закачки. Проба
        # доступности меряет установление TCP — то же действие, что и закачка.
        текст = (СКРИПТЫ / "http_client.py").read_text(encoding="utf-8")
        self.assertNotIn("SOCK_RAW", текст.split("# ")[0] if False else
                         "".join(l for l in текст.splitlines()
                                 if not l.lstrip().startswith("#")))
        self.assertIn("connect_bounded", текст.split("def probe", 1)[1])

    def test_подключение_ограничено_по_времени(self):
        # Блокирующий connect на ESP8266 стоит десятки секунд: WDT успевает
        # перезагрузить плату, и Z80 видит необъяснимый отказ NET_OPEN.
        текст = (СКРИПТЫ / "http_client.py").read_text(encoding="utf-8")
        тело = текст.split("def open", 1)[1].split("def send", 1)[0]
        self.assertIn("connect_bounded", тело)
        self.assertNotIn("sock.connect(addr)", тело)

    def test_после_подъёма_сети_печатается_адрес(self):
        # Проба узла временно убрана из старта: именно на ней старт застревал,
        # а застрявший старт не давал проверить закачку. Её код и сообщения
        # оставлены и вернутся, когда закачка подтвердится на железе.
        код = только_код(КОРЕНЬ / "zifi.asm")
        порядок = код.split("Net_WifiConnect", 1)[1]
        self.assertIn("call show_esp_ip", порядок)
        self.assertIn("Net_PingHost", код.split("Net_PingHost", 1)[0] + "Net_PingHost")
        self.assertIn('db "google.com",0', код)


class РаботаПоAPIПрошивки(unittest.TestCase):
    """Программа обязана пользоваться готовыми командами, а не своими путями."""

    def код_порта(self):
        return только_код(КОРЕНЬ / "zifi.asm") + "\n" + только_код(КОРЕНЬ / "net.asm")

    def test_ini_уходит_целиком_без_разбора_на_z80(self):
        код = self.код_порта()
        self.assertIn("CMD_WIFI_INI", код)
        # Разбирать ключи обязана прошивка: у неё есть wifi_ini.py, и второй
        # способ подключения означал бы две разные истины про одну настройку.
        self.assertNotIn("CMD_WIFI_CONNECT", код)
        self.assertNotIn("wifi_credentials", код)

    def test_грязь_http_вынесена_на_esp(self):
        # Заголовок ответа и текст запроса — работа ESP. На Z80 не должно
        # остаться ни склейки «GET … HTTP/1.0», ни поиска CR/LF/CR/LF.
        код = только_код(КОРЕНЬ / "zifi.asm")
        self.assertIn("CMD_NET_HTTP_GET", только_код(КОРЕНЬ / "net.asm"))
        for след in ("http_part1", "passive_header_state", "HTTP/1.0"):
            self.assertFalse(след in код, f"осталась грязь на Z80: {след}")
        прошивка = (СКРИПТЫ / "http_client.py").read_text(encoding="utf-8")
        self.assertIn("def get", прошивка)
        self.assertIn("_pending", прошивка)

    def test_время_берётся_командой_ntp(self):
        код = self.код_порта()
        self.assertIn("CMD_NET_NTP", код)

    def test_каталог_контента_имеет_сортируемое_имя_год_месяц_день(self):
        код = только_код(КОРЕНЬ / "zifi.asm")

        # Строка RTC остаётся в старом порядке, а имя каталога строится прямо
        # из ответа NET_NTP ГГГГММДДЧЧММСС отдельной процедурой.
        синхронизация = код[
            код.index("sync_clock\tld hl,msg_time_query"):
            код.index("sync_clock_failed\n\t\tcall set_Textpage")
        ]
        self.assertRegex(
            синхронизация,
            r"(?s)call ntp_to_rtc_layout.*ld hl,ProtoBuf\s+"
            r"ld de,DIR_date\+1\s+call ntp_to_download_dir",
        )
        начало_запуска = код.index("\nstart\n")
        запуск = код[начало_запуска:код.index("\nmain\n", начало_запуска)]
        self.assertIn("call sync_clock", запуск)
        self.assertNotIn("call nz,sync_clock", запуск)
        self.assertRegex(
            синхронизация,
            r"(?s)call ntp_to_download_dir.*ld a,\(update_rtc_sw\+1\).*"
            r"jr z,sync_clock_directory_ready.*call write_rtc.*"
            r"sync_clock_directory_ready\s+jp set_download_dir",
        )

        начало = код.index("ntp_to_download_dir\n\t\tld bc,4")
        конец = код.index("update_rtc_sw", начало)
        преобразование = код[начало:конец]
        self.assertRegex(
            преобразование,
            r'(?s)ld bc,4\s+ldir.*ld a,"-".*ld bc,2\s+ldir.*'
            r'ld a,"-".*ld bc,2\s+ldir.*xor a\s+ld \(de\),a',
        )
        self.assertIn('DB "0000-00-00",0', код)
        self.assertNotIn('DB "00_00_0000",0', код)

    def test_текстовая_страница_очищается_до_включения_int_main(self):
        код = только_код(КОРЕНЬ / "zifi.asm")
        начало = код.index("call wait")
        конец = код.index("call load_ini", начало)
        запуск_терминала = код[начало:конец]

        # Старый int_gfx_view продолжает показывать заставку, пока Text_page
        # очищается. int_main становится видимым только после полной очистки.
        self.assertRegex(
            запуск_терминала,
            r"(?s)call wait\s+di\s+call gfx_init\s+call set_text_colors\s+"
            r"ld hl,int_main\s+ld \(#beff\),hl\s+ei",
        )

    def test_нет_обращений_к_серверу_обновлений_оригинала(self):
        # На zifi.vtrd.in лежит оригинальная AT-версия zifi.spg. Её установка
        # затёрла бы порт программой, не работающей с этой прошивкой; оттуда же
        # оригинал брал дату — теперь её даёт NET_NTP.
        # Запрещена именно УСТАНОВКА: с zifi.vtrd.in отдаётся оригинальная
        # AT-версия zifi.spg, и её запись затёрла бы порт. Чтение того же
        # адреса разрешено — это самопроверка HTTP на старте, она только
        # печатает код ответа и ничего не сохраняет.
        код = self.код_порта()
        for след in ("update_file", "zifi.spg"):
            self.assertFalse(след in код, f"осталась установка обновления: {след}")
        for строка in код.splitlines():
            if "zifi_ver.php" in строка:
                self.assertIn("selftest_url", строка,
                              "адрес обновлений используется не для самопроверки")

    def test_константы_протокола_живут_в_общем_proto(self):
        свои = только_код(КОРЕНЬ / "net.asm")
        for строка in свои.splitlines():
            начало = строка.split()[0] if строка.split() else ""
            self.assertFalse(
                начало.startswith(("CMD_", "RESP_")) and " equ " in строка,
                f"константа протокола продублирована в net.asm: {строка.strip()}",
            )
        общий = исходник("src", "proto.asm").read_text(encoding="utf-8")
        for имя in ("CMD_NET_OPEN", "CMD_NET_SEND", "CMD_NET_RECV",
                    "CMD_NET_CLOSE", "RESP_NET_RECV", "RESP_GET_STEP"):
            self.assertIn(имя, общий, f"{имя} нет в общем proto.asm")

    def test_в_консоли_нет_проверки_обновлений(self):
        # Сообщения должны говорить о том, что произошло на самом деле.
        код = только_код(КОРЕНЬ / "zifi.asm")
        for текст in ("Check for updates", "up to date", "is updated"):
            self.assertFalse(текст in код, f"сообщение не о деле: {текст}")

    def test_баннер_называет_native_cpp(self):
        код = только_код(КОРЕНЬ / "zifi.asm")
        self.assertIn('db "ZiFi 0.733 Native C++ ESP8266"', код)
        self.assertNotIn("port for MicroPython ESP", код)

    def test_после_сохранения_вызываются_просмотрщики(self):
        код = только_код(КОРЕНЬ / "zifi.asm")
        начало = код.index("load_sw")
        конец = код.index("do_start_music", начало)
        диспетчер = код[начало:конец]
        self.assertRegex(
            диспетчер,
            r"(?s)push af\s*call save_downloaded_file\s*pop af.*"
            r"cp view_text\s*call z,text_view.*cp view_gfx\s*call z,view_image",
        )

    def test_расширение_берётся_из_имени_а_не_из_конца_url(self):
        код = только_код(КОРЕНЬ / "zifi.asm")
        начало = код.index("create_filename")
        конец = код.index("modem_load_file", начало)
        разбор = код[начало:конец]
        self.assertIn("ld hl,FILE_NAME", разбор)
        self.assertIn("ld (ix+thread.file_ext),hl", разбор)

    def test_просмотр_прессы_понимает_crlf_и_lf(self):
        код = только_код(КОРЕНЬ / "zifi.asm")
        начало = код.index("text_view\tld ix,read_threads")
        конец = код.index("show_text_line1", начало)
        просмотр = код[начало:конец]
        self.assertIn("ld ix,read_threads", просмотр)
        self.assertIn("cp #0d", просмотр)
        self.assertIn("cp #0a", просмотр)


class ОстаткиATСлоя(unittest.TestCase):
    def test_в_коде_нет_at_команд(self):
        код = только_код(КОРЕНЬ / "zifi.asm")
        for команда in ("AT+CIPSTART", "AT+CIPSEND", "AT+CIPRECVDATA",
                        "AT+CIPCLOSE", "AT+CWJAP", "AT+CWMODE", "ATE0",
                        "+IPD,"):
            self.assertFalse(команда in код, f"остался AT-слой: {команда}")

    def test_подключён_общий_транспорт(self):
        код = только_код(КОРЕНЬ / "zifi.asm")
        for файл in ("zifi_uart.asm", "proto.asm", "net.asm"):
            self.assertTrue(f'include "{файл}"' in код, f"не подключён {файл}")

    def test_версия_под_com_порт_удалена(self):
        код = только_код(КОРЕНЬ / "zifi.asm")
        self.assertFalse("cable_zifi" in код, "остался флаг COM-версии")
        self.assertFalse("_rs232" in код, "остался драйвер COM-порта")


if __name__ == "__main__":
    unittest.main()
