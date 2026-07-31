"""Регрессии сетевого обнаружения updater на ПК."""
from __future__ import annotations

import ast
import base64
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock


КОРЕНЬ = Path(__file__).resolve().parents[1]


def прочитать_встроенный_словарь(имя):
    дерево = ast.parse((КОРЕНЬ / "esp_tool.py").read_text(encoding="utf-8"))
    for узел in дерево.body:
        if (
            isinstance(узел, ast.Assign)
            and len(узел.targets) == 1
            and isinstance(узел.targets[0], ast.Name)
            and узел.targets[0].id == имя
        ):
            return ast.literal_eval(узел.value)
    raise AssertionError(f"В esp_tool.py не найден словарь {имя}")


def загрузить_инструмент():
    serial = types.ModuleType("serial")
    serial.Serial = object
    serial_tools = types.ModuleType("serial.tools")
    list_ports = types.ModuleType("serial.tools.list_ports")
    list_ports.comports = lambda: []
    serial.tools = serial_tools
    serial_tools.list_ports = list_ports
    spec = importlib.util.spec_from_file_location(
        "esp_tool_network_test",
        КОРЕНЬ / "tools" / "esp_tool_base.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(
        sys.modules,
        {
            "serial": serial,
            "serial.tools": serial_tools,
            "serial.tools.list_ports": list_ports,
        },
    ):
        spec.loader.exec_module(module)
    return module


def загрузить_инструмент_без_pyserial():
    spec = importlib.util.spec_from_file_location(
        "esp_tool_network_without_serial_test",
        КОРЕНЬ / "tools" / "esp_tool_base.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(
        sys.modules,
        {
            "serial": None,
            "serial.tools": None,
            "serial.tools.list_ports": None,
        },
    ):
        spec.loader.exec_module(module)
    return module


class FakeSocket:
    def __init__(self, reply=b"OK\n") -> None:
        self.reply = reply
        self.sent = []
        self.target = None
        self.timeout = None
        self.closed = False

    def settimeout(self, value) -> None:
        self.timeout = value

    def connect(self, target) -> None:
        self.target = target

    def sendall(self, data) -> None:
        self.sent.append(bytes(data))

    def recv(self, _size):
        reply, self.reply = self.reply, b""
        return reply

    def close(self) -> None:
        self.closed = True


class ТестыСетевогоПоиска(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tool = загрузить_инструмент()

    def test_probe_требует_ping_ok(self) -> None:
        sock = FakeSocket()
        socket_module = types.ModuleType("socket")
        socket_module.socket = lambda: sock
        with mock.patch.dict(sys.modules, {"socket": socket_module}):
            self.assertTrue(self.tool._probe_updater("192.168.1.102"))
        self.assertEqual(sock.target, ("192.168.1.102", 8267))
        self.assertEqual(sock.sent, [b"PING\n"])
        self.assertTrue(sock.closed)

    def test_сетевой_режим_не_требует_pyserial(self) -> None:
        tool = загрузить_инструмент_без_pyserial()
        self.assertIsNone(tool.serial)
        self.assertIsNone(tool.list_ports)

    def test_открытого_чужого_порта_недостаточно(self) -> None:
        sock = FakeSocket(b"HELLO\n")
        socket_module = types.ModuleType("socket")
        socket_module.socket = lambda: sock
        with mock.patch.dict(sys.modules, {"socket": socket_module}):
            self.assertFalse(self.tool._probe_updater("192.168.1.55"))

    def test_auto_повторяет_поиск_после_первого_промаха(self) -> None:
        with mock.patch.object(
            self.tool,
            "_scan_subnet_once",
            side_effect=["", "192.168.1.102"],
        ) as scan, mock.patch.object(self.tool.time, "sleep"):
            found = self.tool.найти_esp("192.168.1")
        self.assertEqual(found, "192.168.1.102")
        self.assertEqual(scan.call_count, 2)

    def test_bundle_содержит_стабильный_loader_и_txn2_слот(self) -> None:
        loader = прочитать_встроенный_словарь("ЗАГРУЗЧИК")
        files = прочитать_встроенный_словарь("ФАЙЛЫ")

        self.assertEqual(set(loader), {"boot.py", "main.py"})
        self.assertIn("txn_store.mpy", files)
        self.assertIn("app.mpy", files)
        self.assertNotIn("main.py", files)

    def test_legacy_updater_обновляет_главный_цикл(self) -> None:
        source = (КОРЕНЬ / "tools" / "esp_tool_base.py").read_text(
            encoding="utf-8"
        )
        block = source.split("legacy_names = (", 1)[1].split(")", 1)[0]
        self.assertIn('"app.mpy"', block)


if __name__ == "__main__":
    unittest.main()
