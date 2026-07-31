"""Собрать ЕДИНЫЙ инструмент esp_tool.py для машины с подключённой ESP.

Берёт tools/esp_tool_base.py и вшивает в него содержимое python_scripts/*.py
(без комментариев — ESP8266 компилирует .py в RAM). На выходе один файл,
который копируется на хост и работает без путей к проекту.

Запуск:  python tools/make_esp_installer.py
"""
from __future__ import annotations

import ast
import base64
import io
import tokenize
from pathlib import Path


КОРЕНЬ = Path(__file__).resolve().parents[1]
СКРИПТЫ = КОРЕНЬ / "python_scripts"
ВЫХОД = КОРЕНЬ / "esp_tool.py"
БАЗА = Path(__file__).resolve().parent / "esp_tool_base.py"

# Порядок важен: main.py заливается последним, чтобы неполный набор модулей
# не остался с уже работающим автозапуском.
ФАЙЛЫ = ("wifi_ini.py", "vfs_uart.py", "ftp_server.py", "webdav_server.py", "main.py")

def убрать_комментарии(исходник: str) -> str:
    """Удалить комментарии и пустые строки для заливки в ESP8266.

    ESP8266 компилирует .py в RAM при импорте, и раздутый файл падает с
    MemoryError. Комментарии на поведение не влияют, поэтому в репозитории
    исходник остаётся с русскими пояснениями, а на устройство уходит сжатая
    версия. Результат сверяется с оригиналом по AST.
    """
    строки = исходник.splitlines(keepends=True)
    вырезать: dict[int, list[tuple[int, int]]] = {}
    поток = io.StringIO(исходник).readline
    for токен in tokenize.generate_tokens(поток):
        if токен.type == tokenize.COMMENT:
            номер = токен.start[0]
            вырезать.setdefault(номер, []).append((токен.start[1], токен.end[1]))

    готовые = []
    for номер, текст in enumerate(строки, 1):
        if номер in вырезать:
            for начало, конец in sorted(вырезать[номер], reverse=True):
                текст = текст[:начало] + текст[конец:]
            текст = текст.rstrip() + "\n"
        if not текст.strip():
            continue
        готовые.append(текст.rstrip() + "\n")
    результат = "".join(готовые)

    # Гарантия эквивалентности: комментарии не меняют дерево разбора.
    if ast.dump(ast.parse(результат)) != ast.dump(ast.parse(исходник)):
        raise SystemExit("Минификация изменила код — прервано")
    return результат


def main() -> int:
    """Собрать установщик со вшитым содержимым скриптов."""
    записи = []
    for имя in ФАЙЛЫ:
        путь = СКРИПТЫ / имя
        if not путь.is_file():
            raise SystemExit(f"Не найден {путь}")
        исходный_текст = путь.read_text(encoding="utf-8")
        сжатый = убрать_комментарии(исходный_текст)
        данные = сжатый.encode("utf-8")
        было = len(исходный_текст.encode("utf-8"))
        закодировано = base64.b64encode(данные).decode("ascii")
        # Разбиваем длинную строку base64 на части, чтобы файл оставался читаемым.
        куски = [закодировано[i : i + 96] for i in range(0, len(закодировано), 96)]
        строка = "\n        ".join(f'"{кусок}"' for кусок in куски)
        записи.append(f'    "{имя}": (\n        {строка}\n    ),')
        print(f"вшит {имя}: {было} -> {len(данные)} байт (комментарии убраны)")

    подстановка = "{\n" + "\n".join(записи) + "\n}"
    основа = БАЗА.read_text(encoding="utf-8")
    маркер = "ФАЙЛЫ: dict[str, str] = {}  # ВШИТЬ_ЗДЕСЬ"
    if маркер not in основа:
        raise SystemExit("В esp_tool_base.py не найден маркер вставки")
    ВЫХОД.write_text(
        основа.replace(маркер, "ФАЙЛЫ = " + подстановка),
        encoding="utf-8",
    )
    print(f"\nГотово: {ВЫХОД} ({ВЫХОД.stat().st_size} байт)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
