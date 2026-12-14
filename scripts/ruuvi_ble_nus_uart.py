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
FRAME_OVERHEAD = 5  # $, length, checksum, CR, LF
POLL_TIMEOUT = 0.5
FRAME_IDLE_TIMEOUT = 1.0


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


def _log_serial_input(log_reply, data):
    """Keep binary bytes, including partial frames, out of text logs."""
    text = data.rstrip(b'\r\n')
    if all(32 <= byte < 127 for byte in text):
        log_reply(f"Read from serial: {text.decode('ascii').strip()}")
    else:
        log_reply(f"Read from serial (hex): {data.hex()}")


class DataParser:
    """Keep incomplete input and queue complete packets in wire order."""

    def __init__(self):
        self.data = bytearray()
        self.frames = deque()
        self.early_bytes = bytearray()
        self.discarded = 0
        self._binary_remaining = 0
        self._needs_boundary = False
        # Offsets refer to early_bytes, which keeps tentative text in wire order.
        self._recovery_window = range(0)
        self._pending_lines = []
        self._reply_index: Optional[int] = None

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
        confirmed = self._parse_input(expired, log_reply)
        if log_reply is None or self._reply_index is None or not (confirmed or expired):
            return None
        reply = self._pending_lines[self._reply_index]
        response = self.early_bytes[reply].strip() == b'! OK'
        for span in self._pending_lines:
            _log_serial_input(log_reply, self.early_bytes[span])
        for span in reversed(self._pending_lines):
            del self.early_bytes[span]
        self._clear_pending_lines()
        # The next binary read will parse these bytes, already captured here.
        self.early_bytes.extend(self.data)
        return response

    def _parse_input(self, expired, log_reply):
        """Return True only for a reply outside the possible damaged packet."""
        while self.data:
            line = self._reply_line(expired) if log_reply is not None else b''
            if line is None:
                break
            if not line:
                if not self._consume_binary(expired, capture=log_reply is not None):
                    break
            elif len(self.early_bytes) in self._recovery_window:
                self._remember_line(line)
            elif log_reply is not None and line.startswith(b'# '):
                _log_serial_input(log_reply, line)
            else:
                self._remember_line(line)
                return True
        return False

    def _remember_line(self, line):
        # Keep tentative status lines and a reply in the capture. A later
        # reply supersedes them without moving any of the intervening frames.
        if line.startswith(b'!'):
            if self._reply_index is not None:
                # Status lines following the old candidate can belong to
                # the real reply. Leave them pending.
                del self._pending_lines[:self._reply_index + 1]
            self._reply_index = len(self._pending_lines)
        start = len(self.early_bytes)
        self.early_bytes.extend(line)
        self._pending_lines.append(slice(start, len(self.early_bytes)))

    def _clear_pending_lines(self):
        self._pending_lines.clear()
        self._reply_index = None

    def _reply_line(self, expired):
        """Consume a reply or status line. Return None for partial text, b'' for binary."""
        data = self.data
        if not data.startswith((b'!', b'#')):
            return b''
        end = data.find(b'\n') + 1
        if not end and not expired:
            return None
        end = end or len(data)
        line = data[:end]
        if line.strip() != b'! OK' and not line.startswith((b'# ', b'! ERROR')):
            return b''
        if len(self.early_bytes) in self._recovery_window:
            if not self._possible_reply(line):
                return b''
            self._binary_remaining = 0
        del data[:end]
        return line

    def _possible_reply(self, line):
        # An impossible length gives no hint where the payload ends. A
        # timeout alone cannot turn text inside that payload into a reply.
        if self._needs_boundary:
            if not self._has_binary_trailer():
                return False
            self._needs_boundary = False
        # A truncated frame can overlap a real reply, but a line wholly
        # inside it belongs to the binary capture.
        if self._binary_remaining and (len(line) < self._binary_remaining or line.startswith(b'# ')):
            return False
        return line.endswith(b'\r\n') and b'$' not in line and b'! ' not in line[1:]

    def _has_binary_trailer(self):
        packet = self.early_bytes[self._recovery_window.start:]
        return (len(packet) >= FRAME_OVERHEAD and packet.endswith(b'\r\n')
                and (sum(packet[2:-3]) & 0xFF) == packet[-3])

    def _consume_binary(self, expired, *, capture):
        # A valid payload can itself contain '$', CR/LF or even a whole frame.
        # Do not resynchronize until the outer frame fails or expires.
        data = self.data
        size = self._check_frame()
        if size is None and (not expired or self._preserve_partial_frame()):
            return False
        if size:
            self.frames.append(data[:size])
            self._needs_boundary = False
            consumed = size
        else:
            # Unframed trailing bytes disprove a tentative command boundary.
            self._clear_pending_lines()
            # Advance one byte at a time so we can still find a frame inside
            # the rejected candidate without interpreting its payload as text.
            if capture and data.startswith(b'$'):
                # Every rejected header starts recovery, even if neither the
                # checksum nor the terminator matches the declared length.
                start = len(self.early_bytes)
                self._recovery_window = range(start, start + MAX_PAYLOAD + FRAME_OVERHEAD)
            self.discarded += 1
            consumed = 1
        # A recovered frame may end before the rejected outer packet does.
        self._binary_remaining = max(0, self._binary_remaining - consumed)
        if capture:
            self.early_bytes.extend(data[:consumed])
        del data[:consumed]
        return True

    def _preserve_partial_frame(self):
        if self._reply_index is None:
            return False
        # A damaged length can leave the original checksum and CR/LF
        # immediately after an embedded reply. If that checksum is '$',
        # verify it against the captured payload before treating it as a header.
        if self.data.startswith(b'$\r\n') and len(self.early_bytes) + 2 in self._recovery_window:
            payload = self.early_bytes[self._recovery_window.start + 2:]
            if (sum(payload) & 0xFF) == ord('$'):
                return False
        # Keep the prefix after a tentative reply unless a later command
        # could be hidden inside another truncated frame.
        return b'! OK\r\n' not in self.data and b'! ERROR' not in self.data

    def _check_frame(self):
        """Mark binary bytes and return the valid frame size, zero for invalid or None for incomplete."""
        data = self.data
        if data[0] != ord('$'):
            return 0
        if len(data) < 2:
            return None
        if not 1 <= data[1] <= MAX_PAYLOAD:
            # A dollar sign inside a known binary span is payload. The
            # outer frame already supplies the end of that span.
            self._needs_boundary = not self._binary_remaining
            return 0
        size = data[1] + FRAME_OVERHEAD
        if len(data) < size:
            return None
        terminated = data[size - 2:size] == b'\r\n'
        checksum_ok = (sum(data[2:size - 3]) & 0xFF) == data[size - 3]
        if terminated and checksum_ok:
            return size
        if terminated or checksum_ok:
            # With a missing terminator, only the bytes through the checksum
            # are known to be binary. A real reply may start immediately after it.
            binary_size = size if terminated else size - 2
            self._binary_remaining = max(self._binary_remaining, binary_size)
        # _consume_binary starts recovery independently of this known span.
        return 0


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


