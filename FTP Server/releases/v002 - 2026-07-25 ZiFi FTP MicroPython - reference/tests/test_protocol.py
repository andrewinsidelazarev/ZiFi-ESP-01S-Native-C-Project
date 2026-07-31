from __future__ import annotations

import re
import unittest
from pathlib import Path


КОРЕНЬ = Path(__file__).resolve().parents[1]


def извлечь_ip_станции(строки: list[str]) -> str | None:
    """Смоделировать распознавание нового и старого ответа AT+CIFSR."""
    for строка in строки:
        начало = строка.lstrip(' \t\r"')
        if "STAIP" not in строка and (not начало or not начало[0].isdigit()):
            continue
        for совпадение in re.finditer(r"\d+(?:\.\d+){3}", строка):
            адрес = совпадение.group(0)
            октеты = адрес.split(".")
            if all(октет.isdigit() and 0 <= int(октет) <= 255 for октет in октеты):
                if адрес != "0.0.0.0":
                    return адрес
    return None


def разобрать_версию_at(строка: str) -> tuple[str, bool]:
    """Вернуть отображаемую версию и признак совместимости с веткой 1.7+."""
    совпадение = re.match(r"AT version:(\d+)\.(\d+)(?:\.\d+)*", строка)
    if not совпадение:
        return "Not Supported", False
    версия = строка[11:].split("(", 1)[0].strip()
    major, minor = map(int, совпадение.groups())
    поддерживается = (major, minor) >= (1, 7)
    if поддерживается:
        return версия, True
    return f"{версия} Not Supported", False


class РазборщикПассивныхIpd:
    """Модель строк +IPD,<id>,<total_len> без TCP payload в UART."""

    def __init__(self) -> None:
        self._строка = bytearray()
        self.ожидает = [0] * 5

    def передать(self, блок: bytes) -> None:
        """Передать очередную произвольно разделённую порцию строк UART."""
        for байт in блок:
            if байт != 10:
                self._строка.append(байт)
                continue
            строка = bytes(self._строка).rstrip(b"\r")
            self._строка.clear()
            совпадение = re.fullmatch(rb"\+IPD,([0-4]),(\d+)", строка)
            if совпадение:
                номер = int(совпадение.group(1))
                self.ожидает[номер] = int(совпадение.group(2))


def извлечь_ciprecvdata(ответ: bytes) -> bytes:
    """Выделить двоичный payload по длине, не интерпретируя CR/LF и +IPD внутри."""
    префикс = b"+CIPRECVDATA,"
    начало = ответ.index(префикс) + len(префикс)
    двоеточие = ответ.index(b":", начало)
    длина = int(ответ[начало:двоеточие])
    данные = ответ[двоеточие + 1 : двоеточие + 1 + длина]
    хвост = ответ[двоеточие + 1 + длина :]
    if len(данные) != длина or b"OK" not in хвост:
        raise ValueError("Неполный ответ CIPRECVDATA")
    return данные


def потоковый_stor(данные: bytes, размер_блока: int = 512) -> tuple[bytes, list[int]]:
    """Смоделировать цикл CIPRECVDATA -> APPEND без общего буфера файла."""
    файл = bytearray()
    длины: list[int] = []
    позиция = 0
    while позиция < len(данные):
        блок = данные[позиция : позиция + размер_блока]
        длины.append(len(блок))
        файл.extend(блок)
        позиция += len(блок)
    return bytes(файл), длины


def разобрать_port(текст: str) -> tuple[str, int]:
    """Разобрать аргумент PORT с теми же границами, что и сервер."""
    части = текст.split(",")
    if len(части) != 6 or any(not часть.isdigit() for часть in части):
        raise ValueError("Неверный формат PORT")
    числа = [int(часть) for часть in части]
    if any(not 0 <= число <= 255 for число in числа):
        raise ValueError("Октет вне диапазона")
    порт = числа[4] * 256 + числа[5]
    if порт == 0:
        raise ValueError("Нулевой порт")
    return ".".join(str(число) for число in числа[:4]), порт


