#!/usr/bin/env python3

# -----------------------------------------------------------------------------------
# File: ruuvi_ble_nus_read_raw_log.py
# Copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
# Author: TheSomeMan
#
# Description: This script reads log messages via UART NUS.
# -----------------------------------------------------------------------------------

import argparse
import time
import logging
import sys
import os
import subprocess
import re
from datetime import datetime
from enum import Enum

description = """
This script is designed to download raw log records from RuuviAir.
The log file with log record is created in the same directory as the script, 
file name is in the format: YYYY-MM-DDTHH-MM-SS_raw_log.log.
The log file is created in the same directory as the script, 
log file name is in the format: YYYY-MM-DDTHH-MM-SS_raw_log_script.log.

Example of usage:

python3 ruuvi_ble_nus_read_raw_log.py --port /dev/ttyACM5 --mac_addr E1:9D:F3:4F:8A:A5

"""

requirements = ['pyserial']

def check_environment():
    def realpath(path):
        """
        Return the canonical path with a normalized case.

        It is useful on Windows for comparison paths in a case-insensitive manner.
        On Unix and Mac OS X it works as `os.path.realpath()` only.
        """
        return os.path.normcase(os.path.realpath(path))

    if sys.version_info[0] < 3:
        print("ERROR: Support for Python 2 is deprecated.")
        sys.exit(1)
    elif sys.version_info[0] == 3 and sys.version_info[1] < 8:
        print("ERROR: Python 3 versions older than 3.8 are not supported.")
        sys.exit(1)

    from importlib.metadata import version as package_version, PackageNotFoundError

    list_of_requirements = requirements
    list_of_requirements_from_file = []
    requirements_path = realpath(os.path.join(os.path.dirname(__file__), "requirements.txt"))
    if os.path.isfile(requirements_path):
        with open(requirements_path) as f:
            for line in f:
                line = line.strip()
                if line == '':
                    continue
                if line.startswith('file://'):
                    line = os.path.basename(line)
                if line.startswith('-e') and '#egg=' in line:
                    # version control URLs, take the egg= part at the end only
                    line = re.search(r'#egg=(\S+)', line).group(1)
                list_of_requirements_from_file.append(line)
        diff1 = [item for item in requirements if item not in list_of_requirements_from_file]
        if len(diff1) > 0:
            print(f"WARNING: The following Python requirements are missing in the {requirements_path}: {diff1}")
            sys.exit(1)
        list_of_requirements = list_of_requirements_from_file

    not_satisfied = []
    for package in list_of_requirements:
        try:
            package_version(package)
        except PackageNotFoundError:
            not_satisfied.append(package)

    if len(not_satisfied) > 0:
        print(f'The following Python requirements are not satisfied: {not_satisfied}')
        try:
            cmd_with_args = ['pip', 'install']
            cmd_with_args.extend(not_satisfied)
            print('Install missing requirements:')
            print(' '.join(cmd_with_args))
            subprocess.check_call(cmd_with_args)
        except subprocess.CalledProcessError as e:
            error("'pip install' execution failed.")
            sys.exit(e.returncode)

check_environment()
import serial

parser = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)

cur_time_str = datetime.now().strftime(f'%Y-%m-%dT%H-%M-%S')

# Define custom TRACE level
LOGGING_LEVEL_TRACE = 5  # Lower than DEBUG (10)
logging.addLevelName(LOGGING_LEVEL_TRACE, 'TRACE')


# This custom filter will allow through any records with a level less than ERROR
class StdoutFilter(logging.Filter):
    def filter(self, record):
        return record.levelno < logging.ERROR


class ColoredFormatter(logging.Formatter):
    """Formatter that adds colors to log messages based on severity level"""

    # ANSI color codes
    COLORS = {
        LOGGING_LEVEL_TRACE: '\033[90m',  # Dark Gray
        logging.DEBUG: '\033[36m',  # Cyan
        logging.INFO: '\033[32m',  # Green
        logging.WARNING: '\033[33m',  # Yellow
        logging.ERROR: '\033[31m',  # Red
        logging.CRITICAL: '\033[31;1m',  # Bold Red
    }
    RESET = '\033[0m'  # Reset color

    def format(self, record):
        # Get the formatted message from the parent formatter
        log_message = super().format(record)

        # Add color based on log level
        color = self.COLORS.get(record.levelno, "")
        if color:
            log_message = f"{color}{log_message}{self.RESET}"

        return log_message


