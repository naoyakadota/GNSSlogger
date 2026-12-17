import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
TEMP = tempfile.TemporaryDirectory()
TEMP_PATH = Path(TEMP.name)
CONFIG_PATH = TEMP_PATH / "config.ini"
CONFIG_PATH.write_text(
    f"""[device]
name = TEST1

[ftp]
host = ftp.example.invalid
port = 21
user = test
password = test
remote_dir = /parent/TEST1

[serial]
port = auto
baud = auto
auto_baud_candidates = 115200,9600
auto_probe_sec = 1
read_timeout_sec = 0.1
startup_commands_file = {TEMP_PATH / 'startup_commands.txt'}
startup_command_delay_sec = 0
startup_command_terminator = CRLF

[reset]
enabled = false
after_no_valid_nmea_sec = 300

[upload]
daily_at = 00:10
retry_interval_minutes = 60

[storage]
log_dir = {TEMP_PATH / 'data'}
""",
    encoding="utf-8",
)
os.environ["GPS_LOGGER_CONFIG"] = str(CONFIG_PATH)
os.environ["GPIOZERO_PIN_FACTORY"] = "mock"

SPEC = importlib.util.spec_from_file_location("gpslogger_under_test", ROOT / "GPSlogger.py")
gps = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gps)


class FakeSerial:
    def __init__(self, baud, lines):
        self.baud = baud
        self.lines = list(lines)
        self.writes = []
        self.closed = False

    @property
    def in_waiting(self):
        return len(self.lines[0]) if self.lines else 0

    def read(self, size):
        if not self.lines:
            return b""
        chunk = self.lines.pop(0)
        if len(chunk) > size:
            self.lines.insert(0, chunk[size:])
        return chunk[:size]

    def write(self, data):
        self.writes.append(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class FakeFTP:
    def __init__(self, existing=()):
        self.existing = set(existing)
        self.current = "/"
        self.created = []

    def cwd(self, part):
        if part == "/":
            self.current = "/"
            return
        target = self.current.rstrip("/") + "/" + part
        if target not in self.existing:
            raise gps.ftplib.error_perm("550 missing")
        self.current = target

    def mkd(self, part):
        target = self.current.rstrip("/") + "/" + part
        self.existing.add(target)
        self.created.append(target)


class UploadFTP:
    def __init__(self):
        self.files = {}

    def size(self, name):
        if name not in self.files:
            raise gps.ftplib.error_perm("550 missing")
        return len(self.files[name])

    def delete(self, name):
        if name not in self.files:
            raise gps.ftplib.error_perm("550 missing")
        del self.files[name]

    def storbinary(self, command, file):
        self.files[command.removeprefix("STOR ")] = file.read()

    def rename(self, source, destination):
        self.files[destination] = self.files.pop(source)


def rtcm_frame(payload):
    body = b"\xd3" + len(payload).to_bytes(2, "big") + payload
    return body + gps.crc24q(body).to_bytes(3, "big")


def ubx_frame(payload):
    body = b"\x02\x15" + len(payload).to_bytes(2, "little") + payload
    return b"\xb5\x62" + body + gps.ubx_checksum(body)


class GPSLoggerTests(unittest.TestCase):
    def setUp(self):
        gps.startup_commands_file = TEMP_PATH / "startup_commands.txt"
        gps.startup_command_delay_sec = 0

    def test_startup_commands_ignore_comments_and_append_crlf(self):
        gps.startup_commands_file.write_text(
            "# comment\n\nCMD ONE\nCMD TWO\n", encoding="utf-8"
        )
        serial_device = FakeSerial(115200, [])
        gps.send_startup_commands(serial_device)
        self.assertEqual(serial_device.writes, [b"CMD ONE\r\n", b"CMD TWO\r\n"])

    def test_auto_baud_selects_first_baud_with_nmea(self):
        gps.startup_commands_file.write_text("", encoding="utf-8")
        devices = []

        def build_serial(_port, baud, timeout):
            lines = [b""] if baud == 115200 else [b"$GPGGA,test\r\n"]
            device = FakeSerial(baud, lines)
            devices.append(device)
            return device

        with mock.patch.object(gps, "serial_port_candidates", return_value=["/dev/test"]), \
             mock.patch.object(gps.serial, "Serial", side_effect=build_serial), \
             mock.patch.object(gps.time, "monotonic", side_effect=[0, 0.1, 2, 3, 3.1]):
            device, pending, port, baud = gps.open_serial()

        self.assertEqual((port, baud), ("/dev/test", 9600))
        self.assertEqual(pending, b"$GPGGA,test\r\n")
        self.assertTrue(devices[0].closed)
        self.assertIs(device, devices[1])

    def test_binary_receiver_output_is_ignored_before_utf8_decode(self):
        self.assertIsNone(gps.decode_nmea_sentence(b"\xd3\x00\xff\r\n"))

    def test_nmea_receiver_output_is_decoded(self):
        self.assertEqual(
            gps.decode_nmea_sentence(b"$GPGGA,test\r\n"),
            "$GPGGA,test\r\n",
        )

    def test_legacy_config_defaults(self):
        self.assertTrue(gps.nmea_logging)
        self.assertFalse(gps.raw_logging)

    def test_crc24q_known_vector(self):
        self.assertEqual(gps.crc24q(b"123456789"), 0xCDE703)

    def test_mixed_stream_every_split_point(self):
        a = b"$GPGGA,test\r\n"
        b = b"$GPGSV,test\r\n"
        binary = rtcm_frame(b"\x43\x50$FAKE,rtcm\r\n\x00") + ubx_frame(b"$FAKE,ubx\r\n\xd3\x00")
        data = a + binary + b
        for split in range(len(data) + 1):
            with self.subTest(split=split):
                parser = gps.MixedStreamParser()
                lines = parser.feed(data[:split]) + parser.feed(data[split:])
                self.assertEqual(lines, [a.decode(), b.decode()])
                self.assertEqual(parser.binary_frames, 2)
                self.assertEqual(parser.buffer, b"")

    def test_byte_by_byte_and_incomplete_nmea(self):
        parser = gps.MixedStreamParser()
        lines = []
        data = b"$TRUNCATED" + rtcm_frame(b"abc") + b"$GPGGA,ok\r\n"
        for c in data:
            lines.extend(parser.feed(bytes([c])))
        self.assertEqual(lines, ["$GPGGA,ok\r\n"])
        self.assertEqual(parser.binary_frames, 1)

    def test_bad_binary_crc_resynchronizes(self):
        parser = gps.MixedStreamParser()
        frame = rtcm_frame(b"abc")
        bad = frame[:-1] + bytes([frame[-1] ^ 1])
        self.assertEqual(parser.feed(bad + b"$GPGGA,ok\r\n"), ["$GPGGA,ok\r\n"])
        self.assertEqual(parser.binary_frames, 0)

    def test_raw_probe_preserves_all_bytes(self):
        gps.startup_commands_file.write_text("", encoding="utf-8")
        frame = rtcm_frame(b"abc")
        data = b"[RTCM] Done\r\n" + frame + b"$GPGGA,partial"
        device = FakeSerial(115200, [data[:5], data[5:]])
        with mock.patch.object(gps, "raw_logging", True), \
             mock.patch.object(gps, "serial_port_candidates", return_value=["/dev/test"]), \
             mock.patch.object(gps.serial, "Serial", return_value=device):
            selected, pending, port, baud = gps.open_serial()
        self.assertIs(selected, device)
        self.assertEqual(pending, data)

    def test_logging_modes_and_exact_raw_bytes(self):
        a = b"$GPGGA,test\r\n"
        data = a + rtcm_frame(b"$FAKE\r\n\x00") + b"$GPGSV,test\r\n"
        for nmea, raw in [(True, False), (True, True), (False, True)]:
            with self.subTest(nmea=nmea, raw=raw), tempfile.TemporaryDirectory() as tmp, \
                 mock.patch.object(gps, "log_dir", Path(tmp)), \
                 mock.patch.object(gps, "nmea_logging", nmea), \
                 mock.patch.object(gps, "raw_logging", raw):
                now = gps.datetime(2026, 12, 16, 12)
                parser = gps.MixedStreamParser()
                gps.record_chunk(parser, data[:7], now)
                gps.record_chunk(parser, data[7:], now)
                log = gps.current_log_path(now)
                binary = gps.current_raw_path(now)
                self.assertEqual(log.exists(), nmea)
                self.assertEqual(binary.exists(), raw)
                if nmea:
                    self.assertEqual(log.read_bytes(), a + b"$GPGSV,test\r\n")
                if raw:
                    self.assertEqual(binary.read_bytes(), data)

    def test_raw_watchdog_and_daily_rotation(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(gps, "log_dir", Path(tmp)), \
             mock.patch.object(gps, "nmea_logging", False), \
             mock.patch.object(gps, "raw_logging", True):
            p = gps.MixedStreamParser()
            first = gps.datetime(2026, 12, 15, 23, 59)
            second = gps.datetime(2026, 12, 16, 0, 0)
            self.assertTrue(gps.record_chunk(p, b"\x00\xff", first))
            self.assertTrue(gps.record_chunk(p, b"\x01", second))
            self.assertEqual(gps.current_raw_path(first).read_bytes(), b"\x00\xff")
            self.assertEqual(gps.current_raw_path(second).read_bytes(), b"\x01")

    def test_pending_and_upload_binary(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(gps, "log_dir", Path(tmp)):
            today = gps.datetime.now()
            gps.current_raw_path(today).write_bytes(b"current")
            gps.current_log_path(today).write_text("current")
            old = Path(tmp) / "test1_2020-01-01.bin"
            payload = b"\x00\xff\xd3\r\n"
            old.write_bytes(payload)
            self.assertEqual(gps.pending_log_files(), [old])
            ftp = UploadFTP()
            gps.upload_one_file(ftp, old)
            self.assertEqual(ftp.files[old.name], payload)
            self.assertEqual((Path(tmp) / "Uploaded" / old.name).read_bytes(), payload)

    def test_remote_directory_creates_only_missing_components(self):
        ftp = FakeFTP(existing={"/parent"})
        gps.ensure_remote_directory(ftp, "/parent/TEST1")
        self.assertEqual(ftp.created, ["/parent/TEST1"])
        self.assertEqual(ftp.current, "/parent/TEST1")

    def test_pending_logs_exclude_today(self):
        gps.log_dir.mkdir(exist_ok=True)
        today = gps.datetime.now().strftime("%Y-%m-%d")
        (gps.log_dir / f"test1_{today}.log").write_text("today", encoding="utf-8")
        old = gps.log_dir / "test1_2020-01-01.log"
        old.write_text("old", encoding="utf-8")
        self.assertEqual(gps.pending_log_files(), [old])

    def test_upload_is_verified_renamed_and_archived(self):
        gps.log_dir.mkdir(exist_ok=True)
        local_file = gps.log_dir / "test1_2019-01-01.log"
        local_file.write_bytes(b"nmea-data")
        ftp = UploadFTP()

        gps.upload_one_file(ftp, local_file)

        self.assertEqual(ftp.files[local_file.name], b"nmea-data")
        self.assertFalse(local_file.exists())
        self.assertEqual(
            (gps.log_dir / "Uploaded" / local_file.name).read_bytes(), b"nmea-data"
        )


if __name__ == "__main__":
    unittest.main()