def разобрать_eprt(текст: str) -> tuple[str, int]:
    """Разобрать IPv4-вариант EPRT и отвергнуть неправильный адрес."""
    if not текст:
        raise ValueError("Пустой EPRT")
    разделитель = текст[0]
    части = текст.split(разделитель)
    if len(части) != 5 or части[0] or части[4] or части[1] != "1":
        raise ValueError("Поддерживается только IPv4 EPRT")
    октеты = части[2].split(".")
    if len(октеты) != 4 or any(not октет.isdigit() for октет in октеты):
        raise ValueError("Неверный IPv4")
    if any(not 0 <= int(октет) <= 255 for октет in октеты):
        raise ValueError("Октет IPv4 вне диапазона")
    if not части[3].isdigit():
        raise ValueError("Неверный порт EPRT")
    порт = int(части[3])
    if not 1 <= порт <= 65535:
        raise ValueError("Порт EPRT вне диапазона")
    return ".".join(str(int(октет)) for октет in октеты), порт


def нормализовать_путь(текущий: str, новый: str) -> str:
    """Смоделировать ограничение корня FTP и обработку точек в CWD."""
    if not новый:
        raise ValueError("Пустой путь")
    части = [] if новый.startswith("/") else [x for x in текущий.split("/") if x]
    for компонент in новый.split("/"):
        if компонент in ("", "."):
            continue
        if компонент == "..":
            if части:
                части.pop()
            continue
        if len(компонент) > 63:
            raise ValueError("Слишком длинный компонент")
        части.append(компонент)
    результат = "/" + "/".join(части)
    if len(результат) > 255:
        raise ValueError("Слишком длинный путь")
    return результат


def utf8_в_cp866_wc(данные: bytes) -> bytes:
    """Преобразовать поддерживаемый FTP UTF-8 в кодировку имён Wild Commander."""
    try:
        текст = данные.decode("utf-8")
    except UnicodeDecodeError as ошибка:
        raise ValueError("Неверный UTF-8") from ошибка
    результат = bytearray()
    for символ in текст:
        код = ord(символ)
        if код < 0x80:
            результат.append(код)
        elif 0x0410 <= код <= 0x043F:
            результат.append(код - 0x0410 + 0x80)
        elif 0x0440 <= код <= 0x044F:
            результат.append(код - 0x0440 + 0xE0)
        elif код == 0x0401:
            результат.append(0xF0)
        elif код == 0x0451:
            результат.append(0xF1)
        else:
            raise ValueError("Символ отсутствует в кодировке Wild Commander")
    return bytes(результат)


def cp866_wc_в_utf8(данные: bytes) -> bytes:
    """Преобразовать русские имена Wild Commander в сетевой UTF-8."""
    текст: list[str] = []
    for байт in данные:
        if байт < 0x80:
            текст.append(chr(байт))
        elif 0x80 <= байт <= 0xAF:
            текст.append(chr(байт - 0x80 + 0x0410))
        elif 0xE0 <= байт <= 0xEF:
            текст.append(chr(байт - 0xE0 + 0x0440))
        elif байт == 0xF0:
            текст.append("Ё")
        elif байт == 0xF1:
            текст.append("ё")
        else:
            текст.append("?")
    return "".join(текст).encode("utf-8")


