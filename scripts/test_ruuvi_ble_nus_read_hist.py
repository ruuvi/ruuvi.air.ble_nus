import argparse
import csv
import io
import logging
import subprocess
import sys
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, call, patch

import ruuvi_ble_nus_uart as uart

# The script sets up file and console handlers on import.
with ExitStack() as logging_patches:
    logging_patches.enter_context(patch('logging.FileHandler', return_value=logging.NullHandler()))
    logging_patches.enter_context(patch('logging.StreamHandler', return_value=logging.NullHandler()))
    import ruuvi_ble_nus_read_hist as hist
    import ruuvi_ble_nus_read_raw_log as raw_log


OK = b'! OK\r\n'
ERROR = b'! ERROR: unavailable\r\n'
MAC = 'DB:50:4B:2A:65:6A'
UART_TIME = 'ruuvi_ble_nus_uart.time'
ENV_END = bytes.fromhex('00 3A 10 FFFFFFFF FFFFFFFF')


def frame(payload):
    return b'$' + bytes([len(payload)]) + payload + bytes([sum(payload) & 0xFF]) + b'\r\n'


def damaged_frames(payload):
    wrong_length = bytearray(frame(payload))
    wrong_length[1] ^= 0x04
    yield bytes(wrong_length)
    bad_trailer = bytearray(frame(payload))
    bad_trailer[-3] ^= 1
    bad_trailer[-2] = ord('!')
    yield bytes(bad_trailer)


def serial_port(*packets, replies=(OK, OK)):
    """Supply line replies followed by framed history packets, one byte per read."""
    port = Mock()
    port.readline.side_effect = replies
    port.read.side_effect = (bytes([b]) for packet in packets for b in frame(packet))
    return port


def wait_for_reply(reader, port, reads):
    """Let an ambiguous reply reach the command deadline after the scripted reads."""
    with patch(UART_TIME) as clock:
        clock.monotonic.side_effect = [0] * (reads + 1) + [3]
        return reader.wait_cmd_response(port)


class TimedPort:
    """A scripted UART. Each None simulates an empty read lasting one poll."""

    def __init__(self, *chunks):
        self.now = 0
        self.timeout = 1
        self.input = self._events(chunks)

    @staticmethod
    def _events(chunks):
        for chunk in chunks:
            if chunk is None:
                yield None
            else:
                for byte in chunk:
                    yield bytes([byte])

    def read(self, size):
        if size != 1:
            raise AssertionError(f'Expected a single-byte read, got {size}')
        data = next(self.input, None)
        if data is None:
            self.now += self.timeout
            return b''
        return data

    def monotonic(self):
        return self.now


def air_packet(*records, multi=False):
    header = bytes([0x00, 0x3B, 0x20 if multi else 0x10, len(records), 38])
    return header + b''.join(records)


def air_record(timestamp, sequence=0):
    return timestamp.to_bytes(4, 'big') + b'\xe1' + bytes(24) + sequence.to_bytes(3, 'big') + bytes(6)


def read_csv(path):
    with path.open(newline='') as output:
        return list(csv.DictReader(output))


class HistoryCsvTestCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        prefix = Path(directory.name) / 'test'
        self.csv_path = Path(f'{prefix}_hist.csv')
        timestamp = patch.object(hist, 'cur_time_str', str(prefix))
        timestamp.start()
        self.addCleanup(timestamp.stop)


class TestEnvironmentalHistory(HistoryCsvTestCase):
    def test_full_history_logs_and_exports_the_merged_record_count(self):
        # A full Tag download can wrap from a newer block to an older one.
        readings = [
            bytes.fromhex('00 30 10 00000514 000008AC'),
            bytes.fromhex('00 30 10 000003E8 000008A2'),
            bytes.fromhex('00 31 10 000003E8 000015E0'),
        ]
        for packets, timestamps in (([], []), (readings, ['1000', '1300'])):
            with self.subTest(timestamps=timestamps):
                port = serial_port(*packets, ENV_END)
                with self.assertLogs(hist.__name__, level='INFO') as logs:
                    self.assertTrue(hist.read_hist_data(port, 'env', False, 1600, None))
                self.assertIn(f'Exporting {len(timestamps)} Tag records', '\n'.join(logs.output))
                self.assertEqual([row['unix_time'] for row in read_csv(self.csv_path)], timestamps)

    def test_old_end_marker_from_mode_switch_does_not_end_new_history(self):
        measurement = frame(bytes.fromhex('00 30 10 5D6740ED FFFFF8AC'))
        port = serial_port(ENV_END, replies=[frame(ENV_END) + OK, measurement + OK])
        self.assertTrue(hist.read_hist_data(port, 'env', False, 1733763600, None))
        row, = read_csv(self.csv_path)
        self.assertEqual(row['temperature'], '-18.76')

    def test_binary_measurements_before_command_acknowledgement(self):
        humidity = frame(bytes.fromhex('00 31 10 67571531 00001A0D'))
        pressure = frame(bytes.fromhex('00 32 10 67571531 00018BCD'))
        port = serial_port(bytes.fromhex('00 30 10 67571531 00000B0C'), ENV_END,
                           replies=[OK, humidity, pressure, OK])
        self.assertTrue(hist.read_hist_data(port, 'env', False, 1733763600, None))
        row, = read_csv(self.csv_path)
        self.assertEqual((row['temperature'], row['humidity'], row['pressure']), ('28.28', '66.69', '101325.0'))

    def test_temperature(self):
        for payload, raw, degrees in (
            ('5D6740ED FFFFF8AC', -1876, -18.76),
            ('5D6740ED 00000000', 0, 0.0),
            ('5D6740ED 0000073C', 1852, 18.52),
        ):
            with self.subTest(payload=payload):
                record = hist.HistRecordEnvTemp(bytearray.fromhex(payload))
                self.assertEqual(record.raw_value, raw)
                self.assertEqual(record.value, degrees)

    def test_timestamp_humidity_and_pressure_are_unsigned(self):
        payload = bytearray.fromhex('FFFFFFFF 80000000')
        self.assertEqual(hist.HistRecordEnvTemp(payload).timestamp, 0xFFFFFFFF)
        self.assertEqual(hist.HistRecordEnvHumid(payload).raw_value, 0x80000000)
        self.assertEqual(hist.HistRecordEnvPressure(payload).raw_value, 0x80000000)

    def test_merge_interleaved_measurements_and_skip_live_data(self):
        port = serial_port(
            bytes.fromhex('00 30 10 5D6740ED FFFFF8AC'),
            b'\x05' + bytes(17),
            bytes.fromhex('00 31 10 5D674219 00000000'),
            bytes.fromhex('00 32 10 5D6740ED 00018BCD'),
            bytes.fromhex('00 31 10 5D6740ED 00001388'),
            bytes.fromhex('00 30 10 5D674345 00000000'),
            ENV_END,
        )
        self.assertTrue(hist.read_hist_data(port, 'env', False, 0x5D674500, 3600, use_utc=True))
        self.assertEqual(port.write.call_args_list, [
            call(b'b\r\n'), call(b'w 3a 00 11 5D 67 45 00 5D 67 34 98\r\n')])
        rows = read_csv(self.csv_path)
        self.assertEqual([int(row['unix_time']) for row in rows], [0x5D6740ED, 0x5D674219, 0x5D674345])
        self.assertEqual(rows[0]['local_time'], '2019-08-29 03:05:17+00:00')
        self.assertEqual([(row['temperature'], row['humidity'], row['pressure']) for row in rows], [
            ('-18.76', '50.0', '101325.0'), ('', '0.0', ''), ('0.0', '', '')])

    def test_tag_interval_includes_both_boundaries_and_excludes_extra_samples(self):
        def temperature(timestamp):
            return b'\x00\x30\x10' + timestamp.to_bytes(4, 'big') + bytes(4)

        # The Tag can omit the first sample after the requested start. Ask
        # for an earlier start, then trim the returned data to the user's hour.
        port = serial_port(temperature(2301), temperature(2000), temperature(5600),
                           temperature(5601), ENV_END, replies=[OK, frame(temperature(1699)), OK])
        self.assertTrue(hist.read_hist_data(port, 'env', False, 5600, 3600))
        port.write.assert_called_with(b'w 3a 00 11 00 00 15 E0 00 00 05 78\r\n')
        self.assertEqual([int(row['unix_time']) for row in read_csv(self.csv_path)], [2000, 2301, 5600])

    def test_tag_interval_near_epoch_does_not_wrap_the_request_start(self):
        port = serial_port(ENV_END)
        self.assertTrue(hist.read_hist_data(port, 'env', False, 3700, 3600))
        port.write.assert_called_with(b'w 3a 00 11 00 00 0E 74 00 00 00 00\r\n')
        self.assertEqual(read_csv(self.csv_path), [])

    def test_tag_window_starting_at_epoch_still_honors_end_time(self):
        timestamps = [0, 1, 3600, 3601]
        packets = [b'\x00\x30\x10' + ts.to_bytes(4, 'big') + bytes(4) for ts in timestamps]
        for interval, expected in ((3600, [0, 1, 3600]), (4000, [0, 1, 3600]),
                                   (0, [3600]), (None, timestamps)):
            with self.subTest(interval=interval):
                port = serial_port(*packets, ENV_END)
                self.assertTrue(hist.read_hist_data(port, 'env', False, 3600, interval))
                if interval != 0:
                    port.write.assert_called_with(b'w 3a 00 11 00 00 0E 10 00 00 00 00\r\n')
                self.assertEqual([int(row['unix_time']) for row in read_csv(self.csv_path)], expected)

    def test_raw_csv_uses_local_time_and_default_request_range(self):
        port = serial_port(bytes.fromhex('00 30 10 5D6740ED FFFFF8AC'), ENV_END)
        with patch.object(hist.time, 'time', return_value=0x5D6740ED):
            self.assertTrue(hist.read_hist_data(port, 'env', False, None, None, store_raw=True))
        port.write.assert_called_with(b'w 3a 00 11 5D 67 40 ED 00 00 00 00\r\n')
        row, = read_csv(self.csv_path)
        self.assertEqual(row['local_time'], str(datetime.fromtimestamp(0x5D6740ED)))
        self.assertEqual(row['temperature'], '-1876')
        self.assertEqual(row['humidity'], '')
        self.assertEqual(row['pressure'], '')

    def test_environment_endpoint_is_only_valid_as_end_marker(self):
        packet = bytes.fromhex('00 3A 10 5D6740ED 00000000')
        with self.assertRaisesRegex(ValueError, 'Invalid environmental end marker'):
            hist.HistDataEnv(packet)


