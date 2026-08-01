from __future__ import annotations

import hashlib
import math
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src"
WMF = ROOT / "build" / "ZIFIWDAV.WMF"
NATIVE = ROOT.parent
FTP_PLUGIN = NATIVE / "FTP Server"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def code_without_comments(text: str) -> str:
    return "\n".join(line.split(";", 1)[0] for line in text.splitlines())


def comment_of(line: str) -> str:
    in_string = False
    for index, character in enumerate(line):
        if character == '"':
            in_string = not in_string
        elif character == ";" and not in_string:
            return line[index + 1 :].strip()
    return ""


def verify_utf8_and_comments() -> None:
    files = sorted(SOURCE.glob("*.asm")) + sorted(SOURCE.glob("*.inc"))
    require(bool(files), "Исходники ASM не найдены")
    for path in files:
        text = path.read_text(encoding="utf-8")
        for line_number, line in enumerate(text.splitlines(), 1):
            comment = comment_of(line)
            if not re.search(r"[A-Za-zА-Яа-яЁё]", comment):
                continue
            require(
                bool(re.search(r"[А-Яа-яЁё]", comment)),
                f"{path.name}:{line_number}: комментарий без русского текста",
            )

    for path in (
        ROOT / "README.md",
        ROOT / "zifi.ini.example",
        ROOT / "tests" / "test_webdav_plugin.py",
        ROOT / "tools" / "verify_build.py",
    ):
        path.read_text(encoding="utf-8")


def verify_sources() -> None:
    main = (SOURCE / "main.asm").read_text(encoding="utf-8")
    server = (SOURCE / "webdav_server.asm").read_text(encoding="utf-8")
    ui = (SOURCE / "ui.asm").read_text(encoding="utf-8")
    vfs = (SOURCE / "vfs.asm").read_text(encoding="utf-8")
    fs = (SOURCE / "fs.asm").read_text(encoding="utf-8")

    require('INCLUDE "webdav_server.asm"' in main,
            "main.asm не включает точку входа WebDAV")
    require('SAVEBIN "../build/ZIFIWDAV.WMF"' in main,
            "main.asm сохраняет неверный WMF")

    executable = code_without_comments(server)
    require("ld a,CMD_FTP_START" in executable,
            "WebDAV обязан запускаться совместимой командой FTP_START")
    require("ld a,CMD_FTP_STOP" in executable,
            "WebDAV обязан останавливаться совместимой командой FTP_STOP")
    require("CMD_WEBDAV" not in executable.upper(),
            "В UART-контракте нет отдельной команды WebDAV")
    require(bool(re.search(r"LinkCompanionFtpPort:\s*\n\s*dw 21", server)),
            "Companion FTP должен использовать порт 21")
    require(bool(re.search(r"LinkWebDavPort:\s*dw 80", server)),
            "WebDAV должен показывать фактический порт 80")
    require("ld hl,(LinkWebDavPort)" in ui,
            "Поле Port не связано с портом WebDAV")

    for command, label in (
        ("#40", "Vfs_Stat"),
        ("#41", "Vfs_OpenDir"),
        ("#42", "Vfs_ReadDir"),
        ("#50", "Vfs_Open"),
        ("#51", "Vfs_Read"),
        ("#52", "Vfs_Write"),
        ("#53", "Vfs_Close"),
        ("#54", "Vfs_Delete"),
        ("#55", "Vfs_Mkdir"),
        ("#56", "Vfs_Block"),
    ):
        require(f"jp z,{label}" in vfs,
                f"Нет обработчика файловой команды {command}")

    forbidden_io = re.compile(r"\b(?:in|out|inir|indr|outi|otir)\b", re.I)
    for name, text in (("vfs.asm", vfs), ("fs.asm", fs)):
        for line_number, line in enumerate(text.splitlines(), 1):
            code = line.split(";", 1)[0]
            require(forbidden_io.search(code) is None,
                    f"{name}:{line_number}: прямой портовый ввод-вывод")

    for name in ("fs.asm", "vfs.asm"):
        require(
            (SOURCE / name).read_bytes()
            == (FTP_PLUGIN / "src" / name).read_bytes(),
            f"{name} разошёлся с проверенным файловым трактом FTP-плагина",
        )

    native_main = (NATIVE / "src" / "main.cpp").read_text(encoding="utf-8")
    native_header = (
        NATIVE / "include" / "zifi" / "webdav_server.hpp"
    ).read_text(encoding="utf-8")
    require("webdav_.start(WebDavServer::kDefaultPort" in native_main,
            "Native-прошивка больше не запускает WebDAV вместе с FTP")
    require("static constexpr uint16_t kDefaultPort = 80" in native_header,
            "Порт Native WebDAV больше не равен 80")

    for name in ("webdav_server.asm", "vfs.asm", "fs.asm"):
        code = code_without_comments((SOURCE / name).read_text(encoding="utf-8"))
        for marker in (
            '"AT+', "+IPD", "CIPSEND", "CIPRECVDATA", "CIPSERVER", "CIPSTART"
        ):
            require(marker not in code, f"{name}: остался текстовый AT-слой {marker}")


