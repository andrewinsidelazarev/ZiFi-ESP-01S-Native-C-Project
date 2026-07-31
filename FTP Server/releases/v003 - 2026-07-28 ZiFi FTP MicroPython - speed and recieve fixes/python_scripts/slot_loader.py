# Стабильный корневой загрузчик двух слотов прошивки.
#
# Файл устанавливается как /main.py только с компьютера и не участвует в
# сетевых обновлениях. Он проверяет обе записи активации, манифест и CRC каждого
# файла. Повреждённый или недописанный новый слот пропускается, после чего
# запускается предыдущий целый слот.

import sys
import uos

try:
    import hashlib
except ImportError:
    import uhashlib as hashlib

try:
    import binascii
except ImportError:
    import ubinascii as binascii

SLOTS = {
    'A': ('/fw_a', '/fw_a.rec'),
    'B': ('/fw_b', '/fw_b.rec'),
}

MODULES = (
    'app',
    'link',
    'wifi_ini',
    'ftp_handlers',
    'ftp_server',
    'webdav_server',
    'netupd',
)


def _sha(data):
    digest = hashlib.sha256()
    digest.update(data)
    return binascii.hexlify(digest.digest()).decode()


def _file_info(path):
    digest = hashlib.sha256()
    size = 0
    stream = open(path, 'rb')
    try:
        while True:
            block = stream.read(512)
            if not block:
                break
            size += len(block)
            digest.update(block)
    finally:
        stream.close()
    return size, binascii.hexlify(digest.digest()).decode()


def _record(slot):
    root, path = SLOTS[slot]
    try:
        data = open(path, 'rb').read().strip()
        parts = data.split(b'|')
        if len(parts) != 4:
            return None
        body = b'|'.join(parts[:3])
        if _sha(body) != parts[3].decode():
            return None
        generation = int(parts[0])
        record_slot = parts[1].decode()
        manifest_hash = parts[2].decode()
        if record_slot != slot or generation < 0:
            return None
        return generation, slot, manifest_hash, root
    except Exception:
        return None


def _safe_name(name):
    if not name or name[0] == '.' or '/' in name or '\\' in name:
        return False
    for char in name:
        if not (char.isalnum() or char in '._-'):
            return False
    return True


def _valid_slot(record):
    _generation, _slot, manifest_hash, root = record
    try:
        manifest = open(root + '/manifest', 'rb').read()
        if _sha(manifest) != manifest_hash:
            return False
        found_app = False
        seen = {}
        for raw_line in manifest.splitlines():
            parts = raw_line.split(b'|')
            if len(parts) != 3:
                return False
            name = parts[0].decode()
            if not _safe_name(name) or name in seen:
                return False
            expected_size = int(parts[1])
            expected_hash = parts[2].decode()
            size, file_hash = _file_info(root + '/' + name)
            if size != expected_size or file_hash != expected_hash:
                return False
            seen[name] = True
            if name == 'app.mpy':
                found_app = True
        return found_app and bool(seen)
    except Exception:
        return False


def _purge():
    for name in MODULES:
        try:
            del sys.modules[name]
        except Exception:
            pass


def _remove_path(path):
    try:
        while path in sys.path:
            sys.path.remove(path)
    except Exception:
        pass


def _cleanup_tmp():
    for root, _record_path in SLOTS.values():
        try:
            for name in uos.listdir(root):
                if name.endswith('.tmp'):
                    try:
                        uos.remove(root + '/' + name)
                    except Exception:
                        pass
        except Exception:
            pass


def _run(record, next_generation):
    generation, slot, _manifest_hash, root = record
    _purge()
    _remove_path(root)
    sys.path.insert(0, root)
    try:
        import app
        configure = getattr(app, 'configure_slot', None)
        if configure is not None:
            configure(slot, generation, next_generation)
        app.main()
    except Exception:
        pass
    _remove_path(root)
    _purge()


_cleanup_tmp()

records = []
for slot_name in ('A', 'B'):
    item = _record(slot_name)
    if item is not None:
        records.append(item)

if len(records) == 2 and records[0][0] < records[1][0]:
    records[0], records[1] = records[1], records[0]

next_generation = 1
for item in records:
    if item[0] >= next_generation:
        next_generation = item[0] + 1

for item in records:
    if _valid_slot(item):
        _run(item, next_generation)
