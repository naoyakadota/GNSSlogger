import threading
from datetime import datetime, timezone
from unittest import mock
from test_ftp_resilience import Resilience, gps

class FlatQueue(Resilience):
    def test_flat_routes_and_current_day(self):
        gps.clock.anchor = datetime(2026,12,19,tzinfo=timezone.utc)
        gps.clock.tick = gps.time.monotonic()
        old = self.make('ex013520.26.bin')
        current = self.make('ex013530.26.bin')
        with mock.patch.object(gps,'ensure_remote_directory') as route:
            self.assertTrue(gps.ftp_uploader())
            self.assertTrue(route.call_args.args[1].endswith('/raw/ex01/2026'))
        self.assertTrue(current.exists())
        self.assertFalse(old.exists())
        self.assertTrue((self.root/'Uploaded/raw/ex01/2026/ex013520.26.bin.gz').exists())
    def test_compression_outside_lock(self):
        gps.clock.anchor = datetime(2026,12,19,tzinfo=timezone.utc)
        gps.clock.tick = gps.time.monotonic()
        old = self.make('ex013520.26.A')
        original = gps.compress_file
        def check(path):
            acquired = []
            def worker():
                with gps.storage_lock:
                    acquired.append(True)
                    self.assertIn(path,gps.upload_reserved)
            t=threading.Thread(target=worker); t.start(); t.join(1)
            self.assertEqual(acquired,[True])
            return original(path)
        with mock.patch.object(gps,'compress_file',side_effect=check):
            self.assertTrue(gps.ftp_uploader())
        self.assertFalse(gps.upload_reserved)
    def test_duplicate_layout_preserved(self):
        gps.clock.anchor = datetime(2026,12,19,tzinfo=timezone.utc)
        gps.clock.tick = gps.time.monotonic()
        a=self.make('ex013520.26.A'); b=self.make('nmea/ex01/2026/ex013520.26.A')
        self.assertFalse(gps.ftp_uploader()); self.assertTrue(a.exists() and b.exists()); self.factory.assert_not_called()
