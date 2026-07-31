import struct

SYNC_BYTE = 0x5A
CMD_ACK = 0xFE

def calc_csum(cmd, data):
    csum = cmd
    for b in data:
        csum ^= b
    return csum

class MockUART:
    def __init__(self, data):
        self.data = data
        self.output = bytearray()
    def any(self):
        return len(self.data) > 0
    def read(self, n):
        if len(self.data) > 0:
            b = self.data[:n]
            self.data = self.data[n:]
            return b
        return None
    def write(self, buf):
        self.output.extend(buf)

def handle_z80_command(cmd, data, uart):
    if cmd == 0x00: # ECHO
        # send_packet
        length = len(data)
        header = struct.pack('<H', length)
        csum = calc_csum(cmd, header + bytes(data))
        packet = bytearray([SYNC_BYTE, cmd, header[0], header[1]])
        packet.extend(bytes(data))
        packet.append(csum)
        uart.write(packet)
        print("ECHO sent:", packet)

def main():
    # Simulate ECHO request from Z80: 5A 00 01 00 4B 4A
    request = bytes([0x5A, 0x00, 0x01, 0x00, 0x4B, 0x4A])
    uart = MockUART(request)
    
    state = 0
    cmd = 0
    length = 0
    data = bytearray()

    while uart.any():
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
            expected_csum = calc_csum(cmd, struct.pack('<H', length) + bytes(data))
            if b == expected_csum:
                handle_z80_command(cmd, bytes(data), uart)
            else:
                print(f"Checksum mismatch! expected {expected_csum}, got {b}")
            state = 0
            data = bytearray()
            
    print("Final output:", uart.output)

main()
