# Транзакционный сетевой updater ESP8266.
#
# Протокол:
#   PING
#   BEGIN <manifest_length> <manifest_sha256>\n<manifest>
#   PUT <name> <length> <sha256>\n<data>
#   COMMIT <manifest_sha256>
#   ABORT
#   RESET
#
# PUT пишет только <неактивный слот>/<name>.tmp. COMMIT выполняется лишь после
# SHA-256-проверки всех tmp. Активный слот переключает последняя короткая запись.
# print() запрещён: stdout ESP8266 уходит в UART0 и станет мусором для Z80.

import socket
import txn_store

PORT = 8267
CHUNK = 512
PROTOCOL = 'TXN2'


def _now():
    import time
    try:
        return time.ticks_ms()
    except AttributeError:
        return int(time.monotonic() * 1000)


def _since(t0):
    import time
    try:
        return time.ticks_diff(time.ticks_ms(), t0)
    except AttributeError:
        return int(time.monotonic() * 1000) - t0


def _pause(ms):
    import time
    try:
        time.sleep_ms(ms)
    except AttributeError:
        time.sleep(ms / 1000.0)


def _rx(sock, size):
    stream_read = getattr(sock, 'read', None)
    if stream_read is not None:
        return stream_read(size)
    try:
        return sock.recv(size)
    except OSError:
        return None


def _tx(sock, data, timeout_ms=8000):
    left = data
    t0 = _now()
    while left:
        try:
            sent = sock.send(left)
        except OSError:
            sent = None
        if sent is None:
            if _since(t0) > timeout_ms:
                raise OSError('send timeout')
            _pause(2)
            continue
        if sent <= 0:
            raise OSError('send closed')
        left = left[sent:]
        t0 = _now()


class Updater:
    def __init__(
        self,
        port=PORT,
        feed=None,
        active_slot='A',
        generation=0,
        next_generation=1,
    ):
        self.port = port
        self.feed = feed
        self.server = None
        self.txn = txn_store.Transaction(
            active_slot=active_slot,
            generation=generation,
            next_generation=next_generation,
            feed=feed,
        )

    def _keepalive(self):
        if self.feed is not None:
            self.feed()

    def start(self):
        if self.server is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('', self.port))
        sock.listen(1)
        sock.setblocking(False)
        self.server = sock

    def stop(self):
        self.txn.abort()
        if self.server is None:
            return
        try:
            self.server.close()
        except Exception:
            pass
        self.server = None

    def poll(self):
        if self.server is None:
            return
        self._keepalive()
        try:
            client, _address = self.server.accept()
        except Exception:
            return
        try:
            client.setblocking(False)
            self._session(client)
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass

    def _line(self, client, tail, timeout_ms=8000):
        t0 = _now()
        while b'\n' not in tail:
            self._keepalive()
            part = _rx(client, 96)
            if part is None:
                if _since(t0) > timeout_ms:
                    return None, tail
                _pause(5)
                continue
            if not part:
                return None, tail
            t0 = _now()
            tail += part
            if len(tail) > 512:
                return None, b''
        line, rest = tail.split(b'\n', 1)
        return line.strip(), rest

    def _read_body(self, client, length, tail, timeout_ms=8000):
        if length < 0 or length > 4096:
            return None, tail
        data = bytearray()
        if tail:
            take = tail[:length]
            data.extend(take)
            tail = tail[len(take):]
        t0 = _now()
        while len(data) < length:
            self._keepalive()
            part = _rx(client, min(CHUNK, length - len(data)))
            if part is None:
                if _since(t0) > timeout_ms:
                    return None, tail
                _pause(2)
                continue
            if not part:
                return None, tail
            t0 = _now()
            data.extend(part)
        return bytes(data), tail

    def _put(self, client, name, length, file_hash, tail):
        try:
            temp = self.txn.expect(name, length, file_hash)
        except Exception as error:
            _tx(client, ('ERR %s\n' % (str(error) or 'metadata')).encode())
            return tail

        left = length
        stream = None
        try:
            stream = open(temp, 'wb')
            if tail:
                take = tail[:left]
                stream.write(take)
                left -= len(take)
                tail = tail[len(take):]
            t0 = _now()
            while left > 0:
                self._keepalive()
                part = _rx(client, min(CHUNK, left))
                if part is None:
                    if _since(t0) > 8000:
                        break
                    _pause(2)
                    continue
                if not part:
                    break
                t0 = _now()
                stream.write(part)
                left -= len(part)
        finally:
            if stream is not None:
                stream.close()

        if left:
            txn_store.remove(temp)
            _tx(client, b'ERR short\n')
            return tail

        try:
            self.txn.received_file(name)
            _tx(client, b'OK PUT\n')
        except Exception as error:
            txn_store.remove(temp)
            _tx(client, ('ERR %s\n' % (str(error) or 'hash')).encode())
        return tail

    def _error(self, client, error):
        text = str(error) or type(error).__name__
        try:
            _tx(client, ('ERR %s\n' % text[:80]).encode())
        except Exception:
            pass

    def _session(self, client):
        tail = b''
        while True:
            self._keepalive()
            line, tail = self._line(client, tail)
            if line is None:
                return
            if not line:
                continue
            parts = line.split(b' ')
            cmd = parts[0].upper()

            try:
                if cmd == b'PING':
                    reply = 'OK %s %s %d\n' % (
                        PROTOCOL,
                        self.txn.active_slot,
                        self.txn.generation,
                    )
                    _tx(client, reply.encode())
                elif cmd == b'BEGIN' and len(parts) == 3:
                    length = int(parts[1])
                    manifest_hash = parts[2].decode().lower()
                    manifest, tail = self._read_body(client, length, tail)
                    if manifest is None:
                        _tx(client, b'ERR short manifest\n')
                        return
                    slot, generation = self.txn.begin(
                        manifest,
                        manifest_hash,
                    )
                    reply = 'OK BEGIN %s %d\n' % (slot, generation)
                    _tx(client, reply.encode())
                elif cmd == b'PUT' and len(parts) == 4:
                    name = parts[1].decode()
                    length = int(parts[2])
                    file_hash = parts[3].decode().lower()
                    tail = self._put(
                        client,
                        name,
                        length,
                        file_hash,
                        tail,
                    )
                elif cmd == b'COMMIT' and len(parts) == 2:
                    if parts[1].decode().lower() != self.txn.manifest_hash:
                        raise ValueError('commit manifest')
                    slot, generation = self.txn.commit()
                    reply = 'OK COMMIT %s %d\n' % (slot, generation)
                    _tx(client, reply.encode())
                elif cmd == b'ABORT':
                    self.txn.abort()
                    _tx(client, b'OK ABORT\n')
                elif cmd == b'INFO':
                    reply = 'OK %s %s %d %s %d\n' % (
                        PROTOCOL,
                        self.txn.active_slot,
                        self.txn.generation,
                        self.txn.slot,
                        self.txn.next_generation,
                    )
                    _tx(client, reply.encode())
                elif cmd == b'RESET':
                    if not self.txn.committed:
                        raise ValueError('commit required')
                    _tx(client, b'OK RESET\n')
                    import machine
                    machine.reset()
                else:
                    _tx(client, b'ERR unknown\n')
                    return
            except Exception as error:
                self._error(client, error)
                if cmd in (b'BEGIN', b'COMMIT'):
                    return
