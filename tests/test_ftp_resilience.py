import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone
from unittest import mock
from test_gpslogger import gps, UploadFTP

class Session(UploadFTP):
    def __init__(self):
        super().__init__()
        self.connects = 0
        self.closed = False
        self.attempts = []
        self.failure = None
    def connect(self, *args, **kwargs): self.connects += 1
    def login(self, *args): pass
    def voidcmd(self, *args): pass
    def close(self): self.closed = True
    def storbinary(self, command, file):
        self.attempts.append(command)
        if self.failure and len(self.attempts) == 1:
            raise self.failure
        super().storbinary(command, file)

class Resilience(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patch = mock.patch.multiple(gps, log_dir=self.root, upload_reserved=set(), sealed_paths=set(), clock=gps.GNSSClock())
        patch.start(); self.addCleanup(patch.stop)
        self.ftp = Session()
        patch = mock.patch.object(gps.ftplib, 'FTP', return_value=self.ftp)
        self.factory = patch.start(); self.addCleanup(patch.stop)
        patch = mock.patch.object(gps, 'ensure_remote_directory')
        patch.start(); self.addCleanup(patch.stop)
    def make(self, name):
        p = self.root/name; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b'payload'); return p
    def pair(self):
        return self.make('test_2020-01-01.bin'), self.make('test_2020-01-02.bin')
    def test_conflict_does_not_block(self):
        a,b = self.pair(); self.ftp.files[a.name] = b'wrong'
        self.assertFalse(gps.ftp_uploader()); self.assertTrue(a.exists()); self.assertFalse(b.exists())
        self.assertEqual(self.ftp.connects,1); self.assertFalse(gps.upload_reserved)
    def test_file_refusal_continues(self):
        a,b = self.pair(); self.ftp.failure = gps.ftplib.error_perm('550 refused')
        self.assertFalse(gps.ftp_uploader()); self.assertTrue(a.exists()); self.assertFalse(b.exists())
        self.assertEqual(len(self.ftp.attempts),2); self.assertEqual(self.ftp.connects,1)
    def test_disconnect_stops(self):
        a,b = self.pair(); self.ftp.failure = EOFError('lost')
        self.assertFalse(gps.ftp_uploader()); self.assertTrue(a.exists() and b.exists())
        self.assertEqual(len(self.ftp.attempts),1); self.assertEqual(self.ftp.connects,1); self.assertTrue(self.ftp.closed)
    def test_empty_no_connect(self):
        self.assertTrue(gps.ftp_uploader()); self.factory.assert_not_called()
    def test_compression_conflict_continues(self):
        gps.clock.anchor = datetime(2026,12,19,tzinfo=timezone.utc); gps.clock.tick = gps.time.monotonic()
        a=self.make('nmea/ex01/2026/ex013510.26.A'); z=self.make(str(a.relative_to(self.root))+'.gz')
        b=self.make('raw/ex01/2026/ex013510.26.bin')
        self.assertFalse(gps.ftp_uploader()); self.assertTrue(a.exists() and z.exists()); self.assertFalse(b.exists())
        self.assertTrue((self.root/'Uploaded/raw/ex01/2026/ex013510.26.bin.gz').exists())
    def test_auth_failure_one_connect(self):
        a,b=self.pair()
        with mock.patch.object(self.ftp,'login',side_effect=gps.ftplib.error_perm('530 denied')):
            self.assertFalse(gps.ftp_uploader())
        self.assertEqual(self.ftp.connects,1); self.assertEqual(self.ftp.attempts,[]); self.assertTrue(a.exists() and b.exists())
