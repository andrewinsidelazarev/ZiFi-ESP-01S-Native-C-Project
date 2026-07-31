"""Собрать ЕДИНЫЙ инструмент esp_tool.py для машины с подключённой ESP.

Берёт tools/esp_tool_base.py и вшивает в него содержимое python_scripts/*.py
(без комментариев — ESP8266 компилирует .py в RAM). На выходе один файл,
который копируется на хост и работает без путей к проекту.

Запуск:  python tools/build_esp_tool.py
"""
from __future__ import annotations

import ast
import base64
import datetime
import io
import re
import subprocess
import sys
import tempfile
import tokenize
from pathlib import Path


КОРЕНЬ = Path(__file__).resolve().parents[1]
СКРИПТЫ = КОРЕНЬ / "python_scripts"
ВЫХОД = КОРЕНЬ / "esp_tool.py"
БАЗА = Path(__file__).resolve().parent / "esp_tool_base.py"

# Корневой загрузчик ставится только с ПК и далее сетевым updater не меняется.
# main.py собирается из slot_loader.py; приложение живёт в A/B-слотах как
# app.mpy и запускается загрузчиком после проверки SHA-256.
ЗАГРУЗЧИК = (
    ("boot.py", "boot.py", None),
    ("main.py", "slot_loader.py", None),
)

# (имя в слоте, исходник, латинское имя для mpy-cross либо None для .py).
ПРОШИВКА = (
    ("netupd.py", "netupd.py", None),
    ("txn_store.mpy", "txn_store.py", "txn_store.py"),
    ("wifi_ini.mpy", "wifi_ini.py", "wifi_ini.py"),
    ("link.mpy", "link.py", "link.py"),
    ("ftp_handlers.mpy", "ftp_handlers.py", "ftp_handlers.py"),
    ("ftp_server.mpy", "ftp_server.py", "ftp_server.py"),
    ("webdav_server.mpy", "webdav_server.py", "webdav_server.py"),
    ("app.mpy", "main.py", "app.py"),
)

# Совместимый ремонт текущей b14 на устройстве. Старый сетевой updater ещё
# понимает PUT/DEL, поэтому нельзя подменять его незавершённым TXN2-набором.
# Берём уже проверенный esp_tool.py b14, обновляем FTP-транспорт и точечно
# добавляем в его legacy main.py выгрузку FTP-модулей перед updater.
FTP_HOTFIX = (
    ("link.mpy", "link.py", "link.py"),
    ("ftp_handlers.mpy", "ftp_handlers.py", "ftp_handlers.py"),
    ("ftp_server.mpy", "ftp_server.py", "ftp_server.py"),
)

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


def в_байткод(имя: str, исходник: str) -> bytes:
    """Скомпилировать модуль в .mpy через mpy-cross."""
    try:
        import mpy_cross
    except ImportError:
        # Голый ImportError из сборки читается как поломка проекта. Пакет
        # ставится одной командой, поэтому называем её прямо.
        raise SystemExit(
            "Не найден mpy-cross. Установите: py -m pip install mpy-cross\n"
            "Он обязателен: без .mpy прошивка не помещается в ОЗУ ESP8266."
        )

    имя.encode("ascii")
    with tempfile.TemporaryDirectory() as каталог:
        путь = Path(каталог) / имя
        путь.write_text(исходник, encoding="utf-8")
        результат = subprocess.run(
            # -s задаёт записываемое в .mpy имя исходника. Без него mpy-cross
            # вшивает абсолютный временный путь, который может содержать
            # кириллицу из имени пользователя Windows.
            [str(mpy_cross.mpy_cross), "-O2", "-s", имя, str(путь)],
            capture_output=True,
            text=True,
        )
        if результат.returncode != 0:
            raise SystemExit(f"mpy-cross не смог собрать {имя}: {результат.stderr}")
        return (путь.with_suffix(".mpy")).read_bytes()