class Logger:
    def __init__(self):
        self.logger = logging.getLogger(__name__)
        self.logger.setLevel(logging.DEBUG)
        # self.logger.setLevel(LOGGING_LEVEL_TRACE)

        # Colored formatter for console output
        console_formatter = ColoredFormatter('[%(asctime)s.%(msecs)03d %(levelname)s] %(message)s',
                                           datefmt='%Y-%m-%dT%H:%M:%S')

        handler_out = logging.StreamHandler(sys.stdout)
        handler_out.setLevel(logging.INFO)
        handler_out.setFormatter(console_formatter)
        # handler_out.addFilter(StdoutFilter())

        handler_err = logging.StreamHandler(sys.stderr)
        handler_err.setLevel(logging.ERROR)
        handler_err.setFormatter(console_formatter)

        self.logger.addHandler(handler_out)
        self.logger.addHandler(handler_err)

    def add_file_logger(self, log_file_name, level=logging.DEBUG):
        file_handler = logging.FileHandler(log_file_name)
        file_handler.setLevel(level)
        file_formatter = logging.Formatter('[%(asctime)s.%(msecs)03d %(levelname)s] %(message)s',
                                          datefmt='%Y-%m-%dT%H:%M:%S')
        file_handler.setFormatter(file_formatter)
        self.logger.addHandler(file_handler)

    def add_handler(self, handler):
        self.logger.addHandler(handler)

    def trace(self, msg):
        self.logger.log(LOGGING_LEVEL_TRACE, msg)

    def debug(self, msg):
        self.logger.debug(msg)

    def info(self, msg):
        self.logger.info(msg)

    def warning(self, msg):
        self.logger.warning(msg)

    def error(self, msg):
        self.logger.error(msg)

    def critical(self, msg):
        self.logger.critical(msg)


logger = Logger()


# Function to print error messages in red
def error(message):
    logger.error(message)
    color_red = '\033[0;31;1m'
    color_no = '\033[0m'  # No Color
    print(f"{color_red}Error: {message}{color_no}", file=sys.stderr)


def parse_arguments():
    parser.add_argument('--port',
                        type=str,
                        required=True,
                        default=None,
                        help='Serial Port')
    parser.add_argument('--mac_addr',
                        type=str,
                        required=True,
                        default=None,
                        help='MAC address of the device')
    parser.add_argument('--log',
                        action='store_true',
                        help='Save script log to file')

    arguments = parser.parse_args()

    return arguments

def wait_cmd_response(ser, timeout=3):
    start_time = time.monotonic()
    try:
        while time.monotonic() - start_time < timeout:
            line = ser.readline().decode('ascii', errors='ignore').strip()
            if not line:
                continue
            logger.debug(f'Read from serial: {line}')
            if line == "! OK":
                return True
            if line.startswith("! ERROR"):
                return False
        return False
    except Exception as e:
        logger.error(f'Error reading from serial port: {e}')
        raise

def send_reboot_cmd_and_wait(ser):
    reboot_timeout = 3
    start_time = time.monotonic()
    # logger.info("Send reboot cmd")
    # write_cmd(ser, 'r\r\n')
    # logger.info("Waiting for device to reboot")
    try:
        flag_rebooted = False
        flag_resp_ok = False
        while time.monotonic() - start_time < reboot_timeout:
            line = ser.readline().decode('ascii', errors='ignore').strip()
            if not line:
                continue
            logger.debug(f'Read from serial: {line}')
            if line == "# ==== REBOOT ====":
                logger.info("Device has rebooted")
                flag_rebooted = True
                break
        if flag_rebooted:
            flag_resp_ok = wait_cmd_response(ser)
        return flag_resp_ok
    except Exception as e:
        logger.error(f'Error reading from serial port: {e}')
        raise

