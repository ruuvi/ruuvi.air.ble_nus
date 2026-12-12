#!/usr/bin/env python3

# -----------------------------------------------------------------------------------
# File: ruuvi_ble_nus_read_hist.py
# Copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
# Author: TheSomeMan
#
# Description: This script reads historical data from Ruuvi sensors via UART NUS.
# -----------------------------------------------------------------------------------

import argparse
import time
import logging
import sys
import os
import subprocess
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Dict
import csv

description = """
This script is designed to download measurement history from Ruuvi sensors: RuuviTag and RuuviAir.
The log file is created in the same directory as the script, 
log file name is in the format: YYYY-MM-DDTHH-MM-SS_read_hist.log.
The CSV file with historical data is created in the same directory as the script, 
file name is in the format: YYYY-MM-DDTHH-MM-SS_hist.csv.

Examples of usage:

1. Read all historical data from RuuviTag sensor:
python3 ruuvi_ble_nus_read_hist.py --port /dev/ttyACM5 --mac_addr DB:50:4B:2A:65:6A --req env

2. Read historical data from the RuuviTag sensor for the last hour:
python3 ruuvi_ble_nus_read_hist.py --port /dev/ttyACM5 --mac_addr DB:50:4B:2A:65:6A --req env --time_interval 3600

3. Read all historical data from RuuviAir sensor:
python3 ruuvi_ble_nus_read_hist.py --port /dev/ttyACM5 --mac_addr D0:EE:40:C1:60:DC --req airq --multi

4. Read all historical data from RuuviAir sensor for the last hour:
python3 ruuvi_ble_nus_read_hist.py --port /dev/ttyACM5 --mac_addr D0:EE:40:C1:60:DC --req airq --multi --time_interval 3600

"""

requirements = ['pyserial']

REQ_TYPE_AIRQ = 'airq'
REQ_TYPE_ENV = 'env'

parser = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)

cur_time_str = datetime.now().strftime(f'%Y-%m-%dT%H-%M-%S')


# This custom filter will allow through any records with a level less than ERROR
class StdoutFilter(logging.Filter):
    def filter(self, record):
        return record.levelno < logging.ERROR


class Logger:
    def __init__(self):
        self.logger = logging.getLogger(__name__)
        self.logger.setLevel(logging.INFO)

        formatter = logging.Formatter('[%(asctime)s.%(msecs)03d %(levelname)s] %(message)s',
                                      datefmt='%Y-%m-%dT%H:%M:%S')

        log_file_name = f'{cur_time_str}_read_hist.log'
        file_handler = logging.FileHandler(log_file_name)
        # file_handler.setLevel(logging.DEBUG)
        file_handler.setLevel(logging.INFO)

        handler_out = logging.StreamHandler(sys.stdout)
        handler_out.setLevel(logging.INFO)
        handler_out.setFormatter(formatter)
        # handler_out.addFilter(StdoutFilter())

        handler_err = logging.StreamHandler(sys.stderr)
        handler_err.setLevel(logging.ERROR)
        handler_err.setFormatter(formatter)

        self.logger.addHandler(handler_out)
        self.logger.addHandler(handler_err)
        self.logger.addHandler(file_handler)

    def addHandler(self, handler):
        self.logger.addHandler(handler)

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
    parser.add_argument('--req',
                        type=str,
                        choices=[REQ_TYPE_AIRQ, REQ_TYPE_ENV],
                        required=True,
                        default=None,
                        help='Request type')
    parser.add_argument('--multi',
                        action="store_true",
                        required=False,
                        default=False,
                        help='Request multiple records')
    parser.add_argument('--raw',
                        action="store_true",
                        required=False,
                        default=False,
                        help='Store raw values in the CSV, including Ruuvi Air unavailable codes '
                             'that otherwise appear as empty fields')
    parser.add_argument('--utc',
                        action="store_true",
                        required=False,
                        default=False,
                        help='Use UTC time in the csv file instead of local time')
    parser.add_argument('--cur_time',
                        type=int,
                        required=False,
                        default=None,
                        help='Use this current time in the request instead of the actual current time')
    parser.add_argument('--time_interval',
                        type=int,
                        required=False,
                        default=None,
                        help='Time interval in seconds for the request')

    arguments = parser.parse_args()

    return arguments

