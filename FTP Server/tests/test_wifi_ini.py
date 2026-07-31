"""Тесты разбора zifi.ini на стороне ESP (python_scripts/wifi_ini.py).

Z80 больше не разбирает INI сам: он читает файл с SD и передаёт его целиком
командой WIFI_INI (0x03). Разбор выполняет MicroPython. Кроме Wi-Fi в файле
могут быть параметры других подсистем (никнейм и пароль мессенджера и т.п.):
парсер складывает ВСЕ пары ключ:значение в словарь, сколько бы их ни было.

main.py импортируется с заглушками железа: настоящие machine/network/uos
существуют только на ESP8266.
"""
from __future__ import annotations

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


def _подставить_заглушки_железа() -> None:
    """Заменить модули ESP8266 заглушками, чтобы main.py импортировался на ПК."""
    время = types.ModuleType("time")
    время.ticks_ms = lambda: 0
    время.ticks_diff = lambda a, b: a - b
    время.sleep_ms = lambda ms: None
    время.sleep = lambda s: None
    время.localtime = lambda *a: (2026, 7, 24, 15, 0, 0, 0, 0)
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

    сеть = types.ModuleType("network")
    сеть.WLAN = lambda *args: None
    сеть.STA_IF = 0
    sys.modules["network"] = сеть

    система = types.ModuleType("uos")
    система.dupterm = lambda *args: None
    система.statvfs = lambda путь: (4096, 0, 100, 50, 0, 0, 0, 0, 0, 0)
    sys.modules["uos"] = система

    sys.modules["ntptime"] = types.ModuleType("ntptime")


_подставить_заглушки_железа()
sys.path.insert(0, str(СКРИПТЫ))
import main  # noqa: E402  (импорт возможен только после заглушек)
import wifi_ini  # noqa: E402


def ssid(данные: bytes):
    return wifi_ini.find_value(данные, b"SSID:")


def пароль(данные: bytes):
    return wifi_ini.find_value(данные, b"password:")