def connect_device(ser, mac_addr):
    logger.info(f'Connect to device with MAC address: {mac_addr}')
    write_cmd(ser, f'c {mac_addr}\r\n')
    if not wait_cmd_response(ser):
        logger.error(f'Failed to connect to device with MAC address: {mac_addr}')
        return False
    logger.info(f'Connected to device with MAC address: {mac_addr}')
    timeout = 4
    start_time = time.monotonic()
    flag_received_data = False
    try:
        while not flag_received_data and (time.monotonic() - start_time < timeout):
            line = ser.readline().decode('ascii', errors='ignore').strip()
            if not line:
                continue
            logger.debug(f'Read from serial: {line}')
            flag_received_data = True
    except Exception as e:
        logger.error(f'Error reading from serial port: {e}')
        raise
    if not flag_received_data:
        logger.error(f'Failed to receive any data from device')
        return False
    return True

def disconnect_device(ser):
    logger.info(f'Disconnect from device')
    write_cmd(ser, f'd\r\n')
    if not wait_cmd_response(ser):
        logger.error(f'Failed to disconnect from device')
        return False
    logger.info(f'Disconnected from device')
    return True

class DataParser(object):
    class ParsingState(Enum):
        INITIAL = 0
        WAITING_FOR_START = 1
        WAITING_FOR_LEN = 2
        WAITING_FOR_DATA = 3
        WAITING_FOR_CHECKSUM = 4
        WAITING_FOR_END_CR = 5
        WAITING_FOR_END_LF = 6
        DONE = 7

    def __init__(self):
        self.parsing_state: DataParser.ParsingState = self.ParsingState.WAITING_FOR_START
        self.data: bytearray = bytearray()
        self.data_len: int = 0

    def handle_byte(self, byte):
        logger.trace(f'DataParser: handle byte: {byte:02x}')
        self.data.append(byte)
        while not self._parse_data():
            start_idx = self.data.find(b'$')
            if start_idx > 0:
                logger.error(f'DataParser: Drop first bytes: {self.data[0:start_idx].hex()}')
                self.data = self.data[start_idx:]
            else:
                logger.error(f'DataParser: Drop first bytes: {self.data.hex()}')
                self.data.clear()
            self._set_state(self.ParsingState.INITIAL)
        if self.parsing_state == self.ParsingState.DONE:
            return True
        return False

    def handle_timeout(self):
        if len(self.data) > 0:
            logger.warning(f'DataParser: Timeout: Drop accumulated data: {self.data.hex()}')
            self.data.clear()
        self._set_state_initial()

    def _set_state(self, state: ParsingState):
        if self.parsing_state != state:
            logger.trace(f'DataParser: {self.parsing_state} -> {state}')
        self.parsing_state = state

    def _set_state_initial(self):
        if self.parsing_state != self.ParsingState.INITIAL:
            logger.trace(f'DataParser: {self.parsing_state} -> INITIAL')
        if len(self.data) > 0:
            logger.warning(f'DataParser: Drop accumulated data: {self.data.hex()}')
        self._set_state(self.ParsingState.WAITING_FOR_START)

    def _parse_data(self) -> bool:
        if self.parsing_state == self.ParsingState.INITIAL:
            if len(self.data) == 0:
                return True
            self._set_state(self.ParsingState.WAITING_FOR_START)
        if self.parsing_state == self.ParsingState.WAITING_FOR_START:
            if len(self.data) < 1:
                return True
            if self.data[0] != b'$'[0]:
                return False
            self._set_state(self.ParsingState.WAITING_FOR_LEN)
        if self.parsing_state == self.ParsingState.WAITING_FOR_LEN:
            if len(self.data) < 2:
                return True
            self.data_len = self.data[1]
            self._set_state(self.ParsingState.WAITING_FOR_DATA)
        if self.parsing_state == self.ParsingState.WAITING_FOR_DATA:
            if len(self.data) < 2 + self.data_len:
                logger.trace(f"DataParser: data len: {len(self.data)}, expected len: {2 + self.data_len}")
                return True
            logger.trace(f'DataParser: data len: {len(self.data)}')
            self._set_state(self.ParsingState.WAITING_FOR_CHECKSUM)
        if self.parsing_state == self.ParsingState.WAITING_FOR_CHECKSUM:
            if len(self.data) < 2 + self.data_len + 1:
                return True
            checksum = self.data[2 + self.data_len]
            calculated_checksum = 0
            for b in self.data[2 + self.data_len: 3 + self.data_len]:
                calculated_checksum += b
            calculated_checksum = calculated_checksum & 0xFF
            if calculated_checksum != checksum:
                return False
            self._set_state(self.ParsingState.WAITING_FOR_END_CR)
        if self.parsing_state == self.ParsingState.WAITING_FOR_END_CR:
            if len(self.data) < 2 + self.data_len + 2:
                return True
            if self.data[3 + self.data_len] != b'\r'[0]:
                return False
            self._set_state(self.ParsingState.WAITING_FOR_END_LF)
        if self.parsing_state == self.ParsingState.WAITING_FOR_END_LF:
            if len(self.data) < 2 + self.data_len + 3:
                return True
            if self.data[4 + self.data_len] != b'\n'[0]:
                return False
            self._set_state(self.ParsingState.DONE)
        return True

    def get_received_data(self):
        assert self.parsing_state == self.ParsingState.DONE
        data = self.data[2:2 + self.data_len]
        logger.debug(f'DataParser: Received data: {self.data.hex()}')
        self.data.clear()
        self._set_state_initial()
        return data


