# Транзакционное хранилище сетевого updater.
#
# Все принятые файлы остаются *.tmp в неактивном слоте. COMMIT сначала повторно
# проверяет SHA-256 каждого tmp, затем завершает файлы внутри неактивного слота,
# проверяет их ещё раз и лишь последней операцией публикует запись активации.

import uos

try:
    import hashlib
except ImportError:
    import uhashlib as hashlib

try:
    import binascii
except ImportError:
    import ubinascii as binascii

SLOT_ROOTS = {
    'A': '/fw_a',
    'B': '/fw_b',
}

RECORD_PATHS = {
    'A': '/fw_a.rec',
    'B': '/fw_b.rec',
}

REQUIRED = (
    'app.mpy',
    'link.mpy',
    'netupd.py',
    'txn_store.mpy',
)

HEX = '0123456789abcdef'
ALLOWED = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-'


def new_hash():
    return hashlib.sha256()


def hash_hex(digest):
    return binascii.hexlify(digest.digest()).decode()


def sha_bytes(data):
    digest = new_hash()
    digest.update(data)
    return hash_hex(digest)


def sha_file(path, feed=None):
    digest = new_hash()
    size = 0
    stream = open(path, 'rb')
    try:
        while True:
            if feed is not None:
                feed()
            block = stream.read(512)
            if not block:
                break
            size += len(block)
            digest.update(block)
    finally:
        stream.close()
    return size, hash_hex(digest)


def safe_name(name):
    if not name or name[0] == '.' or len(name) > 48:
        return False
    for char in name:
        if char not in ALLOWED:
            return False
    return True


def valid_hash(value):
    if len(value) != 64:
        return False
    for char in value:
        if char not in HEX:
            return False
    return True


def parse_manifest(data):
    if not data or len(data) > 4096:
        raise ValueError('manifest size')
    entries = {}
    for raw_line in data.splitlines():
        parts = raw_line.split(b'|')
        if len(parts) != 3:
            raise ValueError('manifest line')
        name = parts[0].decode()
        size = int(parts[1])
        file_hash = parts[2].decode().lower()
        if not safe_name(name) or name in entries:
            raise ValueError('manifest name')
        if size < 0 or size > 131072 or not valid_hash(file_hash):
            raise ValueError('manifest value')
        entries[name] = (size, file_hash)
    if len(entries) > 32:
        raise ValueError('manifest count')
    for name in REQUIRED:
        if name not in entries:
            raise ValueError('manifest required')
    return entries


def sync():
    try:
        uos.sync()
    except Exception:
        pass


def ensure_dir(path):
    try:
        uos.mkdir(path)
    except Exception:
        pass


def remove(path):
    try:
        uos.remove(path)
    except Exception:
        pass


def cleanup_tmp(root):
    try:
        names = uos.listdir(root)
    except Exception:
        return
    for name in names:
        if name.endswith('.tmp'):
            remove(root + '/' + name)


def write_file(path, data):
    stream = open(path, 'wb')
    try:
        stream.write(data)
    finally:
        stream.close()
    sync()


def record_bytes(generation, slot, manifest_hash):
    body = ('%d|%s|%s' % (generation, slot, manifest_hash)).encode()
    return body + b'|' + sha_bytes(body).encode() + b'\n'


class Transaction:
    def __init__(
        self,
        active_slot='A',
        generation=0,
        next_generation=1,
        feed=None,
    ):
        if active_slot not in SLOT_ROOTS:
            raise ValueError('active slot')
        self.active_slot = active_slot
        self.slot = 'B' if active_slot == 'A' else 'A'
        self.generation = generation
        self.next_generation = next_generation
        self.feed = feed
        self.root = SLOT_ROOTS[self.slot]
        self.manifest = None
        self.manifest_hash = ''
        self.entries = {}
        self.received = {}
        self.committed = False

    def begin(self, manifest, manifest_hash):
        manifest_hash = manifest_hash.lower()
        if not valid_hash(manifest_hash):
            raise ValueError('manifest hash')
        if sha_bytes(manifest) != manifest_hash:
            raise ValueError('manifest mismatch')
        entries = parse_manifest(manifest)
        ensure_dir(self.root)
        cleanup_tmp(self.root)
        self.manifest = bytes(manifest)
        self.manifest_hash = manifest_hash
        self.entries = entries
        self.received = {}
        self.committed = False
        return self.slot, self.next_generation

    def expect(self, name, size, file_hash):
        file_hash = file_hash.lower()
        if self.manifest is None:
            raise ValueError('no begin')
        if name not in self.entries:
            raise ValueError('unexpected file')
        if self.entries[name] != (size, file_hash):
            raise ValueError('file metadata')
        return self.root + '/' + name + '.tmp'

    def received_file(self, name):
        size, file_hash = self.entries[name]
        actual_size, actual_hash = sha_file(
            self.root + '/' + name + '.tmp',
            self.feed,
        )
        if actual_size != size or actual_hash != file_hash:
            remove(self.root + '/' + name + '.tmp')
            raise ValueError('file hash')
        self.received[name] = True

    def abort(self):
        cleanup_tmp(self.root)
        self.manifest = None
        self.entries = {}
        self.received = {}

    def _verify_all_tmp(self):
        if set(self.received) != set(self.entries):
            raise ValueError('files missing')
        for name, expected in self.entries.items():
            actual = sha_file(self.root + '/' + name + '.tmp', self.feed)
            if actual != expected:
                raise ValueError('tmp verify')

    def _finish_files(self):
        for name in self.entries:
            target = self.root + '/' + name
            temp = target + '.tmp'
            remove(target)
            uos.rename(temp, target)
        sync()

    def _verify_finished(self):
        for name, expected in self.entries.items():
            actual = sha_file(self.root + '/' + name, self.feed)
            if actual != expected:
                raise ValueError('final verify')

    def _remove_extra(self):
        allowed = set(self.entries)
        allowed.add('manifest')
        for name in uos.listdir(self.root):
            if name not in allowed:
                remove(self.root + '/' + name)
        sync()

    def _publish_manifest(self):
        target = self.root + '/manifest'
        temp = target + '.tmp'
        write_file(temp, self.manifest)
        remove(target)
        uos.rename(temp, target)
        sync()
        size, file_hash = sha_file(target, self.feed)
        if size != len(self.manifest) or file_hash != self.manifest_hash:
            raise ValueError('manifest verify')

    def _activate(self):
        target = RECORD_PATHS[self.slot]
        temp = target + '.tmp'
        data = record_bytes(
            self.next_generation,
            self.slot,
            self.manifest_hash,
        )
        write_file(temp, data)
        remove(target)
        uos.rename(temp, target)
        sync()
        if open(target, 'rb').read() != data:
            raise ValueError('record verify')

    def commit(self):
        if self.manifest is None:
            raise ValueError('no begin')
        self._verify_all_tmp()
        self._finish_files()
        self._verify_finished()
        self._remove_extra()
        self._publish_manifest()
        self._activate()
        self.committed = True
        return self.slot, self.next_generation
