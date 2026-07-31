from __future__ import annotations

import hashlib
import importlib.util
import socket
import tempfile
import threading
import unittest
from pathlib import Path


PROJECT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("esp_tool", PROJECT / "tools" / "esp_tool.py")
assert SPEC and SPEC.loader
esp_tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(esp_tool)


def read_line(connection: socket.socket) -> str:
    data = bytearray()
    while True:
        byte = connection.recv(1)
        if byte == b"\n":
            return data.decode("ascii")
        if not byte:
            raise RuntimeError("client closed")
        data.extend(byte)


class FakeUpdater:
    """Мини-сервер проверяет байты, которые реально отправил esp_tool.py."""

    def __init__(self, expected: bytes, wrong_digest: bool = False):
        self.expected = expected
        self.wrong_digest = wrong_digest
        self.error: BaseException | None = None
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.thread.join(5)
        self.listener.close()
        if self.error and exc is None:
            raise self.error

    def _serve(self):
        try:
            connection, _ = self.listener.accept()
            with connection:
                connection.sendall(b"ZIFI-OTA/1 test-build 900000\n")
                begin = read_line(connection).split()
                if len(begin) != 3 or begin[0] != "BEGIN":
                    raise AssertionError(begin)
                size = int(begin[1])
                digest = begin[2]
                connection.sendall(b"READY 1024\n")
                received = bytearray()
                while len(received) < size:
                    chunk = connection.recv(size - len(received))
                    if not chunk:
                        raise AssertionError("short upload")
                    received.extend(chunk)
                if bytes(received) != self.expected:
                    raise AssertionError("uploaded bytes differ")
                if hashlib.sha256(received).hexdigest() != digest:
                    raise AssertionError("BEGIN digest differs")
                final = "0" * 64 if self.wrong_digest else digest
                connection.sendall(f"OK {final}\n".encode("ascii"))
        except BaseException as error:  # Ошибку потока возвращаем основному test.
            self.error = error


class EspToolTests(unittest.TestCase):
    def test_banner(self):
        self.assertEqual(esp_tool.parse_banner("ZIFI-OTA/1 native-1 123"), ("native-1", 123))
        with self.assertRaises(esp_tool.UpdateError):
            esp_tool.parse_banner("HTTP/1.1 200 OK")

    def test_exact_upload_and_sha(self):
        data = bytes((index * 73 + 19) & 0xFF for index in range(32771))
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "firmware.bin"
            image.write_bytes(data)
            with FakeUpdater(data) as server:
                esp_tool.update("127.0.0.1", server.port, image)

    def test_rejects_wrong_final_sha(self):
        data = b"firmware" * 100
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "firmware.bin"
            image.write_bytes(data)
            with FakeUpdater(data, wrong_digest=True) as server:
                with self.assertRaises(esp_tool.UpdateError):
                    esp_tool.update("127.0.0.1", server.port, image)


if __name__ == "__main__":
    unittest.main()
