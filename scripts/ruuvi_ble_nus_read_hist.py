#!/usr/bin/env python3

# -----------------------------------------------------------------------------------
# File: ruuvi_ble_nus_read_hist.py
# Copyright Ruuvi Innovations Ltd, license BSD-3-Clause.
# Author: TheSomeMan
#
# Description: This script reads historical data from Ruuvi sensors via UART NUS.
# -----------------------------------------------------------------------------------

import argparse
import csv
import logging
import sys
import time
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional

import ruuvi_ble_nus_uart as uart

# Keep the reader module's original parser API available to callers.
DataParser = uart.DataParser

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

REQUIREMENTS_PATH = Path(__file__).with_name('requirements.txt')

REQ_TYPE_AIRQ = 'airq'
REQ_TYPE_ENV = 'env'
AIR_HISTORY_INTERVAL_SECONDS = 300
TAG_HISTORY_LOOKBACK_SECONDS = 600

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
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)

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


def wait_cmd_response(ser, timeout=3, *, keep_data=True):
    return uart.wait_cmd_response(ser, timeout, logger.info, keep_data=keep_data)


def connect_device(ser, mac_addr):
    return uart.connect_device(ser, mac_addr, logger, logger.info)


def disconnect_device(ser, ignore_error=False):
    return uart.disconnect_device(ser, logger, logger.info, ignore_error=ignore_error)


def wait_binary_data(ser, timeout=10) -> Optional[bytearray]:
    return uart.wait_binary_data(ser, timeout, logger.logger)


class HistRecordAirQ(object):
    LENGTH = 38
    SEQ_NUM_UNAVAILABLE = 0xFFFFFF

    def __init__(self, data):
        data_hex = ' '.join([f'{x:02x}' for x in data])
        logger.info(f'HistRecordAirQ Data: {data_hex}')
        if len(data) != self.LENGTH:
            raise ValueError(f"Invalid data length: {len(data)} != {self.LENGTH}")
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
        def value(raw: int, invalid: int, *, scale: float = 1, offset: int = 0):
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
            value(self.seq_num, self.SEQ_NUM_UNAVAILABLE),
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
        self.records: List[HistRecordAirQ] = []
        self.record_len = None
        self.num_records = None
        fmt = self.data[0]
        if fmt == HistData.BinaryDataType.FMT_E1.value[0]:
            self.fmt = HistData.BinaryDataType.FMT_E1
            return
        if fmt != HistData.BinaryDataType.HIST_DATA.value[0]:
            raise ValueError(f"Invalid format: 0x{fmt:02x}")
        self.fmt = HistData.BinaryDataType.HIST_DATA
        self._parse_fmt_hist_data()

    def __str__(self):
        return f"type={self.dest}, num_records={self.num_records}"

    def _parse_fmt_hist_data(self):
        if len(self.data) < 5:
            raise ValueError(f"Length {len(self.data)} of data is less than 5")
        dest = self.data[1]
        op = self.data[2]
        if dest != HistData.BinaryDataDest.DEST_AIRQ.value[0]:
            raise ValueError(f"Invalid destination: 0x{dest:02x}")
        if op == HistData.BinaryDataOp.OP_WRITE.value[0]:
            self.op = HistData.BinaryDataOp.OP_WRITE
        elif op == HistData.BinaryDataOp.OP_MULTI_WRITE.value[0]:
            self.op = HistData.BinaryDataOp.OP_MULTI_WRITE
        else:
            raise ValueError(f"Invalid operation: 0x{op:02x}")
        self.dest = HistData.BinaryDataDest.DEST_AIRQ
        self.num_records = self.data[3]
        self.record_len = self.data[4]
        if self.record_len != HistRecordAirQ.LENGTH:
            raise ValueError(f"Invalid Air record length: {self.record_len}")
        if self.op == HistData.BinaryDataOp.OP_WRITE and self.num_records > 1:
            raise ValueError(f"Invalid single-write record count: {self.num_records}")
        expected_packet_len = 5 + self.record_len * self.num_records
        if len(self.data) != expected_packet_len:
            raise ValueError(f"Invalid data length: {len(self.data)} != {expected_packet_len}")
        for i in range(self.num_records):
            self.records.append(
                HistRecordAirQ(self.data[5 + i * self.record_len: 5 + (i + 1) * self.record_len]))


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

    def add_measurement(self, measurement):
        if isinstance(measurement, HistRecordEnvTemp):
            self.raw_temperature = measurement.raw_value
        elif isinstance(measurement, HistRecordEnvHumid):
            self.raw_humidity = measurement.raw_value
        elif isinstance(measurement, HistRecordEnvPressure):
            self.raw_pressure = measurement.raw_value

    def csv_values(self, store_raw: bool):
        if store_raw:
            return [self.raw_temperature, self.raw_humidity, self.raw_pressure]
        return [self.get_temperature(), self.get_humidity(), self.get_pressure()]


