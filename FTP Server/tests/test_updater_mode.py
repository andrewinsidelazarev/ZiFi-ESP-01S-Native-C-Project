"""Регрессии отдельного режима update.sna на прошивке ESP8266."""
from __future__ import annotations

import contextlib
import importlib.util
import sys
import types
import unittest
from pathlib import Path


КОРЕНЬ = Path(__file__).resolve().parents[1]

# Часть исходников общая для проектов ZiFi и лежит уровнем выше, в Firmware:
# proto.asm, zifi_uart.asm, link.py и прочая база прошивки. Ищем файл сначала
# в проекте, затем в общей части — так тест не зависит от того, где он лежит.
ОБЩЕЕ = КОРЕНЬ.parent / "Firmware"


def исходник(подкаталог, имя):
    путь = КОРЕНЬ / подкаталог / имя
    return путь if путь.is_file() else ОБЩЕЕ / подкаталог / имя


def все_исходники(подкаталог, маска):
    свои = sorted((КОРЕНЬ / подкаталог).glob(маска))
    общие = sorted((ОБЩЕЕ / подкаталог).glob(маска))
    return свои + общие


СКРИПТЫ = ОБЩЕЕ / "python_scripts"
НЕТ = object()


class ЗаглушкаWlan:
    def __init__(self) -> None:
        self.connected = True
        self.active_calls: list[bool] = []
        self.config = ("192.168.1.103", "255.255.255.0",
                       "192.168.1.1", "192.168.1.1")

    def active(self, value=None):
        if value is not None:
            self.active_calls.append(bool(value))
        return True

    def isconnected(self) -> bool:
        return self.connected

    def ifconfig(self):
        return self.config


class ЗаглушкаWdt:
    def __init__(self) -> None:
        self.feeds = 0

    def feed(self) -> None:
        self.feeds += 1