class TestAirHistory(HistoryCsvTestCase):
    def export(self, *records, raw=False):
        multi = len(records) > 1
        port = serial_port(air_packet(*records, multi=multi), air_packet(multi=multi))
        self.assertTrue(hist.read_hist_data(port, 'airq', multi, 0, None, store_raw=raw, use_utc=True))
        return read_csv(self.csv_path)

    def test_multi_packet_gap_and_live_data(self):
        port = serial_port(
            air_packet(air_record(1000), air_record(1300), multi=True),
            b'\xe1' + bytes(33),
            air_packet(air_record(1605), multi=True),
            air_packet(air_record(2205), multi=True),
            air_packet(multi=True),
        )
        with self.assertLogs(hist.__name__, level='WARNING') as logs:
            self.assertTrue(hist.read_hist_data(port, 'airq', True, 2300, None))
        port.write.assert_called_with(b'w 3b 00 21 00 00 08 FC 00 00 00 00\r\n')
        self.assertEqual(len(logs.records), 1)
        self.assertIn('expected time 1905, actual time 2205', logs.output[0])
        rows = read_csv(self.csv_path)
        self.assertEqual([int(row['unix_time']) for row in rows], [1000, 1300, 1605, 2205])
        self.assertEqual(rows[0]['local_time'], str(datetime.fromtimestamp(1000)))

    def test_air_sampling_drift_and_sequence_reset_do_not_imply_record_loss(self):
        # Live Air history advanced about 303 seconds per sample, with six samples per packet.
        records = [air_record(1000 + i * 303, 300 * (i + 1)) for i in range(7)]
        port = serial_port(
            air_packet(*records[:6], multi=True),
            air_packet(records[6], air_record(3250, 300), multi=True),
            air_packet(multi=True),
        )
        with self.assertLogs(hist.__name__, level='INFO') as logs:
            self.assertTrue(hist.read_hist_data(port, 'airq', True, 3300, None))
        self.assertFalse([r for r in logs.records if r.levelno >= logging.WARNING])
        self.assertIn('Air sequence number decreased from 2100 to 300 after 432 s', '\n'.join(logs.output))
        self.assertIn('Estimated missing Air records: 0', logs.output[-2])
        self.assertEqual(len(read_csv(self.csv_path)), 8)

    def test_air_gap_inside_packet_and_out_of_order_timestamps(self):
        records = [air_record(t) for t in (1000, 1909, 1909, 1606, 1909)]
        with self.assertLogs(hist.__name__, level='INFO') as logs:
            rows = self.export(*records)
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 3)
        self.assertIn('expected time 1300, actual time 1909', warnings[0])
        self.assertIn('Estimated missing Air records: 2', logs.output[-2])
        self.assertEqual([int(row['unix_time']) for row in rows], [1000, 1909, 1909, 1606, 1909])

    def test_signed_temperature_in_both_csv_modes(self):
        records = [bytearray.fromhex('5D6740ED E1 ' + temp) + bytes(31)
                   for temp in ('FE3D', '0000', '01C3', '8001', '7FFF')]
        scaled = self.export(*records)
        raw = self.export(*records, raw=True)
        self.assertEqual([row['temperature'] for row in scaled], ['-2.255', '0.0', '2.255', '-163.835', '163.835'])
        self.assertEqual([row['temperature'] for row in raw], ['-451', '0', '451', '-32767', '32767'])

    def test_invalid_codes_are_blank_only_in_scaled_csv(self):
        record = bytearray.fromhex('5D6740ED E1 8000') + b'\xff' * 31
        scaled, = self.export(record)
        raw, = self.export(record, raw=True)
        expected = {
            'temperature': 0x8000, 'humidity': 0xFFFF, 'pressure': 0xFFFF,
            'pm1p0': 0xFFFF, 'pm2p5': 0xFFFF, 'pm4p0': 0xFFFF, 'pm10p0': 0xFFFF,
            'co2': 0xFFFF, 'voc': 0x1FF, 'nox': 0x1FF, 'luminosity': 0xFFFFFF,
            'sound_dba_inst': 0x1FF, 'sound_dba_avg': 0x1FF, 'sound_dba_peak': 0x1FF,
            'seq_num': 0xFFFFFF,
        }
        for field, code in expected.items():
            with self.subTest(field=field):
                self.assertEqual(raw[field], str(code))
                self.assertEqual(scaled[field], '')
        self.assertEqual(scaled['flags'], '7')
        self.assertEqual(scaled['unix_time'], str(0x5D6740ED))

    def test_firmware_example_in_both_csv_modes(self):
        # E1 valid-data example from ruuvi.endpoints.c/test/test_ruuvi_endpoint_e1.c.
        record = bytearray.fromhex(
            '5D6740ED E1 170C 5668 C79E 0065 0070 04BD 11CA 00C9 '
            '05 01 13E0AC 3D 4A 9C DECDEE 00 FFFFFFFFFF')
        scaled, = self.export(record)
        raw, = self.export(record, raw=True)
        expected = {
            'temperature': ('5900', '29.5'), 'humidity': ('22120', '55.3'), 'pressure': ('51102', '101102'),
            'pm1p0': ('101', '10.1'), 'pm2p5': ('112', '11.2'), 'pm4p0': ('1213', '121.3'),
            'pm10p0': ('4554', '455.4'), 'co2': ('201', '201'), 'voc': ('10', '10'), 'nox': ('2', '2'),
            'luminosity': ('1302700', '13027.0'), 'sound_dba_inst': ('122', '42.4'),
            'sound_dba_avg': ('148', '47.6'), 'sound_dba_peak': ('312', '80.4'),
        }
        for field, (expected_raw, expected_scaled) in expected.items():
            with self.subTest(field=field):
                self.assertEqual(raw[field], expected_raw)
                self.assertEqual(scaled[field], expected_scaled)

    def test_split_fields_at_sound_limits(self):
        # The same 0xFF sound byte means 510 or 511 depending on its flag bit.
        record = bytearray.fromhex(
            '5D6740ED E1 FE3D 9C40 C87D 0065 0070 04BD 11CA 0190 '
            '74 FF 13E0AC 00 FF FF FFFFFE E1 FFFFFFFFFF')
        scaled, = self.export(record)
        raw, = self.export(record, raw=True)
        sound = ('sound_dba_inst', 'sound_dba_avg', 'sound_dba_peak')
        self.assertEqual([raw[key] for key in sound], ['0', '510', '511'])
        self.assertEqual([scaled[key] for key in sound], ['18.0', '120.0', ''])
        self.assertEqual(scaled['voc'], '233')
        self.assertEqual(scaled['nox'], '')
        self.assertEqual(scaled['flags'], '1')
        self.assertEqual(scaled['humidity'], '100.0')
        self.assertEqual(scaled['pressure'], '101325')
        self.assertEqual(scaled['seq_num'], '16777214')


