"""UART framing and command replies shared by the Ruuvi NUS readers."""

from collections import deque
import logging
import time


# uart_tx_writeln_buf_binary() uses a 255-byte buffer, including $/length/checksum/CR/LF.
MAX_PAYLOAD = 250
POLL_TIMEOUT = 0.5
FRAME_IDLE_TIMEOUT = 1.0


class DataParser:
    """Keep incomplete input and queue complete packets in wire order."""

    def __init__(self):
        self.data = bytearray()
        self.frames = deque()
        self.early_bytes = bytearray()
        self.discarded = 0

    def handle_byte(self, byte):
        self.feed(bytes([byte]))
        return bool(self.frames)

    def get_received_data(self):
        return self.frames.popleft()[2:-3]

    def handle_timeout(self):
        """Abandon incomplete candidates, salvaging any complete frames inside."""
        self.feed(expired=True)
        return bool(self.frames)

    def feed(self, chunk=b'', *, expired=False, log_reply=None):
        """Queue packets. While waiting for a reply, recognize text only between frames."""
        data = self.data
        data.extend(chunk)
        while data:
            if log_reply is not None and data.startswith((b'!', b'#')):
                end = data.find(b'\n') + 1
                if not end and not expired:
                    break
                end = end or len(data)
                line = data[:end].strip()
                if line.startswith((b'# ', b'! ERROR')) or line == b'! OK':
                    log_reply(f"Read from serial: {line.decode('ascii', errors='replace')}")
                    del data[:end]
                    if line.startswith(b'# '):
                        continue
                    # Retain any binary bytes delivered in the same read as the reply.
                    self.early_bytes.extend(data)
                    return line == b'! OK'

            # A valid payload can itself contain '$', CR/LF or even a whole frame.
            # Do not resynchronize until the outer frame fails or expires.
            size = self._frame_size()
            if size is None and not expired:
                break
            if size:
                self.frames.append(data[:size])
            else:
                self.discarded += 1
            # On failure only discard the candidate's first byte. The next
            # byte might already belong to a subsequent valid frame.
            consumed = size or 1
            if log_reply is not None:
                self.early_bytes.extend(data[:consumed])
            del data[:consumed]
        return None

    def _frame_size(self):
        """Return a complete frame's size, zero for invalid, or None for incomplete."""
        data = self.data
        if data[0] != ord('$'):
            return 0
        if len(data) < 2:
            return None
        if not 1 <= data[1] <= MAX_PAYLOAD:
            return 0
        size = data[1] + 5
        if len(data) < size:
            return None
        if data[size - 2:size] != b'\r\n':
            return 0
        if (sum(data[2:size - 3]) & 0xFF) != data[size - 3]:
            return 0
        return size


def reset_parser(ser):
    """Discard queued frames, partial packets and pending raw capture bytes."""
    ser._ruuvi_parser = None


def reset_input_buffer(ser):
    reset_parser(ser)
    ser.reset_input_buffer()


def _parser_for(ser):
    # Successive reads for one request can share several recovered packets.
    parser = getattr(ser, '_ruuvi_parser', None)
    if not isinstance(parser, DataParser):
        parser = ser._ruuvi_parser = DataParser()
    return parser


def wait_cmd_response(ser, timeout, log_reply, *, keep_data=True):
    """Start a new request. Only a successful reply can hand data to its reader."""
    reset_parser(ser)
    parser = DataParser()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chunk = ser.readline()
        # readline() can split binary payloads at embedded LF bytes.
        response = parser.feed(chunk, log_reply=log_reply)
        if response is not None:
            break
    else:
        # A truncated packet may have hidden the actual reply.
        response = parser.feed(log_reply=log_reply, expired=True)
    if response and keep_data:
        ser._ruuvi_parser = parser
    return bool(response)


def wait_for_connection_data(ser, timeout, log_reply):
    """Wait for text or binary input without consuming the first frame."""
    parser = _parser_for(ser)
    # Frames can precede the ACK, and the ACK read can include trailing data.
    if parser.frames or parser.data.strip():
        return True

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        chunk = ser.readline()
        if not chunk.strip():
            continue
        # A line may be a text notification or only part of a binary packet.
        parser.early_bytes.extend(chunk)
        parser.feed(chunk)
        log_reply(f"Read from serial: {chunk.decode('ascii', errors='replace').strip()}")
        return True
    return False


def wait_binary_data(ser, timeout, logger, fd_raw=None, level=logging.INFO):
    parser = _parser_for(ser)
    if parser.early_bytes:
        if fd_raw is not None:
            fd_raw.write(bytes(parser.early_bytes))
        parser.early_bytes.clear()
        parser.feed()
    last_byte = time.monotonic()
    deadline = last_byte + timeout
    while not parser.frames:
        now = time.monotonic()
        if now >= deadline:
            if not parser.handle_timeout():
                return None
            break
        if parser.data and now - last_byte >= FRAME_IDLE_TIMEOUT:
            if parser.handle_timeout():
                break
        poll = min(POLL_TIMEOUT, deadline - now)
        if getattr(ser, 'timeout', None) != poll:
            ser.timeout = poll
        chunk = ser.read(size=1)
        if not chunk:
            continue
        if fd_raw is not None:
            fd_raw.write(chunk)
        last_byte = time.monotonic()
        parser.feed(chunk)

    if parser.discarded:
        logger.warning('DataParser: discarded %d bytes before recovering', parser.discarded)
        parser.discarded = 0
    logger.log(level, 'DataParser: Received data: %s', parser.frames[0].hex())
    return parser.get_received_data()