def wait_cmd_response(ser, timeout=3):
    start_time = time.monotonic()
    try:
        while time.monotonic() - start_time < timeout:
            line = ser.readline().decode('ascii', errors='ignore').strip()
            if not line:
                continue
            logger.info(f'Read from serial: {line}')
            if line == "! OK":
                return True
            if line.startswith("! ERROR"):
                return False
        return False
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
            logger.info(f'Read from serial: {line}')
            flag_received_data = True
    except Exception as e:
        logger.error(f'Error reading from serial port: {e}')
        raise
    if not flag_received_data:
        logger.error(f'Failed to receive any data from device')
        return False
    return True

def disconnect_device(ser, ignore_error=False):
    logger.info(f'Disconnect from device')
    write_cmd(ser, f'd\r\n')
    if not wait_cmd_response(ser):
        if not ignore_error:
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
        logger.debug(f'DataParser: handle byte: {byte:02x}')
        self.data.append(byte)
        while not self._parse_data():
            start_idx = self.data.find(b'$')
            if start_idx > 0:
                logger.debug(f'DataParser: Drop first bytes: {self.data[0:start_idx].hex()}')
                self.data = self.data[start_idx:]
            else:
                logger.debug(f'DataParser: Drop first bytes: {self.data.hex()}')
                self.data.clear()
            self._set_state(self.ParsingState.INITIAL)
        if self.parsing_state == self.ParsingState.DONE:
            return True
        return False

    def handle_timeout(self):
        logger.warning(f'DataParser: Timeout')
        if len(self.data) > 0:
            logger.warning(f'DataParser: Drop accumulated data: {self.data.hex()}')
            self.data.clear()
        self._set_state_initial()

    def _set_state(self, state: ParsingState):
        if self.parsing_state != state:
            logger.debug(f'DataParser: {self.parsing_state} -> {state}')
        self.parsing_state = state

    def _set_state_initial(self):
        if self.parsing_state != self.ParsingState.INITIAL:
            logger.debug(f'DataParser: {self.parsing_state} -> INITIAL')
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
                logger.debug(f"DataParser: data len: {len(self.data)}, expected len: {2 + self.data_len}")
                return True
            logger.debug(f'DataParser: data len: {len(self.data)}')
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
        logger.info(f'DataParser: Received data: {self.data.hex()}')
        self.data.clear()
        self._set_state_initial()
        return data


def wait_binary_data(ser, timeout=10) -> bytearray | None:
    ser.timeout = 0.5

    data_parser = DataParser()

    start_time = time.monotonic()
    while (time.monotonic() - start_time) < timeout:
        byte = ser.read(size=1)
        if byte is None or len(byte) == 0:
            data_parser.handle_timeout()
            continue
        if data_parser.handle_byte(byte[0]):
            return data_parser.get_received_data()
    return None