def wait_binary_data(ser, fd_raw=None, timeout=2) -> bytearray | None:
    ser.timeout = 0.5
    data_parser = DataParser()
    buf = bytearray()
    start_time = time.monotonic()
    while (time.monotonic() - start_time) < timeout:
        byte = ser.read(size=1)
        if byte is None or len(byte) == 0:
            data_parser.handle_timeout()
            if fd_raw is not None and len(buf) > 0:
                fd_raw.write(buf)
                fd_raw.write(b'\n')
            continue
        buf.extend(byte)
        if data_parser.handle_byte(byte[0]):
            if fd_raw is not None:
                fd_raw.write(buf)
            return data_parser.get_received_data()
    return None


def write_cmd(ser, cmd):
    logger.debug(f'Write cmd to UART: {cmd.strip()}')
    ser.write(cmd.encode('ascii'))

def read_raw_log(ser):
    logger.debug("Set binary mode")
    write_cmd(ser, 'b\r\n')
    if not wait_cmd_response(ser, timeout=3):
        logger.error("Failed to read historical data")
        return
    logger.debug("Read log messages")
    raw_file_name = f'{cur_time_str}_raw_log.raw'
    raw_log_file_name = f'{cur_time_str}_raw_log.log'
    logger.info(f'Save log records to file: {raw_log_file_name}')
    with open(raw_file_name, 'wb') as f_raw:
        with open(raw_log_file_name, 'w', newline='') as f:
            try:
                while True:
                    data = wait_binary_data(ser, f_raw)
                    if not data:
                        logger.error("Timeout waiting for binary data")
                        return
                    try:
                        decoded_data = data.decode('ascii', errors='strict')
                    except UnicodeDecodeError as e:
                        logger.error(f"Failed to decode data: {e}")
                        decoded_data = data.decode('ascii', errors='ignore')
                    decoded_data = decoded_data.rstrip('\n')
                    logger.debug(f'Decoded data: {decoded_data}')
                    f.write(f'{decoded_data}\n')
                    print(f'{decoded_data}', file=sys.stdout, flush=True)
            except KeyboardInterrupt:
                logger.warning("Interrupted by user (Ctrl+C)")


def main():
    args = parse_arguments()

    if args.log:
        logger.add_file_logger(f'{cur_time_str}_raw_log_script.log')

    logger.info(f'Opening port: {args.port}')

    with serial.Serial(args.port, baudrate=115200, timeout=1) as ser:
        send_reboot_cmd_and_wait(ser)
        if connect_device(ser, args.mac_addr):
            try:
                read_raw_log(ser)
            finally:
                disconnect_device(ser)
    pass


if __name__ == "__main__":
    main()
