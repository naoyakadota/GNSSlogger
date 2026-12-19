import tempfile
import unittest
from pathlib import Path
from unittest import mock
from datetime import datetime, timezone
from test_gpslogger import gps

class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patch = mock.patch.multiple(gps, log_dir=self.root, max_storage_mb=1, min_free_space_mb=0, delete_unuploaded_on_full=True, file_format='gnssrefl', site_id='ex01', clock=gps.GNSSClock(), upload_reserved=set())
        patch.start(); self.addCleanup(patch.stop)
    def make(self, name, size=600000):
        p=self.root/name; p.parent.mkdir(parents=True,exist_ok=True); p.write_bytes(b'x'*size); return p
    def test_uploaded_first(self):
        old=self.make('ex01_2020-01-01.bin'); sent=self.make('Uploaded/ex01_2026-01-01.bin')
        gps.enforce_storage_limits(); self.assertTrue(old.exists()); self.assertFalse(sent.exists())
    def test_protection_and_unuploaded(self):
        gps.clock.anchor=datetime(2026,12,17,tzinfo=timezone.utc); gps.clock.tick=gps.time.monotonic()
        active=self.make('raw/ex01/2026/ex013510.26.bin'); reserved=self.make('ex01_2020-01-01.bin'); gps.upload_reserved.add(reserved)
        journal=self.make('pending/ex01/'+'a'*32+'.journal'); gps.clock.spool=journal
        old=self.make('pending/ex01/'+'b'*32+'.recovery'); unknown=self.make('notes.txt')
        gps.enforce_storage_limits(); self.assertFalse(old.exists()); self.assertTrue(all(p.exists() for p in (active,reserved,journal,unknown)))
    def test_opt_out_and_free_space(self):
        old=self.make('ex01_2020-01-01.bin'); sent=self.make('Uploaded/ex01_2026-01-01.bin',1)
        with mock.patch.multiple(gps, delete_unuploaded_on_full=False, min_free_space_mb=2), mock.patch.object(gps.shutil,'disk_usage',return_value=mock.Mock(free=0)):
            gps.enforce_storage_limits()
        self.assertTrue(old.exists()); self.assertFalse(sent.exists())
    def test_scan_and_unlink_outside_lock(self):
        import threading
        sent=self.make('Uploaded/ex01_2026-01-01.bin', 1200000)
        def check():
            acquired=[]
            def probe():
                ok=gps.storage_lock.acquire(timeout=0.5); acquired.append(ok)
                if ok: gps.storage_lock.release()
            t=threading.Thread(target=probe); t.start(); t.join()
            self.assertEqual(acquired,[True])
        walk=gps.os.walk; unlink=Path.unlink
        def scan(*a,**kw):
            check(); return walk(*a,**kw)
        def remove(path,*a,**kw):
            check(); return unlink(path,*a,**kw)
        with mock.patch.object(gps.os,'walk',side_effect=scan), mock.patch.object(Path,'unlink',remove):
            gps.enforce_storage_limits()
        self.assertFalse(sent.exists())
