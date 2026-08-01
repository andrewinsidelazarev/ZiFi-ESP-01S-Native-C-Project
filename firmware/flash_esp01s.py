#!/usr/bin/env python3
"""Безопасная первичная прошивка ZiFi в ESP-01S через USB-UART.

Скрипт намеренно не содержит собственной реализации протокола загрузчика.
Он проверяет выбранный образ и запускает официальный пакет ``esptool`` через
тот же интерпретатор Python. Так мы не зависим от PATH и не дублируем сложный
протокол ROM-загрузчика ESP8266.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional, Sequence, Tuple


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_FIRMWARE = SCRIPT_DIR / "firmware.bin"
FLASH_OFFSET = "0x00000"
MAX_IMAGE_SIZE = 958_448
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class FlashError(RuntimeError):
    """Понятная пользователю ошибка до или во время прошивки."""


def sha256_file(path: Path) -> str:
    """Считаем SHA-256 потоком, не загружая весь образ в heap Python."""

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(64 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def read_expected_sha(path: Path) -> Optional[str]:
    """Читаем обычный SHA256SUMS-совместимый файл рядом с firmware.bin."""

    checksum_file = path.with_name(path.name + ".sha256")
    if not checksum_file.is_file():
        return None

    try:
        fields = checksum_file.read_text(encoding="ascii").split()
    except (OSError, UnicodeError) as error:
        raise FlashError(
            f"Не удалось прочитать {checksum_file.name}: {error}"
        ) from error

    if not fields or not SHA256_RE.fullmatch(fields[0]):
        raise FlashError(f"Некорректная контрольная сумма в {checksum_file}")
    return fields[0].lower()


def validate_firmware(
    path: Path,
    expected_from_cli: Optional[str],
    allow_unverified: bool,
) -> Tuple[int, str]:
    """Проверяем, что это именно собранный для ESP-01S образ, до стирания flash."""

    if not path.is_file():
        raise FlashError(f"Файл прошивки не найден: {path}")

    size = path.stat().st_size
    if size < 16 or size > MAX_IMAGE_SIZE:
        raise FlashError(
            f"Недопустимый размер firmware.bin: {size} байт "
            f"(ожидалось 16..{MAX_IMAGE_SIZE})"
        )

    with path.open("rb") as stream:
        header = stream.read(4)

    # ESP8266 image header: E9, число сегментов, flash mode, size/frequency.
    # Для нашего ESP-01S зафиксированы DOUT (03), flash 1 MiB и 40 MHz (20).
    if len(header) != 4 or header[0] != 0xE9:
        raise FlashError("Это не загрузочный образ ESP8266: нет magic 0xE9")
    if header[2] != 0x03 or header[3] != 0x20:
        raise FlashError(
            "Образ собран не для ESP-01S DOUT/1MiB/40MHz: "
            f"header={header.hex(' ').upper()}"
        )

    actual_sha = sha256_file(path)
    expected_sha = expected_from_cli.lower() if expected_from_cli else read_expected_sha(path)

    if expected_sha is None:
        if not allow_unverified:
            raise FlashError(
                f"Нет файла {path.name}.sha256. Скопируйте комплект целиком "
                "или явно укажите --allow-unverified."
            )
    elif not SHA256_RE.fullmatch(expected_sha):
        raise FlashError("Параметр --sha256 должен содержать ровно 64 hex-символа")
    elif actual_sha != expected_sha:
        raise FlashError(
            "SHA-256 firmware.bin не совпадает. Прошивка отменена до обращения "
            f"к ESP.\nОжидалось: {expected_sha}\nПолучено:  {actual_sha}"
        )

    return size, actual_sha


def serial_ports() -> list[Tuple[str, str]]:
    """Получаем список портов через pyserial, который ставится вместе с esptool."""

    try:
        from serial.tools import list_ports
    except ImportError as error:
        raise FlashError(
            "Не найден pyserial. Установите официальный esptool командой:\n"
            f"  {Path(sys.executable).name} -m pip install --upgrade esptool"
        ) from error

    return sorted(
        (item.device, item.description or "без описания")
        for item in list_ports.comports()
    )


def resolve_port(requested: str) -> str:
    """Автовыбор разрешаем только тогда, когда найден ровно один COM-порт."""

    if requested.lower() != "auto":
        return requested

    ports = serial_ports()
    if not ports:
        raise FlashError(
            "COM-порты не найдены. Подключите USB-UART и повторите команду."
        )
    if len(ports) != 1:
        choices = "\n".join(f"  {port}: {description}" for port, description in ports)
        raise FlashError(
            "Найдено несколько портов; выберите нужный через --port:\n" + choices
        )
    return ports[0][0]


def esptool_command_names() -> Tuple[str, str, str]:
    """У esptool 5 CLI использует дефисы, старые версии — подчёркивания."""

    try:
        from importlib.metadata import PackageNotFoundError, version

        installed = version("esptool")
    except (ImportError, PackageNotFoundError):
        installed = "unknown"

    match = re.match(r"^(\d+)", installed)
    major = int(match.group(1)) if match else 5
    if major >= 5:
        return "erase-flash", "write-flash", installed
    return "erase_flash", "write_flash", installed


def printable_command(command: Sequence[str]) -> str:
    """Показываем точную команду в форме, удобной для текущей ОС."""

    if sys.platform == "win32":
        return subprocess.list2cmdline(command)
    return shlex.join(command)


def run_command(command: Sequence[str], dry_run: bool) -> None:
    """Запускаем без shell=True: имя порта и путь не могут стать shell-командой."""

    print(f"\n> {printable_command(command)}")
    if dry_run:
        return

    completed = subprocess.run(list(command), check=False)
    if completed.returncode != 0:
        raise FlashError(
            f"esptool завершился с кодом {completed.returncode}. "
            "Проверьте питание 3.3 V, RX/TX, GPIO0 и выбранный порт."
        )


def confirm_flash(port: str, firmware: Path, size: int, sha256: str, erase: bool) -> None:
    """Последняя защита от случайного стирания не того устройства."""

    print("\nБудет прошит ESP8266:")
    print(f"  порт:       {port}")
    print(f"  файл:       {firmware}")
    print(f"  размер:     {size} байт")
    print(f"  SHA-256:    {sha256}")
    print(f"  полный erase: {'ДА' if erase else 'нет'}")
    answer = input("\nДля продолжения напечатайте FLASH: ").strip()
    if answer != "FLASH":
        raise FlashError("Отменено пользователем; flash не изменялась")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Первичная UART-прошивка ZiFi ESP-01S проверенным firmware.bin",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--port",
        default="auto",
        help="COM5, /dev/ttyUSB0 или auto при единственном порте",
    )
    parser.add_argument(
        "--firmware",
        type=Path,
        default=DEFAULT_FIRMWARE,
        help="путь к firmware.bin",
    )
    parser.add_argument("--baud", type=int, default=460800, help="скорость UART загрузчика")
    parser.add_argument(
        "--erase-all",
        action="store_true",
        help="стереть весь старый MicroPython/flash перед записью",
    )
    parser.add_argument("--sha256", help="ожидаемый SHA-256 вместо sidecar-файла")
    parser.add_argument(
        "--allow-unverified",
        action="store_true",
        help="разрешить образ без firmware.bin.sha256 (не рекомендуется)",
    )
    parser.add_argument("--yes", action="store_true", help="не спрашивать слово FLASH")
    parser.add_argument(
        "--list-ports",
        action="store_true",
        help="показать последовательные порты и ничего не прошивать",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="проверить образ и показать команды без обращения к ESP",
    )
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.list_ports:
            ports = serial_ports()
            if not ports:
                print("Последовательные порты не найдены.")
            for port, description in ports:
                print(f"{port}: {description}")
            return 0

        firmware = args.firmware.expanduser().resolve()
        size, actual_sha = validate_firmware(
            firmware,
            args.sha256,
            args.allow_unverified,
        )

        # В dry-run разрешён условный порт: это удобно для проверки комплекта
        # на компьютере, к которому ESP ещё не подключён.
        port = args.port if args.dry_run and args.port.lower() == "auto" else resolve_port(args.port)

        if not args.dry_run and importlib.util.find_spec("esptool") is None:
            raise FlashError(
                "Официальный esptool не установлен. Выполните:\n"
                f"  {Path(sys.executable).name} -m pip install --upgrade esptool"
            )

        erase_command, write_command, esptool_version = esptool_command_names()
        print(f"esptool: {esptool_version}")

        if not args.yes and not args.dry_run:
            confirm_flash(port, firmware, size, actual_sha, args.erase_all)

        common = [
            sys.executable,
            "-m",
            "esptool",
            "--chip",
            "esp8266",
            "--port",
            port,
            "--baud",
            str(args.baud),
        ]

        # Полный erase нужен только при первом переходе с MicroPython. При
        # следующих UART-прошивках esptool сам стирает затрагиваемые секторы.
        if args.erase_all:
            run_command(common + [erase_command], args.dry_run)

        # Параметры DOUT/1MiB/40MHz уже находятся в заголовке проверенного BIN.
        # Не переопределяем их, чтобы записывались именно проверенные байты.
        run_command(common + [write_command, FLASH_OFFSET, str(firmware)], args.dry_run)

        if args.dry_run:
            print("\nDry-run завершён: ESP и flash не открывались.")
        else:
            print(
                "\nПрошивка и автоматическая проверка esptool завершены.\n"
                "Отключите питание, отсоедините GPIO0 от GND и включите ESP снова."
            )
        return 0

    except FlashError as error:
        print(f"\nОШИБКА: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nОтменено Ctrl+C.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