class TestSerialCommands(unittest.TestCase):
    def test_connect_preserves_first_frame_before_with_or_after_acknowledgement(self):
        first = frame(b'first')
        for reader in (hist, raw_log):
            for replies in ([first, OK], [OK + first], [OK, first]):
                with self.subTest(reader=reader.__name__, replies=replies):
                    port = serial_port(b'next', replies=replies)
                    self.assertTrue(reader.connect_device(port, MAC))
                    self.assertEqual(port.readline.call_count, len(replies))
                    self.assertEqual(reader.wait_binary_data(port), b'first')
                    port.read.assert_not_called()
                    self.assertEqual(reader.wait_binary_data(port), b'next')

    def test_connect_preserves_partial_input_and_raw_capture(self):
        packet = frame(b'a\nb')
        for replies in ([OK + packet[:4]], [OK, packet[:4]]):
            with self.subTest(replies=replies):
                port = serial_port(replies=replies)
                port.read.side_effect = (bytes([b]) for b in packet[4:])
                capture = io.BytesIO()
                self.assertTrue(raw_log.connect_device(port, MAC))
                self.assertEqual(raw_log.wait_binary_data(port, capture), b'a\nb')
                self.assertEqual(capture.getvalue(), packet)

    def test_binary_connection_data_is_logged_as_hex_without_changing_capture(self):
        payload = b'\x00\xff\n\x1b'
        packet = frame(payload)
        port = serial_port(replies=[OK, packet[:5]])
        port.read.side_effect = (bytes([b]) for b in packet[5:])
        with self.assertLogs(raw_log.__name__, level='DEBUG') as logs:
            self.assertTrue(raw_log.connect_device(port, MAC))
        self.assertIn(f'Read from serial (hex): {packet[:5].hex()}', logs.output[-1])
        capture = io.BytesIO()
        self.assertEqual(raw_log.wait_binary_data(port, capture), payload)
        self.assertEqual(capture.getvalue(), packet)

    def test_new_command_discards_queued_and_partial_input(self):
        old = frame(b'old') + OK + b'$\xfa'
        fresh = frame(b'fresh')
        port = serial_port(replies=[old, fresh + OK])
        capture = io.BytesIO()
        self.assertTrue(raw_log.wait_cmd_response(port))
        self.assertTrue(raw_log.wait_cmd_response(port))
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'fresh')
        self.assertEqual(capture.getvalue(), fresh)

    def test_connect_does_not_reuse_data_from_previous_request(self):
        for reader in (hist, raw_log):
            with self.subTest(reader=reader.__name__):
                port = serial_port(replies=[frame(b'old') + OK, OK, frame(b'fresh')])
                self.assertTrue(reader.wait_cmd_response(port))
                self.assertTrue(reader.connect_device(port, MAC))
                self.assertEqual(reader.wait_binary_data(port), b'fresh')

    def test_disconnect_discards_data_received_during_disconnect(self):
        for reader in (hist, raw_log):
            with self.subTest(reader=reader.__name__):
                port = serial_port(b'fresh', replies=[frame(b'old') + OK])
                self.assertTrue(reader.disconnect_device(port))
                self.assertEqual(reader.wait_binary_data(port), b'fresh')

    def test_input_flush_clears_queued_frames_and_raw_bytes(self):
        port = serial_port(b'fresh', replies=[frame(b'old') + OK + frame(b'older')])
        self.assertTrue(raw_log.wait_cmd_response(port))
        uart.reset_input_buffer(port)
        port.reset_input_buffer.assert_called_once_with()
        capture = io.BytesIO()
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'fresh')
        self.assertEqual(capture.getvalue(), frame(b'fresh'))

    def test_connect_waits_for_first_data_after_acknowledgement(self):
        port = serial_port(replies=[b'', b'# CONNECTED\r\n', OK, b'\r\n', b'$ 05 01\r\n'])
        self.assertTrue(hist.connect_device(port, MAC))
        port.write.assert_called_once_with(f'c {MAC}\r\n'.encode())
        self.assertEqual(port.readline.call_count, 5)

    def test_rejected_connection_does_not_wait_for_data(self):
        port = serial_port(replies=[ERROR])
        self.assertFalse(hist.connect_device(port, MAC))
        port.readline.assert_called_once()

    def test_disconnect_notification_after_ack_is_not_connection_data(self):
        disconnected = b'# DISCONNECTED\r\n'
        stale = frame(b'old')
        for reader in (hist, raw_log):
            for replies in ([OK, disconnected], [OK + disconnected], [OK + disconnected + stale],
                            [OK, disconnected + stale], [OK + b'# DISCON', b'NECTED\r\n' + stale]):
                with self.subTest(reader=reader.__name__, replies=replies):
                    port = serial_port(replies=replies)
                    self.assertFalse(reader.connect_device(port, MAC))
                    port.write.assert_called_once_with(f'c {MAC}\r\n'.encode())
                    self.assertIsNone(port._ruuvi_parser)

    def test_disconnect_after_first_frame_preserves_queued_data(self):
        first = frame(b'first')
        disconnected = b'# DISCONNECTED\r\n'
        for reader in (hist, raw_log):
            for replies in ([first + OK + disconnected], [first, OK + disconnected],
                            [OK + first + disconnected], [OK, first + disconnected]):
                with self.subTest(reader=reader.__name__, replies=replies):
                    port = serial_port(replies=replies)
                    self.assertTrue(reader.connect_device(port, MAC))
                    self.assertEqual(reader.wait_binary_data(port), b'first')
                    port.read.assert_not_called()

    def test_disconnect_text_inside_first_frame_is_connection_data(self):
        payload = b'# DISCONNECTED\r\n'
        for replies in ([OK, frame(payload)], [OK + frame(payload)]):
            with self.subTest(replies=replies):
                port = serial_port(replies=replies)
                capture = io.BytesIO()
                self.assertTrue(raw_log.connect_device(port, MAC))
                self.assertEqual(raw_log.wait_binary_data(port, capture), payload)
                self.assertEqual(capture.getvalue(), frame(payload))

    def test_command_and_first_data_timeouts(self):
        with patch(UART_TIME) as clock:
            clock.monotonic.side_effect = [0, 1, 3]
            self.assertFalse(hist.wait_cmd_response(serial_port(replies=[b''])))
            clock.monotonic.side_effect = [0, 0, 1, 5]
            self.assertFalse(hist.connect_device(serial_port(replies=[OK]), MAC))

    def test_serial_errors_propagate_before_and_after_acknowledgement(self):
        for replies in ([OSError('closed')], [OK, OSError('closed')]):
            port = serial_port(replies=replies)
            with self.subTest(replies=replies), self.assertRaisesRegex(OSError, 'closed'):
                hist.connect_device(port, MAC)

    def test_disconnect_can_suppress_initial_error(self):
        port = serial_port(replies=[ERROR, ERROR, OK])
        with self.assertLogs(hist.__name__, level='INFO') as logs:
            self.assertFalse(hist.disconnect_device(port, ignore_error=True))
        self.assertFalse(any(record.levelno >= logging.ERROR for record in logs.records))
        with self.assertLogs(hist.__name__, level='ERROR'):
            self.assertFalse(hist.disconnect_device(port))
        self.assertTrue(hist.disconnect_device(port))
        self.assertEqual(port.write.call_args_list, [call(b'd\r\n')] * 3)


