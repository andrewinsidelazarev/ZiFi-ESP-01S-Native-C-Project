import usocket as socket
import uselect as select
import vfs_uart

class FTPServer:
    def __init__(self, poller, port=21):
        self.poller = poller
        self.port = port
        self.cwd = '/'
        self.data_ip = None
        self.data_port = None
        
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
            try:
                client.sendall(b"220 ZiFi FTP (MicroPython)\r\n")
            except:
                pass
        elif sock in self.clients:
            if ev & select.POLLIN:
                try:
                    data = sock.recv(1024)
                    if not data:
                        self.close_client(sock)
                        return
                    self.clients[sock] += data
                    while b'\n' in self.clients[sock]:
                        line, self.clients[sock] = self.clients[sock].split(b'\n', 1)
                        self.process_command(sock, line.decode('utf-8').strip())
                except Exception:
                    self.close_client(sock)
            if ev & (select.POLLERR | select.POLLHUP):
                self.close_client(sock)

    def close_client(self, sock):
        self.poller.unregister(sock)
        sock.close()
        del self.clients[sock]

    def process_command(self, sock, line):
        if not line: return
        parts = line.split(' ', 1)
        cmd = parts[0].upper()
        arg = parts[1] if len(parts) > 1 else ''

        try:
            if cmd == 'USER':
                sock.sendall(b"331 Please specify the password.\r\n")
            elif cmd == 'PASS':
                sock.sendall(b"230 Login successful.\r\n")
            elif cmd == 'PWD':
                sock.sendall('257 "{}" is the current directory\r\n'.format(self.cwd).encode('utf-8'))
            elif cmd == 'CWD':
                if arg == '..':
                    parts_dir = self.cwd.rstrip('/').split('/')
                    self.cwd = '/' + '/'.join(parts_dir[:-1]).lstrip('/')
                else:
                    if arg.startswith('/'):
                        self.cwd = arg
                    else:
                        self.cwd = (self.cwd.rstrip('/') + '/' + arg)
                stat = vfs_uart.stat(self.cwd)
                if stat and stat['is_dir']:
                    sock.sendall(b"250 Directory successfully changed.\r\n")
                else:
                    sock.sendall(b"550 Failed to change directory.\r\n")
            elif cmd == 'TYPE':
                sock.sendall(b"200 Switching to Binary mode.\r\n")
            elif cmd == 'PORT':
                vals = arg.split(',')
                self.data_ip = '.'.join(vals[:4])
                self.data_port = (int(vals[4]) << 8) + int(vals[5])
                sock.sendall(b"200 PORT command successful.\r\n")
            elif cmd == 'LIST':
                sock.sendall(b"150 Here comes the directory listing.\r\n")
                try:
                    data_sock = socket.socket()
                    data_sock.connect(socket.getaddrinfo(self.data_ip, self.data_port)[0][-1])
                    entries = vfs_uart.listdir(self.cwd)
                    if entries:
                        for entry in entries:
                            type_char = 'd' if entry['is_dir'] else '-'
                            size = entry['size']
                            name = entry['name']
                            line_out = "{}rwxr-xr-x 1 zx zx {} Jan 01 00:00 {}\r\n".format(type_char, size, name)
                            data_sock.sendall(line_out.encode('utf-8'))
                    data_sock.close()
                    sock.sendall(b"226 Directory send OK.\r\n")
                except Exception:
                    sock.sendall(b"425 Failed to establish connection.\r\n")
            
            elif cmd == 'RETR':
                sock.sendall(b"150 Opening data connection.\r\n")
                path = arg if arg.startswith('/') else self.cwd.rstrip('/') + '/' + arg
                try:
                    if vfs_uart.open_file(path, 'r'):
                        data_sock = socket.socket()
                        data_sock.connect(socket.getaddrinfo(self.data_ip, self.data_port)[0][-1])
                        while True:
                            chunk = vfs_uart.read_file(512)
                            if not chunk:
                                break
                            data_sock.sendall(chunk)
                        data_sock.close()
                        vfs_uart.close_file()
                        sock.sendall(b"226 Transfer complete.\r\n")
                    else:
                        sock.sendall(b"550 File not found.\r\n")
                except Exception:
                    sock.sendall(b"425 Transfer failed.\r\n")
                    
            elif cmd == 'STOR':
                sock.sendall(b"150 Opening data connection.\r\n")
                path = arg if arg.startswith('/') else self.cwd.rstrip('/') + '/' + arg
                try:
                    if vfs_uart.open_file(path, 'w'):
                        data_sock = socket.socket()
                        data_sock.connect(socket.getaddrinfo(self.data_ip, self.data_port)[0][-1])
                        while True:
                            chunk = data_sock.recv(512)
                            if not chunk:
                                break
                            vfs_uart.write_file(chunk)
                        data_sock.close()
                        vfs_uart.close_file()
                        sock.sendall(b"226 Transfer complete.\r\n")
                    else:
                        sock.sendall(b"550 Could not open file for writing.\r\n")
                except Exception:
                    sock.sendall(b"425 Transfer failed.\r\n")
                    
            elif cmd == 'DELE':
                path = arg if arg.startswith('/') else self.cwd.rstrip('/') + '/' + arg
                if vfs_uart.remove(path):
                    sock.sendall(b"250 File deleted.\r\n")
                else:
                    sock.sendall(b"550 Delete failed.\r\n")
                    
            elif cmd == 'QUIT':
                sock.sendall(b"221 Goodbye.\r\n")
                self.close_client(sock)
            else:
                sock.sendall(b"502 Command not implemented.\r\n")
        except Exception:
            try:
                sock.sendall(b"500 Internal error.\r\n")
            except Exception:
                pass
