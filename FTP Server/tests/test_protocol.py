from __future__ import annotations

import re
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


def потоковый_stor(данные: bytes, размер_блока: int = 256) -> tuple[bytes, list[int]]:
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

    def test_stor_больше_256_киб_пишется_потоком(self) -> None:
        данные = bytes(range(256)) * 4097
        результат, блоки = потоковый_stor(данные)
        self.assertEqual(результат, данные)
        self.assertGreater(len(результат), 256 * 1024)
        self.assertTrue(блоки)
        self.assertLessEqual(max(блоки), 256)

    def test_asm_не_содержит_текстового_обмена_at(self) -> None:
        """Разбор AT-строк на Z80 удалён целиком: он и был источником зависаний."""
        for имя in ("proto.asm", "vfs.asm", "zifi_uart.asm", "ftp_server.asm", "fs.asm"):
            текст = (исходник("src", имя)).read_text(encoding="utf-8")
            # Комментарии не считаем: там объясняется, почему AT-слой удалён.
            код = "\n".join(с.split(";", 1)[0] for с in текст.splitlines())
            for запрещено in ('"AT+', "+IPD", "CIPSEND", "CIPRECVDATA", "CIPSERVER",
                              "CIPSTART", "SEND OK", "TokConnect"):
                self.assertNotIn(запрещено, код, f"{имя}: остался AT-слой {запрещено}")

    def test_asm_не_содержит_ftp_протокола(self) -> None:
        """FTP разбирает ESP; на Z80 не должно остаться ни команд, ни ответов."""
        объединение = ""
        for путь in (все_исходники("src", "*.asm")):
            текст = путь.read_text(encoding="utf-8")
            объединение += "\n".join(с.split(";", 1)[0] for с in текст.splitlines())
        for запрещено in ('"USER"', '"RETR"', '"STOR"', "220 ZiFi", "550 File", "226 "):
            self.assertNotIn(запрещено, объединение)

    def test_asm_формат_пакета_совпадает_с_esp(self) -> None:
        """SYNC, предел payload и коды команд обязаны совпадать с прошивкой."""
        proto = (исходник("src", "proto.asm")).read_text(encoding="utf-8")
        self.assertIn("PROTO_SYNC      equ #5A", proto)
        self.assertIn("PROTO_MAX       equ 1024", proto)
        for строка in ("CMD_WIFI_INI    equ #03", "CMD_PING        equ #04",
                       "CMD_FTP_START   equ #06", "CMD_UPDATE_START equ #08",
                       "CMD_UPDATE_STOP equ #09", "RESP_UPDATE_START equ #88",
                       "RESP_UPDATE_STOP equ #89", "RESP_READY      equ #F0",
                       "EVT_FTP_CLIENT  equ #60", "EVT_FTP_COMMAND equ #61",
                       "RESP_ERROR      equ #EE", "RESP_ACK        equ #FE"):
            self.assertIn(строка, proto)

    def test_asm_показывает_клиента_и_последнюю_ftp_команду(self) -> None:
        сервер = (исходник("src", "ftp_server.asm")).read_text(encoding="utf-8")
        цикл = сервер.split("Vfs_Serve:", 1)[1].split("; --- данные", 1)[0]
        self.assertIn("cp EVT_FTP_CLIENT", цикл)
        self.assertIn("cp EVT_FTP_COMMAND", цикл)
        self.assertIn("call Ui_SetClient", цикл)
        self.assertIn("call Ui_SetLast", цикл)
        self.assertIn("call Ui_Draw", цикл)
        self.assertIn("call Utf8_ToOemInPlace", цикл)

    def test_asm_отвечает_на_все_файловые_запросы(self) -> None:
        """Каждая команда VFS из link.py должна иметь обработчик в плагине."""
        vfs = (исходник("src", "vfs.asm")).read_text(encoding="utf-8")
        for код, метка in (("#40", "Vfs_Stat"), ("#41", "Vfs_OpenDir"), ("#42", "Vfs_ReadDir"),
                           ("#50", "Vfs_Open"), ("#51", "Vfs_Read"), ("#52", "Vfs_Write"),
                           ("#53", "Vfs_Close"), ("#54", "Vfs_Delete"),
                           ("#55", "Vfs_Mkdir"), ("#56", "Vfs_Block")):
            self.assertIn(код, vfs)
            self.assertIn(метка + ":", vfs)
            self.assertIn("jp z," + метка, vfs)

    def test_asm_mkdir_использует_api_73_improved(self) -> None:
        """MKD должен дойти до WC_MKDIR с именем без служебного префикса."""
        vfs = (исходник("src", "vfs.asm")).read_text(encoding="utf-8")
        # Коды команд VFS переехали из link.py в zvfs.py: файловый клиент
        # вынесен отдельным модулем, чтобы не занимать кучу платы, пока
        # FTP не поднят. Проверяем там, где они теперь объявлены.
        link = (исходник("python_scripts", "zvfs.py")).read_text(encoding="utf-8")
        mkdir = vfs.split("Vfs_Mkdir:", 1)[1].split("; --- данные", 1)[0]
        self.assertIn("CMD_VFS_MKDIR = 0x55", link)
        self.assertIn("VFS_MKDIR       equ #55", vfs)
        self.assertIn("call Vfs_TakePath", mkdir)
        self.assertIn("call Vfs_SplitPath", mkdir)
        self.assertIn("ld hl,VfsName", mkdir)
        self.assertIn("call WC_MKDIR", mkdir)
        self.assertIn("ld a,VFS_MKDIR", mkdir)

    def test_asm_запись_только_через_mkfile_и_append(self) -> None:
        """WC умеет лишь создать пустой файл и дописать в конец — иного пути нет."""
        vfs = (исходник("src", "vfs.asm")).read_text(encoding="utf-8")
        self.assertIn("call WC_MKFILE", vfs)
        self.assertIn("ld a,FN_APPEND", vfs)
        self.assertIn("call WC_API", vfs)
        self.assertNotIn("WC_SAVE512", vfs)

    def test_asm_разделяет_raw_512_wire_256_и_append_16k(self) -> None:
        """512 байт кодируются отдельно, UART ACK идёт <=256, SD — по 16 КиБ."""
        vfs = (исходник("src", "vfs.asm")).read_text(encoding="utf-8")
        header = (исходник("src", "wc_header.inc")).read_text(encoding="utf-8")
        # Коды команд VFS переехали из link.py в zvfs.py: файловый клиент
        # вынесен отдельным модулем, чтобы не занимать кучу платы, пока
        # FTP не поднят. Проверяем там, где они теперь объявлены.
        link = (исходник("python_scripts", "zvfs.py")).read_text(encoding="utf-8")
        self.assertIn("VFS_WIRE_SIZE   equ 256", vfs)
        self.assertIn("VFS_BLOCK_SIZE  equ #0200", vfs)
        self.assertIn("VFS_APPEND_SIZE equ #4000", vfs)
        self.assertIn("VfsCompBuf:     ds VFS_BLOCK_SIZE", vfs)
        self.assertIn("db 2", header)
        self.assertIn("CMD_VFS_BLOCK = 0x56", link)
        self.assertIn("VFS_BLOCK       equ #56", vfs)
        self.assertIn("call Vfs_WriteFlush", vfs)
        self.assertIn("ld a,FN_APPEND", vfs)
        закрытие = vfs.split("Vfs_Close:", 1)[1].split("Vfs_Delete:", 1)[0]
        self.assertIn("call Vfs_WriteFlush", закрытие)
        self.assertIn("ld a,(ProtoBuf)", закрытие, "CLOSE [0] должен отменять остаток")
        после_flush = закрытие.split("call Vfs_WriteFlush", 1)[1].split(
            ".failed:", 1
        )[0]
        self.assertIn(
            "ld c,VFS_OK",
            после_flush,
            "WC_APPEND меняет BC: успешный CLOSE обязан заново поставить статус 0",
        )

    def test_asm_lz4_без_словаря_и_crc16(self) -> None:
        vfs = (исходник("src", "vfs.asm")).read_text(encoding="utf-8")
        декодер = vfs.split("Vfs_Lz4Decode:", 1)[1].split("Vfs_Crc16:", 1)[0]
        crc = vfs.split("Vfs_Crc16:", 1)[1].split("Vfs_MapData:", 1)[0]
        self.assertIn("ld hl,(VfsLzProduced)", декодер)
        self.assertIn("sbc hl,de", декодер)
        self.assertIn("ldir", декодер.lower())
        self.assertNotIn("dictionary", декодер.lower())
        self.assertIn("ld de,#FFFF", crc)
        self.assertIn("xor #10", crc)
        self.assertIn("xor #21", crc)

    def test_asm_16k_trampoline_не_вызывает_исчезнувшую_code_page(self) -> None:
        vfs = (исходник("src", "vfs.asm")).read_text(encoding="utf-8")
        api = (исходник("src", "wc_api.inc")).read_text(encoding="utf-8")
        tramp = vfs.split("Vfs_WriteFlush_C:", 1)[1].split(
            "Vfs_WriteFlush_Resume:", 1
        )[0]
        self.assertIn("FN_MNG8_PL  equ #4F", api)
        self.assertIn("jp Vfs_WriteFlush_C + #4000", vfs)
        self.assertIn("ld hl,#8000", tramp)
        self.assertIn("ld a,FN_APPEND", tramp)
        self.assertGreaterEqual(tramp.count("call WC_API"), 3)
        self.assertNotIn("call WC_APPEND", tramp)
        self.assertNotIn("call WC_MNG8_PL", tramp)

    def test_proto_принимает_uart_через_inir_burst(self) -> None:
        proto = (исходник("src", "proto.asm")).read_text(encoding="utf-8")
        uart = (исходник("src", "zifi_uart.asm")).read_text(encoding="utf-8")
        poll = proto.split("Proto_Poll:", 1)[1].split("Proto_GetByte:", 1)[0]
        get_byte = proto.split("Proto_GetByte:", 1)[1].split("Proto_AddCsum:", 1)[0]
        burst = uart.split("ZiFi_ReadBurst:", 1)[1].split("ZiFi_PutChar:", 1)[0]
        self.assertIn("call Proto_GetByte", poll)
        self.assertNotIn("call ZiFi_GetChar", poll)
        self.assertIn("call ZiFi_ReadBurst", get_byte)
        self.assertIn("inir", burst.lower())
        self.assertIn("ProtoBurstBuf:  ds #BF", proto)

    def test_asm_mkfile_использует_abi_wildcommander_improved(self) -> None:
        """API 72 ждёт [attr][size_le32][name,0], а не имя перед размером."""
        vfs = (исходник("src", "vfs.asm")).read_text(encoding="utf-8")
        сборка = vfs.split("Vfs_BuildMkFile:", 1)[1].split("Vfs_Read:", 1)[0]
        код = "\n".join(
            строка.split(";", 1)[0].strip() for строка in сборка.splitlines()
        )
        обязательный_порядок = (
            "ld de,MkFileBuffer",
            "xor a",
            "ld (de),a",
            "inc de",
            "ld b,4",
            ".zero_size:",
            "ld (de),a",
            "inc de",
            "djnz .zero_size",
            "ld hl,VfsName",
            "jp Vfs_CopyZ",
        )
        позиция = -1
        for строка in обязательный_порядок:
            следующая = код.find(строка, позиция + 1)
            self.assertGreater(
                следующая,
                позиция,
                f"Нарушен ABI MKFILE возле {строка}",
            )
            позиция = следующая

        запись = vfs.split(".for_write:", 1)[1].split("Vfs_BuildMkFile:", 1)[0]
        self.assertIn("call Vfs_BuildMkFile", запись)
        self.assertLess(
            запись.index("call Vfs_BuildMkFile"),
            запись.index("call WC_MKFILE"),
        )
        self.assertLess(
            запись.index("call WC_MKFILE"),
            запись.rindex("call WC_FENTRY"),
            "после создания нужен новый FENTRY для контекста APPEND",
        )

    def test_asm_ini_уходит_на_esp_целиком(self) -> None:
        """Z80 не разбирает zifi.ini: он отдаёт байты, разбирает MicroPython."""
        сервер = (исходник("src", "ftp_server.asm")).read_text(encoding="utf-8")
        запуск = сервер.split("Link_Start:", 1)[1].split("Link_WaitLong:", 1)[0]
        self.assertIn("ld hl,IniBuffer", запуск)
        self.assertIn("ld bc,(IniLength)", запуск)
        self.assertIn("CMD_WIFI_INI", запуск)

    def test_asm_долгий_ответ_ждётся_по_ready_а_не_по_часам(self) -> None:
        """Длительность операций ESP заранее неизвестна.

        Угаданные пределы уже давали ложную ошибку «Wi-Fi не подключился», хотя
        модуль просто ещё не закончил. Поэтому ждать надо сам ответ, а живость
        проверять пингом: пришёл READY — ESP работает, ожидание продолжается.
        """
        сервер = (исходник("src", "ftp_server.asm")).read_text(encoding="utf-8")
        ожидание = сервер.split("Link_WaitResult:", 1)[1].split("Link_Stop:", 1)[0]
        self.assertIn("CMD_PING", ожидание, "живость обязана проверяться пингом")
        self.assertIn("RESP_READY", ожидание, "признак жизни — именно READY")
        # Ни одного пути выхода по исчерпанию времени: только ответ или молчание.
        self.assertIn("LinkSilence", ожидание)
        for мёртвое in ("LINK_WAIT_WIFI", "LINK_WAIT_FTP", "LINK_WAIT_FAST"):
            self.assertNotIn(мёртвое, сервер, f"вернулся угаданный предел {мёртвое}")
        # Долгие ответы ждём одинаково, без индивидуальных «часов».
        for ответ in ("RESP_WIFI_INI", "RESP_FTP_START", "RESP_SYS_INFO"):
            позиция = сервер.index(ответ + "\n")
            хвост = сервер[позиция:позиция + 200]
            self.assertIn("call Link_WaitResult", хвост, f"{ответ} ждут не по READY")

    def test_asm_показывает_версию_прошивки_esp(self) -> None:
        """Строку версии раньше давал AT+GMR; теперь её берём из SYS_INFO."""
        сервер = (исходник("src", "ftp_server.asm")).read_text(encoding="utf-8")
        запуск = сервер.split("Link_Start:", 1)[1].split("Link_WaitResult:", 1)[0]
        self.assertIn("CMD_SYS_INFO", запуск)
        self.assertIn("call Ui_SetFirmware", запуск)
        интерфейс = (исходник("src", "ui.asm")).read_text(encoding="utf-8")
        self.assertIn("UiFirmwareSilent", интерфейс, "нужна пометка о молчащем ESP")
        self.assertNotIn("ESP AT firmware", интерфейс, "формулировки про AT устарели")


if __name__ == "__main__":
    unittest.main()
