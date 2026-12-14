"""Shared startup checks, UART framing and commands for the Ruuvi NUS readers."""

from collections import deque
import logging
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Optional


# uart_tx_writeln_buf_binary() uses a 255-byte buffer, including $/length/checksum/CR/LF.
MAX_PAYLOAD = 250
POLL_TIMEOUT = 0.5
FRAME_IDLE_TIMEOUT = 1.0
ACK = b'! OK\r\n'


def _read_requirements(path):
    if not path.is_file():
        return ['pyserial']

    packages = []
    for line in path.read_text().splitlines():
        package = line.strip()
        if not package or package.startswith('#'):
            continue
        if package.startswith('file://'):
            package = Path(package).name
        elif package.startswith('-e') and '#egg=' in package:
            match = re.search(r'#egg=(\S+)', package)
            if not match:
                print(f"ERROR: Missing package name after #egg= in {path}")
                sys.exit(1)
            package = match.group(1)
        packages.append(package)
    if 'pyserial' not in packages:
        print(f"WARNING: Missing required package pyserial in {path}")
        sys.exit(1)
    return packages


def check_environment(requirements_path, report_error):
    """Check the interpreter and install missing dependencies before importing serial."""
    if sys.version_info[:2] < (3, 8):
        print("ERROR: Python 3.8 or newer is required.")
        sys.exit(1)

    from importlib.metadata import version, PackageNotFoundError

    missing = []
    for package in _read_requirements(requirements_path):
        try:
            version(package)
        except PackageNotFoundError:
            missing.append(package)

    if not missing:
        return
    command = ['pip', 'install', *missing]
    print('Install missing requirements:', ' '.join(command))
    try:
        subprocess.check_call(command)
    except subprocess.CalledProcessError as exc:
        report_error("'pip install' execution failed.")
        sys.exit(exc.returncode)


class DataParser:
    """Keep incomplete input and queue complete packets in wire order."""

    def __init__(self):
        self.data = bytearray()
        self.frames = deque()
        self.early_bytes = bytearray()
        self.discarded = 0
        # Zero between packets, a byte count for known binary data, or None
        # while searching for a boundary after a truncated frame.
        self._binary_remaining: Optional[int] = 0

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
        self.data.extend(chunk)
        while self.data:
            if log_reply is not None:
                line = self._reply_line(expired)
                if line is None:
                    break
                if line:
                    log_reply(f"Read from serial: {line.decode('ascii', errors='replace')}")
                    if line.startswith(b'# '):
                        continue
                    # The next binary read will parse these bytes, already captured here.
                    self.early_bytes.extend(self.data)
                    return line == b'! OK'
            if not self._consume_binary(expired, capture=log_reply is not None):
                break
        return None

    def _reply_line(self, expired):
        """Consume a reply or status line. Return None for partial text, b'' for binary."""
        data = self.data
        if not data.startswith((b'!', b'#')):
            return b''
        if self._binary_remaining:
            return self._overlapping_ack(expired)
        end = data.find(b'\n') + 1
        if not end and not expired:
            return None
        end = end or len(data)
        line = data[:end].strip()
        if line != b'! OK' and not line.startswith((b'# ', b'! ERROR')):
            return b''
        if self._binary_remaining is None and not self._is_recovery_reply(line):
            return b''
        del data[:end]
        return line

    def _overlapping_ack(self, expired):
        # A truncated frame can borrow bytes from the ACK as its checksum or
        # terminator. Keep an ambiguous suffix pending until more input arrives.
        if not ACK.startswith(self.data):
            return b''
        if not expired:
            return None
        if self.data != ACK:
            return b''
        self._binary_remaining = 0
        self.data.clear()
        return ACK.rstrip()

    def _is_recovery_reply(self, line):
        # A truncated packet can run directly into the reply. Ignore status
        # prefixes and apparent errors that would consume another frame or ACK.
        if line.startswith(b'# ') or b'$' in line or b'! ' in line[1:]:
            return False
        # Prefer a separate reply after the recovered packets, without
        # matching command strings in the middle of a buffered payload.
        _, separator, last = self.data.rstrip(b'\r\n').rpartition(b'\n')
        return not separator or (last != b'! OK' and not last.startswith(b'! ERROR'))

    def _consume_binary(self, expired, *, capture):
        # A valid payload can itself contain '$', CR/LF or even a whole frame.
        # Do not resynchronize until the outer frame fails or expires.
        data = self.data
        size = self._check_frame()
        if size is None and not expired:
            return False
        if size:
            self.frames.append(data[:size])
            consumed = size
        else:
            # Advance one byte at a time so we can still find a frame inside
            # the rejected candidate without interpreting its payload as text.
            if data.startswith(b'$') and self._binary_remaining == 0:
                self._binary_remaining = None
            self.discarded += 1
            consumed = 1
        # A recovered frame may end before the rejected outer packet does.
        if self._binary_remaining:
            self._binary_remaining -= consumed
        if capture:
            self.early_bytes.extend(data[:consumed])
        del data[:consumed]
        return True

    def _check_frame(self):
        """Mark binary bytes and return the valid frame size, zero for invalid or None for incomplete."""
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
        terminated = data[size - 2:size] == b'\r\n'
        checksum_ok = (sum(data[2:size - 3]) & 0xFF) == data[size - 3]
        if terminated or checksum_ok:
            # With a missing terminator, only the bytes through the checksum
            # are known to be binary. A real reply may start immediately after it.
            binary_size = size if terminated else size - 2
            self._binary_remaining = max(self._binary_remaining or 0, binary_size)
        return size if terminated and checksum_ok else 0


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


