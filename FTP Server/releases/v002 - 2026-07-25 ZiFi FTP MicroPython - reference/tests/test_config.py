from __future__ import annotations

from pathlib import Path
import re
import unittest


КОРЕНЬ = Path(__file__).resolve().parents[1]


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

    def test_asm_вызывает_пропуск_bom(self) -> None:
        исходник = (КОРЕНЬ / "src" / "config.asm").read_text(encoding="utf-8")
        поиск = исходник.split("Ini_FindKey:", 1)[1].split("Ini_SkipUtf8Bom:", 1)[0]
        пропуск = исходник.split("Ini_SkipUtf8Bom:", 1)[1].split("Ini_SkipHorizontal:", 1)[0]
        self.assertIn("call Ini_SkipUtf8Bom", поиск)
        for байт in ("cp #EF", "cp #BB", "cp #BF"):
            self.assertIn(байт, пропуск)

    def test_asm_разделяет_строки_по_cr_и_lf(self) -> None:
        исходник = (КОРЕНЬ / "src" / "config.asm").read_text(encoding="utf-8")
        поиск = исходник.split("Ini_FindKey:", 1)[1].split("Ini_SkipUtf8Bom:", 1)[0]
        разделители = исходник.split("Ini_SkipLineBreaks:", 1)[1].split(
            "Ini_SkipHorizontal:", 1
        )[0]
        self.assertIn("call Ini_SkipLineBreaks", поиск)
        self.assertIn("cp 13", разделители)
        self.assertIn("cp 10", разделители)

    def test_asm_не_читает_ftp_поля_из_ini(self) -> None:
        исходник = (КОРЕНЬ / "src" / "config.asm").read_text(encoding="utf-8")
        загрузка = исходник.split("Config_Load:", 1)[1].split(
            "Config_RestoreRoot:", 1
        )[0]
        for поле in ("ftp_user", "ftp_password", "ftp_port", "ftp_timeout"):
            self.assertNotIn(поле, загрузка.lower())


if __name__ == "__main__":
    unittest.main()
