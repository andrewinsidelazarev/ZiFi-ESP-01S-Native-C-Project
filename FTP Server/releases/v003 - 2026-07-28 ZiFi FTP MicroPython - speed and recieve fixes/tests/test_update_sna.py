"""Проверки отдельного доступа к сетевому updater."""
from __future__ import annotations

import unittest
from pathlib import Path


КОРЕНЬ = Path(__file__).resolve().parents[1]


class ТестыUpdateSna(unittest.TestCase):
    def setUp(self) -> None:
        self.исходник = (
            КОРЕНЬ / "src" / "update.asm"
        ).read_text(encoding="utf-8")
        self.код = "\n".join(
            строка.split(";", 1)[0] for строка in self.исходник.splitlines()
        )

    def test_только_открывает_и_закрывает_сетевой_updater(self) -> None:
        self.assertIn("CMD_SYS_RESET", self.код)
        self.assertIn("CMD_UPDATE_START", self.код)
        self.assertIn("RESP_UPDATE_START", self.код)
        self.assertIn("CMD_UPDATE_STOP", self.код)
        self.assertIn("RESP_UPDATE_STOP", self.код)
        self.assertLess(
            self.код.index("CMD_SYS_RESET"),
            self.код.index("CMD_UPDATE_START"),
        )
        self.assertLess(
            self.код.index("CMD_UPDATE_START"),
            self.код.index("CMD_UPDATE_STOP"),
        )

    def test_не_пишет_файлы_и_не_входит_в_repl(self) -> None:
        for запрещено in (
            "EnterRaw",
            "RawExec",
            "InstallPayload",
            "UpdateCommandTable",
            "update_payload.inc",
            "ZiFi_PutBlock",
            "RawReset",
            "Flash command",
            "Repairing ESP files",
        ):
            self.assertNotIn(запрещено, self.исходник)

    def test_останавливается_по_любой_клавише(self) -> None:
        self.assertIn("WaitAnyKey:", self.исходник)
        self.assertIn("AnyKeyPressed:", self.исходник)
        self.assertIn("ld bc,#FEFE", self.код)
        self.assertIn("ld d,8", self.код)
        self.assertIn("rlc b", self.код)
        self.assertNotIn("#7FFE", self.код)
        self.assertIn('db "ANY KEY = stop updater"', self.исходник)

    def test_сборка_не_генерирует_flash_payload(self) -> None:
        сборка = (КОРЕНЬ / "build.bat").read_text(encoding="utf-8")
        self.assertNotIn("build_update_payload", сборка)
        self.assertNotIn("update_payload", сборка)

    def test_ftp_и_wifi_конфиг_не_запускаются(self) -> None:
        self.assertNotIn("CMD_FTP_START", self.код)
        self.assertNotIn("CMD_WIFI_INI", self.код)

    def test_перед_update_всегда_перезапускает_esp_и_ждёт_ready(self) -> None:
        """Каждый запуск должен получить чистую кучу независимо от старого режима."""
        reset = self.исходник.split("ResetEsp:", 1)[1].split(
            "StartNetworkUpdater:", 1
        )[0]
        self.assertIn("CMD_SYS_RESET", reset)
        self.assertIn("RESP_ACK", reset)
        self.assertIn("jp WaitReady", reset)
        self.assertIn('db "Resetting ESP..."', self.исходник)


if __name__ == "__main__":
    unittest.main()