def загрузить_main():
    """Импортировать firmware main.py с изолированными заглушками железа."""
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

    time_stub = types.ModuleType("time")
    time_stub.ticks_ms = lambda: 0
    time_stub.ticks_diff = lambda a, b: a - b
    time_stub.sleep_ms = lambda _ms: None
    time_stub.sleep = lambda _seconds: None

    link = types.ModuleType("link")
    link.uart = object()
    link.wdt = wdt
    link.send_packet = lambda cmd, data=b"": sent.append((cmd, bytes(data)))
    link.send_ack = lambda: sent.append((0xFE, b""))
    link.send_error = lambda data: sent.append((0xEE, bytes(data)))
    link.FTP_STAGE = "none"
    link.LOOPS = 0
    link.FTP_POLLS = 0
    link.LAST_STAGE_ERR = "none"
    link.abort = False
    link.poll = lambda _handler: None
    link.reset_parser = lambda: None
    link.VFS_BLOCK_SIZE = 512
    link.reserve_rx = lambda _size: None

    replacements = {
        "machine": machine,
        "network": network,
        "uos": uos,
        "time": time_stub,
        "link": link,
    }
    saved = {name: sys.modules.get(name, НЕТ) for name in replacements}
    old_path = list(sys.path)
    try:
        sys.modules.update(replacements)
        sys.path.insert(0, str(СКРИПТЫ))
        spec = importlib.util.spec_from_file_location(
            "firmware_main_update_test", СКРИПТЫ / "main.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = old_path
        for name, previous in saved.items():
            if previous is НЕТ:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    # Заглушки нужны ещё раз — позже, при ленивом импорте внутри обработчика.
    # Держать их установленными всё время нельзя: другие тесты в этом же
    # процессе работают с настоящими socket и time.
    module._заглушки_для_тестов = replacements
    return module, wlan, wdt, sent


@contextlib.contextmanager
def среда_прошивки(main):
    """Вернуть заглушки железа и путь к скриптам на время вызова.

    Загрузчик снимает их сразу после импорта main.py, а сетевое обновление
    импортирует upd_cmds уже во время работы: без этого ленивый import не нашёл
    бы ни самого модуля, ни заглушек network и link.
    """
    замены = main._заглушки_для_тестов
    было = {имя: sys.modules.get(имя, НЕТ) for имя in замены}
    старый_путь = list(sys.path)
    sys.modules.update(замены)
    sys.path.insert(0, str(СКРИПТЫ))
    try:
        yield
    finally:
        sys.path[:] = старый_путь
        for имя, прежнее in было.items():
            if прежнее is НЕТ:
                sys.modules.pop(имя, None)
            else:
                sys.modules[имя] = прежнее
        sys.modules.pop("upd_cmds", None)


def загрузить_netupd():
    """Импортировать netupd.py без зависимости от сокетов тестового процесса."""
    socket_stub = types.ModuleType("socket")
    txn_store = types.ModuleType("txn_store")

    class FakeTransaction:
        def __init__(
            self,
            active_slot="A",
            generation=0,
            next_generation=1,
            feed=None,
        ):
            self.active_slot = active_slot
            self.generation = generation
            self.next_generation = next_generation
            self.feed = feed

        def abort(self):
            pass

    txn_store.Transaction = FakeTransaction
    txn_store.remove = lambda _path: None
    replacements = {"socket": socket_stub, "txn_store": txn_store}
    saved = {name: sys.modules.get(name, НЕТ) for name in replacements}
    try:
        sys.modules.update(replacements)
        spec = importlib.util.spec_from_file_location(
            "firmware_netupd_test", исходник("python_scripts", "netupd.py")
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, previous in saved.items():
            if previous is НЕТ:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return module


class ТестыРежимаUpdater(unittest.TestCase):
    def test_main_не_завершается_после_непредвиденной_ошибки(self) -> None:
        main, _wlan, _wdt, _sent = загрузить_main()

        class FlakyWdt:
            def __init__(self) -> None:
                self.calls = 0

            def feed(self) -> None:
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("feed failed")
                main.link.abort = True

        flaky = FlakyWdt()
        main.wdt = flaky
        main.main()

        self.assertGreaterEqual(flaky.calls, 2)
        self.assertEqual(
            main.link.LAST_STAGE_ERR,
            "main:RuntimeError:feed failed",
        )

    def test_stop_ftp_выгружает_оба_модуля_перед_updater(self) -> None:
        main, _wlan, _wdt, _sent = загрузить_main()
        stopped = []

        class FakeFtp:
            def stop(self) -> None:
                stopped.append(True)

        replacements = {
            "ftp_server": types.ModuleType("ftp_server"),
            "ftp_handlers": types.ModuleType("ftp_handlers"),
        }
        saved = {name: sys.modules.get(name, НЕТ) for name in replacements}
        try:
            sys.modules.update(replacements)
            main.ftp = FakeFtp()
            main.stop_ftp()

            self.assertEqual(stopped, [True])
            self.assertIsNone(main.ftp)
            self.assertNotIn("ftp_server", sys.modules)
            self.assertNotIn("ftp_handlers", sys.modules)
        finally:
            for name, previous in saved.items():
                if previous is НЕТ:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = previous

    def test_start_updater_лениво_создаёт_listener_и_передаёт_feed(self) -> None:
        main, wlan, wdt, _sent = загрузить_main()
        created = []

        class FakeUpdater:
            def __init__(self, port=8267, feed=None, **firmware_state) -> None:
                self.port = port
                self.feed = feed
                self.firmware_state = firmware_state
                self.started = False
                self.stopped = False
                created.append(self)

            def start(self) -> None:
                self.started = True

            def stop(self) -> None:
                self.stopped = True

        netupd = types.ModuleType("netupd")
        netupd.Updater = FakeUpdater
        old = sys.modules.get("netupd", НЕТ)
        try:
            sys.modules["netupd"] = netupd
            with среда_прошивки(main):
                ip, port = main.start_updater()
            self.assertEqual((ip, port), ("192.168.1.103", 8267))
            self.assertEqual(len(created), 1)
            self.assertTrue(created[0].started)
            self.assertIs(created[0].feed.__self__, wdt)
            self.assertEqual(
                created[0].firmware_state,
                {
                    "active_slot": main.FW_SLOT,
                    "generation": main.FW_GENERATION,
                    "next_generation": main.FW_NEXT_GENERATION,
                },
            )
            self.assertIs(main.updater, created[0])
            self.assertEqual(wlan.active_calls, [True])

            main.stop_updater()
            self.assertTrue(created[0].stopped)
            self.assertIsNone(main.updater)
            self.assertNotIn("netupd", sys.modules)
        finally:
            if old is НЕТ:
                sys.modules.pop("netupd", None)
            else:
                sys.modules["netupd"] = old

    def test_ftp_и_updater_взаимно_исключаются(self) -> None:
        main, _wlan, _wdt, _sent = загрузить_main()
        main.ftp = object()
        with self.assertRaisesRegex(Exception, "ftp active"):
            main.start_updater()

        main.ftp = None
        main.updater = object()
        with self.assertRaisesRegex(Exception, "update active"):
            main.start_ftp(b"")

    def test_неудачный_ftp_start_выгружает_частичные_модули(self) -> None:
        main, _wlan, _wdt, _sent = загрузить_main()

        # Подъём живёт в самом ftp_server (он и так загружается в этот момент),
        # поэтому отказ изображаем его handle_start.
        def broken_start(_data):
            main.link.FTP_STAGE = "object"
            raise MemoryError()

        ftp_server = types.ModuleType("ftp_server")
        ftp_server.handle_start = broken_start
        ftp_handlers = types.ModuleType("ftp_handlers")
        old_server = sys.modules.get("ftp_server", НЕТ)
        old_handlers = sys.modules.get("ftp_handlers", НЕТ)
        try:
            sys.modules["ftp_server"] = ftp_server
            sys.modules["ftp_handlers"] = ftp_handlers
            with self.assertRaises(MemoryError):
                main.start_ftp(b"")
            self.assertIsNone(main.ftp)
            self.assertNotIn("ftp_server", sys.modules)
            self.assertNotIn("ftp_handlers", sys.modules)
            self.assertEqual(main.link.FTP_STAGE, "object")
        finally:
            for name, previous in (
                ("ftp_server", old_server),
                ("ftp_handlers", old_handlers),
            ):
                if previous is НЕТ:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = previous

    def test_ftp_start_memoryerror_всегда_возвращает_status_0(self) -> None:
        main, _wlan, _wdt, sent = загрузить_main()
        main.start_ftp = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            MemoryError()
        )

        main.handle_z80_command(0x06, b"\x15\x00")

        self.assertEqual(sent[0], (0xFE, b""))
        self.assertEqual(sent[-1], (0x86, b"\x00\x00\x00"))

    def test_неудачный_start_выгружает_netupd(self) -> None:
        main, _wlan, _wdt, _sent = загрузить_main()
        instances = []

        class BrokenUpdater:
            def __init__(self, port=8267, feed=None, **_firmware_state) -> None:
                self.port = port
                self.stopped = False
                instances.append(self)

            def start(self) -> None:
                raise OSError("bind failed")

            def stop(self) -> None:
                self.stopped = True

        netupd = types.ModuleType("netupd")
        netupd.Updater = BrokenUpdater
        old = sys.modules.get("netupd", НЕТ)
        try:
            sys.modules["netupd"] = netupd
            with среда_прошивки(main), self.assertRaisesRegex(OSError, "bind failed"):
                main.start_updater()
            self.assertIsNone(main.updater)
            self.assertTrue(instances[0].stopped)
            self.assertNotIn("netupd", sys.modules)
        finally:
            if old is НЕТ:
                sys.modules.pop("netupd", None)
            else:
                sys.modules["netupd"] = old

    def test_update_start_возвращает_ip_и_порт_в_пакете_088(self) -> None:
        main, _wlan, _wdt, _sent = загрузить_main()
        events = []
        main.send_ack = lambda: events.append(("ack", b""))
        main.send_packet = lambda cmd, data=b"": events.append((cmd, bytes(data)))
        main.start_updater = lambda: ("192.168.1.103", 8267)

        main.handle_z80_command(0x08, b"")

        self.assertEqual(events[0], ("ack", b""))
        self.assertEqual(
            events[1],
            (0x88, b"\x01\xc0\xa8\x01\x67\x4b\x20"),
        )

    def test_update_stop_имеет_отдельную_команду(self) -> None:
        main, _wlan, _wdt, _sent = загрузить_main()
        events = []
        stopped = []
        main.send_ack = lambda: events.append(("ack", b""))
        main.send_packet = lambda cmd, data=b"": events.append((cmd, bytes(data)))
        main.stop_updater = lambda: stopped.append(True)

        main.handle_z80_command(0x09, b"")

        self.assertEqual(stopped, [True])
        self.assertEqual(events, [("ack", b""), (0x89, b"\x01")])

    def test_netupd_кормит_wdt_во_время_сессии(self) -> None:
        netupd = загрузить_netupd()
        feeds = []

        class Client:
            def __init__(self) -> None:
                self.parts = [b"PING\n", b""]
                self.output = bytearray()

            def read(self, _size):
                return self.parts.pop(0)

            def send(self, data) -> int:
                self.output.extend(data)
                return len(data)

        client = Client()
        updater = netupd.Updater(feed=lambda: feeds.append(True))
        updater._session(client)

        self.assertEqual(bytes(client.output), b"OK TXN2 A 0\n")
        self.assertGreaterEqual(len(feeds), 2)


if __name__ == "__main__":
    unittest.main()