class HistRecordAirQ(object):
    def __init__(self, data):
        data_hex = ' '.join([f'{x:02x}' for x in data])
        logger.info(f'HistRecordAirQ Data: {data_hex}')
        if len(data) != 38:
            raise ValueError(f"Invalid data length: {len(data)} != 38")
        self.data = data
        self.timestamp = int.from_bytes(self.data[0:4], byteorder='big')
        self.data_fmt = int.from_bytes(self.data[4:5], byteorder='big')
        if self.data_fmt != 0xE1:
            raise ValueError(f"Invalid data format: {self.data_fmt:02x} != 0xE1")
        self.temperature = int.from_bytes(self.data[5:7], byteorder='big', signed=True)
        self.humidity = int.from_bytes(self.data[7:9], byteorder='big')
        self.pressure = int.from_bytes(self.data[9:11], byteorder='big')
        self.pm1p0 = int.from_bytes(self.data[11:13], byteorder='big')
        self.pm2p5 = int.from_bytes(self.data[13:15], byteorder='big')
        self.pm4p0 = int.from_bytes(self.data[15:17], byteorder='big')
        self.pm10p0 = int.from_bytes(self.data[17:19], byteorder='big')
        self.co2 = int.from_bytes(self.data[19:21], byteorder='big')
        self.voc = int.from_bytes(self.data[21:22], byteorder='big')
        self.nox = int.from_bytes(self.data[22:23], byteorder='big')
        self.luminosity = int.from_bytes(self.data[23:26], byteorder='big')
        self.sound_dba_inst = int.from_bytes(self.data[26:27], byteorder='big')
        self.sound_dba_avg = int.from_bytes(self.data[27:28], byteorder='big')
        self.sound_dba_peak = int.from_bytes(self.data[28:29], byteorder='big')
        self.seq_num = int.from_bytes(self.data[29:32], byteorder='big')
        self.flags = int.from_bytes(self.data[32:33], byteorder='big')
        self.reserved1 = int.from_bytes(self.data[33:34], byteorder='big')
        self.reserved2 = int.from_bytes(self.data[34:35], byteorder='big')
        self.reserved3 = int.from_bytes(self.data[35:36], byteorder='big')
        self.reserved4 = int.from_bytes(self.data[36:37], byteorder='big')
        self.reserved5 = int.from_bytes(self.data[37:38], byteorder='big')
        self.nox <<= 1
        self.nox += 1 if (self.flags & 0x80) != 0 else 0
        self.voc <<= 1
        self.voc += 1 if (self.flags & 0x40) != 0 else 0
        self.sound_dba_peak <<= 1
        self.sound_dba_peak += 1 if (self.flags & 0x20) != 0 else 0
        self.sound_dba_avg <<= 1
        self.sound_dba_avg += 1 if (self.flags & 0x10) != 0 else 0
        self.sound_dba_inst <<= 1
        self.sound_dba_inst += 1 if (self.flags & 0x08) != 0 else 0
        self.flags &= 0x07

    def csv_values(self, store_raw: bool):
        def value(raw, invalid, *, scale=1, offset=0):
            if store_raw:
                return raw
            if raw == invalid:
                return None
            # Humidity has the finest E1 resolution at 0.0025 %.
            return round(raw * scale + offset, 4)

        # Preserve the original unsigned code for unavailable temperature in --raw.
        temperature = 0x8000 if self.temperature == -0x8000 else self.temperature
        return [
            value(temperature, 0x8000, scale=0.005),
            value(self.humidity, 0xFFFF, scale=0.0025),
            value(self.pressure, 0xFFFF, offset=50000),
            value(self.pm1p0, 0xFFFF, scale=0.1),
            value(self.pm2p5, 0xFFFF, scale=0.1),
            value(self.pm4p0, 0xFFFF, scale=0.1),
            value(self.pm10p0, 0xFFFF, scale=0.1),
            value(self.co2, 0xFFFF),
            value(self.voc, 0x1FF),
            value(self.nox, 0x1FF),
            value(self.luminosity, 0xFFFFFF, scale=0.01),
            value(self.sound_dba_inst, 0x1FF, scale=0.2, offset=18),
            value(self.sound_dba_avg, 0x1FF, scale=0.2, offset=18),
            value(self.sound_dba_peak, 0x1FF, scale=0.2, offset=18),
            value(self.seq_num, 0xFFFFFF),
            self.flags,
        ]

    def __str__(self):
        return f"timestamp: {self.timestamp}, " \
               f"temp: {self.temperature}, " \
               f"humid: {self.humidity}, " \
               f"press: {self.pressure}, " \
               f"pm1_0: {self.pm1p0}, " \
               f"pm2_5: {self.pm2p5}, " \
               f"pm4_0: {self.pm4p0}, " \
               f"pm10: {self.pm10p0}, " \
               f"co2: {self.co2}, " \
               f"voc: {self.voc}, " \
               f"nox: {self.nox}, " \
               f"luminosity: {self.luminosity}, " \
               f"sound_dba_inst: {self.sound_dba_inst}, " \
               f"sound_dba_avg: {self.sound_dba_avg}, " \
               f"sound_dba_peak: {self.sound_dba_peak}, " \
               f"seq_num: {self.seq_num}, " \
               f"flags: {self.flags}"

    def __repr__(self):
        return str(self)

    def hex(self):
        return self.data.hex()


