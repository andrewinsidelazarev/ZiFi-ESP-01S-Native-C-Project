# Разбор zifi.ini, присланного Z80 целиком (команда WIFI_INI 0x03).
#
# Вынесено из main.py намеренно: ESP8266 компилирует .py в RAM при импорте, и
# держать этот код в загрузочном пути значило бы рисковать MemoryError. main.py
# импортирует модуль лениво, только когда пакет действительно пришёл.
#
# Разбираются ВСЕ пары "ключ: значение", сколько бы их ни было. Кроме Wi-Fi
# (SSID/password/time) в файле могут быть параметры других подсистем — например
# никнейм и пароль мессенджера. Парсер их не знает и не обязан знать: он просто
# складывает всё в словарь, а каждая подсистема берёт нужные ей ключи.
#
# Имена в коде латиницей, комментарии по-русски — как в остальных модулях.
# Семантика значения повторяет Ini_CopyValue прежнего src/config.asm: UTF-8 BOM,
# строки через CR и/или LF, ведущие пробелы/TAB, кавычки вокруг значения
# снимаются, хвостовые пробелы обрезаются. Ключи регистронезависимы (в нижнем
# регистре), их порядок в словаре сохраняется.


def _decode(raw):
    # Значения бывают русскими: пробуем UTF-8, иначе байты как есть.
    try:
        return raw.decode('utf-8')
    except Exception:
        return ''.join(chr(b) for b in raw)


def _clean_value(raw):
    # Снять обрамляющие кавычки и хвостовые пробелы, декодировать.
    raw = raw.lstrip(b' \t')
    if raw[:1] == b'"':
        raw = raw[1:]
        end = raw.find(b'"')
        if end >= 0:
            raw = raw[:end]
    return _decode(raw.rstrip(b' \t'))


def parse_all(data):
    # Вернуть словарь {ключ_в_нижнем_регистре: значение} по всем строкам файла.
    if data[:3] == b'\xef\xbb\xbf':
        data = data[3:]
    result = {}
    line = bytearray()
    lines = []
    for b in data:
        if b in (13, 10):
            if line:
                lines.append(bytes(line))
                line = bytearray()
        else:
            line.append(b)
    if line:
        lines.append(bytes(line))
    for text in lines:
        text = text.lstrip(b' \t')
        # Пустые строки и комментарии пропускаем.
        if not text or text[:1] in (b';', b'#'):
            continue
        sep = text.find(b':')
        if sep < 0:
            continue
        key = text[:sep].rstrip(b' \t').lower()
        if not key:
            continue
        try:
            name = key.decode('ascii')
        except Exception:
            continue
        result[name] = _clean_value(text[sep + 1:])
    return result


def find_value(data, key, limit=0):
    # Совместимость: значение одного ключа. key — с двоеточием, как в config.asm.
    name = key.rstrip(b':').decode('ascii').lower()
    value = parse_all(data).get(name)
    if value is None:
        return None
    return value[:limit] if limit else value


def parse_credentials(data):
    # Вернуть (ssid, password) из уже разобранного словаря. Подключается main.py.
    config = parse_all(data)
    ssid = config.get('ssid')
    if not ssid:
        raise ValueError("no ssid")
    return ssid, config.get('password', '')


def find_time(data):
    # Сырое значение time: (смещение GMT). Разбирает и применяет его main.py.
    return parse_all(data).get('time')