class HistDataEnv(HistData):
    def __init__(self, data):
        super().__init__(data)
        self.record: Optional[HistRecordEnv] = None
        fmt = self.data[0]
        if fmt == HistData.BinaryDataType.FMT_05.value[0]:
            self.fmt = HistData.BinaryDataType.FMT_05
            return
        if fmt != HistData.BinaryDataType.HIST_DATA.value[0]:
            raise ValueError(f"Invalid format: 0x{fmt:02x}")
        self.fmt = HistData.BinaryDataType.HIST_DATA
        self.record = self._parse_fmt_hist_data()

    def __str__(self):
        return f"type={self.dest}, record={self.record}"

    def _parse_fmt_hist_data(self) -> HistRecordEnv:
        if len(self.data) != 11:
            raise ValueError(f"Length {len(self.data)} of data is not equal to 11")
        dest = self.data[1]
        op = self.data[2]
        if op == HistData.BinaryDataOp.OP_WRITE.value[0]:
            self.op = HistData.BinaryDataOp.OP_WRITE
        else:
            raise ValueError(f"Invalid operation: 0x{op:02x}")

        if dest == HistData.BinaryDataDest.DEST_TEMPERATURE.value[0]:
            self.dest = HistData.BinaryDataDest.DEST_TEMPERATURE
            record = HistRecordEnvTemp(self.data[3:11])
        elif dest == HistData.BinaryDataDest.DEST_HUMIDITY.value[0]:
            self.dest = HistData.BinaryDataDest.DEST_HUMIDITY
            record = HistRecordEnvHumid(self.data[3:11])
        elif dest == HistData.BinaryDataDest.DEST_PRESSURE.value[0]:
            self.dest = HistData.BinaryDataDest.DEST_PRESSURE
            record = HistRecordEnvPressure(self.data[3:11])
        elif dest == HistData.BinaryDataDest.DEST_RUUVI_TAG_ENVIRONMENTAL.value[0]:
            if self.data[3:] != b'\xff' * 8:
                raise ValueError("Invalid environmental end marker")
            self.dest = HistData.BinaryDataDest.DEST_RUUVI_TAG_ENVIRONMENTAL
            return HistRecordEnv(self.data[3:11])
        else:
            raise ValueError(f"Invalid destination: 0x{dest:02x}")
        if record.timestamp == 0xFFFFFFFF:
            raise ValueError("Invalid measurement timestamp")
        return record


def write_cmd(ser, cmd):
    uart.write_cmd(ser, cmd, logger.info)


def write_cmd_read_hist(ser, req_type, flag_multi, cur_time, time_start):
    cmd = f'w {req_type:02x} 00 {(0x21 if flag_multi else 0x11):02x} '
    cmd += f'{(cur_time >> 24) & 0xFF:02X} {(cur_time >> 16) & 0xFF:02X} {(cur_time >> 8) & 0xFF:02X} {cur_time & 0xFF:02X} '
    cmd += f'{(time_start >> 24) & 0xFF:02X} {(time_start >> 16) & 0xFF:02X} {(time_start >> 8) & 0xFF:02X} {time_start & 0xFF:02X}'
    cmd += '\r\n'
    write_cmd(ser, cmd)