class HistRecordEnv(object):
    def __init__(self, data: bytearray, *, signed: bool = False):
        if len(data) != 8:
            raise ValueError(f"Invalid data length: {len(data)} != 8")
        self.data = data
        self.timestamp = int.from_bytes(self.data[0:4], byteorder='big')
        self.raw_value = int.from_bytes(self.data[4:8], byteorder='big', signed=signed)

    def __str__(self):
        return f"timestamp: {self.timestamp}, raw_value: {self.raw_value}"

    def __repr__(self):
        return str(self)

    def hex(self):
        return self.data.hex()


class HistRecordEnvTemp(HistRecordEnv):
    def __init__(self, data):
        super().__init__(data, signed=True)
        self.value = self.raw_value / 100.0

    def __str__(self):
        return f"timestamp: {self.timestamp}, raw_value: {self.raw_value}, temperature: {self.value}"


class HistRecordEnvHumid(HistRecordEnv):
    def __init__(self, data):
        super().__init__(data)
        self.value = self.raw_value / 100.0

    def __str__(self):
        return f"timestamp: {self.timestamp}, raw_value: {self.raw_value}, humidity: {self.value}"


class HistRecordEnvPressure(HistRecordEnv):
    def __init__(self, data):
        super().__init__(data)
        self.value = self.raw_value / 1.0

    def __str__(self):
        return f"timestamp: {self.timestamp}, raw_value: {self.raw_value}, pressure: {self.value}"


class HistData(object):
    class BinaryDataType(Enum):
        FMT_05 = 0x05,
        FMT_E1 = 0xE1,
        HIST_DATA = 0x00,
        UNKNOWN = 0xFF,

    class BinaryDataDest(Enum):
        DEST_TEMPERATURE = 0x30,
        DEST_HUMIDITY = 0x31,
        DEST_PRESSURE = 0x32,
        DEST_RUUVI_TAG_ENVIRONMENTAL = 0x3A,
        DEST_AIRQ = 0x3B,
        UNKNOWN = 0xFF,

    class BinaryDataOp(Enum):
        OP_WRITE = 0x10,
        OP_READ = 0x11,
        OP_MULTI_WRITE = 0x20,
        OP_MULTI_READ = 0x21,
        UNKNOWN = 0xFF,

    def __init__(self, data):
        self.data = data
        if len(self.data) == 0:
            raise ValueError("Invalid data length")
        self.fmt = HistData.BinaryDataType.UNKNOWN
        self.dest = HistData.BinaryDataDest.UNKNOWN
        self.op = 0

    def __repr__(self):
        return str(self)


class HistDataAirq(HistData):
    def __init__(self, data):
        super().__init__(data)
        self.records: list[HistRecordAirQ] = []
        self.record_len = None
        self.num_records = None
        fmt = self.data[0]
        if fmt == HistData.BinaryDataType.FMT_E1.value[0]:
            self.fmt = HistData.BinaryDataType.FMT_E1
            return
        if fmt != HistData.BinaryDataType.HIST_DATA.value[0]:
            raise ValueError(f"Invalid format: {fmt:0x2x}")
        self.fmt = HistData.BinaryDataType.HIST_DATA
        try:
            self._parse_fmt_hist_data()
        except ValueError as e:
            logger.error(f'Error parsing binary data: {e}')
            data_hex = [f'{x:02x} ' for x in self.data]
            logger.error(f'Data: {data_hex}')
            raise

    def __str__(self):
        return f"type={self.dest}, num_records={self.num_records}"

    def _parse_fmt_hist_data(self):
        if len(self.data) < 5:
            raise ValueError(f"Length {len(self.data)} of data is less than 5")
        dest = self.data[1]
        op = self.data[2]
        if dest == HistData.BinaryDataDest.DEST_AIRQ.value[0]:
            if op == HistData.BinaryDataOp.OP_WRITE.value[0]:
                self.op = HistData.BinaryDataOp.OP_WRITE
            elif op == HistData.BinaryDataOp.OP_MULTI_WRITE.value[0]:
                self.op = HistData.BinaryDataOp.OP_MULTI_WRITE
            else:
                raise ValueError(f"Invalid operation: {op:0x2x}")
            self.dest = HistData.BinaryDataDest.DEST_AIRQ
            self.num_records = self.data[3]
            self.record_len = self.data[4]
            expected_packet_len = 5 + self.record_len * self.num_records
            if len(self.data) != expected_packet_len:
                raise ValueError(f"Invalid data length: {len(self.data)} != {expected_packet_len}")
            for i in range(self.num_records):
                self.records.append(
                    HistRecordAirQ(self.data[5 + i * self.record_len: 5 + (i + 1) * self.record_len]))
        else:
            raise ValueError(f"Invalid destination: {dest:0x2x}")


