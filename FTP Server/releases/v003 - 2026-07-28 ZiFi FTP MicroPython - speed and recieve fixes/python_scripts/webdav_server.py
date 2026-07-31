import socket
import select
import link as vfs_uart          # VFS переехал в общий транспорт

class WebDAVServer:
    def __init__(self, poller, port=80):
        self.poller = poller
        self.port = port
        self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.clients = {} # sock -> buffer string

    def start(self):
        # Без print(): на ESP8266 stdout уходит в UART0 и превращается в мусор
        # для бинарного протокола Z80.
        # MicroPython safe bind
        self.server_socket.bind(('', self.port))
        self.server_socket.listen(1)
        self.poller.register(self.server_socket, select.POLLIN)

    def handle_event(self, sock, ev):
        if sock == self.server_socket:
            client, addr = self.server_socket.accept()
            client.setblocking(False)
            self.poller.register(client, select.POLLIN)
            self.clients[client] = b""
        elif sock in self.clients:
            if ev & select.POLLIN:
                try:
                    data = sock.recv(1024)
                    if not data:
                        self.close_client(sock)
                        return
                    self.clients[sock] += data
                    if b'\r\n\r\n' in self.clients[sock] or b'\n\n' in self.clients[sock]:
                        self.process_request(sock)
                except Exception:
                    self.close_client(sock)
            if ev & (select.POLLERR | select.POLLHUP):
                self.close_client(sock)

    def close_client(self, sock):
        self.poller.unregister(sock)
        sock.close()
        del self.clients[sock]

    def process_request(self, sock):
        buf = self.clients[sock]
        sep = b'\r\n\r\n' if b'\r\n\r\n' in buf else b'\n\n'
        headers_part, body_part = buf.split(sep, 1)
        
        lines = headers_part.decode('utf-8').split('\n')
        req_line = lines[0].strip()
        if not req_line:
            self.close_client(sock)
            return
            
        parts = req_line.split(' ')
        if len(parts) < 3:
            self.close_client(sock)
            return
            
        method, path, version = parts[0], parts[1], parts[2]

        headers = {}
        for line in lines[1:]:
            line = line.strip()
            if ':' in line:
                k, v = line.split(':', 1)
                headers[k.lower()] = v.strip()
                
        try:
            # We will use blocking sends for the response to simplify VFS synchronization
            sock.setblocking(True)
            
            if method == 'OPTIONS':
                sock.sendall(b"HTTP/1.1 200 OK\r\n")
                sock.sendall(b"Allow: OPTIONS, PROPFIND, GET, PUT, DELETE, MKCOL\r\n")
                sock.sendall(b"DAV: 1\r\n")
                sock.sendall(b"Connection: close\r\n")
                sock.sendall(b"Content-Length: 0\r\n\r\n")
                
            elif method == 'PROPFIND':
                depth = headers.get('depth', '1')
                stat = vfs_uart.stat(path)
                
                if not stat:
                    sock.sendall(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
                else:
                    sock.sendall(b"HTTP/1.1 207 Multi-Status\r\n")
                    sock.sendall(b"Content-Type: text/xml; charset=\"utf-8\"\r\n")
                    sock.sendall(b"Connection: close\r\n\r\n")
                    sock.sendall(b'<?xml version="1.0" encoding="utf-8" ?>\n')
                    sock.sendall(b'<d:multistatus xmlns:d="DAV:">\n')
                    
                    self._write_propfind_response(sock, path, stat)
                    
                    if depth != '0' and stat['is_dir']:
                        entries = vfs_uart.listdir(path)
                        if entries:
                            for entry in entries:
                                child_path = path.rstrip('/') + '/' + entry['name']
                                self._write_propfind_response(sock, child_path, entry)
                                
                    sock.sendall(b'</d:multistatus>\n')
                    
            elif method == 'GET':
                if vfs_uart.open_file(path, 'r'):
                    sock.sendall(b"HTTP/1.1 200 OK\r\n")
                    sock.sendall(b"Content-Type: application/octet-stream\r\n")
                    sock.sendall(b"Connection: close\r\n\r\n")
                    while True:
                        chunk = vfs_uart.read_file(512)
                        if not chunk:
                            break
                        sock.sendall(chunk)
                    vfs_uart.close_file()
                else:
                    sock.sendall(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
                    
            elif method == 'PUT':
                content_length = int(headers.get('content-length', 0))
                if vfs_uart.open_file(path, 'w'):
                    # Write whatever was in the buffer already
                    if body_part:
                        vfs_uart.write_file(body_part)
                        read_bytes = len(body_part)
                    else:
                        read_bytes = 0
                        
                    while read_bytes < content_length:
                        to_read = min(512, content_length - read_bytes)
                        chunk = sock.recv(to_read)
                        if not chunk:
                            break
                        vfs_uart.write_file(chunk)
                        read_bytes += len(chunk)
                        
                    vfs_uart.close_file()
                    sock.sendall(b"HTTP/1.1 201 Created\r\nConnection: close\r\n\r\n")
                else:
                    sock.sendall(b"HTTP/1.1 409 Conflict\r\nConnection: close\r\n\r\n")
                    
            elif method == 'MKCOL':
                if vfs_uart.opendir(path):
                    sock.sendall(b"HTTP/1.1 201 Created\r\nConnection: close\r\n\r\n")
                else:
                    sock.sendall(b"HTTP/1.1 409 Conflict\r\nConnection: close\r\n\r\n")
                    
            elif method == 'DELETE':
                if vfs_uart.remove(path):
                    sock.sendall(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                else:
                    sock.sendall(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
            else:
                sock.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
                
        except Exception:
            pass
        finally:
            self.close_client(sock)

    def _write_propfind_response(self, sock, path, stat):
        sock.sendall(b'<d:response>\n')
        sock.sendall('<d:href>{}</d:href>\n'.format(path).encode('utf-8'))
        sock.sendall(b'<d:propstat>\n')
        sock.sendall(b'<d:prop>\n')
        if stat['is_dir']:
            sock.sendall(b'<d:resourcetype><d:collection/></d:resourcetype>\n')
        else:
            sock.sendall(b'<d:resourcetype/>\n')
            sock.sendall('<d:getcontentlength>{}</d:getcontentlength>\n'.format(stat["size"]).encode('utf-8'))
        sock.sendall(b'</d:prop>\n')
        sock.sendall(b'<d:status>HTTP/1.1 200 OK</d:status>\n')
        sock.sendall(b'</d:propstat>\n')
        sock.sendall(b'</d:response>\n')
