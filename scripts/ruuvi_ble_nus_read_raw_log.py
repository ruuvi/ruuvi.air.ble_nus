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

import ruuvi_ble_nus_uart as uart
from ruuvi_ble_nus_uart import DataParser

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
    return uart.wait_cmd_response(ser, timeout, logger.debug)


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


def wait_binary_data(ser, fd_raw=None, timeout=2) -> bytearray | None:
    return uart.wait_binary_data(ser, timeout, logger.logger, fd_raw, level=logging.DEBUG)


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
                    if data is None:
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
    check_environment()
    import serial

    main()
