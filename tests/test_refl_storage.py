import gzip
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from datetime import datetime, timezone
from test_gpslogger import gps, rtcm_frame, UploadFTP


def rmc(date, time='123456'):
    body = f'GNRMC,{time}.00,V,,,,,,, {date},,,N'.replace(' ', '')
    checksum = 0
    for c in body:
        checksum ^= ord(c)
    return f'${body}*{checksum:02X}\r\n'


class ReflTests(unittest.TestCase):
    def test_clock(self):
        clock = gps.GNSSClock()
        clock.update(rmc('010100'))
        self.assertIsNone(clock.anchor)
        clock.update(rmc('290224'), 10)
        clock.update(rmc('290224', '123457'), 11)
        self.assertEqual(clock.anchor.date().isoformat(), '2024-02-29')
        clock.update(rmc('010125').replace('*', '*00'))
        self.assertEqual(clock.anchor.year, 2024)

    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(gps, log_dir=Path(tmp), file_format='both', site_id='ex01', raw_logging=True, nmea_logging=True, clock=gps.GNSSClock()):
            data = rmc('161226').encode() + rtcm_frame(b'abc')
            gps.record_chunk(gps.MixedStreamParser(), data, datetime(2026,12,17))
            self.assertIsNotNone(gps.clock.anchor)
            self.assertEqual(len(list(Path(tmp).glob('pending/*/*.journal'))), 0)
            with mock.patch.object(gps.time, 'monotonic', return_value=gps.clock.tick+1):
                gps.record_chunk(gps.MixedStreamParser(), rmc('161226', '123457').encode(), datetime(2026,12,17))
            data += rmc('161226', '123457').encode()
            raw = Path(tmp)/'ex013500.26.bin'
            nmea = Path(tmp)/'ex013500.26.A'
            self.assertEqual(raw.read_bytes(), data)
            self.assertEqual(nmea.read_bytes(), rmc('161226').encode()+rmc('161226', '123457').encode())
            self.assertTrue((Path(tmp)/'test1_2026-12-17.bin').exists())
            gps.clock.anchor = datetime(2026,12,17,0,11,tzinfo=timezone.utc)
            files = gps.pending_log_files()
            zipped = Path(str(raw)+'.gz')
            self.assertIn(zipped, files)
            self.assertEqual(gzip.decompress(zipped.read_bytes()), data)
            ftp = UploadFTP()
            gps.upload_one_file(ftp, zipped)
            self.assertTrue((Path(tmp)/'Uploaded/raw/ex01/2026'/zipped.name).exists())
            gps.clock.anchor = datetime(2026,12,16,12,tzinfo=timezone.utc)
            gps.record_chunk(gps.MixedStreamParser(), data, datetime(2026,12,17))
            self.assertEqual(Path(str(raw)+'.late').read_bytes(), data)

    def test_wrong_host_midnight_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(gps, log_dir=Path(tmp), file_format='gnssrefl', site_id='ex01', raw_logging=True, nmea_logging=True, clock=gps.GNSSClock()):
            parser = gps.MixedStreamParser()
            host = datetime(2001,1,1)
            def record(tick, data):
                with mock.patch.object(gps.time, 'monotonic', return_value=tick):
                    gps.record_chunk(parser, data, host)
            record(10, b'unknown')
            abandoned = gps.clock.spool
            gps.clock = gps.GNSSClock()
            record(19, b'pre-anchor')
            record(20, rmc('161226','235959').encode())
            with mock.patch.object(gps.time, "monotonic", return_value=gps.clock.tick or 0):
                self.assertEqual(gps.pending_log_files(), [])
            record(21, rmc('171226','000000').encode())
            self.assertTrue(abandoned.exists())
            self.assertEqual((Path(tmp)/'ex013500.26.bin').read_bytes(), b'pre-anchor'+rmc('161226','235959').encode())
            self.assertEqual((Path(tmp)/'ex013510.26.bin').read_bytes(), rmc('171226','000000').encode())
            self.assertFalse((Path(tmp)/'raw/ex01/2001').exists())
            gps.clock.update(rmc('181226','000001'), 22)
            self.assertEqual(gps.clock.anchor.day, 18)

    def test_midnight_eligibility(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(gps, log_dir=Path(tmp), file_format='gnssrefl', site_id='ex01', clock=gps.GNSSClock(), sealed_paths=set()):
            old = Path(tmp)/'ex013500.26.A'
            old.parent.mkdir(parents=True, exist_ok=True)
            old.write_bytes(b'old')
            current = old.with_name('ex013510.26.A')
            current.write_bytes(b'current')
            with mock.patch.object(gps.time, "monotonic", return_value=gps.clock.tick or 0):
                self.assertEqual(gps.pending_log_files(), [])
            gps.clock.anchor = datetime(2026,12,17,0,0,tzinfo=timezone.utc)
            gps.clock.tick = gps.time.monotonic()
            self.assertEqual(gps.pending_log_files(), [Path(str(old)+'.gz')])
            self.assertTrue(current.exists())

    def test_upload_schedule(self):
        for hour, minute in [(0,0), (0,5), (0,10), (6,0), (23,59)]:
            planner = gps.UploadSchedule(f'{hour:02}:{minute:02}', 60)
            now = datetime(2026,12,17,hour,minute,tzinfo=timezone.utc)
            self.assertFalse(planner.due(None, 0))
            if hour or minute:
                self.assertFalse(planner.due(now.replace(hour=0,minute=0), 0))
            self.assertTrue(planner.due(now, 10))
            planner.mark(now, 10)
            self.assertFalse(planner.due(now, 3609))
            self.assertTrue(planner.due(now, 3610))
            self.assertTrue(planner.due(now.replace(day=18), 3611))
            planner.mark(now, 3610)
            self.assertFalse(planner.due(now.replace(day=18), 3611))
