from __future__ import annotations

import re
import unittest
from pathlib import Path


PROJECT = Path(__file__).resolve().parent.parent


class SourceContractTests(unittest.TestCase):
    def test_uart_remains_binary_and_watchdog_enabled(self):
        source = "\n".join(path.read_text(encoding="utf-8") for path in (PROJECT / "src").glob("*.cpp"))
        self.assertNotRegex(source, r"Serial\.(?:print|println|printf)\s*\(")
        self.assertNotIn("ESP.wdtDisable", source)
        self.assertIn("ESP.wdtEnable(0)", source)
        self.assertIn("ESP.wdtFeed()", source)

        transport = (PROJECT / "src" / "uart_transport.cpp").read_text(encoding="utf-8")
        self.assertLess(
            transport.index("serial_.begin("),
            transport.index("serial_.setDebugOutput(false);"),
        )

    def test_project_does_not_allocate_heap_directly(self):
        source = "\n".join(
            path.read_text(encoding="utf-8")
            for folder in (PROJECT / "src", PROJECT / "include")
            for path in folder.rglob("*")
            if path.is_file()
        )
        self.assertNotRegex(source, r"\b(?:new|malloc|calloc|realloc|free|delete)\s*\(")
        self.assertIn("static_assert(sizeof(Application) <= 16 * 1024", source)

    def test_reset_ack_is_flushed_before_restart(self):
        source = (PROJECT / "src" / "main.cpp").read_text(encoding="utf-8")
        # В файле есть и объявление класса, и определение; проверяем последнее.
        begin = source.rindex("void Application::handleReset()")
        end = source.index("\n}\n", begin)
        handler = source[begin:end]
        ack = handler.index("transport_.sendAck();")
        flush = handler.index("transport_.flush();")
        restart = handler.index("\n  ESP.restart();")
        self.assertLess(ack, flush)
        self.assertLess(flush, restart)

    def test_unchanged_ini_does_not_mount_littlefs(self):
        source = (PROJECT / "src" / "config_store.cpp").read_text(encoding="utf-8")
        begin = source.index("ConfigSaveResult ConfigStore::saveIfChanged")
        handler = source[begin:]
        unchanged = handler.index("ConfigSaveResult::kUnchanged")
        mount = handler.index("LittleFS.begin()")
        self.assertLess(unchanged, mount)
        self.assertIn("LittleFS.end()", handler)

    def test_webdav_and_ftp_commands_are_present(self):
        webdav = (PROJECT / "src" / "webdav_server.cpp").read_text(encoding="utf-8")
        ftp = (PROJECT / "src" / "ftp_server.cpp").read_text(encoding="utf-8")
        for method in ("OPTIONS", "PROPFIND", "GET", "HEAD", "PUT", "DELETE", "MKCOL"):
            self.assertIn(f'"{method}"', webdav)
        for command in ("PASV", "EPSV", "PORT", "EPRT", "LIST", "NLST", "RETR", "STOR"):
            self.assertIn(f'"{command}"', ftp)

    def test_diagnostics_is_lazy_one_shot_and_reuses_uart_buffer(self):
        header = (PROJECT / "include" / "zifi" / "diagnostics.hpp").read_text(encoding="utf-8")
        diagnostics = (PROJECT / "src" / "diagnostics.cpp").read_text(encoding="utf-8")
        main = (PROJECT / "src" / "main.cpp").read_text(encoding="utf-8")

        self.assertIn("kPort = 8268", header)
        self.assertIn("if (!pending_)", diagnostics)
        self.assertIn("pending_ = false;", diagnostics)
        self.assertIn('emitDiagnostic("ftp"', (PROJECT / "src" / "ftp_server.cpp").read_text(encoding="utf-8"))
        self.assertIn('emitDiagnostic("webdav"', (PROJECT / "src" / "webdav_server.cpp").read_text(encoding="utf-8"))
        self.assertIn('emitDiagnostic("ota"', (PROJECT / "src" / "ota_server.cpp").read_text(encoding="utf-8"))
        self.assertIn('emitDiagnostic("vfs"', (PROJECT / "src" / "vfs_client.cpp").read_text(encoding="utf-8"))
        self.assertIn("diagnostics_.poll(response_, sizeof(response_)", main)


if __name__ == "__main__":
    unittest.main()