class HistDataEnvRecord(object):
    def __init__(self, timestamp):
        self.timestamp = timestamp
        self.raw_temperature = None
        self.raw_humidity = None
        self.raw_pressure = None

    def __str__(self):
        return f"timestamp: {self.timestamp}, temp: {self.get_temperature()}, humid: {self.get_humidity()}, press: {self.get_pressure()}"

    def __repr__(self):
        return str(self)

    def get_temperature(self):
        if self.raw_temperature is None:
            return None
        return self.raw_temperature / 100.0

    def get_humidity(self):
        if self.raw_humidity is None:
            return None
        return self.raw_humidity / 100.0

    def get_pressure(self):
        if self.raw_pressure is None:
            return None
        return self.raw_pressure / 1.0


class HistDataEnv(HistData):
    def __init__(self, data):
        super().__init__(data)
        self.record: HistRecordEnv | None = None
        fmt = self.data[0]
        if fmt == HistData.BinaryDataType.FMT_05.value[0]:
            self.fmt = HistData.BinaryDataType.FMT_05
            return
        if fmt != HistData.BinaryDataType.HIST_DATA.value[0]:
            raise ValueError(f"Invalid format: {fmt:0x2x}")
        self.fmt = HistData.BinaryDataType.HIST_DATA
        try:
            self._parse_fmt_hist_data()
        except ValueError as e:
            logger.error(f'Error parsing binary data: {e}')
            data_hex = [f'{x:02x} ' for x in self.data]
            logger.error(f'Data: {data_hex}')

    def __str__(self):
        return f"type={self.dest}, record={self.record}"

    def _parse_fmt_hist_data(self):
        if len(self.data) != 11:
            raise ValueError(f"Length {len(self.data)} of data is not equal to 11")
        dest = self.data[1]
        op = self.data[2]
        if op == HistData.BinaryDataOp.OP_WRITE.value[0]:
            self.op = HistData.BinaryDataOp.OP_WRITE
        else:
            raise ValueError(f"Invalid operation: {op:0x2x}")

        if dest == HistData.BinaryDataDest.DEST_TEMPERATURE.value[0]:
            self.dest = HistData.BinaryDataDest.DEST_TEMPERATURE
            self.record = HistRecordEnvTemp(self.data[3:11])
        elif dest == HistData.BinaryDataDest.DEST_HUMIDITY.value[0]:
            self.dest = HistData.BinaryDataDest.DEST_HUMIDITY
            self.record = HistRecordEnvHumid(self.data[3:11])
        elif dest == HistData.BinaryDataDest.DEST_PRESSURE.value[0]:
            self.dest = HistData.BinaryDataDest.DEST_PRESSURE
            self.record = HistRecordEnvPressure(self.data[3:11])
        elif dest == HistData.BinaryDataDest.DEST_RUUVI_TAG_ENVIRONMENTAL.value[0]:
            self.dest = HistData.BinaryDataDest.DEST_RUUVI_TAG_ENVIRONMENTAL
            self.record = HistRecordEnv(self.data[3:11])
        else:
            raise ValueError(f"Invalid destination: {dest:0x2x}")


def write_cmd(ser, cmd):
    logger.info(f'Write cmd to UART: {cmd.strip()}')
    ser.write(cmd.encode('ascii'))

