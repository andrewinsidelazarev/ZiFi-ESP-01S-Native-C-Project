from __future__ import annotations

from pathlib import Path
import re
import unittest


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




def найти_значение(данные: bytes, ключ: bytes) -> bytes | None:
    """Смоделировать поиск ключа Ini_FindKey в первом секторе конфигурации."""
    if данные.startswith(b"\xef\xbb\xbf"):
        данные = данные[3:]
    искомый = ключ.lower()
    for строка in re.split(br"[\r\n]+", данные):
        строка = строка.lstrip(b" \t")
        if строка[: len(ключ)].lower() == искомый:
            return строка[len(ключ) :].lstrip(b" \t")
    return None


class ТестыКонфигурации(unittest.TestCase):
    def test_utf8_bom_перед_ssid(self) -> None:
        данные = b'\xef\xbb\xbfSSID: "Home"\r\npassword: "secret"\r\n'
        self.assertEqual(найти_значение(данные, b"SSID:"), b'"Home"')
        self.assertEqual(найти_значение(данные, b"password:"), b'"secret"')

    def test_обычный_файл_без_bom(self) -> None:
        данные = b"SSID: Home\r\npassword: secret\r\n"
        self.assertEqual(найти_значение(данные, b"SSID:"), b"Home")

    def test_старые_строки_только_cr(self) -> None:
        данные = b"SSID: Home\rpassword: secret\rtime: +2\r"
        self.assertEqual(найти_значение(данные, b"SSID:"), b"Home")
        self.assertEqual(найти_значение(данные, b"password:"), b"secret")

    def test_lf_crlf_и_пустые_строки_можно_смешивать(self) -> None:
        данные = b"\r\n\tSSID: Home\n\rpassword: secret\r\n"
        self.assertEqual(найти_значение(данные, b"SSID:"), b"Home")
        self.assertEqual(найти_значение(данные, b"password:"), b"secret")

    def test_asm_не_парсит_ini_на_z80(self) -> None:
        """Разбор zifi.ini переехал на ESP: плагин отдаёт тело файла целиком."""
        текст = (исходник("src", "config.asm")).read_text(encoding="utf-8")
        # Парсер ключей и построение CWJAP удалены вместе с AT-слоем.
        for мёртвое in ("Ini_FindKey", "Ini_CopyValue", "Config_BuildCwjap",
                        "WifiSsid", "WifiPassword", "CWJAP"):
            self.assertNotIn(мёртвое, текст, f"остался артефакт AT: {мёртвое}")
        # Config_Load читает файл в IniBuffer и задаёт его длину — и только.
        загрузка = текст.split("Config_Load:", 1)[1].split("Config_RestoreRoot:", 1)[0]
        self.assertIn("ld (IniLength),hl", загрузка)
        self.assertIn("call WC_LOAD512", загрузка)

    def test_asm_отдаёт_ini_целиком_на_esp(self) -> None:
        """Link_Start шлёт всё тело zifi.ini командой WIFI_INI."""
        сервер = (исходник("src", "ftp_server.asm")).read_text(encoding="utf-8")
        запуск = сервер.split("Link_Start:", 1)[1].split("Link_FindVersion:", 1)[0]
        self.assertIn("ld hl,IniBuffer", запуск)
        self.assertIn("ld bc,(IniLength)", запуск)
        self.assertIn("CMD_WIFI_INI", запуск)


if __name__ == "__main__":
    unittest.main()