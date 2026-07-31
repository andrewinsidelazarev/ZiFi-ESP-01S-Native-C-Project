"""Регрессии двоичного транспорта ESP -> Z80 без настоящего UART."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock


КОРЕНЬ = Path(__file__).resolve().parents[1]
LINK_PY = КОРЕНЬ / "python_scripts" / "link.py"


def ожидаемая_сумма(cmd, данные):
    """Контрольная сумма протокола, посчитанная НЕЗАВИСИМО от прошивки.

    Раньше тест брал link.calc_csum — эталон совпадал с проверяемым кодом и не
    поймал бы ошибку в нём. Заодно функция была на устройстве мёртвой: её никто
    не вызывал, а память ESP8266 она занимала.
    """
    сумма = cmd
    for байт in данные:
        сумма ^= байт
    return сумма


class ЧастичныйUART:
    def __init__(self, предел: int, пустых: int = 0):
        self.предел = предел
        self.пустых = пустых
        self.записано = bytearray()

    def write(self, данные):
        if self.пустых:
            self.пустых -= 1
            return None
        сколько = min(self.предел, len(данные))
        self.записано.extend(bytes(данные[:сколько]))
        return сколько

    def any(self):
        return 0

    def read(self, _сколько):
        return None


class ПотоковыйUART(ЧастичныйUART):
    """UART с readinto — как настоящий: тело пакета читается пачкой."""

    def __init__(self, поток: bytes, предел: int = 64):
        super().__init__(предел=предел)
        self.поток = bytearray(поток)

    def any(self):
        return len(self.поток)

    def readinto(self, буфер):
        сколько = min(len(буфер), len(self.поток))
        if not сколько:
            return None
        буфер[:сколько] = self.поток[:сколько]
        del self.поток[:сколько]
        return сколько


class ЗаглушкаWDT:
    def __init__(self, *_args, **_kwargs):
        self.кормлений = 0

    def feed(self):
        self.кормлений += 1


def загрузить_link(uart: ЧастичныйUART):
    machine = types.ModuleType("machine")
    machine.UART = lambda *_args, **_kwargs: uart
    machine.WDT = ЗаглушкаWDT

    часы = {"ms": 0}
    time_stub = types.ModuleType("time")
    time_stub.ticks_ms = lambda: часы["ms"]
    time_stub.ticks_diff = lambda a, b: a - b

    def sleep_ms(ms):
        часы["ms"] += ms

    time_stub.sleep_ms = sleep_ms

    имя = "_zifi_link_transport_test"
    spec = importlib.util.spec_from_file_location(имя, LINK_PY)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"machine": machine, "time": time_stub}):
        assert spec.loader is not None
        spec.loader.exec_module(module)
    return module


def декодировать_lz4(данные: bytes, ожидается: int) -> bytes:
    """Независимая модель декодера LZ4 Block без словаря."""
    вход = 0
    выход = bytearray()
    while вход < len(данные):
        token = данные[вход]
        вход += 1
        literals = token >> 4
        if literals == 15:
            while True:
                добавка = данные[вход]
                вход += 1
                literals += добавка
                if добавка != 255:
                    break
        выход.extend(данные[вход:вход + literals])
        вход += literals
        if вход == len(данные):
            break
        смещение = данные[вход] | (данные[вход + 1] << 8)
        вход += 2
        if смещение == 0 or смещение > len(выход):
            raise AssertionError("bad LZ4 offset")
        совпадение = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                добавка = данные[вход]
                вход += 1
                совпадение += добавка
                if добавка != 255:
                    break
        for _ in range(совпадение):
            выход.append(выход[-смещение])
    if len(выход) != ожидается:
        raise AssertionError("bad LZ4 output length")
    return bytes(выход)


class МодельБлоков:
    def __init__(self):
        self.фрагменты = []
        self.блоки = []
        self.текущий = None

    def request(self, cmd, data, want, timeout_ms=0, handler=None,
                wait_hook=None, data_len=None):
        limit = len(data) if data_len is None else data_len
        payload = bytes(data[:limit])
        self.фрагменты.append((cmd, payload, want, timeout_ms, wait_hook))
        if cmd != 0x56:
            return b"\x00"
        if payload[0] != 0x80:
            kind = payload[0]
            seq = payload[1]
            raw_len = payload[2] | (payload[3] << 8)
            stored_len = payload[4] | (payload[5] << 8)
            crc = payload[6] | (payload[7] << 8)
            stored = bytearray(payload[8:])
            self.текущий = [kind, seq, raw_len, stored_len, crc, stored]
            accepted = len(stored)
        else:
            seq = payload[1]
            offset = payload[2] | (payload[3] << 8)
            if self.текущий is None or self.текущий[1] != seq:
                raise AssertionError("continuation without first fragment")
            if offset != len(self.текущий[5]):
                raise AssertionError("bad continuation offset")
            self.текущий[5].extend(payload[4:])
            accepted = len(self.текущий[5])
        if self.текущий is not None and accepted == self.текущий[3]:
            kind, seq, raw_len, _stored_len, crc, stored = self.текущий
            if kind == 0:
                raw = bytes(stored)
            elif kind == 1:
                raw = декодировать_lz4(bytes(stored), raw_len)
            else:
                raise AssertionError("bad block kind")
            self.блоки.append((seq, raw, crc))
            self.текущий = None
        return bytes((0, seq, accepted & 0xFF, accepted >> 8))


class ТестТранспортаLink(unittest.TestCase):
    def test_send_packet_дописывает_все_частичные_uart_write(self) -> None:
        uart = ЧастичныйUART(предел=17)
        link = загрузить_link(uart)
        payload = bytes(range(256)) * 3

        link.send_packet(0x52, payload)

        длина = len(payload)
        header = bytes((0x5A, 0x52, длина & 0xFF, длина >> 8))
        csum = ожидаемая_сумма(0x52, header[2:] + payload)
        self.assertEqual(bytes(uart.записано), header + payload + bytes((csum,)))

    def test_send_packet_переживает_none_до_первого_байта(self) -> None:
        uart = ЧастичныйUART(предел=3, пустых=2)
        link = загрузить_link(uart)

        link.send_packet(0x55, b"/zifi/111\x00")

        self.assertGreater(link.wdt.кормлений, 0)
        self.assertEqual(uart.записано[0], 0x5A)
        self.assertEqual(uart.записано[1], 0x55)

    def test_send_packet_data_len_передаёт_только_префикс(self) -> None:
        uart = ЧастичныйUART(предел=11)
        link = загрузить_link(uart)
        payload = bytearray(range(64))

        link.send_packet(0x56, memoryview(payload), data_len=17)

        header = bytes((0x5A, 0x56, 17, 0))
        body = bytes(payload[:17])
        csum = ожидаемая_сумма(0x56, header[2:] + body)
        self.assertEqual(bytes(uart.записано), header + body + bytes((csum,)))

    def test_parser_ack_переиспользует_буфер_и_считает_csum_без_копий(self) -> None:
        link = загрузить_link(ЧастичныйUART(предел=64))

        def подать(cmd, payload):
            length = len(payload)
            csum = cmd ^ (length & 0xFF) ^ (length >> 8)
            frame = bytearray((0x5A, cmd, length & 0xFF, length >> 8))
            for value in payload:
                frame.append(value)
                csum ^= value
            frame.append(csum)
            result = None
            for value in frame:
                packet = link.feed(value)
                if packet is not None:
                    result = packet
            return result

        # Буфер приёма только РАСТЁТ и никогда не сжимается. Прежний код держал
        # его ровно под длину текущего пакета: мелкие ответы чередовались с
        # 513-байтными секторами, куча ESP8266 дробилась, и большой кусок
        # переставал выделяться — чтение файла больше сектора отдавало ноль.
        крупный = подать(0x56, bytes(range(200)))
        self.assertIsNotNone(крупный)
        self.assertEqual(bytes(крупный[1]), bytes(range(200)))
        буфер = link._data
        self.assertGreaterEqual(len(буфер), 200)

        # Следующий короткий пакет обязан взять ТОТ ЖЕ буфер, не выделяя новый.
        мелкий = подать(0x56, b"\x00\x02\x00\x02")
        self.assertIs(link._data, буфер, "буфер не должен сжиматься под пакет")
        self.assertEqual(bytes(мелкий[1]), b"\x00\x02\x00\x02")
        self.assertEqual(len(мелкий[1]), 4, "срез обязан ограничивать длину")


    def test_тело_пакета_читается_пачкой_а_не_побайтно(self) -> None:
        # Быстрый путь: заголовок разбирается побайтно, тело забирается одним
        # readinto прямо в буфер. Побайтный разбор держал чтение около 1890 Б/с
        # при линии 11520 Б/с, потому что на каждый байт приходился вызов
        # readinto и полный проход конечного автомата.
        payload = bytes((i * 5 + 3) % 256 for i in range(513))
        csum = ожидаемая_сумма(0x51, bytes((len(payload) & 0xFF,
                                            len(payload) >> 8)) + payload)
        кадр = bytes((0x5A, 0x51, len(payload) & 0xFF, len(payload) >> 8))
        кадр += payload + bytes((csum,))
        uart = ПотоковыйUART(кадр)
        link = загрузить_link(uart)

        пакет = None
        for _ in range(64):
            пакет = link._pump()
            if пакет is not None:
                break
        self.assertIsNotNone(пакет, "пакет обязан собраться")
        self.assertEqual(пакет[0], 0x51)
        self.assertEqual(bytes(пакет[1]), payload)
        self.assertEqual(len(uart.поток), 0, "поток обязан быть вычитан")

    def test_битая_сумма_после_пачки_отбрасывает_пакет(self) -> None:
        payload = bytes(range(200))
        csum = ожидаемая_сумма(0x51, bytes((len(payload), 0)) + payload) ^ 0xFF
        кадр = bytes((0x5A, 0x51, len(payload), 0)) + payload + bytes((csum,))
        link = загрузить_link(ПотоковыйUART(кадр))

        for _ in range(64):
            self.assertIsNone(link._pump(), "битый пакет не должен приниматься")
            if not link.uart.поток:
                break

    def test_mkdir_использует_длинный_timeout(self) -> None:
        uart = ЧастичныйUART(предел=64)
        link = загрузить_link(uart)
        seen = []

        def request(cmd, data, want, timeout_ms=0, handler=None):
            seen.append((cmd, bytes(data), want, timeout_ms, handler))
            return b"\x00"

        link.request = request
        self.assertTrue(link.mkdir("/zifi/111"))
        self.assertEqual(seen[0][0], 0x55)
        self.assertEqual(seen[0][3], link.VFS_MUTATE_TIMEOUT_MS)
        self.assertGreater(seen[0][3], link.VFS_TIMEOUT_MS)

    def test_request_уступает_wifi_пока_uart_молчит(self) -> None:
        uart = ЧастичныйUART(предел=64)
        link = загрузить_link(uart)
        hooks = []

        ответ = link.request(
            0x52,
            b"DATA",
            0x52,
            timeout_ms=3,
            wait_hook=lambda: hooks.append(1),
        )

        self.assertIsNone(ответ)
        self.assertEqual(link.LAST_VFS_ERROR, "timeout-52")
        self.assertGreater(link.wdt.кормлений, 0)
        self.assertGreater(len(hooks), 0)

    def test_crc16_ccitt_false_эталонный_вектор(self) -> None:
        link = загрузить_link(ЧастичныйUART(предел=64))
        self.assertEqual(link.crc16_ccitt_false(b"123456789"), 0x29B1)

    # Тесты LZ4 удалены вместе с компрессором: сжатие блоков на ESP снято,
    # потому что компрессор и его буферы занимали около 2,5 КБ кучи и из-за
    # этого не выделялся ответ на чтение сектора. Всегда посылается RAW.

    def test_write_file_берёт_диапазон_без_среза_кольца(self) -> None:
        link = загрузить_link(ЧастичныйUART(предел=64))
        модель = МодельБлоков()
        link.request = модель.request
        link._reset_write_state(True)
        raw = bytes(range(256)) * 2
        ring = bytearray(b"BAD" + raw + b"TAIL")

        self.assertTrue(link.write_file(ring, offset=3, length=len(raw)))
        self.assertEqual(модель.блоки[0][1], raw)

    def test_open_write_сбрасывает_буфер_и_sequence(self) -> None:
        link = загрузить_link(ЧастичныйUART(предел=64))
        link._write_count = 123
        link._write_seq = 77
        link._write_failed = True
        вызовы = []

        def request(cmd, data, want, timeout_ms=0, handler=None,
                    wait_hook=None, data_len=None):
            вызовы.append((cmd, bytes(data), want))
            return b"\x00"

        link.request = request
        self.assertTrue(link.open_file("/new.bin", "w"))
        self.assertEqual(вызовы[0][0], 0x50)
        self.assertEqual(link._write_count, 0)
        self.assertEqual(link._write_seq, 0)
        self.assertFalse(link._write_failed)
        self.assertTrue(link._write_active)

    def test_write_file_передаёт_hook_в_ожидание_ответа(self) -> None:
        uart = ЧастичныйUART(предел=64)
        link = загрузить_link(uart)
        hooks = []
        модель = МодельБлоков()

        def request(cmd, data, want, timeout_ms=0, handler=None,
                    wait_hook=None, data_len=None):
            self.assertEqual(cmd, 0x56)
            self.assertEqual(want, 0x56)
            self.assertIsNotNone(wait_hook)
            wait_hook()
            return модель.request(
                cmd, data, want, timeout_ms, handler, wait_hook, data_len
            )

        link.request = request
        link._reset_write_state(True)

        self.assertTrue(
            link.write_file(b"A" * 512, wait_hook=lambda: hooks.append(1))
        )
        self.assertGreater(len(hooks), 0)

    def test_raw_fallback_и_фрагментация_с_ack(self) -> None:
        uart = ЧастичныйUART(предел=64)
        link = загрузить_link(uart)
        модель = МодельБлоков()
        link.request = модель.request
        link._reset_write_state(True)

        # Детерминированный поток без повторяющихся четырёхбайтных цепочек.
        value = 0x12345678
        raw = bytearray()
        for _ in range(512):
            value ^= (value << 13) & 0xFFFFFFFF
            value ^= value >> 17
            value ^= (value << 5) & 0xFFFFFFFF
            raw.append(value & 0xFF)

        self.assertTrue(link.write_file(raw))

        wire = [item[1] for item in модель.фрагменты]
        self.assertEqual(wire[0][0], 0)
        self.assertEqual([len(item) for item in wire], [256, 256, 16])
        self.assertEqual(wire[1][:2], b"\x80\x00")
        self.assertEqual(wire[2][:2], b"\x80\x00")
        self.assertEqual(модель.блоки[0][1], bytes(raw))
        self.assertEqual(
            модель.блоки[0][2],
            link.crc16_ccitt_false(raw),
        )

    def test_ack_sequence_и_accepted_обязаны_совпадать(self) -> None:
        uart = ЧастичныйUART(предел=64)
        link = загрузить_link(uart)
        link._reset_write_state(True)

        def request(cmd, data, want, timeout_ms=0, handler=None,
                    wait_hook=None, data_len=None):
            return b"\x00\x01\x00\x00"

        link.request = request
        self.assertFalse(link.write_file(b"A" * 512))
        self.assertIn("block-seq", link.LAST_VFS_ERROR)

        link._reset_write_state(True)

        def неверно_accepted(cmd, data, want, timeout_ms=0, handler=None,
                            wait_hook=None, data_len=None):
            return b"\x00\x00\x01\x00"

        link.request = неверно_accepted
        self.assertFalse(link.write_file(b"B" * 512))
        self.assertIn("block-accepted", link.LAST_VFS_ERROR)

    def test_write_buffering_полные_512_и_close_остаток(self) -> None:
        link = загрузить_link(ЧастичныйUART(предел=64))
        модель = МодельБлоков()
        link.request = модель.request
        link._reset_write_state(True)

        self.assertTrue(link.write_file(b"A" * 100))
        self.assertTrue(link.write_file(b"B" * 300))
        self.assertEqual(модель.блоки, [])
        self.assertTrue(link.write_file(b"C" * 112 + b"D" * 37))
        self.assertEqual(len(модель.блоки), 1)
        self.assertEqual(
            модель.блоки[0][1],
            b"A" * 100 + b"B" * 300 + b"C" * 112,
        )
        self.assertTrue(link.close_file(True))
        self.assertEqual(len(модель.блоки), 2)
        self.assertEqual(модель.блоки[1][1], b"D" * 37)
        self.assertEqual(модель.блоки[0][0], 0)
        self.assertEqual(модель.блоки[1][0], 1)
        self.assertEqual(модель.фрагменты[-1][0], 0x53)
        self.assertEqual(модель.фрагменты[-1][1], b"")

    def test_abort_отбрасывает_остаток_без_vfs_block(self) -> None:
        link = загрузить_link(ЧастичныйUART(предел=64))
        модель = МодельБлоков()
        link.request = модель.request
        link._reset_write_state(True)

        self.assertTrue(link.write_file(b"pending"))
        self.assertTrue(link.close_file(False))

        self.assertEqual(модель.блоки, [])
        self.assertEqual(len(модель.фрагменты), 1)
        self.assertEqual(модель.фрагменты[0][0], 0x53)
        self.assertEqual(модель.фрагменты[0][1], b"\x00")


if __name__ == "__main__":
    unittest.main()