def write_cmd_read_hist(ser, req_type, flag_multi, cur_time, time_start):
    cmd = f'w {req_type:02x} 00 {(0x21 if flag_multi else 0x11):02x} '
    cmd += f'{(cur_time >> 24) & 0xFF:02X} {(cur_time >> 16) & 0xFF:02X} {(cur_time >> 8) & 0xFF:02X} {cur_time & 0xFF:02X} '
    cmd += f'{(time_start >> 24) & 0xFF:02X} {(time_start >> 16) & 0xFF:02X} {(time_start >> 8) & 0xFF:02X} {time_start & 0xFF:02X}'
    cmd += '\r\n'
    write_cmd(ser, cmd)


def read_hist_data_airq(ser, req, flag_multi, cur_time, time_start, store_raw=False, use_utc=False):
    req_type = 0x3B
    write_cmd_read_hist(ser, req_type, flag_multi, cur_time, time_start)
    if not wait_cmd_response(ser, timeout=5):
        logger.error("Failed to read historical data")
        return False

    packet_cnt = 0
    record_cnt = 0
    records_lost_cnt = 0
    timestamp_start = time.monotonic()
    expected_timestamp = None
    records_list: list[HistRecordAirQ] = []
    while True:
        data = wait_binary_data(ser)
        if not data:
            logger.error("Timeout waiting for binary data")
            return False
        packet_cnt += 1
        logger.debug(f'Read binary data: {data.hex()}')
        hist_data = HistDataAirq(data)
        if hist_data.fmt != HistData.BinaryDataType.HIST_DATA:
            logger.info(f'Skip record, fmt={hist_data.fmt}')
            continue
        logger.info(f'hist_data: {hist_data}')
        if hist_data.num_records is None:
            return False
        if hist_data.num_records == 0:
            logger.info(f'End of history')
            break
        records_list.extend(hist_data.records)
        record_cnt += len(hist_data.records)
        first_record_timestamp = hist_data.records[0].timestamp
        if expected_timestamp is None:
            expected_timestamp = first_record_timestamp
        else:
            if abs(expected_timestamp - first_record_timestamp) > 5:
                lost_cnt = (first_record_timestamp - expected_timestamp) / 300
                records_lost_cnt += lost_cnt
                logger.warning(f'Lost records, expected time {expected_timestamp}, actual time {first_record_timestamp}, lost {lost_cnt} records')
        expected_timestamp = first_record_timestamp + 300 * hist_data.num_records
        for record in hist_data.records:
            logger.debug(f'Record: {record.hex()}')
            logger.debug(f'Record: {record}')
    timestamp_finish = time.monotonic()
    logger.info(f'Read {packet_cnt} packets ({record_cnt} records) in {timestamp_finish - timestamp_start} seconds')
    logger.info(f'Lost {records_lost_cnt} records')
    csv_list = [["unix_time", "local_time", "temperature", "humidity", "pressure", "pm1p0", "pm2p5", "pm4p0", "pm10p0", "co2", "voc", "nox", "luminosity", "sound_dba_inst", "sound_dba_avg", "sound_dba_peak", "seq_num", "flags"]]
    for record in records_list:
        if use_utc:
            dt = datetime.fromtimestamp(record.timestamp, timezone.utc)
        else:
            dt = datetime.fromtimestamp(record.timestamp)
        csv_list.append([record.timestamp, dt, *record.csv_values(store_raw)])
    csv_file_name = f'{cur_time_str}_hist.csv'
    logger.info(f'Save data to CSV file: {csv_file_name}')
    with open(csv_file_name, 'w', newline='') as f:
        writer = csv.writer(f)
        writer.writerows(csv_list)
    return True