class TestBinaryFrames(unittest.TestCase):
    def test_recover_all_truncated_prefixes_without_an_idle_gap(self):
        packet = frame(bytes.fromhex('003010 5D6740ED FFFFF8AC'))
        for length in range(1, len(packet)):
            with self.subTest(length=length):
                port = TimedPort(packet[:length], frame(b'B'), frame(b'C'))
                with patch(UART_TIME, port):
                    self.assertEqual(hist.wait_binary_data(port), b'B')
                    self.assertEqual(hist.wait_binary_data(port), b'C')

    def test_impossible_lengths_do_not_block_the_following_packet(self):
        for length in (0, 251, 252, 253, 254, 255):
            with self.subTest(length=length):
                port = TimedPort(frame(bytes(length)), frame(b'next'))
                with patch(UART_TIME, port):
                    self.assertEqual(hist.wait_binary_data(port), b'next')
                self.assertEqual(port.now, 0)

    def test_recovery_preserves_trailing_partial_frame(self):
        # The first candidate fails just as the C frame's header arrives.
        port = TimedPort(b'$\x05', frame(b'B'), frame(b'C'))
        with patch(UART_TIME, port):
            self.assertEqual(hist.wait_binary_data(port), b'B')
            self.assertEqual(hist.wait_binary_data(port), b'C')

    def test_corrupt_length_recovered_at_overall_deadline(self):
        port = TimedPort(b'$\xfa', frame(b'B'), frame(b'C'))
        with patch(UART_TIME, port):
            self.assertEqual(raw_log.wait_binary_data(port, timeout=0.75), b'B')
            self.assertEqual(raw_log.wait_binary_data(port), b'C')
        self.assertEqual(port.now, 0.75)

    def test_abandoned_partial_frame_and_lone_start_marker(self):
        port = TimedPort(b'$\x10x', None, None, frame(b'next'), b'$')
        with patch(UART_TIME, port):
            self.assertEqual(hist.wait_binary_data(port), b'next')
            self.assertIsNone(hist.wait_binary_data(port, timeout=1))
        self.assertEqual(port.now, 2)

    def test_binary_before_ack_can_contain_apparent_command_lines(self):
        payload = b'\xff\n! ERROR\r\n! OK\r\n' + frame(b'nested')
        early = frame(payload) + frame(b'second')
        port = serial_port(b'third', replies=[*io.BytesIO(early), b'! O', b'K\r\n'])
        other = serial_port(b'unrelated')
        self.assertTrue(raw_log.wait_cmd_response(port))
        self.assertEqual(raw_log.wait_binary_data(other), b'unrelated')
        self.assertEqual(raw_log.wait_binary_data(port), payload)
        self.assertEqual(raw_log.wait_binary_data(port), b'second')
        self.assertEqual(raw_log.wait_binary_data(port), b'third')

    def test_failed_command_does_not_leak_queued_data(self):
        port = serial_port(b'new', replies=[frame(b'old'), ERROR, OK])
        self.assertFalse(hist.wait_cmd_response(port))
        self.assertTrue(hist.wait_cmd_response(port))
        self.assertEqual(hist.wait_binary_data(port), b'new')

    def test_recover_command_reply_after_truncated_frame(self):
        port = serial_port(replies=[b'$\xfapartial' + frame(b'valid') + OK])
        with patch(UART_TIME) as clock:
            clock.monotonic.side_effect = [0, 0, 3]
            self.assertTrue(hist.wait_cmd_response(port))
        self.assertEqual(hist.wait_binary_data(port), b'valid')

    def assert_recovered_before_ack(self, early):
        # Match readline() splitting at every LF, including those inside payloads.
        replies = [*io.BytesIO(early), OK]
        port = serial_port(replies=replies)
        capture = io.BytesIO()
        self.assertTrue(wait_for_reply(raw_log, port, len(replies)))
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'B')
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'C')
        self.assertEqual(capture.getvalue(), early)
        port.read.assert_not_called()

    def test_truncated_binary_text_does_not_hide_frames_before_ack(self):
        for prefix in (b'$\x04# xx', b'$\x07! ERROR'):
            with self.subTest(prefix=prefix):
                self.assert_recovered_before_ack(prefix + frame(b'B') + frame(b'C'))

    def test_expired_binary_text_preserves_frames_and_raw_bytes(self):
        for text in (b'# xx', OK, ERROR):
            with self.subTest(text=text):
                early = b'$\xfa' + text + frame(b'B') + frame(b'C')
                port = serial_port(replies=[early + OK])
                capture = io.BytesIO()
                with patch(UART_TIME) as clock:
                    clock.monotonic.side_effect = [0, 0, 3]
                    self.assertTrue(raw_log.wait_cmd_response(port))
                self.assertEqual(raw_log.wait_binary_data(port, capture), b'B')
                self.assertEqual(raw_log.wait_binary_data(port, capture), b'C')
                self.assertEqual(capture.getvalue(), early)
                port.read.assert_not_called()

    def test_bad_checksum_preserves_binary_text_but_excludes_real_status(self):
        for payload in (b'# xx', b'! ERROR', b'x\r\n# xx', b'# $\xff'):
            with self.subTest(payload=payload):
                damaged = bytearray(frame(payload))
                damaged[-3] ^= 1
                early = frame(b'B')
                replies = [*io.BytesIO(damaged), b'# CONNECTED\r\n', early, OK]
                port = serial_port(replies=replies)
                capture = io.BytesIO()
                self.assertTrue(wait_for_reply(raw_log, port, len(replies)))
                self.assertEqual(raw_log.wait_binary_data(port, capture), b'B')
                self.assertEqual(capture.getvalue(), damaged + early)
                port.read.assert_not_called()

    def test_nested_frame_does_not_expose_rejected_packet_tail(self):
        for tail in (b'! ERROR: payload\r\n', b'# payload\r\n', OK):
            with self.subTest(tail=tail):
                damaged = bytearray(frame(frame(b'B') + tail))
                damaged[-3] ^= 1
                replies = [*io.BytesIO(damaged), b'# CONNECTED\r\n', OK]
                port = serial_port(replies=replies)
                capture = io.BytesIO()
                self.assertTrue(wait_for_reply(raw_log, port, len(replies)))
                self.assertEqual(port.readline.call_count, len(replies))
                self.assertEqual(raw_log.wait_binary_data(port, capture), b'B')
                self.assertEqual(capture.getvalue(), damaged)
                port.read.assert_not_called()

    def test_invalid_terminator_keeps_embedded_reply_binary_across_line_reads(self):
        for index in (-2, -1):
            with self.subTest(index=index):
                damaged = bytearray(frame(b'! ERROR: sample\r\n'))
                damaged[index] = ord('!')
                self.assert_recovered_before_ack(damaged + frame(b'B') + frame(b'C'))

    def test_damaged_packet_cannot_override_real_command_reply(self):
        for reader in (hist, raw_log):
            for payload, reply in ((OK, ERROR), (b'! ERROR: sample\r\n', OK)):
                for damaged in damaged_frames(payload):
                    with self.subTest(reader=reader.__name__, damaged=damaged):
                        early = damaged + frame(b'B') + frame(b'C')
                        wire = early + reply
                        stream = io.BytesIO(wire)
                        port = Mock(readline=stream.readline, read=lambda size: stream.read(size))
                        self.assertEqual(wait_for_reply(reader, port, wire.count(b'\n')), reply == OK)
                        self.assertEqual(stream.tell(), len(wire))
                        if reply == OK:
                            self.assertEqual(reader.wait_binary_data(port), b'B')
                            self.assertEqual(reader.wait_binary_data(port), b'C')

    def test_damaged_packet_keeps_embedded_replies_in_raw_capture(self):
        for payload in (OK, b'! ERROR: sample\r\n'):
            for damaged in damaged_frames(payload):
                with self.subTest(damaged=damaged):
                    self.assert_recovered_before_ack(damaged + frame(b'B') + frame(b'C'))

    def test_corrupt_length_does_not_confirm_embedded_ack_before_real_error(self):
        damaged = bytearray(frame(OK))
        damaged[1] = 2
        parser = uart.DataParser()
        logs = []
        for chunk in io.BytesIO(damaged + ERROR):
            self.assertIsNone(parser.feed(chunk, log_reply=logs.append))
        self.assertEqual(logs, [])
        self.assertIs(parser.feed(expired=True, log_reply=logs.append), False)
        self.assertEqual(logs, ['Read from serial: ! ERROR: unavailable'])
        self.assertEqual(parser.early_bytes, damaged)

    def test_impossible_length_cannot_supply_a_reply_at_expiry(self):
        for length in (0, 251, 252, 253, 254, 255):
            for payload in (OK, ERROR, b'prefix\r\n' + OK):
                with self.subTest(length=length, payload=payload):
                    damaged = b'$' + bytes([length]) + payload
                    parser = uart.DataParser()
                    logs = []
                    for byte in damaged:
                        self.assertIsNone(parser.feed(bytes([byte]), log_reply=logs.append))
                    self.assertIsNone(parser.feed(expired=True, log_reply=logs.append))
                    self.assertEqual(parser.early_bytes, damaged)
                    self.assertEqual(logs, [])

    def test_real_reply_after_impossible_length_requires_a_packet_boundary(self):
        for length in (0, 255):
            for embedded, reply in ((OK, ERROR), (ERROR, OK)):
                damaged = b'$' + bytes([length]) + embedded
                for boundary in (frame(embedded)[-3:], frame(b'B')):
                    with self.subTest(length=length, reply=reply, boundary=boundary):
                        parser = uart.DataParser()
                        logs = []
                        early = damaged + boundary
                        self.assertIsNone(parser.feed(early + reply, log_reply=logs.append))
                        self.assertIs(parser.feed(expired=True, log_reply=logs.append), reply == OK)
                        self.assertEqual(parser.early_bytes, early)
                        self.assertEqual(logs, [f"Read from serial: {reply.strip().decode()}"])

    def test_dollar_checksum_after_embedded_reply_is_not_a_partial_frame(self):
        # Each payload sums to '$'. The remaining CR/LF can look like a
        # length of 13 followed by the first byte of another packet.
        for payload in (b'2' + OK, b'd' + ERROR):
            damaged = bytearray(frame(payload))
            damaged[1] ^= 4
            self.assertEqual(damaged[-3:], b'$\r\n')
            for tail in (b'', frame(b'B') + frame(b'C')):
                with self.subTest(payload=payload, tail=tail):
                    parser = uart.DataParser()
                    logs = []
                    for chunk in io.BytesIO(damaged + tail):
                        self.assertIsNone(parser.feed(chunk, log_reply=logs.append))
                    self.assertIsNone(parser.feed(expired=True, log_reply=logs.append))
                    self.assertEqual(logs, [])
                    self.assertEqual(parser.early_bytes, damaged + tail)
                    self.assertEqual(b''.join(parser.frames), tail)

    def test_real_partial_frame_starting_with_dollar_cr_lf_survives_expiry(self):
        prefix = b'$\x04# xx'
        packet = frame(b'\n' + b'a' * 12)
        self.assertEqual(packet[:3], b'$\r\n')
        port = serial_port(replies=[prefix + OK + packet[:3]])
        port.read.side_effect = (bytes([b]) for b in packet[3:])
        capture = io.BytesIO()
        self.assertTrue(wait_for_reply(raw_log, port, 1))
        self.assertEqual(raw_log.wait_binary_data(port, capture), packet[2:-3])
        self.assertEqual(capture.getvalue(), prefix + packet)

    def test_embedded_line_boundary_does_not_restore_command_parsing(self):
        # The bad length puts the first CR/LF exactly at the expected frame end.
        for prefix in (b'', b'# status\r\n', frame(b'N'), b'# status\r\n' + frame(b'N')):
            for embedded, reply in ((OK, ERROR), (ERROR, OK)):
                damaged = bytearray(frame(b'prefix\r\n' + prefix + embedded))
                damaged[1] = 5
                early = damaged + frame(b'B') + frame(b'C')
                wire = early + reply
                for chunks in ([wire], io.BytesIO(wire), (bytes([b]) for b in wire)):
                    with self.subTest(prefix=prefix, embedded=embedded, chunks=type(chunks).__name__):
                        parser = uart.DataParser()
                        logs = []
                        for chunk in chunks:
                            self.assertIsNone(parser.feed(chunk, log_reply=logs.append))
                        result = parser.feed(expired=True, log_reply=logs.append)
                        self.assertIs(result, reply == OK)
                        self.assertEqual(logs, [f"Read from serial: {reply.strip().decode()}"])
                        self.assertEqual(parser.early_bytes, early)
                        expected = [frame(b'B'), frame(b'C')]
                        if frame(b'N') in prefix:
                            expected.insert(0, frame(b'N'))
                        self.assertEqual(list(parser.frames), expected)

    def test_truncated_frame_after_embedded_ack_does_not_hide_real_error(self):
        early = b'$\x02AA\r\n' + OK + b'$\xfa' + frame(b'B')
        parser = uart.DataParser()
        logs = []
        self.assertIsNone(parser.feed(early + ERROR, log_reply=logs.append))
        self.assertIs(parser.feed(expired=True, log_reply=logs.append), False)
        self.assertEqual(parser.early_bytes, early)
        self.assertEqual(parser.get_received_data(), b'B')

    def test_partial_frame_after_recovered_reply_survives_command_deadline(self):
        early = b'$\x04# xx'
        packet = frame(b'a\nb')
        port = serial_port(replies=[early + OK + packet[:4]])
        port.read.side_effect = (bytes([b]) for b in packet[4:])
        capture = io.BytesIO()
        self.assertTrue(wait_for_reply(raw_log, port, 1))
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'a\nb')
        self.assertEqual(capture.getvalue(), early + packet)

    def test_status_after_recovered_reply_keeps_command_result(self):
        prefix = b'$\x04# xx'
        for reply in (OK, ERROR):
            with self.subTest(reply=reply):
                parser = uart.DataParser()
                logs = []
                wire = prefix + reply + b'# CONNECTED\r\n' + frame(b'B')
                for line in io.BytesIO(wire):
                    self.assertIsNone(parser.feed(line, log_reply=logs.append))
                self.assertIs(parser.feed(expired=True, log_reply=logs.append), reply == OK)
                self.assertEqual(logs, [f"Read from serial: {reply.strip().decode()}",
                                        "Read from serial: # CONNECTED"])
                self.assertEqual(parser.early_bytes, prefix + frame(b'B'))
                self.assertEqual(parser.get_received_data(), b'B')

    def test_reply_beyond_longest_possible_packet_is_immediate(self):
        damaged = bytearray(frame(b'x' * uart.MAX_PAYLOAD))
        damaged[1] = 1
        parser = uart.DataParser()
        self.assertTrue(parser.feed(damaged + OK, log_reply=Mock()))
        self.assertEqual(parser.early_bytes, damaged)

    def test_valid_short_frame_followed_by_reply_is_unambiguous(self):
        for reply in (OK, ERROR):
            with self.subTest(reply=reply):
                parser = uart.DataParser()
                packet = b'$\x01AA\r\n'
                self.assertIsNone(parser.feed(packet, log_reply=Mock()))
                self.assertIs(parser.feed(reply, log_reply=Mock()), reply == OK)
                self.assertEqual(parser.early_bytes, packet)
                self.assertEqual(parser.get_received_data(), b'A')

    def test_confirmed_reply_supersedes_candidate_before_long_frame(self):
        early = b'$\x02xx' + ERROR + frame(b'A' * uart.MAX_PAYLOAD)
        parser = uart.DataParser()
        logs = []
        self.assertTrue(parser.feed(early + OK, log_reply=logs.append))
        self.assertEqual(logs, ['Read from serial: ! OK'])
        self.assertEqual(parser.early_bytes, early)
        self.assertEqual(parser.get_received_data(), b'A' * uart.MAX_PAYLOAD)

    def test_embedded_ack_with_trailing_damage_is_not_a_reply_at_expiry(self):
        for damaged in damaged_frames(OK):
            with self.subTest(damaged=damaged):
                parser = uart.DataParser()
                log_reply = Mock()
                for line in io.BytesIO(damaged + frame(b'B')):
                    self.assertIsNone(parser.feed(line, log_reply=log_reply))
                self.assertIsNone(parser.feed(expired=True, log_reply=log_reply))
                log_reply.assert_not_called()
                self.assertEqual(parser.early_bytes, damaged + frame(b'B'))
                self.assertEqual(parser.get_received_data(), b'B')

    def test_truncated_packet_can_end_at_the_real_ack_boundary(self):
        # The corrupt length counts the ACK's CR/LF as the frame terminator.
        early = b'$\x11xx' + frame(b'B') + frame(b'C')
        port = serial_port(replies=[*io.BytesIO(early), OK])
        capture = io.BytesIO()
        with patch(UART_TIME) as clock:
            clock.monotonic.side_effect = [0, 0, 0, 0, 3]
            self.assertTrue(raw_log.wait_cmd_response(port))
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'B')
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'C')
        self.assertEqual(capture.getvalue(), early)

    def test_apparent_ack_ending_at_bad_checksum_is_binary_if_reply_follows(self):
        # The last payload bytes and the wrong checksum together spell "! OK".
        damaged = frame(frame(b'B') + b'! O')[:-3] + b'K\r\n'
        port = serial_port(replies=[*io.BytesIO(damaged), ERROR])
        self.assertFalse(wait_for_reply(hist, port, 3))

    def test_ack_start_can_look_like_the_missing_checksum(self):
        # The payload's checksum would be '!', also the first byte of the ACK.
        prefix = frame(b'!')[:-3]
        for reply in (b'! O', OK):
            with self.subTest(reply=reply):
                parser = uart.DataParser()
                self.assertIsNone(parser.feed(prefix + reply, log_reply=Mock()))
                response = parser.feed(expired=True, log_reply=Mock())
                self.assertEqual(bool(response), reply == OK)
                self.assertEqual(parser.early_bytes, prefix if reply == OK else prefix + reply)

    def test_ack_directly_after_expired_prefix_preserves_raw_input(self):
        early = b'$\xfa# xx'
        port = serial_port(b'next', replies=[early + OK])
        capture = io.BytesIO()
        with patch(UART_TIME) as clock:
            clock.monotonic.side_effect = [0, 0, 3]
            self.assertTrue(raw_log.wait_cmd_response(port))
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'next')
        self.assertEqual(capture.getvalue(), early + frame(b'next'))

    def test_split_reply_directly_after_truncated_packet(self):
        for prefix in (b'$\x04# xx', frame(b'A')[:-2], frame(b'A')[:-1]):
            for reply in (OK, ERROR):
                with self.subTest(prefix=prefix, reply=reply):
                    port = serial_port(replies=[prefix + reply[:3], reply[3:]])
                    self.assertEqual(wait_for_reply(raw_log, port, 2), reply == OK)

    def test_truncated_packet_and_buffered_frame_on_opposite_sides_of_ack(self):
        prefix = b'$\x07! ERROR'
        later = frame(b'! OK')
        port = serial_port(replies=[prefix + OK + later])
        capture = io.BytesIO()
        self.assertTrue(wait_for_reply(raw_log, port, 1))
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'! OK')
        self.assertEqual(capture.getvalue(), prefix + later)

    def test_unrecognized_text_before_ack_is_raw_input(self):
        early = b'! data\r\n' + frame(b'B')
        port = serial_port(replies=[early + OK])
        capture = io.BytesIO()
        self.assertTrue(raw_log.wait_cmd_response(port))
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'B')
        self.assertEqual(capture.getvalue(), early)

    def test_capture_both_sides_of_a_buffered_acknowledgement(self):
        early = b'$\x01A!\r\n' + frame(b'first')  # Bad checksum resembling a reply prefix.
        later = frame(b'second')
        port = serial_port(replies=[b'# CONNECTED\r\n' + early + OK + later])
        capture = io.BytesIO()
        self.assertTrue(wait_for_reply(raw_log, port, 1))
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'first')
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'second')
        self.assertEqual(capture.getvalue(), early + later)
        port.read.assert_not_called()

    def test_checksum_wraps_and_excludes_header(self):
        # The payload sums to 0x101, so the transmitted checksum is 0x01.
        packet = bytes.fromhex('24 02 FF 02 01 0D 0A')
        for reader in (hist, raw_log):
            with self.subTest(reader=reader.__name__):
                parser = reader.DataParser()
                for byte in packet[:-1]:
                    self.assertFalse(parser.handle_byte(byte))
                self.assertTrue(parser.handle_byte(packet[-1]))
                self.assertEqual(parser.get_received_data(), b'\xff\x02')

    def test_checksum_mismatch_discards_frame_and_recovers(self):
        for reader in (hist, raw_log):
            for corrupt in ('24 02 FF 02 00 0D 0A',   # Changed checksum
                            '24 02 FE 02 01 0D 0A'):  # Changed payload
                with self.subTest(reader=reader.__name__, corrupt=corrupt):
                    port = serial_port()
                    stream = bytes.fromhex(corrupt) + frame(b'next')
                    port.read.side_effect = (bytes([b]) for b in stream)
                    self.assertEqual(reader.wait_binary_data(port), b'next')

    def test_parser_reuses_buffer_and_preserves_embedded_delimiters(self):
        parser = hist.DataParser()
        for payload in (b'$\r\n\xff', bytes(range(250)), b'prefix' + frame(b'nested') + b'suffix'):
            packet = frame(payload)
            for byte in packet[:-1]:
                self.assertFalse(parser.handle_byte(byte))
            self.assertTrue(parser.handle_byte(packet[-1]))
            self.assertEqual(parser.get_received_data(), payload)

    def test_recover_after_noise_and_invalid_terminators(self):
        for bad in (b'noise', b'$\x01AA!\n', b'$\x01AA\r!'):
            with self.subTest(bad=bad):
                parser = hist.DataParser()
                for byte in bad:
                    self.assertFalse(parser.handle_byte(byte))
                for byte in frame(b'next'):
                    complete = parser.handle_byte(byte)
                self.assertTrue(complete)
                self.assertEqual(parser.get_received_data(), b'next')

    def test_short_pause_keeps_incomplete_frame(self):
        for reader in (hist, raw_log):
            with self.subTest(reader=reader.__name__):
                port = serial_port()
                stream = [bytes([b]) for b in frame(b'new')]
                port.read.side_effect = stream[:3] + [b'', None] + stream[3:]
                self.assertEqual(reader.wait_binary_data(port), b'new')

    def test_read_stops_at_deadline(self):
        port = TimedPort()
        with patch(UART_TIME, port):
            self.assertIsNone(hist.wait_binary_data(port, timeout=2))
        self.assertEqual(port.now, 2)


