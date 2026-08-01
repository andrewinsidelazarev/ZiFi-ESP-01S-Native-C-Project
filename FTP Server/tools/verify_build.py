from __future__ import annotations

import hashlib
import math
import re
import sys
from pathlib import Path


КОРЕНЬ = Path(__file__).resolve().parents[1]
ПУТЬ_WMF = КОРЕНЬ / "build" / "ZIFIFTP.WMF"
# Общие Z80/MicroPython-исходники берём из соседнего эталонного проекта, а
# проверяем именно update.sna, который публикуется в текущем native-проекте.
ОБЩЕЕ = КОРЕНЬ.parent.parent / "ZiFi Micro Python" / "Firmware"
ПУТЬ_UPDATE = КОРЕНЬ.parent / "firmware" / "update.sna"
КАТАЛОГ_ИСХОДНИКОВ = КОРЕНЬ / "src"
# proto.asm и zifi_uart.asm общие для проектов ZiFi и лежат в эталоне.
# Ищем файл сначала у себя, затем в общей части.
ОБЩИЕ_ИСХОДНИКИ = ОБЩЕЕ / "src"


def исходник(имя):
    путь = КАТАЛОГ_ИСХОДНИКОВ / имя
    return путь if путь.is_file() else ОБЩИЕ_ИСХОДНИКИ / имя


def все_исходники(маска):
    return (sorted(КАТАЛОГ_ИСХОДНИКОВ.glob(маска))
            + sorted(ОБЩИЕ_ИСХОДНИКИ.glob(маска)))


def проверить(условие: bool, сообщение: str) -> None:
    """Завершить проверку с понятным описанием нарушенного условия."""
    if not условие:
        raise AssertionError(сообщение)


def извлечь_комментарий(строка: str) -> str:
    """Найти точку с запятой вне строкового литерала ассемблера."""
    в_строке = False
    for номер, символ in enumerate(строка):
        if символ == '"':
            в_строке = not в_строке
        elif символ == ";" and not в_строке:
            return строка[номер + 1 :].strip()
    return ""


def проверить_utf8_и_комментарии() -> None:
    """Проверить кодировку и наличие русского текста во всех комментариях ASM."""
    исходники = все_исходники("*.asm") + все_исходники("*.inc")
    проверить(bool(исходники), "Исходники ASM не найдены")
    for путь in исходники:
        текст = путь.read_text(encoding="utf-8")
        for номер, строка in enumerate(текст.splitlines(), 1):
            комментарий = извлечь_комментарий(строка)
            if not re.search(r"[A-Za-zА-Яа-яЁё]", комментарий):
                continue
            проверить(
                bool(re.search(r"[А-Яа-яЁё]", комментарий)),
                f"{путь.name}:{номер}: комментарий без русского текста",
            )

    для_utf8 = [КОРЕНЬ / "README.md", КОРЕНЬ / "zifi.ini.example"]
    для_utf8 += sorted((КОРЕНЬ / "tests").glob("*.py"))
    для_utf8 += sorted((КОРЕНЬ / "tools").glob("*.py"))
    for путь in для_utf8:
        путь.read_text(encoding="utf-8")


