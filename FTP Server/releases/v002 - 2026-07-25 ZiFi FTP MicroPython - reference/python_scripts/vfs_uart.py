import machine
import time
import struct

# UART Config
UART_ID = 0
BAUDRATE = 115200

# Constants
SYNC_BYTE = 0x5A

# VFS Commands
CMD_VFS_STAT = 0x40
CMD_VFS_OPENDIR = 0x41
CMD_VFS_READDIR = 0x42
CMD_VFS_OPEN = 0x50
CMD_VFS_READ = 0x51
CMD_VFS_WRITE = 0x52
CMD_VFS_CLOSE = 0x53
CMD_VFS_DELETE = 0x54

uart = machine.UART(UART_ID, BAUDRATE)

def _calc_csum(cmd, data):
    csum = cmd
    for b in data:
        csum ^= b
    return csum

def _send_packet(cmd, data):
    length = len(data)
    header = struct.pack('<H', length)
    csum = _calc_csum(cmd, header + data)
    
    packet = bytearray([SYNC_BYTE, cmd, header[0], header[1]])
    packet.extend(data)
    packet.append(csum)
    
    # Send
    uart.write(packet)
    # Give it a moment to transmit
    time.sleep_ms(2)

def _recv_packet(expected_cmd, timeout_ms=5000):
    start = time.ticks_ms()
    state = 0
    cmd = 0
    length = 0
    data = bytearray()
    
    while time.ticks_diff(time.ticks_ms(), start) < timeout_ms:
        if uart.any():
            b = uart.read(1)[0]
            if state == 0:
                if b == SYNC_BYTE:
                    state = 1
            elif state == 1:
                cmd = b
                state = 2
            elif state == 2:
                length = b
                state = 3
            elif state == 3:
                length |= (b << 8)
                if length > 0:
                    state = 4
                else:
                    state = 5
            elif state == 4:
                data.append(b)
                if len(data) == length:
                    state = 5
            elif state == 5:
                # b is checksum
                expected_csum = _calc_csum(cmd, struct.pack('<H', length) + data)
                if b == expected_csum:
                    if cmd == expected_cmd:
                        return data
                    else:
                        # Unexpected packet, ignore for now
                        state = 0
                else:
                    # Checksum error
                    state = 0
        else:
            pass # Tight polling since it's fully synchronous now
            
    raise Exception("UART Timeout")

# --- VFS API ---

def stat(path):
    _send_packet(CMD_VFS_STAT, path.encode('utf-8') + b'\x00')
    res = _recv_packet(CMD_VFS_STAT)
    status = res[0]
    if status != 0:
        return None # Not found
    is_dir = res[1]
    size = struct.unpack('<I', res[2:6])[0]
    return {'is_dir': bool(is_dir), 'size': size}

def opendir(path):
    _send_packet(CMD_VFS_OPENDIR, path.encode('utf-8') + b'\x00')
    res = _recv_packet(CMD_VFS_OPENDIR)
    return res[0] == 0

def readdir():
    _send_packet(CMD_VFS_READDIR, b'')
    res = _recv_packet(CMD_VFS_READDIR)
    status = res[0]
    if status != 0:
        return None # EOF or error
    is_dir = res[1]
    size = struct.unpack('<I', res[2:6])[0]
    name = res[6:].decode('utf-8').rstrip('\x00')
    return {'name': name, 'is_dir': bool(is_dir), 'size': size}

def listdir(path):
    if not opendir(path):
        return None
    entries = []
    while True:
        entry = readdir()
        if not entry:
            break
        entries.append(entry)
    return entries

def open_file(path, mode='r'):
    m = 1 if 'w' in mode else 0
    _send_packet(CMD_VFS_OPEN, bytes([m]) + path.encode('utf-8') + b'\x00')
    res = _recv_packet(CMD_VFS_OPEN)
    return res[0] == 0

def read_file(size):
    _send_packet(CMD_VFS_READ, struct.pack('<H', size))
    res = _recv_packet(CMD_VFS_READ)
    status = res[0]
    if status != 0:
        return None
    return res[1:]

def write_file(data):
    # Max payload usually 1024 bytes, we chunk if needed
    for i in range(0, len(data), 512):
        chunk = data[i:i+512]
        _send_packet(CMD_VFS_WRITE, chunk)
        res = _recv_packet(CMD_VFS_WRITE)
        if res[0] != 0:
            return False
    return True

def close_file():
    _send_packet(CMD_VFS_CLOSE, b'')
    res = _recv_packet(CMD_VFS_CLOSE)
    return res[0] == 0

def remove(path):
    _send_packet(CMD_VFS_DELETE, path.encode('utf-8') + b'\x00')
    res = _recv_packet(CMD_VFS_DELETE)
    return res[0] == 0
