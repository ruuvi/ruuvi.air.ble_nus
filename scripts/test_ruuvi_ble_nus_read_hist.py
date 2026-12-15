import csv
import logging
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

# The script initializes its file logger on import.
with patch('logging.FileHandler', return_value=logging.NullHandler()):
    import ruuvi_ble_nus_read_hist as hist


class TestEnvironmentalHistory(unittest.TestCase):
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


class TestAirHistory(unittest.TestCase):
    def export(self, *records, raw=False):
        multi = len(records) > 1
        header = bytearray([0x00, 0x3B, 0x20 if multi else 0x10])
        packet = header + bytes([len(records), 38]) + b''.join(records)
        end = header + bytes([0, 38])
        serial = Mock()
        serial.readline.return_value = b'! OK\r\n'
        with TemporaryDirectory() as directory:
            prefix = Path(directory) / 'test'
            with (patch.object(hist, 'cur_time_str', str(prefix)),
                  patch.object(hist, 'wait_binary_data', side_effect=[packet, end]),
                  patch.object(hist, 'logger')):
                self.assertTrue(hist.read_hist_data_airq(serial, 'airq', multi, 0, 0, store_raw=raw, use_utc=True))
            with open(f'{prefix}_hist.csv', newline='') as output:
                return list(csv.DictReader(output))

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

    def test_sound_offset_for_all_channels(self):
        # E1 valid-data example from ruuvi.endpoints.c/test/test_ruuvi_endpoint_e1.c.
        record = bytearray.fromhex(
            '5D6740ED E1 170C 5668 C79E 0065 0070 04BD 11CA 00C9 '
            '05 01 13E0AC 3D 4A 9C DECDEE 00 FFFFFFFFFF')
        scaled, = self.export(record)
        raw, = self.export(record, raw=True)
        sound = ('sound_dba_inst', 'sound_dba_avg', 'sound_dba_peak')
        self.assertEqual([raw[key] for key in sound], ['122', '148', '312'])
        self.assertEqual([scaled[key] for key in sound], ['42.4', '47.6', '80.4'])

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