def verify_wmf(path: Path) -> tuple[int, str]:
    require(path.is_file(), f"Не найден файл {path}")
    data = path.read_bytes()
    require(len(data) > 512, "WMF короче заголовка")
    require(data[:16] == bytes(16), "Нарушен резерв начала заголовка")
    require(data[16:32] == b"WildCommanderMDL", "Неверная сигнатура WMF")
    require(data[32] == 0x0A, "Неверная версия формата WMF")
    require(data[33] == 0, "Ненулевой резервный байт +33")
    require(data[34] == 2, "Плагину нужны code-page и raw-буфер")
    require(data[35] == 0, "Страница кода должна подключаться к #8000")

    code_size = len(data) - 512
    blocks = math.ceil(code_size / 512)
    require(data[36] == 0, "Код должен загружаться из страницы 0")
    require(data[37] == blocks, "В заголовке неверно число блоков кода")
    require(data[38:48] == bytes(10), "Неиспользуемые дескрипторы не очищены")
    require(data[48:165] == bytes(117), "Нарушен резерв заголовка +48..+164")
    require(
        data[165:197].rstrip(b" ") == b"ZiFi WebDAV Server v0.1",
        "Неверное имя плагина",
    )
    require(data[197] == 0x03, "Плагин должен запускаться из меню F10")
    require(data[198:512] == bytes(314), "Нарушен хвост заголовка")
    require(0 < code_size <= 0x4000,
            "Код не помещается в страницу #8000..#BFFF")

    for literal in (
        b"zifi.ini",
        b"ZiFi WebDAV Server",
        b"PROPFIND GET HEAD PUT DELETE MKCOL",
        b"companion FTP listener on port 21",
    ):
        require(literal in data, f"В WMF отсутствует литерал {literal!r}")

    for forbidden in (
        b"AT+GMR",
        b"AT+CIPMUX",
        b"AT+CIPSERVER",
        b"AT+CIPSEND",
        b"AT+CIPRECVDATA",
        b"AT+CIPSTART",
        b"+IPD",
        b"220 ZiFi FTP ready",
    ):
        require(forbidden not in data,
                f"В WMF остался удалённый сетевой слой {forbidden!r}")

    return code_size, hashlib.sha256(data).hexdigest()


def main() -> int:
    path = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else WMF
    verify_utf8_and_comments()
    verify_sources()
    code_size, digest = verify_wmf(path)
    print(f"WMF проверен: {path}")
    print(f"Размер файла: {path.stat().st_size} байт; код: {code_size} байт")
    print(f"SHA-256: {digest}")
    print("WebDAV: Native port 80; совместимый FTP_START/FTP_STOP")
    print("FAT: проверенный VFS-тракт Wild Commander без прямого доступа к SD")
    print("Комментарии и документация: UTF-8, русский текст")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(f"Ошибка проверки: {error}", file=sys.stderr)
        raise SystemExit(1)