class TestMalformedHistory(unittest.TestCase):
    def test_invalid_record_lengths_and_air_format(self):
        for record, size in ((hist.HistRecordEnv, 8), (hist.HistRecordAirQ, 38)):
            for length in (size - 1, size + 1):
                with self.subTest(record=record, length=length), self.assertRaisesRegex(ValueError, 'length'):
                    record(bytes(length))
        with self.assertRaisesRegex(ValueError, 'format'):
            hist.HistRecordAirQ(bytes(38))

    def test_empty_or_unknown_packet_format(self):
        for decoder in (hist.HistDataAirq, hist.HistDataEnv):
            for data in (b'', b'\xff'):
                with self.subTest(decoder=decoder, data=data), self.assertRaises(ValueError):
                    decoder(data)

    def test_air_rejects_bad_header_or_record_count(self):
        for data in ('00 3B', '00 30 10 00 26', '00 3B 11 00 26', '00 3B 20 02 26'):
            packet = bytes.fromhex(data)
            with self.subTest(data=data), self.assertRaises(ValueError):
                hist.HistDataAirq(packet)

    def test_bad_headers_report_the_offending_byte(self):
        for decoder, payload, reason in (
            (hist.HistDataEnv, '00 30', 'Length 2'),
            (hist.HistDataEnv, '00 30 11 00000000 00000000', 'Invalid operation: 0x11'),
            (hist.HistDataEnv, '00 99 10 00000000 00000000', 'Invalid destination: 0x99'),
            (hist.HistDataEnv, 'aa', 'Invalid format: 0xaa'),
            (hist.HistDataAirq, 'aa', 'Invalid format: 0xaa'),
            (hist.HistDataAirq, '00 3B 11 00 26', 'Invalid operation: 0x11'),
            (hist.HistDataAirq, '00 99 10 00 26', 'Invalid destination: 0x99'),
        ):
            packet = bytes.fromhex(payload)
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, reason):
                decoder(packet)