class ТестыРазбораIni(unittest.TestCase):
    def test_формат_из_примера_с_кавычками(self) -> None:
        данные = '; коммент\nSSID: "Имя сети"\npassword: "Пароль Wi-Fi"\n'.encode("utf-8")
        self.assertEqual(ssid(данные), "Имя сети")
        self.assertEqual(пароль(данные), "Пароль Wi-Fi")

    def test_значения_без_кавычек(self) -> None:
        данные = b"SSID: Home\r\npassword: secret\r\n"
        self.assertEqual(ssid(данные), "Home")
        self.assertEqual(пароль(данные), "secret")

    def test_utf8_bom_перед_ssid(self) -> None:
        данные = b'\xef\xbb\xbfSSID: "Home"\r\npassword: "secret"\r\n'
        self.assertEqual(ssid(данные), "Home")
        self.assertEqual(пароль(данные), "secret")

    def test_старые_строки_только_cr(self) -> None:
        данные = b"SSID: Home\rpassword: secret\rtime: +2\r"
        self.assertEqual(ssid(данные), "Home")
        self.assertEqual(пароль(данные), "secret")

    def test_lf_crlf_и_пустые_строки_можно_смешивать(self) -> None:
        данные = b"\r\n\tSSID: Home\n\rpassword: secret\r\n"
        self.assertEqual(ssid(данные), "Home")
        self.assertEqual(пароль(данные), "secret")

    def test_регистр_ключа_не_важен(self) -> None:
        данные = b"ssid: Home\r\nPASSWORD: secret\r\n"
        self.assertEqual(ssid(данные), "Home")
        self.assertEqual(пароль(данные), "secret")

    def test_хвостовые_пробелы_обрезаются(self) -> None:
        данные = b"SSID: Home   \r\npassword: secret\t\r\n"
        self.assertEqual(ssid(данные), "Home")
        self.assertEqual(пароль(данные), "secret")

    def test_строка_комментария_не_подменяет_ключ(self) -> None:
        данные = b"; SSID: NotThis\r\nSSID: Real\r\npassword: p\r\n"
        self.assertEqual(ssid(данные), "Real")

    def test_пробелы_внутри_кавычек_сохраняются(self) -> None:
        данные = b'SSID: "My Home Net"\r\npassword: "a b c"\r\n'
        self.assertEqual(ssid(данные), "My Home Net")
        self.assertEqual(пароль(данные), "a b c")

    def test_отсутствие_ключа_даёт_none(self) -> None:
        self.assertIsNone(ssid(b"password: x\r\n"))

    def test_без_ssid_разбор_отвергается(self) -> None:
        with self.assertRaises(ValueError):
            wifi_ini.parse_credentials(b"password: secret\r\n")

    def test_разбор_возвращает_пару(self) -> None:
        self.assertEqual(
            wifi_ini.parse_credentials(b'SSID: "Home"\r\npassword: "sec"\r\n'),
            ("Home", "sec"),
        )

    def test_поле_time_читается(self) -> None:
        # Формат как в настоящем zifi.ini: SSID / password / time.
        данные = b"SSID: Reklamera\r\npassword: 1q2w3e4r\r\ntime: -2\r\n"
        self.assertEqual(wifi_ini.find_time(данные), "-2")
        self.assertEqual(ssid(данные), "Reklamera")
        self.assertEqual(пароль(данные), "1q2w3e4r")

    def test_смещение_gmt_разбирает_wifi_ini(self) -> None:
        # Смещение разбирает wifi_ini вместе с остальным файлом, а применяет
        # main.py — он же отвечает за NTP.
        self.assertEqual(wifi_ini.parse_tz_offset("+2"), 2)
        self.assertEqual(wifi_ini.parse_tz_offset("-2"), -2)
        self.assertEqual(wifi_ini.parse_tz_offset("3"), 3)
        self.assertEqual(wifi_ini.parse_tz_offset(" +1 "), 1)
        self.assertEqual(wifi_ini.parse_tz_offset("-11"), -11)

    def test_битое_смещение_не_ломает_ntp(self) -> None:
        # Сломанное поле не должно лишать Z80 ответа: считаем GMT.
        for значение in (None, "", "abc", "+", "-", "+99", "+15"):
            with self.subTest(значение=значение):
                self.assertEqual(wifi_ini.parse_tz_offset(значение), 0)

    def test_ini_без_time_даёт_gmt(self) -> None:
        данные = b"SSID: Home\r\npassword: secret\r\n"
        self.assertIsNone(wifi_ini.find_time(данные))
        self.assertEqual(wifi_ini.parse_tz_offset(wifi_ini.find_time(данные)), 0)

    def test_main_ленив_к_разбору_ini(self) -> None:
        # Парсер обязан оставаться вне загрузочного пути main.py, иначе
        # ESP8266 рискует MemoryError при компиляции в RAM.
        исходник = (СКРИПТЫ / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("def parse_all", исходник)
        # Вместе с парсером в wifi_ini уехали подключение к сети и обе ветки
        # Wi-Fi: диспетчер загружен всегда, и этой кучи не хватало FTP.
        self.assertNotIn("def connect_wifi", исходник)
        обработчик = исходник.split("def _wifi_command", 1)[1].split("def ", 1)[0]
        self.assertIn("import wifi_ini", обработчик)
        self.assertIn("del sys.modules['wifi_ini']", обработчик)

    def test_main_выгружает_парсер_после_разбора(self) -> None:
        # CONFIG обязан сохраниться целиком, но код одноразового парсера не
        # должен отнимать RAM у следующего FTP_START.
        old_connect = wifi_ini._connect
        old_module = sys.modules.get("wifi_ini")
        old_send = main.send_packet
        отправлено = []
        try:
            sys.modules["wifi_ini"] = wifi_ini
            wifi_ini._connect = lambda _ssid, _password, _feed: "192.168.1.103"
            main.send_packet = lambda cmd, data=b"": отправлено.append(
                (cmd, bytes(data)))
            err = main._wifi_command(
                0x03, b"SSID: Home\r\npassword: secret\r\nnick: test\r\n"
            )
            self.assertEqual(err, b"")
            # Ответ шлёт сам модуль: 0x83 со статусом 1 и адресом.
            self.assertEqual(отправлено, [(0x83, b"\x01\xc0\xa8\x01\x67")])
            self.assertEqual(main.CONFIG["nick"], "test")
            self.assertNotIn("wifi_ini", sys.modules)
        finally:
            main.send_packet = old_send
            wifi_ini._connect = old_connect
            if old_module is not None:
                sys.modules["wifi_ini"] = old_module


class ТестыПроизвольныхКлючей(unittest.TestCase):
    """ESP обязан разобрать любые ключи, а не только Wi-Fi."""

    def test_разбирает_параметры_разных_подсистем(self) -> None:
        имя = "Макс".encode("utf-8")
        данные = (
            b"SSID: Home\r\n"
            b"password: wifipass\r\n"
            b"time: +3\r\n"
            b"nick: " + имя + b"\r\n"
            b'msg_password: "s3 cret"\r\n'
            b"; comment line\r\n"
            b"server: chat.example.com\r\n"
        )
        конфиг = wifi_ini.parse_all(данные)
        self.assertEqual(конфиг["ssid"], "Home")
        self.assertEqual(конфиг["password"], "wifipass")
        self.assertEqual(конфиг["time"], "+3")
        self.assertEqual(конфиг["nick"], "Макс")
        self.assertEqual(конфиг["msg_password"], "s3 cret")
        self.assertEqual(конфиг["server"], "chat.example.com")
        self.assertNotIn(";", конфиг)

    def test_сколько_бы_ключей_ни_было(self) -> None:
        данные = b"SSID: Net\r\npassword: p\r\n"
        данные += b"".join(b"k%d: v%d\r\n" % (i, i) for i in range(50))
        конфиг = wifi_ini.parse_all(данные)
        self.assertEqual(len(конфиг), 52)
        self.assertEqual(конфиг["k49"], "v49")

    def test_порядок_ключей_сохраняется(self) -> None:
        данные = b"SSID: a\r\nzeta: 1\r\nalpha: 2\r\n"
        self.assertEqual(list(wifi_ini.parse_all(данные)), ["ssid", "zeta", "alpha"])

    def test_ключи_регистронезависимы(self) -> None:
        конфиг = wifi_ini.parse_all(b"SSID: Home\r\nPassWord: secret\r\n")
        self.assertEqual(конфиг["ssid"], "Home")
        self.assertEqual(конфиг["password"], "secret")

    def test_строка_без_двоеточия_пропускается(self) -> None:
        данные = b"SSID: Home\r\nline without separator\r\npassword: x\r\n"
        self.assertEqual(set(wifi_ini.parse_all(данные)), {"ssid", "password"})

    def test_все_четыре_формы_записи(self) -> None:
        # Формат всегда один: имя: значение, с пробелом или без, в кавычках
        # или без. Все четыре варианта дают одно и то же значение.
        варианты = (
            b"name: value",
            b'name: "value"',
            b"name:value",
            b'name:"value"',
        )
        for строка in варианты:
            with self.subTest(строка=строка):
                конфиг = wifi_ini.parse_all(b"SSID: x\r\n" + строка + b"\r\n")
                self.assertEqual(конфиг["name"], "value")

    def test_значение_с_двоеточием_внутри(self) -> None:
        # Например URL: делим только по первому двоеточию.
        конфиг = wifi_ini.parse_all(b"SSID: Home\r\nserver: host:8080\r\n")
        self.assertEqual(конфиг["server"], "host:8080")

    def test_main_сохраняет_весь_конфиг(self) -> None:
        # Другие подсистемы берут свои ключи из main.CONFIG после разбора.
        self.assertTrue(hasattr(main, "CONFIG"))
        обработчик = (СКРИПТЫ / "main.py").read_text(encoding="utf-8")
        обработчик = обработчик.split("def _wifi_command", 1)[1].split("def ", 1)[0]
        # Разбор уехал в wifi_ini, но словарь обязан пережить его выгрузку:
        # диспетчер забирает результат себе.
        self.assertIn("wifi_ini.handle(cmd, data", обработчик)
        self.assertIn("CONFIG = config", обработчик)


if __name__ == "__main__":
    unittest.main()