def _connection_status(data) -> Optional[bool]:
    """Return None while a leading disconnect notification may still be incomplete."""
    disconnected = b'# DISCONNECTED'
    first, newline, _ = data.lstrip().partition(b'\n')
    if first.rstrip() == disconnected:
        return False
    if not newline and disconnected.startswith(first):
        return None
    return True


def wait_for_connection_data(ser, timeout, log_reply):
    """Wait for text or binary input without consuming the first frame."""
    parser = _parser_for(ser)
    # Frames can precede the ACK, and the ACK read can include trailing data.
    if parser.frames and not parser.data.strip():
        return True

    deadline = time.monotonic() + timeout
    status = _connection_status(parser.data)
    while status is None:
        if time.monotonic() >= deadline:
            reset_parser(ser)
            return False
        chunk = ser.readline()
        if not chunk.strip() and not parser.data.strip():
            continue
        # As with bytes buffered after the ACK, let the first binary read
        # parse the input after copying the original bytes to the raw log.
        parser.early_bytes.extend(chunk)
        parser.data.extend(chunk)
        status = _connection_status(parser.data)
    _log_serial_input(log_reply, parser.data if status else b'# DISCONNECTED')
    if not status:
        reset_parser(ser)
    return status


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
    logger.info('Initial disconnect (the adapter may already be idle)' if ignore_error else 'Disconnect from device')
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