class TestHistoryFailures(HistoryCsvTestCase):
    def test_malformed_packets_and_false_end_markers_do_not_end_history(self):
        tag = bytes.fromhex('00 30 10 5D6740ED FFFFF8AC')
        air = bytes.fromhex('5D6740ED E1 FE3D') + bytes(31)
        cases = (
            ('env', [b'\x00\x30', b'\x99', bytes.fromhex('00 30 10 FFFFFFFF 00000000'),
                     bytes.fromhex('00 3A 10 FFFFFFFF 00000000')], tag, ENV_END, '-18.76'),
            ('airq', [b'\x00\x3b', b'\x99', bytes.fromhex('00 3B 10 00 37'),
                      air_packet(multi=True), air_packet(air, air)], air_packet(air), air_packet(), '-2.255'),
        )
        for req, bad, good, end, temperature in cases:
            with self.subTest(req=req), self.assertLogs(hist.__name__, level='WARNING') as logs:
                port = serial_port(*bad, good, end)
                self.assertTrue(hist.read_hist_data(port, req, False, 1700000000, None))
                self.assertEqual(len(logs.records), len(bad))
                row, = read_csv(self.csv_path)
                self.assertEqual(row['temperature'], temperature)

    def test_missing_line_feed_does_not_lose_next_record(self):
        for req, good, end in (
            ('env', bytes.fromhex('00 30 10 5D6740ED FFFFF8AC'), ENV_END),
            ('airq', air_packet(bytes.fromhex('5D6740ED E1 FE3D') + bytes(31)), air_packet()),
        ):
            with self.subTest(req=req):
                port = serial_port()
                stream = frame(b'bad')[:-1] + frame(good) + frame(end)
                port.read.side_effect = (bytes([byte]) for byte in stream)
                self.assertTrue(hist.read_hist_data(port, req, False, 1700000000, None))
                row, = read_csv(self.csv_path)
                self.assertEqual(row['unix_time'], str(0x5D6740ED))

    def test_invalid_requests_do_not_send_history_command(self):
        for req, multi in (('env', True), ('unknown', False)):
            with self.subTest(req=req):
                port = serial_port()
                with self.assertRaisesRegex(ValueError, 'request type'):
                    hist.read_hist_data(port, req, multi, 1000, None)
                port.write.assert_called_once_with(b'b\r\n')

    def test_failed_command_aborts_before_binary_read(self):
        for req in ('airq', 'env'):
            for replies in ([ERROR], [OK, ERROR]):
                with self.subTest(req=req, replies=replies):
                    port = serial_port(replies=replies)
                    self.assertFalse(hist.read_hist_data(port, req, False, 1000, None))
                    port.read.assert_not_called()
                    self.assertFalse(self.csv_path.exists())

    def test_missing_end_marker_does_not_export_partial_history(self):
        for req, packet in (('env', bytes.fromhex('00 30 10 00000001 00000000')),
                            ('airq', air_packet(bytes(4) + b'\xe1' + bytes(33)))):
            with self.subTest(req=req), patch.object(hist, 'wait_binary_data', side_effect=[packet, None]):
                self.assertFalse(hist.read_hist_data(serial_port(), req, False, 1000, None))
                self.assertFalse(self.csv_path.exists())