def _save_history_csv(records, fields, store_raw, use_utc):
    csv_file_name = f'{cur_time_str}_hist.csv'
    logger.info(f'Save data to CSV file: {csv_file_name}')
    tz = timezone.utc if use_utc else None
    with open(csv_file_name, 'w', newline='') as output:
        writer = csv.writer(output)
        writer.writerow(['unix_time', 'local_time', *fields])
        for record in records:
            dt = datetime.fromtimestamp(record.timestamp, tz)
            writer.writerow([record.timestamp, dt, *record.csv_values(store_raw)])


def _decode_air_history(data, expected_op):
    try:
        packet = HistDataAirq(data)
    except ValueError as exc:
        logger.warning(f'Skipping malformed Air packet: {exc}, data={data.hex()}')
        return None
    if packet.fmt != HistData.BinaryDataType.HIST_DATA:
        logger.info(f'Skip record, fmt={packet.fmt}')
        return None
    if packet.op != expected_op:
        logger.warning(f'Skipping unexpected Air operation: {packet.op}')
        return None
    return packet


def _estimate_missing_air_records(previous: HistRecordAirQ, current: HistRecordAirQ) -> int:
    elapsed = current.timestamp - previous.timestamp
    if elapsed <= 0:
        logger.warning(f'Non-increasing Air timestamps: {previous.timestamp} then {current.timestamp}')
        return 0
    if current.seq_num < previous.seq_num < HistRecordAirQ.SEQ_NUM_UNAVAILABLE:
        logger.info(f'Air sequence number decreased from {previous.seq_num} to {current.seq_num} '
                    f'after {elapsed} s at timestamp {current.timestamp}')

    # The sampling clock drifts by a few seconds per record. Round each
    # adjacent interval separately so drift cannot accumulate across a batch.
    interval = AIR_HISTORY_INTERVAL_SECONDS
    missing = max(0, (elapsed + interval // 2) // interval - 1)
    if missing:
        logger.warning(f'Air history gap, expected time {previous.timestamp + interval}, '
                       f'actual time {current.timestamp}, estimated missing records: {missing}')
    return missing


def read_hist_data_airq(ser, req, flag_multi, cur_time, time_start, store_raw=False, use_utc=False):
    req_type = 0x3B
    expected_op = HistData.BinaryDataOp.OP_MULTI_WRITE if flag_multi else HistData.BinaryDataOp.OP_WRITE
    write_cmd_read_hist(ser, req_type, flag_multi, cur_time, time_start)
    if not wait_cmd_response(ser, timeout=5):
        logger.error(f"Failed to read historical data for {req}")
        return False

    packet_cnt = 0
    missing = 0
    timestamp_start = time.monotonic()
    records_list: List[HistRecordAirQ] = []
    while True:
        data = wait_binary_data(ser)
        if data is None:
            logger.error("Timeout waiting for binary data")
            return False
        packet_cnt += 1
        logger.debug(f'Read binary data: {data.hex()}')
        hist_data = _decode_air_history(data, expected_op)
        if hist_data is None:
            continue
        logger.info(f'hist_data: {hist_data}')
        if hist_data.num_records == 0:
            logger.info(f'End of history')
            break
        for record in hist_data.records:
            if records_list:
                missing += _estimate_missing_air_records(records_list[-1], record)
            records_list.append(record)
            logger.debug(f'Record: {record.hex()}')
            logger.debug(f'Record: {record}')
    timestamp_finish = time.monotonic()
    logger.info(f'Read {packet_cnt} packets ({len(records_list)} records) '
                f'in {timestamp_finish - timestamp_start} seconds')
    logger.info(f'Estimated missing Air records: {missing}')
    fields = ['temperature', 'humidity', 'pressure', 'pm1p0', 'pm2p5', 'pm4p0', 'pm10p0', 'co2', 'voc', 'nox',
              'luminosity', 'sound_dba_inst', 'sound_dba_avg', 'sound_dba_peak', 'seq_num', 'flags']
    _save_history_csv(records_list, fields, store_raw, use_utc)
    return True


def read_hist_data_env(ser, req, cur_time, time_start: Optional[int], store_raw=False, use_utc=False):
    req_type = 0x3A
    # Some Tags omit the first sample after the requested start. Allow two
    # five-minute periods for that sample and clock drift, then trim the CSV.
    request_start = max(0, (time_start or 0) - TAG_HISTORY_LOOKBACK_SECONDS)
    write_cmd_read_hist(ser, req_type, False, cur_time, request_start)
    if not wait_cmd_response(ser, timeout=10):
        logger.error(f"Failed to read historical data for {req}")
        return False
    packet_cnt = 0
    timestamp_start = time.monotonic()
    records_dict: Dict[int, HistDataEnvRecord] = {}
    while True:
        data = wait_binary_data(ser)
        if data is None:
            logger.error("Timeout waiting for binary data")
            return False
        packet_cnt += 1
        logger.debug(f'Read binary data: {data.hex()}')
        try:
            hist_data = HistDataEnv(data)
        except ValueError as e:
            logger.warning(f'Skipping malformed environmental packet: {e}, data={data.hex()}')
            continue
        measurement = hist_data.record
        if measurement is None:
            logger.info(f'Skip record, fmt={hist_data.fmt}')
            continue
        logger.info(f'hist_data: {hist_data}')
        if hist_data.dest == HistData.BinaryDataDest.DEST_RUUVI_TAG_ENVIRONMENTAL:
            logger.info(f'End of history')
            break
        logger.debug(f'Record: {measurement.hex()}')
        logger.debug(f'Record: {measurement}')
        if measurement.timestamp not in records_dict:
            records_dict[measurement.timestamp] = HistDataEnvRecord(measurement.timestamp)
        records_dict[measurement.timestamp].add_measurement(measurement)

    timestamp_finish = time.monotonic()
    logger.info(f'Read {packet_cnt} packets in {timestamp_finish - timestamp_start} seconds')
    # Tags can send blocks out of order. Sort after merging all measurements
    # so the count and CSV use the same chronological list.
    timestamps = sorted(records_dict)
    if time_start is not None:
        logger.info(f'Export Tag records from {time_start} to {cur_time} inclusive')
        timestamps = [ts for ts in timestamps if time_start <= ts <= cur_time]
    records = [records_dict[ts] for ts in timestamps]
    logger.info(f'Exporting {len(records)} Tag records')
    _save_history_csv(records, ['temperature', 'humidity', 'pressure'], store_raw, use_utc)
    return True


def read_hist_data(ser, req, flag_multi, cur_time, time_interval, store_raw=False, use_utc=False):
    logger.info("Set binary mode")
    write_cmd(ser, 'b\r\n')
    if not wait_cmd_response(ser, timeout=3, keep_data=False):
        logger.error("Failed to read historical data")
        return False

    logger.info("Read historical data")

    if cur_time is None:
        cur_time = int(time.time())
    # Only an omitted interval requests full history. A bounded window may
    # start at the Unix epoch, which is also encoded as zero on the wire.
    time_start = None if time_interval is None else max(0, cur_time - time_interval)

    if req == REQ_TYPE_AIRQ:
        return read_hist_data_airq(ser, req, flag_multi, cur_time, time_start or 0, store_raw, use_utc)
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
        uart.reset_input_buffer(ser)
        if not connect_device(ser, args.mac_addr):
            return 1
        try:
            exported = read_hist_data(ser, args.req, args.multi, args.cur_time, args.time_interval, args.raw, args.utc)
        finally:
            disconnect_device(ser)
        return 0 if exported else 1


def check_environment(requirements_path=REQUIREMENTS_PATH):
    uart.check_environment(requirements_path, error)


if __name__ == "__main__":
    check_environment()
    import serial

    sys.exit(main())