def write_cmd(ser, cmd, log_command):
    log_command(f'Write cmd to UART: {cmd.strip()}')
    ser.write(cmd.encode('ascii'))


def connect_device(ser, mac_addr, logger, log_command):
    logger.info(f'Connect to device with MAC address: {mac_addr}')
    write_cmd(ser, f'c {mac_addr}\r\n', log_command)
    if not wait_cmd_response(ser, 3, log_command):
        logger.error(f'Failed to connect to device with MAC address: {mac_addr}')
        return False
    logger.info(f'Connected to device with MAC address: {mac_addr}')
    try:
        received_data = wait_for_connection_data(ser, 4, log_command)
    except Exception as exc:
        logger.error(f'Error reading from serial port: {exc}')
        raise
    if not received_data:
        logger.error('Failed to receive any data from device')
    return received_data


def disconnect_device(ser, logger, log_command, *, ignore_error=False):
    logger.info('Disconnect from device')
    write_cmd(ser, 'd\r\n', log_command)
    if not wait_cmd_response(ser, 3, log_command, keep_data=False):
        if not ignore_error:
            logger.error('Failed to disconnect from device')
        return False
    logger.info('Disconnected from device')
    return True


def _wait_for_frame(ser, parser, timeout, fd_raw):
    """Poll until a frame is available, retrying incomplete input after idle gaps."""
    last_byte = time.monotonic()
    deadline = last_byte + timeout
    while not parser.frames:
        now = time.monotonic()
        if now >= deadline:
            return parser.handle_timeout()
        if parser.data and now - last_byte >= FRAME_IDLE_TIMEOUT and parser.handle_timeout():
            return True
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
    return True


def wait_binary_data(ser, timeout, logger, fd_raw=None, level=logging.INFO):
    parser = _parser_for(ser)
    if parser.early_bytes:
        if fd_raw is not None:
            fd_raw.write(bytes(parser.early_bytes))
        parser.early_bytes.clear()
        parser.feed()
    if not _wait_for_frame(ser, parser, timeout, fd_raw):
        return None
    if parser.discarded:
        logger.warning('DataParser: discarded %d bytes before recovering', parser.discarded)
        parser.discarded = 0
    logger.log(level, 'DataParser: Received data: %s', parser.frames[0].hex())
    return parser.get_received_data()