def проверить_fat_api() -> None:
    """Проверить, что файловый доступ идёт только через DOS API Wild Commander.

    Плагин переведён с текстовых AT-команд на двоичный протокол: сеть, TCP и сам
    протокол FTP теперь на стороне MicroPython, а на Z80 остались только
    файловые операции. Поэтому здесь проверяется новая архитектура.
    """
    имена = ("config.asm", "vfs.asm", "fs.asm")
    запрещено = re.compile(r"\b(?:in|out|inir|indr|outi|otir)\b", re.IGNORECASE)
    файловый_код = ""
    for имя in имена:
        путь = исходник(имя)
        текст = путь.read_text(encoding="utf-8")
        файловый_код += текст
        for номер, строка in enumerate(текст.splitlines(), 1):
            код = строка.split(";", 1)[0]
            проверить(
                запрещено.search(код) is None,
                f"{имя}:{номер}: прямой портовый ввод-вывод в файловом модуле",
            )

    for имя in ("WC_STREAM", "WC_FENTRY", "WC_ADIR", "WC_FINDNEXT", "WC_GFILE",
                "WC_GDIR", "WC_LOAD512", "WC_MKFILE", "WC_MKDIR",
                "WC_DELETE"):
        проверить(f"call {имя}" in файловый_код, f"Нет обязательного вызова {имя}")

    # Запись ограничена самим API: создать пустой файл и дописывать в конец.
    vfs = (исходник("vfs.asm")).read_text(encoding="utf-8")
    проверить("call WC_MKFILE" in vfs and "ld a,FN_APPEND" in vfs,
              "Запись обязана идти через MKFILE и APPEND")
    проверить("WC_SAVE512" not in vfs,
              "Перезаписи середины файла в API нет, SAVE512 использовать нельзя")
    mkfile = vfs.split("Vfs_BuildMkFile:", 1)[1].split("Vfs_Read:", 1)[0]
    проверить(
        "ld b,4" in mkfile
        and "djnz .zero_size" in mkfile
        and mkfile.index("ld b,4") < mkfile.index("ld hl,VfsName"),
        "MKFILE обязан получать [атрибут][размер LE32][имя,0]",
    )
    запись = vfs.split(".for_write:", 1)[1].split("Vfs_BuildMkFile:", 1)[0]
    проверить(
        запись.index("call Vfs_BuildMkFile")
        < запись.index("call WC_MKFILE")
        < запись.rindex("call WC_FENTRY"),
        "Перед MKFILE нужен правильный ABI, после него новый FENTRY для APPEND",
    )

    # Никакого текстового обмена: только код, комментарии не считаем.
    for имя in ("proto.asm", "vfs.asm", "zifi_uart.asm", "ftp_server.asm", "fs.asm"):
        текст = (исходник(имя)).read_text(encoding="utf-8")
        код = "\n".join(с.split(";", 1)[0] for с in текст.splitlines())
        for след in ('"AT+', "+IPD", "CIPSEND", "CIPRECVDATA", "CIPSERVER", "CIPSTART"):
            проверить(след not in код, f"{имя}: остался текстовый AT-слой {след}")

    # Протокол обязан совпадать с прошивкой ESP.
    proto = (исходник("proto.asm")).read_text(encoding="utf-8")
    проверить("PROTO_SYNC      equ #5A" in proto, "Неверный байт синхронизации")
    проверить("PROTO_MAX       equ 1024" in proto, "Предел payload должен совпадать с ESP")

    # Все файловые запросы ESP должны иметь обработчик.
    for код_команды, метка in (("#40", "Vfs_Stat"), ("#41", "Vfs_OpenDir"),
                               ("#42", "Vfs_ReadDir"), ("#50", "Vfs_Open"),
                               ("#51", "Vfs_Read"), ("#52", "Vfs_Write"),
                               ("#53", "Vfs_Close"), ("#54", "Vfs_Delete"),
                               ("#55", "Vfs_Mkdir"), ("#56", "Vfs_Block")):
        проверить(f"jp z,{метка}" in vfs, f"Нет обработчика файлового запроса {код_команды}")
    # Файловый клиент вынесен из link.py в zvfs.py ради меньшего пика heap.
    zvfs = (ОБЩЕЕ / "python_scripts" / "zvfs.py").read_text(encoding="utf-8")
    проверить(
        "CMD_VFS_MKDIR = 0x55" in zvfs and "VFS_MKDIR       equ #55" in vfs,
        "Код VFS_MKDIR не совпадает между ESP и Z80",
    )

    # zifi.ini отдаётся целиком: разбор строк выполняет ESP.
    сервер = (исходник("ftp_server.asm")).read_text(encoding="utf-8")
    запуск = сервер.split("Link_Start:", 1)[1].split("Link_WaitLong:", 1)[0]
    проверить("ld hl,IniBuffer" in запуск and "CMD_WIFI_INI" in запуск,
              "Плагин обязан отдавать zifi.ini целиком")


def проверить_wmf(путь: Path) -> tuple[int, str]:
    """Проверить структуру заголовка, размер страницы кода и ключевые литералы."""
    проверить(путь.is_file(), f"Не найден файл {путь}")
    данные = путь.read_bytes()
    проверить(len(данные) > 512, "Файл WMF короче заголовка")
    проверить(данные[:16] == bytes(16), "Нарушен резерв в начале заголовка")
    проверить(данные[16:32] == b"WildCommanderMDL", "Неверная сигнатура WMF")
    проверить(данные[32] == 0x0A, "Неверная версия формата плагина")
    проверить(данные[33] == 0, "Ненулевой резервный байт +33")
    проверить(данные[34] == 2, "Плагину нужны code-page и raw-буфер 16 КиБ")
    проверить(данные[35] == 0, "В окно #8000 должна включаться страница 0")

    размер_кода = len(данные) - 512
    блоки = math.ceil(размер_кода / 512)
    проверить(данные[36] == 0, "Код должен загружаться в страницу 0")
    проверить(данные[37] == блоки, "В заголовке неверно указано число блоков кода")
    проверить(данные[38:48] == bytes(10), "Неиспользуемые описатели блоков не очищены")
    проверить(данные[48:165] == bytes(117), "Нарушен резерв заголовка +48..+164")
    проверить(
        данные[165:197].rstrip(b" ") == b"ZiFi FTP Server v0.11",
        "Неверное имя плагина",
    )
    проверить(данные[197] == 0x03, "Плагин должен запускаться из меню F10")
    проверить(данные[198:512] == bytes(314), "Нарушен резерв до конца заголовка")
    проверить(0 < размер_кода <= 0x4000, "Код не помещается в страницу #8000..#BFFF")

    # Литералы новой архитектуры: текстовых AT-команд в образе быть не должно.
    литералы = (
        b"zifi.ini",
        b"ZiFi FTP Server",
    )
    for литерал in литералы:
        проверить(литерал in данные, f"В WMF отсутствует литерал {литерал!r}")

    for запрещённый in (
        b"AT+GMR",
        b"AT+CIPMUX",
        b"AT+CIPSERVER",
        b"AT+CIPSEND",
        b"AT+CIPRECVDATA",
        b"AT+CIPSTART",
        b"+IPD",
        b"220 ZiFi FTP ready",
        b"USER",
        b"RETR",
        b"STOR",
    ):
        проверить(
            запрещённый not in данные,
            f"В WMF остался текстовый слой {запрещённый!r}: сеть и FTP теперь на ESP",
        )

    # Учётные данные FTP теперь ЗАДАЁТ ПЛАГИН и передаёт их ESP в FTP_START:
    # сменить логин или пароль можно пересборкой WMF, без перепрошивки модуля.
    # Поэтому пара обязана присутствовать в образе, а не отсутствовать.
    проверить(
        bytes((122, 120, 0, 122, 120, 0)) in данные,
        "В WMF нет пары логин/пароль для FTP_START",
    )
    for запрещённый_ключ in (
        b"ftp_user:",
        b"ftp_password:",
        b"ftp_port:",
        b"ftp_timeout:",
    ):
        проверить(
            запрещённый_ключ not in данные,
            f"В WMF остался незапрошенный ключ {запрещённый_ключ!r}",
        )

    # Слой FTP-протокола на Z80 удалён вместе с файлом ftp_commands.asm.
    проверить(
        not (КАТАЛОГ_ИСХОДНИКОВ / "ftp_commands.asm").exists(),
        "ftp_commands.asm должен быть удалён: FTP разбирает ESP",
    )
    проверить(
        not (КАТАЛОГ_ИСХОДНИКОВ / "network.asm").exists(),
        "network.asm должен быть удалён: сеть на стороне ESP",
    )

    сумма = hashlib.sha256(данные).hexdigest()
    return размер_кода, сумма


