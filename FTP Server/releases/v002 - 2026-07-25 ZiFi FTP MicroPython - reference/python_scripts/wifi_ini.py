# Разбор zifi.ini, присланного Z80 целиком (команда WIFI_INI 0x03).
# Вынесено из main.py намеренно: ESP8266 компилирует .py в RAM при импорте, и
# держать этот код в загрузочном пути значило бы рисковать MemoryError. main.py
# импортирует модуль лениво, только когда пакет действительно пришёл.
#
# Имена переменных — только латиницей, как и в остальных модулях прошивки:
# комментарии по-русски, идентификаторы ASCII.
#
# Семантика повторяет Ini_FindKey/Ini_CopyValue из src/config.asm: UTF-8 BOM,
# строки через CR и/или LF, ведущие пробелы/TAB, регистр ключа не важен,
# кавычки вокруг значения снимаются, хвостовые пробелы обрезаются.

# Реальный zifi.ini (репозиторий ZiFi, _Current_version_executable) содержит
# ровно три ключа без кавычек:
#     SSID: Reklamera
#     password: 1q2w3e4r
#     time: -2
SSID_MAX = 32       # как WifiSsid ds 33 в src/config.asm
PASSWORD_MAX = 63   # как WifiPassword ds 64 в src/config.asm
TIME_MAX = 8        # хватает на "+13" с запасом


def _decode(raw):
    # Имена сетей бывают русскими: пробуем UTF-8, иначе байты как есть.
    try:
        return raw.decode('utf-8')
    except Exception:
        return ''.join(chr(b) for b in raw)


def find_value(data, key, limit):
    if data[:3] == b'\xef\xbb\xbf':
        data = data[3:]
    wanted = key.lower()
    current = bytearray()
    lines = []
    for b in data:
        if b in (13, 10):
            if current:
                lines.append(bytes(current))
                current = bytearray()
        else:
            current.append(b)
    if current:
        lines.append(bytes(current))
    for line in lines:
        line = line.lstrip(b' \t')
        if line[:len(key)].lower() != wanted:
            continue
        value = line[len(key):].lstrip(b' \t')
        if value[:1] == b'"':
            value = value[1:]
            end = value.find(b'"')
            if end >= 0:
                value = value[:end]
        return _decode(value[:limit].rstrip(b' \t'))
    return None


def parse_credentials(data):
    # Вернуть (ssid, password). Подключением занимается main.py.
    ssid = find_value(data, b'SSID:', SSID_MAX)
    if not ssid:
        raise ValueError("no ssid")
    return ssid, find_value(data, b'password:', PASSWORD_MAX) or ''


def find_time(data):
    # Сырое значение поля time: (смещение от GMT, например "+1" или "-2").
    # Разбирает и применяет его main.py — он отвечает за NTP.
    return find_value(data, b'time:', TIME_MAX)
