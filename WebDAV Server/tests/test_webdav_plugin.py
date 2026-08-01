from __future__ import annotations

import math
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src"
NATIVE = ROOT.parent
FTP_PLUGIN = NATIVE / "FTP Server"
COMMON = ROOT.parent.parent / "ZiFi Micro Python" / "Firmware"
WMF = ROOT / "build" / "ZIFIWDAV.WMF"


def source(name: str) -> str:
    return (SOURCE / name).read_text(encoding="utf-8")


def code_without_comments(text: str) -> str:
    return "\n".join(line.split(";", 1)[0] for line in text.splitlines())


class WebDavPluginTests(unittest.TestCase):
    def test_wmf_header_and_menu_name(self) -> None:
        data = WMF.read_bytes()
        self.assertEqual(data[:16], bytes(16))
        self.assertEqual(data[16:32], b"WildCommanderMDL")
        self.assertEqual(data[32:36], bytes((0x0A, 0, 2, 0)))
        self.assertEqual(data[165:197].rstrip(b" "), b"ZiFi WebDAV Server v0.1")
        self.assertEqual(data[197], 0x03)
        code_size = len(data) - 512
        self.assertEqual(data[37], math.ceil(code_size / 512))
        self.assertLessEqual(code_size, 0x4000)

    def test_build_produces_dedicated_artifact(self) -> None:
        main = source("main.asm")
        build = (ROOT / "build.bat").read_text(encoding="utf-8")
        self.assertIn('SAVEBIN "../build/ZIFIWDAV.WMF"', main)
        self.assertIn("ZIFIWDAV.WMF", build)
        self.assertNotIn("ZIFIFTP.WMF", main + build)

    def test_plugin_uses_existing_combined_storage_command(self) -> None:
        server = source("webdav_server.asm")
        executable = code_without_comments(server)
        self.assertIn("ld a,CMD_FTP_START", executable)
        self.assertIn("ld a,RESP_FTP_START", executable)
        self.assertIn("ld a,CMD_FTP_STOP", executable)
        self.assertNotIn("CMD_WEBDAV", executable.upper())

    def test_webdav_and_companion_ftp_ports_are_separate(self) -> None:
        server = source("webdav_server.asm")
        self.assertRegex(server, r"LinkCompanionFtpPort:\s*\n\s*dw 21")
        self.assertRegex(server, r"LinkWebDavPort:\s*dw 80")
        ui = source("ui.asm")
        self.assertIn("ld hl,(LinkWebDavPort)", ui)
        self.assertNotIn("ld hl,(LinkCompanionFtpPort)", ui)

    def test_native_firmware_starts_webdav_on_port_80_with_ftp(self) -> None:
        native_main = (NATIVE / "src" / "main.cpp").read_text(encoding="utf-8")
        native_header = (
            NATIVE / "include" / "zifi" / "webdav_server.hpp"
        ).read_text(encoding="utf-8")
        protocol = (NATIVE / "docs" / "PROTOCOL.md").read_text(encoding="utf-8")
        self.assertIn("webdav_.start(WebDavServer::kDefaultPort", native_main)
        self.assertIn("static constexpr uint16_t kDefaultPort = 80", native_header)
        self.assertIn("`FTP_START` одновременно открывает FTP", protocol)
        self.assertIn("WebDAV на порту", protocol)

    def test_native_firmware_drains_propfind_request_body(self) -> None:
        native = (NATIVE / "src" / "webdav_server.cpp").read_text(encoding="utf-8")
        begin = native.index("void WebDavServer::processRequest")
        end = native.index("\n}\n", begin)
        handler = native[begin:end]

        self.assertIn('const bool isPut = equalsNoCase(method, "PUT")', handler)
        self.assertIn("if (!isPut && hasContentLength", handler)
        self.assertLess(
            handler.index("discardRequestBody(contentLength)"),
            handler.index("handlePropfind(path"),
        )
        self.assertIn(
            "client_.read(ioBuffer_",
            native[native.index("bool WebDavServer::discardRequestBody"):begin],
        )

    def test_startup_order_matches_working_ftp_plugin(self) -> None:
        server = code_without_comments(source("webdav_server.asm"))
        positions = [
            server.index("CMD_SYS_RESET"),
            server.index("CMD_SYS_INFO"),
            server.index("CMD_WIFI_INI"),
            server.index("CMD_FTP_START"),
        ]
        self.assertEqual(positions, sorted(positions))

    def test_ftp_ui_events_are_ignored_but_vfs_is_served(self) -> None:
        server = code_without_comments(source("webdav_server.asm"))
        loop = server.split("Vfs_Serve:", 1)[1].split("; --- данные", 1)[0]
        self.assertIn("cp EVT_FTP_CLIENT", loop)
        self.assertIn("cp EVT_FTP_COMMAND", loop)
        self.assertGreaterEqual(loop.count("jr z,Vfs_Serve"), 2)
        self.assertIn("call Vfs_Dispatch", loop)
        self.assertNotIn("FtpEvent_", server)

    def test_all_webdav_vfs_operations_have_handlers(self) -> None:
        vfs = source("vfs.asm")
        for command, label in (
            ("#40", "Vfs_Stat"),
            ("#41", "Vfs_OpenDir"),
            ("#42", "Vfs_ReadDir"),
            ("#50", "Vfs_Open"),
            ("#51", "Vfs_Read"),
            ("#53", "Vfs_Close"),
            ("#54", "Vfs_Delete"),
            ("#55", "Vfs_Mkdir"),
            ("#56", "Vfs_Block"),
        ):
            self.assertIn(f"jp z,{label}", vfs, command)

    def test_file_layer_is_exactly_the_proven_ftp_layer(self) -> None:
        for name in ("fs.asm", "vfs.asm"):
            self.assertEqual(
                (SOURCE / name).read_bytes(),
                (FTP_PLUGIN / "src" / name).read_bytes(),
                name,
            )

    def test_ui_describes_webdav_and_security_boundary(self) -> None:
        ui = source("ui.asm")
        self.assertIn("ZiFi WebDAV Server", ui)
        self.assertIn("PROPFIND GET HEAD PUT DELETE MKCOL", ui)
        self.assertIn("none (trusted local network only)", ui)
        self.assertIn("companion FTP listener on port 21", ui)
        self.assertNotIn("UiClientField", ui)
        self.assertNotIn("UiLastField", ui)

    def test_readme_has_beginner_winscp_workflow(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for marker in (
            "## Шаг 1. Установите или обновите Native-прошивку ESP",
            "## Шаг 2. Установите плагин Wild Commander",
            "## Шаг 3. Создайте `/zifi/zifi.ini`",
            "## Шаг 5. Установите WinSCP на Windows",
            "## Шаг 6. Создайте подключение WinSCP",
            "Тайм-аут ответа сервера",
            "## Безопасная первая проверка записи",
            "Get-FileHash -Algorithm SHA256",
            "WebDAV работает без логина, пароля и TLS",
            "native-0.2.2",
        ):
            self.assertIn(marker, readme)

    def test_no_text_at_transport_returned(self) -> None:
        for name in ("webdav_server.asm", "vfs.asm", "fs.asm"):
            executable = code_without_comments(source(name))
            for marker in (
                '"AT+',
                "+IPD",
                "CIPSEND",
                "CIPRECVDATA",
                "CIPSERVER",
                "CIPSTART",
            ):
                self.assertNotIn(marker, executable, f"{name}: {marker}")

    def test_ini_is_sent_to_esp_as_one_payload(self) -> None:
        server = source("webdav_server.asm")
        start = server.split("Link_Start:", 1)[1].split("Link_BuildFail:", 1)[0]
        self.assertIn("ld a,CMD_WIFI_INI", start)
        self.assertIn("ld hl,IniBuffer", start)
        self.assertIn("ld bc,(IniLength)", start)

    def test_shared_protocol_source_is_available(self) -> None:
        self.assertTrue((COMMON / "src" / "proto.asm").is_file())
        self.assertTrue((COMMON / "src" / "config.asm").is_file())
        self.assertTrue((COMMON / "src" / "zifi_uart.asm").is_file())


if __name__ == "__main__":
    unittest.main()