def read_hist_data_env(ser, req, cur_time, time_start, store_raw=False, use_utc=False):
    req_type = 0x3A
    write_cmd_read_hist(ser, req_type, False, cur_time, time_start)
    if not wait_cmd_response(ser, timeout=10):
        logger.error("Failed to read historical data")
        return False
    packet_cnt = 0
    timestamp_start = time.monotonic()
    records_dict: Dict[int, HistDataEnvRecord] = {}
    records_list: list[HistDataEnvRecord] = []
    while True:
        data = wait_binary_data(ser)
        if not data:
            logger.error("Timeout waiting for binary data")
            return False
        packet_cnt += 1
        logger.debug(f'Read binary data: {data.hex()}')
        hist_data = HistDataEnv(data)
        if hist_data.fmt != HistData.BinaryDataType.HIST_DATA:
            logger.info(f'Skip record, fmt={hist_data.fmt}')
            continue
        logger.info(f'hist_data: {hist_data}')
        if hist_data.record.timestamp == 0xffffffff:
            logger.info(f'End of history')
            break
        logger.debug(f'Record: {hist_data.record.hex()}')
        logger.debug(f'Record: {hist_data.record}')
        if hist_data.record.timestamp in records_dict:
            record = records_dict[hist_data.record.timestamp]
        else:
            record = HistDataEnvRecord(hist_data.record.timestamp)
            records_dict[hist_data.record.timestamp] = record
            records_list.append(record)
        if isinstance(hist_data.record, HistRecordEnvTemp):
            record.raw_temperature = hist_data.record.raw_value
        elif isinstance(hist_data.record, HistRecordEnvHumid):
            record.raw_humidity = hist_data.record.raw_value
        elif isinstance(hist_data.record, HistRecordEnvPressure):
            record.raw_pressure = hist_data.record.raw_value
        else:
            raise ValueError(f"Invalid record type: {hist_data.record}")

    timestamp_finish = time.monotonic()
    logger.info(f'Read {packet_cnt} packets in {timestamp_finish - timestamp_start} seconds')
    csv_list = [["unix_time", "local_time", "temperature", "humidity", "pressure"]]
    for record in records_list:
        if use_utc:
            dt = datetime.fromtimestamp(record.timestamp, timezone.utc)
        else:
            dt = datetime.fromtimestamp(record.timestamp)
        if store_raw:
            csv_list.append([record.timestamp, dt, record.raw_temperature, record.raw_humidity, record.raw_pressure])
        else:
            csv_list.append([record.timestamp, dt, record.get_temperature(), record.get_humidity(), record.get_pressure()])
    csv_file_name = f'{cur_time_str}_hist.csv'
    logger.info(f'Save data to CSV file: {csv_file_name}')
    with open(csv_file_name, 'w', newline='') as f:
        writer = csv.writer(f)
        writer.writerows(csv_list)
    return True

def read_hist_data(ser, req, flag_multi, cur_time, time_interval, store_raw=False, use_utc=False):
    logger.info("Set binary mode")
    write_cmd(ser, 'b\r\n')
    if not wait_cmd_response(ser, timeout=3):
        logger.error("Failed to read historical data")
        return False

    logger.info("Read historical data")

    if cur_time is None:
        cur_time = int(time.time())
    if time_interval is None:
        time_start = 0
    else:
        time_start = cur_time - time_interval

    if req == REQ_TYPE_AIRQ:
        return read_hist_data_airq(ser, req, flag_multi, cur_time, time_start, store_raw, use_utc)
    elif req == REQ_TYPE_ENV:
        if flag_multi:
            raise ValueError(f"Multi-mode is not supported for request type: {req}")
        return read_hist_data_env(ser, req, cur_time, time_start, store_raw, use_utc)
    else:
        raise ValueError(f"Invalid request type: {req}")


def main():
    args = parse_arguments()

    logger.info(f'Opening port: {args.port}')

    with serial.Serial(args.port, baudrate=115200, timeout=1) as ser:
        disconnect_device(ser, ignore_error=True)
        ser.reset_input_buffer()
        if connect_device(ser, args.mac_addr):
            try:
                read_hist_data(ser, args.req, args.multi, args.cur_time, args.time_interval, args.raw, args.utc)
            finally:
                disconnect_device(ser)
    pass


def realpath(path):
    """
    Return the canonical path with normalized case.

    It is useful on Windows for comparison paths in case-insensitive manner.
    On Unix and Mac OS X it works as `os.path.realpath()` only.
    """
    return os.path.normcase(os.path.realpath(path))


def check_environment():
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


if __name__ == "__main__":
    check_environment()
    import serial

    main()