class TestRawLog(unittest.TestCase):
    def test_reboot_does_not_leak_binary_data_into_capture(self):
        port = serial_port(b'fresh', replies=[b'# ==== REBOOT ====\r\n', frame(b'old') + OK])
        self.assertTrue(raw_log.send_reboot_cmd_and_wait(port))
        capture = io.BytesIO()
        self.assertEqual(raw_log.wait_binary_data(port, capture), b'fresh')
        self.assertEqual(capture.getvalue(), frame(b'fresh'))

    def test_capture_is_byte_exact_through_timeouts_and_deadline(self):
        corrupt = b'$\x01AB\r\n'
        prefix = b'$\x10x'
        good = frame(b'line\n')
        partial = b'$\x04ab'
        port = TimedPort(prefix, None, None, corrupt, good[:4], None, good[4:], partial)
        capture = io.BytesIO()
        with patch(UART_TIME, port):
            self.assertEqual(raw_log.wait_binary_data(port, capture, timeout=3), b'line\n')
            self.assertIsNone(raw_log.wait_binary_data(port, capture, timeout=0.25))
        self.assertEqual(capture.getvalue(), prefix + corrupt + good + partial)

    def test_capture_of_recovered_packets_is_not_repeated(self):
        wire = b'$\xfa' + frame(b'first') + frame(b'second')
        port = TimedPort(wire)
        capture = io.BytesIO()
        with patch(UART_TIME, port):
            self.assertEqual(raw_log.wait_binary_data(port, capture), b'first')
            self.assertEqual(raw_log.wait_binary_data(port, capture), b'second')
        self.assertEqual(capture.getvalue(), wire)

    def test_log_files_include_early_frames_and_preserve_non_ascii_input(self):
        early = frame(b'early\n')
        later = frame(b'la\xffte')
        port = serial_port(replies=[early, OK])
        port.read.side_effect = [bytes([b]) for b in later] + [KeyboardInterrupt]
        with TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as console:
            prefix = Path(directory) / 'capture'
            with patch.object(raw_log, 'cur_time_str', str(prefix)):
                raw_log.read_raw_log(port)
            self.assertEqual(Path(f'{prefix}_raw_log.raw').read_bytes(), early + later)
            self.assertEqual(Path(f'{prefix}_raw_log.log').read_text(), 'early\nlate\n')
            self.assertEqual(console.getvalue(), 'early\nlate\n')

    def test_raw_log_timeout_closes_files_and_disconnects(self):
        port = serial_port(replies=[b'', b'# boot\r\n', b'# ==== REBOOT ====\r\n', OK, OK,
                                    b'\r\n', b'$ E1\r\n', OK, OK])
        serial = MagicMock()
        serial.Serial.return_value.__enter__.return_value = port
        argv = ['raw_log', '--port', 'test-port', '--mac_addr', MAC, '--log']
        with TemporaryDirectory() as directory:
            prefix = Path(directory) / 'capture'
            log = raw_log.logger.logger
            original_handlers = set(log.handlers)
            with ExitStack() as stack:
                stack.enter_context(patch.object(sys, 'argv', argv))
                stack.enter_context(patch.object(raw_log, 'parser', argparse.ArgumentParser()))
                stack.enter_context(patch.object(raw_log, 'cur_time_str', str(prefix)))
                stack.enter_context(patch.object(raw_log, 'serial', serial, create=True))
                stack.enter_context(patch.object(raw_log, 'wait_binary_data', return_value=None))
                try:
                    raw_log.main()
                finally:
                    for handler in set(log.handlers) - original_handlers:
                        log.removeHandler(handler)
                        handler.close()
            self.assertIn('Timeout waiting for binary data', Path(f'{prefix}_raw_log_script.log').read_text())
            self.assertEqual(Path(f'{prefix}_raw_log.raw').read_bytes(), b'')
        self.assertEqual(port.write.call_args_list, [
            call(f'c {MAC}\r\n'.encode()), call(b'b\r\n'), call(b'd\r\n')])
        serial.Serial.return_value.__exit__.assert_called_once()

    def test_command_failures(self):
        port = serial_port(replies=[ERROR, ERROR, ERROR])
        self.assertFalse(raw_log.connect_device(port, MAC))
        raw_log.read_raw_log(port)
        self.assertFalse(raw_log.disconnect_device(port))
        port.read.assert_not_called()

    def test_failed_connection_skips_capture_without_log_option(self):
        port = serial_port(replies=[ERROR])
        serial = MagicMock()
        serial.Serial.return_value.__enter__.return_value = port
        argv = ['raw_log', '--port', 'test-port', '--mac_addr', MAC]
        with ExitStack() as stack:
            stack.enter_context(patch.object(sys, 'argv', argv))
            stack.enter_context(patch.object(raw_log, 'parser', argparse.ArgumentParser()))
            stack.enter_context(patch.object(raw_log, 'serial', serial, create=True))
            stack.enter_context(patch.object(raw_log, 'send_reboot_cmd_and_wait'))
            raw_log.main()
        port.write.assert_called_once_with(f'c {MAC}\r\n'.encode())
        serial.Serial.return_value.__exit__.assert_called_once()

    def test_serial_errors_and_timeouts(self):
        reboot_port = serial_port(replies=[OSError('closed')])
        with self.assertRaises(OSError):
            raw_log.send_reboot_cmd_and_wait(reboot_port)
        connect_port = serial_port(replies=[OK, OSError('closed')])
        with self.assertRaises(OSError):
            raw_log.connect_device(connect_port, MAC)
        with patch('ruuvi_ble_nus_read_raw_log.time') as clock:
            clock.monotonic.side_effect = [0, 4]
            self.assertFalse(raw_log.send_reboot_cmd_and_wait(serial_port()))
        with patch(UART_TIME) as clock:
            clock.monotonic.side_effect = [0, 0, 0, 5]
            self.assertFalse(raw_log.connect_device(serial_port(), MAC))

    def test_console_filter_and_colors(self):
        formatter = raw_log.ColoredFormatter('%(message)s')
        stdout_filter = raw_log.StdoutFilter()
        for level in (logging.INFO, logging.ERROR):
            record = logging.LogRecord('reader', level, '', 0, 'message', (), None)
            self.assertEqual(stdout_filter.filter(record), level < logging.ERROR)
            self.assertEqual(formatter.format(record), formatter.COLORS[level] + 'message' + formatter.RESET)