def собрать_набор(описания) -> list[tuple[str, bytes, int]]:
    записи = []
    for имя, исходник, имя_mpy in описания:
        путь = СКРИПТЫ / исходник
        if not путь.is_file():
            raise SystemExit(f"Не найден {путь}")
        исходный_текст = путь.read_text(encoding="utf-8")
        сжатый = убрать_комментарии(исходный_текст)
        было = len(исходный_текст.encode("utf-8"))
        if имя_mpy is not None:
            данные = в_байткод(имя_mpy, сжатый)
        else:
            данные = сжатый.encode("utf-8")
        записи.append((имя, данные, было))
    return записи


def представить(записи) -> str:
    готовые = []
    for имя, данные, _было in записи:
        закодировано = base64.b64encode(данные).decode("ascii")
        # Разбиваем длинную строку base64 на части, чтобы файл оставался читаемым.
        куски = [закодировано[i : i + 96] for i in range(0, len(закодировано), 96)]
        строка = "\n        ".join(f'"{кусок}"' for кусок in куски)
        готовые.append(f'    "{имя}": (\n        {строка}\n    ),')
    return "{\n" + "\n".join(готовые) + "\n}"


def метка_сборки() -> str:
    версия = ""
    for строка in (СКРИПТЫ / "link.py").read_text(encoding="utf-8").splitlines():
        if строка.startswith("BUILD ="):
            версия = строка.split("=", 1)[1].strip().strip("'\"")
            break
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M") + " fw:" + версия


def добавить_выгрузку_ftp(встроенные: dict[str, str]) -> None:
    """Исправить legacy main.py, не затрагивая незавершённый TXN2."""
    имя = "main.py"
    if имя not in встроенные:
        raise SystemExit("В совместимом esp_tool.py нет main.py")
    данные = base64.b64decode(встроенные[имя])
    исходник = данные.decode("utf-8")
    if "def _unload_ftp():" not in исходник:
        старый = (
            "def stop_ftp():\n"
            "    global ftp\n"
            "    if ftp is not None:\n"
            "        ftp.stop()\n"
            "        ftp = None\n"
        )
        новый = (
            "def _unload_ftp():\n"
            "    import sys\n"
            "    for name in ('ftp_server', 'ftp_handlers'):\n"
            "        if name in sys.modules:\n"
            "            del sys.modules[name]\n"
            "    gc.collect()\n"
            "def stop_ftp():\n"
            "    global ftp\n"
            "    if ftp is not None:\n"
            "        ftp.stop()\n"
            "        ftp = None\n"
            "    _unload_ftp()\n"
        )
        if исходник.count(старый) != 1:
            raise SystemExit("Не найден ожидаемый stop_ftp в legacy main.py")
        исходник = исходник.replace(старый, новый)
    ast.parse(исходник)
    исправленные = исходник.encode("utf-8")
    встроенные[имя] = base64.b64encode(исправленные).decode("ascii")
    print(f"обновлён {имя}: {len(данные)} -> {len(исправленные)} байт")