class ТестыПротокола(unittest.TestCase):
    def test_asm_нормализует_формат_connect(self) -> None:
        сеть = (КОРЕНЬ / "src" / "network.asm").read_text(encoding="utf-8")
        self.assertIn('db "AT+SYSMSG_CUR=0"', сеть)
        self.assertIn('db "AT+SYSMSG=0"', сеть)

    def test_asm_сбрасывает_состояние_до_listener(self) -> None:
        сеть = (КОРЕНЬ / "src" / "network.asm").read_text(encoding="utf-8")
        запуск = сеть.split("Net_Start:", 1)[1].split("Net_Stop:", 1)[0]
        self.assertEqual(запуск.count("call Server_ResetState"), 1)
        self.assertLess(
            запуск.index("call Server_ResetState"),
            запуск.index("call BuildServerCommand"),
        )

    def test_asm_не_теряет_connect_в_ожидании_at(self) -> None:
        сеть = (КОРЕНЬ / "src" / "network.asm").read_text(encoding="utf-8")
        ожидание = сеть.split("Net_ObserveWaitLine:", 1)[1].split("Deferred_SetConnect:", 1)[0]
        опрос = сеть.split("Server_Poll:", 1)[1].split("Server_ReadOnce:", 1)[0]
        отложенный = сеть.split("Deferred_ProcessConnect:", 1)[1].split(
            "Passive_NoticeLine:",
            1,
        )[0]
        self.assertIn("TokConnect", ожидание)
        self.assertIn("jp Deferred_SetConnect", ожидание)
        self.assertIn("call Deferred_ProcessConnect", опрос)
        self.assertIn("call Event_HandleConnect", отложенный)

    def test_asm_отложенный_connect_не_стирает_user(self) -> None:
        сеть = (КОРЕНЬ / "src" / "network.asm").read_text(encoding="utf-8")
        обработчик = сеть.split("Event_HandleConnect:", 1)[1].split(
            "Net_ObserveWaitLine:",
            1,
        )[0]
        обычный = обработчик.split(".accept_event:", 1)[1].split(".data_connect:", 1)[0]
        замена = обработчик.split(".replace_event:", 1)[1].split(".accept_event:", 1)[0]
        self.assertNotIn("Passive_PendingPtr", обычный)
        self.assertIn("Passive_PendingPtr", замена)

    def test_asm_connect_fail_не_считается_connect(self) -> None:
        сеть = (КОРЕНЬ / "src" / "network.asm").read_text(encoding="utf-8")
        асинхронный = сеть.split("Event_Handle:", 1)[1].split(
            "Event_HandleConnect:",
            1,
        )[0]
        синхронный = сеть.split("Net_ObserveWaitLine:", 1)[1].split(
            "Deferred_SetConnect:",
            1,
        )[0]
        проверка = сеть.split("SocketEvent_IsConnect:", 1)[1].split(
            "Deferred_SetConnect:",
            1,
        )[0]
        self.assertIn("TokConnectFail", асинхронный)
        self.assertIn("TokConnectFail", синхронный)
        self.assertIn("call SocketEvent_IsConnect", асинхронный)
        self.assertIn("call SocketEvent_IsConnect", синхронный)
        self.assertIn("cp 13", проверка)
        self.assertNotIn("TokConnect\n        call Str_Contains", сеть)

    def test_asm_не_перезагружает_esp_при_выходе(self) -> None:
        сеть = (КОРЕНЬ / "src" / "network.asm").read_text(encoding="utf-8")
        остановка = сеть.split("Net_Stop:", 1)[1].split("Net_DhcpPause:", 1)[0]
        self.assertIn("CmdServerOff", остановка)
        self.assertNotIn("CmdReset", сеть)
        self.assertNotIn('"AT+RST"', сеть)

    def test_asm_не_содержит_fallback_для_at_ниже_17(self) -> None:
        сеть = (КОРЕНЬ / "src" / "network.asm").read_text(encoding="utf-8")
        конфигурация = (КОРЕНЬ / "src" / "config.asm").read_text(encoding="utf-8")
        запуск = сеть.split("Net_Start:", 1)[1].split("Net_Stop:", 1)[0]
        таймаут = запуск.split("call BuildTimeoutCommand", 1)[1]
        self.assertNotIn('"AT+CWMODE=1"', сеть)
        self.assertNotIn('"AT+CWJAP="', конфигурация)
        self.assertNotIn("Legacy", сеть + конфигурация)
        self.assertIn("jr nz,.server_fail", таймаут)

    def test_asm_разбирает_формат_ciprecvdata_из_sdk(self) -> None:
        сеть = (КОРЕНЬ / "src" / "network.asm").read_text(encoding="utf-8")
        чтение = сеть.split("Passive_Read:", 1)[1].split("Passive_SubtractRead:", 1)[0]
        self.assertIn('TokRecvHeader:    db "+CIPRECVDATA,",0', сеть)
        self.assertIn("cp ':'", чтение)
        self.assertNotIn('"+CIPRECVDATA:"', сеть)

    def test_ip_из_cifsr(self) -> None:
        новый = ['+CIFSR:STAIP,"192.168.1.27"\r', '+CIFSR:STAMAC,"aa:bb:cc:dd:ee:ff"\r']
        старый = ['192.168.0.44\r', 'OK\r']
        ещё_нет = ['+CIFSR:APIP,"192.168.4.1"\r', '+CIFSR:STAIP,"0.0.0.0"\r']
        self.assertEqual(извлечь_ip_станции(новый), "192.168.1.27")
        self.assertEqual(извлечь_ip_станции(старый), "192.168.0.44")
        self.assertIsNone(извлечь_ip_станции(ещё_нет))

    def test_версия_at(self) -> None:
        self.assertEqual(разобрать_версию_at("AT version:1.7.6.0(Oct 24 2018)"), ("1.7.6.0", True))
        self.assertEqual(разобрать_версию_at("AT version:1.10.0.0(test)"), ("1.10.0.0", True))
        self.assertEqual(разобрать_версию_at("AT version:2.0.0.0(test)"), ("2.0.0.0", True))
        self.assertEqual(
            разобрать_версию_at("AT version:1.6.2.0(old)"),
            ("1.6.2.0 Not Supported", False),
        )
        self.assertEqual(разобрать_версию_at("SDK version:3.0.5"), ("Not Supported", False))

    def test_ipd_принимает_разорванные_строки(self) -> None:
        разборщик = РазборщикПассивныхIpd()
        for часть in (b"noise\r\n+I", b"PD,1,4096\r", b"\n+IPD,2,17\r\n"):
            разборщик.передать(часть)
        self.assertEqual(разборщик.ожидает, [0, 4096, 17, 0, 0])

    def test_ipd_обновляет_полную_длину(self) -> None:
        разборщик = РазборщикПассивныхIpd()
        разборщик.передать(b"+IPD,0,600\r\n+IPD,0,88\r\n")
        self.assertEqual(разборщик.ожидает[0], 88)

    def test_ciprecvdata_двоично_безопасен(self) -> None:
        payload = b"\x00USER\r\n+IPD,4,999\r\n\xff"
        ответ = b"\r\n+CIPRECVDATA," + str(len(payload)).encode() + b":" + payload + b"\r\nOK\r\n"
        self.assertEqual(извлечь_ciprecvdata(ответ), payload)

    def test_port(self) -> None:
        self.assertEqual(разобрать_port("192,168,1,23,7,138"), ("192.168.1.23", 1930))
        with self.assertRaises(ValueError):
            разобрать_port("192,168,1,256,7,138")
        with self.assertRaises(ValueError):
            разобрать_port("127,0,0,1,0,0")

    def test_eprt(self) -> None:
        self.assertEqual(разобрать_eprt("|1|192.168.1.23|65535|"), ("192.168.1.23", 65535))
        self.assertEqual(разобрать_eprt("|1|255.255.255.255|21|"), ("255.255.255.255", 21))
        for значение in ("|2|192.168.1.23|21|", "|1|999.1.1.1|21|", "|1|1.2.3|21|", "|1|1.2.3.4|65536|"):
            with self.subTest(значение=значение), self.assertRaises(ValueError):
                разобрать_eprt(значение)

    def test_корень_пути_нельзя_покинуть(self) -> None:
        self.assertEqual(нормализовать_путь("/games/demo", "../../../system"), "/system")
        self.assertEqual(нормализовать_путь("/games", "/music/./mods"), "/music/mods")

    def test_имя_чат_преобразуется_между_utf8_и_cp866(self) -> None:
        команда = "STOR Чат.txt".encode("utf-8")
        внутренняя = b"STOR \x97\xa0\xe2.txt"
        self.assertEqual(utf8_в_cp866_wc(команда), внутренняя)
        self.assertEqual(cp866_wc_в_utf8(внутренняя), команда)

    def test_кодировка_поддерживает_весь_русский_алфавит_и_ё(self) -> None:
        имя = "Ёжик_Съешь_ещё_этих.txt".encode("utf-8")
        self.assertEqual(cp866_wc_в_utf8(utf8_в_cp866_wc(имя)), имя)
        with self.assertRaises(ValueError):
            utf8_в_cp866_wc("цена€.txt".encode("utf-8"))

    def test_asm_перекодирует_имена_до_fat_и_обратно_для_ftp(self) -> None:
        команды = (КОРЕНЬ / "src" / "ftp_commands.asm").read_text(encoding="utf-8")
        обработчик = команды.split("Ftp_HandleCommand:", 1)[1].split(
            "Ftp_ParseCommand:",
            1,
        )[0]
        self.assertLess(
            обработчик.index("call Utf8_ToOemInPlace"),
            обработчик.index("call Ui_SetLast"),
        )
        self.assertLess(
            обработчик.index("call Utf8_ToOemInPlace"),
            обработчик.index("call Ftp_ParseCommand"),
        )
        self.assertGreaterEqual(команды.count("call Oem_CopyUtf8NoTerm"), 4)
        возможности = команды.split("Reply211Features:", 1)[1].split(
            "Reply211FeaturesLen",
            1,
        )[0]
        self.assertIn('db " UTF8"', возможности)

    def test_stor_больше_256_киб_пишется_потоком(self) -> None:
        данные = bytes(range(256)) * 4097
        результат, блоки = потоковый_stor(данные)
        self.assertEqual(результат, данные)
        self.assertGreater(len(результат), 256 * 1024)
        self.assertTrue(блоки)
        self.assertLessEqual(max(блоки), 512)


if __name__ == "__main__":
    unittest.main()