class TestCommandLine(unittest.TestCase):
    def setUp(self):
        self.serial = MagicMock()

    def run_main(self, port, *args):
        argv = ['read_hist', '--port', 'test-port', '--mac_addr', MAC, *args]
        self.serial.Serial.return_value.__enter__.return_value = port
        # The CLI creates its parser at import time and imports serial only on startup.
        with ExitStack() as stack:
            stack.enter_context(patch.object(sys, 'argv', argv))
            stack.enter_context(patch.object(hist, 'parser', argparse.ArgumentParser()))
            stack.enter_context(patch.object(hist, 'serial', self.serial, create=True))
            return hist.main()

    def test_default_options_and_connection_lifecycle(self):
        port = serial_port(replies=[ERROR, OK, b'$ 05\r\n', OK])
        with patch.object(hist, 'read_hist_data') as read:
            self.assertEqual(self.run_main(port, '--req', 'env'), 0)
        self.serial.Serial.assert_called_once_with('test-port', baudrate=115200, timeout=1)
        self.serial.Serial.return_value.__exit__.assert_called_once()
        port.reset_input_buffer.assert_called_once()
        self.assertEqual(port.write.call_args_list, [
            call(b'd\r\n'), call(f'c {MAC}\r\n'.encode()), call(b'd\r\n')])
        read.assert_called_once_with(port, 'env', False, None, None, False, False)

    def test_air_options_and_disconnect_after_read_failure(self):
        port = serial_port(replies=[OK, OK, b'$ E1\r\n', OK])
        with patch.object(hist, 'read_hist_data', side_effect=OSError('read failed')) as read:
            with self.assertRaisesRegex(OSError, 'read failed'):
                self.run_main(port, '--req', 'airq', '--multi', '--raw', '--utc',
                              '--cur_time', '1700000000', '--time_interval', '3600')
        read.assert_called_once_with(port, 'airq', True, 1700000000, 3600, True, True)
        port.write.assert_called_with(b'd\r\n')
        self.serial.Serial.return_value.__exit__.assert_called_once()

    def test_connection_failure_skips_history(self):
        port = serial_port(replies=[OK, ERROR])
        with patch.object(hist, 'read_hist_data') as read:
            self.assertEqual(self.run_main(port, '--req', 'env'), 1)
        read.assert_not_called()

    def test_failed_history_read_disconnects_and_returns_failure(self):
        port = serial_port(replies=[ERROR, OK, b'$ E1\r\n', OK, ERROR, OK])
        self.assertEqual(self.run_main(port, '--req', 'airq', '--multi'), 1)
        port.write.assert_called_with(b'd\r\n')

    def test_reject_invalid_arguments_before_opening_port(self):
        for args in ((), ('--req', 'invalid'), ('--req', 'airq', '--cur_time', 'today')):
            with self.subTest(args=args):
                port = serial_port()
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    self.run_main(port, *args)
                self.assertEqual(error.exception.code, 2)
                self.serial.Serial.assert_not_called()


class TestEnvironment(unittest.TestCase):
    module = hist

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(TemporaryDirectory())
        self.requirements = Path(directory) / 'requirements.txt'
        self.install = stack.enter_context(patch.object(subprocess, 'check_call'))
        self.version = stack.enter_context(patch('importlib.metadata.version', return_value='1.0'))

    def test_unsupported_python_versions(self):
        for version in ((2, 7), (3, 7)):
            with self.subTest(version=version), patch.object(sys, 'version_info', version):
                with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as error:
                    self.module.check_environment(self.requirements)
                self.assertEqual(error.exception.code, 1)
        self.install.assert_not_called()

    def test_default_requirements_without_file(self):
        self.module.check_environment(self.requirements)
        self.version.assert_called_once_with('pyserial')
        self.install.assert_not_called()

    def test_requirements_file_must_include_pyserial(self):
        self.requirements.write_text('other-package\n')
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as error:
            self.module.check_environment(self.requirements)
        self.assertEqual(error.exception.code, 1)
        self.assertIn('pyserial', output.getvalue())
        self.install.assert_not_called()

    def test_install_only_missing_packages(self):
        self.requirements.write_text('pyserial\n\n# Local packages\nfile:///tmp/local-package\n'
                                     '-e git+https://example.org/#egg=extra\n')
        self.version.side_effect = ['1.0', PackageNotFoundError, PackageNotFoundError]
        with redirect_stdout(io.StringIO()):
            self.module.check_environment(self.requirements)
        self.install.assert_called_once_with(['pip', 'install', 'local-package', 'extra'])

    def test_editable_requirement_needs_a_package_name(self):
        self.requirements.write_text('pyserial\n-e git+https://example.org/#egg=\n')
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as error:
            self.module.check_environment(self.requirements)
        self.assertEqual(error.exception.code, 1)
        self.assertIn('#egg=', output.getvalue())
        self.install.assert_not_called()

    def test_install_failure_reports_error_and_exits_with_pip_status(self):
        self.version.side_effect = PackageNotFoundError
        self.install.side_effect = subprocess.CalledProcessError(7, 'pip')
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            with self.assertRaises(SystemExit) as error:
                self.module.check_environment(self.requirements)
        self.assertEqual(error.exception.code, 7)
        self.assertIn('pip install', errors.getvalue())


class TestRawLogEnvironment(TestEnvironment):
    module = raw_log
