"""Тесты разбора zifi.ini на стороне ESP (python_scripts/main.py).

Z80 больше не разбирает INI сам: он читает файл с SD и передаёт его целиком
командой WIFI_INI (0x03). Разбор выполняет MicroPython, поэтому семантика
обязана совпадать с прежним Ini_FindKey/Ini_CopyValue из src/config.asm.
Здесь main.py импортируется с заглушками железа: настоящие machine/network/uos
существуют только на ESP8266.
"""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path


КОРЕНЬ = Path(__file__).resolve().parents[1]
СКРИПТЫ = КОРЕНЬ / "python_scripts"


def _подставить_заглушки_железа() -> None:
    """Заменить модули ESP8266 заглушками, чтобы main.py импортировался на ПК."""
    время = types.ModuleType("time")
    время.ticks_ms = lambda: 0
    время.ticks_diff = lambda a, b: a - b
    время.sleep_ms = lambda ms: None
    время.sleep = lambda s: None
    время.localtime = lambda: (2026, 7, 24, 15, 0, 0, 0, 0)
    sys.modules["time"] = время

    class ЗаглушкаUart:
        def __init__(self, *args, **kwargs) -> None:
            self.output = bytearray()

        def any(self) -> int:
            return 0

        def read(self, n: int = 1):
            return None

        def write(self, buf) -> None:
            self.output.extend(buf)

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


КЛЮЧ_SSID = b"SSID:"
КЛЮЧ_ПАРОЛЬ = b"password:"


def ssid(данные: bytes):
    return wifi_ini.find_value(данные, КЛЮЧ_SSID, wifi_ini.SSID_MAX)


def пароль(данные: bytes):
    return wifi_ini.find_value(данные, КЛЮЧ_ПАРОЛЬ, wifi_ini.PASSWORD_MAX)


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

    def test_длина_ограничена_как_в_asm(self) -> None:
        self.assertEqual(len(ssid(b"SSID: " + b"A" * 80 + b"\r\n")), wifi_ini.SSID_MAX)
        значение = пароль(b"password: " + b"B" * 200 + b"\r\n")
        self.assertEqual(len(значение), wifi_ini.PASSWORD_MAX)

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

    def test_смещение_gmt_разбирает_main(self) -> None:
        # Смещение применяет main.py — он же отвечает за NTP.
        self.assertEqual(main.parse_tz_offset("+2"), 2)
        self.assertEqual(main.parse_tz_offset("-2"), -2)
        self.assertEqual(main.parse_tz_offset("3"), 3)
        self.assertEqual(main.parse_tz_offset(" +1 "), 1)
        self.assertEqual(main.parse_tz_offset("-11"), -11)

    def test_битое_смещение_не_ломает_ntp(self) -> None:
        # Сломанное поле не должно лишать Z80 ответа: считаем GMT.
        for значение in (None, "", "abc", "+", "-", "+99", "+15"):
            with self.subTest(значение=значение):
                self.assertEqual(main.parse_tz_offset(значение), 0)

    def test_ini_без_time_даёт_gmt(self) -> None:
        данные = b"SSID: Home\r\npassword: secret\r\n"
        self.assertIsNone(wifi_ini.find_time(данные))
        self.assertEqual(main.parse_tz_offset(wifi_ini.find_time(данные)), 0)

    def test_main_ленив_к_разбору_ini(self) -> None:
        # Парсер обязан оставаться вне загрузочного пути main.py, иначе
        # ESP8266 рискует MemoryError при компиляции в RAM.
        исходник = (СКРИПТЫ / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("def find_value", исходник)
        обработчик = исходник.split("def apply_wifi_ini", 1)[1].split("def ", 1)[0]
        self.assertIn("import wifi_ini", обработчик)


if __name__ == "__main__":
    unittest.main()