def обновить_ftp_hotfix() -> int:
    """Обновить FTP и переключение режимов в совместимом esp_tool.py b14."""
    if not ВЫХОД.is_file():
        raise SystemExit("Нет существующего esp_tool.py для совместимого hotfix")
    исходник = ВЫХОД.read_text(encoding="utf-8")
    дерево = ast.parse(исходник)
    узел_файлов = None
    for узел in дерево.body:
        if (
            isinstance(узел, ast.Assign)
            and len(узел.targets) == 1
            and isinstance(узел.targets[0], ast.Name)
            and узел.targets[0].id == "ФАЙЛЫ"
        ):
            узел_файлов = узел.value
            break
    if узел_файлов is None:
        raise SystemExit("В esp_tool.py не найден словарь ФАЙЛЫ")
    встроенные = ast.literal_eval(узел_файлов)
    if not isinstance(встроенные, dict):
        raise SystemExit("ФАЙЛЫ в esp_tool.py имеет неожиданный формат")

    добавить_выгрузку_ftp(встроенные)
    горячие = собрать_набор(FTP_HOTFIX)
    for имя, данные, было in горячие:
        if имя not in встроенные:
            raise SystemExit(f"В совместимом esp_tool.py нет {имя}")
        встроенные[имя] = base64.b64encode(данные).decode("ascii")
        print(f"обновлён {имя}: {было} -> {len(данные)} байт")

    записи = [
        (имя, base64.b64decode(код), 0)
        for имя, код in встроенные.items()
    ]
    строки = исходник.splitlines(keepends=True)
    смещения = []
    позиция = 0
    for строка in строки:
        смещения.append(позиция)
        позиция += len(строка)
    # AST хранит col_offset в байтах UTF-8, а срез Python-строки — в символах.
    # До значения стоит кириллическое имя ФАЙЛЫ, поэтому прямое сложение
    # смещало начало внутрь словаря и давало незакрытую фигурную скобку.
    первая = строки[узел_файлов.lineno - 1]
    последняя = строки[узел_файлов.end_lineno - 1]
    колонка_начала = len(
        первая.encode("utf-8")[:узел_файлов.col_offset].decode("utf-8")
    )
    колонка_конца = len(
        последняя.encode("utf-8")[:узел_файлов.end_col_offset].decode("utf-8")
    )
    начало = смещения[узел_файлов.lineno - 1] + колонка_начала
    конец = смещения[узел_файлов.end_lineno - 1] + колонка_конца
    готовый = исходник[:начало] + представить(записи) + исходник[конец:]
    готовый, замен = re.subn(
        r'^СБОРКА = ".*"$',
        'СБОРКА = "' + метка_сборки() + '"',
        готовый,
        count=1,
        flags=re.MULTILINE,
    )
    if замен != 1:
        raise SystemExit("В esp_tool.py не найдена метка СБОРКА")
    ast.parse(готовый)
    ВЫХОД.write_text(готовый, encoding="utf-8")
    print(f"\nГотово: {ВЫХОД} ({ВЫХОД.stat().st_size} байт)")
    return 0


def main() -> int:
    """Собрать установщик со стабильным загрузчиком и A/B-комплектом."""
    загрузчик = собрать_набор(ЗАГРУЗЧИК)
    файлы_слота = собрать_набор(ПРОШИВКА)
    for группа, записи in (("root", загрузчик), ("slot", файлы_слота)):
        for имя, данные, было in записи:
            print(
                f"вшит {группа}/{имя}: {было} -> {len(данные)} байт "
                "(комментарии убраны)"
            )

    основа = БАЗА.read_text(encoding="utf-8")
    маркер_загрузчика = "ЗАГРУЗЧИК: dict[str, str] = {}  # ВШИТЬ_ЗАГРУЗЧИК"
    маркер_прошивки = "ФАЙЛЫ: dict[str, str] = {}  # ВШИТЬ_ПРОШИВКУ"
    if маркер_загрузчика not in основа or маркер_прошивки not in основа:
        raise SystemExit("В esp_tool_base.py не найдены маркеры вставки")
    # Метка сборки: дата, время и версия прошивки — по ней сразу видно,
    # какая копия инструмента запущена и что она несёт на плату.
    метка = метка_сборки()
    готовый = основа.replace(
        маркер_загрузчика,
        "ЗАГРУЗЧИК = " + представить(загрузчик),
    )
    готовый = готовый.replace(
        маркер_прошивки,
        "ФАЙЛЫ = " + представить(файлы_слота),
    )
    готовый = готовый.replace("ЗАМЕНИТЬ_ВЕРСИЮ", метка)
    ВЫХОД.write_text(готовый, encoding="utf-8")
    print(f"\nГотово: {ВЫХОД} ({ВЫХОД.stat().st_size} байт)")
    return 0


if __name__ == "__main__":
    if "--ftp-hotfix" in sys.argv:
        raise SystemExit(обновить_ftp_hotfix())
    raise SystemExit(main())