def проверить_update_sna(путь: Path) -> str:
    """Проверить отдельный snapshot, включающий только режим обновления."""
    проверить(путь.is_file(), f"Не найден файл {путь}")
    данные = путь.read_bytes()
    проверить(len(данные) == 49179, "update.sna должен быть обычным 48K SNA")
    for литерал in (
        b"ZiFi network updater",
        b"Build: u5-reset-first",
        b"Resetting ESP",
        b"py esp_tool.py --net <IP>",
        b"ANY KEY = stop updater",
    ):
        проверить(литерал in данные, f"В update.sna отсутствует {литерал!r}")

    текст_update = (исходник("update.asm")).read_text(encoding="utf-8")
    код = "\n".join(строка.split(";", 1)[0] for строка in текст_update.splitlines())
    проверить("CMD_SYS_RESET" in код, "update.sna не перезапускает ESP")
    проверить("CMD_UPDATE_START" in код, "update.sna не запускает updater")
    проверить("CMD_UPDATE_STOP" in код, "update.sna не умеет остановить updater")
    проверить(
        код.index("CMD_SYS_RESET") < код.index("CMD_UPDATE_START"),
        "update.sna запускает updater до перезапуска ESP",
    )
    reset = текст_update.split("ResetEsp:", 1)[1].split(
        "StartNetworkUpdater:", 1
    )[0]
    проверить("RESP_ACK" in reset and "jp WaitReady" in reset,
              "update.sna не ждёт ACK и новую READY после SYS_RESET")
    проверить("WaitAnyKey:" in код, "update.sna не ждёт любую клавишу")
    проверить("ld bc,#FEFE" in код and "ld d,8" in код and "rlc b" in код,
              "update.sna не сканирует все восемь полустрок клавиатуры")
    for запрещено in (
        "EnterRaw", "RawExec", "InstallPayload", "UpdateCommandTable",
        "update_payload.inc", "ZiFi_PutBlock", "RawReset",
    ):
        проверить(запрещено not in текст_update,
                  f"update.sna не должен содержать {запрещено}")
    проверить("CMD_FTP_START" not in код, "update.sna не должен запускать FTP")
    проверить("CMD_WIFI_INI" not in код, "В update.sna нельзя вшивать Wi-Fi конфиг")
    return hashlib.sha256(данные).hexdigest()


def main() -> int:
    """Выполнить все проверки и вывести краткий отчёт."""
    путь = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ПУТЬ_WMF
    проверить_utf8_и_комментарии()
    проверить_fat_api()
    размер_кода, сумма = проверить_wmf(путь)
    сумма_update = проверить_update_sna(ПУТЬ_UPDATE)
    print(f"WMF проверен: {путь}")
    print(f"Размер файла: {путь.stat().st_size} байт; код: {размер_кода} байт")
    print(f"SHA-256: {сумма}")
    print(f"update.sna проверен: {ПУТЬ_UPDATE}")
    print(f"SHA-256 update.sna: {сумма_update}")
    print("FAT: только встроенный драйвер Wild Commander; прямых портов SD нет")
    print("Комментарии и документация: UTF-8, русский текст")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as ошибка:
        print(f"Ошибка проверки: {ошибка}", file=sys.stderr)
        raise SystemExit(1)
