#!/usr/bin/env python3
"""Simple GNSS NMEA and raw binary logger with daily FTP upload.

Original code: Naoya Kadota, 2020
Portfolio: https://nkadota.com
Version: 2.3.3
"""

import configparser
import gzip
import struct
import uuid
import re
import calendar
import ftplib
import os
import shutil
import threading
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path, PurePosixPath

import schedule
import serial
from gpiozero import OutputDevice
from serial.tools import list_ports

CONFIG_PATH = Path(os.environ.get("GPS_LOGGER_CONFIG", "/etc/gps-logger/config.ini"))


def load_config(path: Path = CONFIG_PATH) -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None)
    if not config.read(path, encoding="utf-8"):
        raise RuntimeError(f"GPS logger config not found: {path}")
    return config


config = load_config()

# Device-specific settings live outside this file so program updates do not
# replace credentials or deployment settings.
device_name = config.get("device", "name")
ftp_host = config.get("ftp", "host")
ftp_user = config.get("ftp", "user")
ftp_password = config.get("ftp", "password")
ftp_port = config.getint("ftp", "port", fallback=21)
ftp_remote_dir = config.get("ftp", "legacy_remote_dir", fallback=config.get("ftp", "remote_dir", fallback="/"))

serial_port_setting = config.get("serial", "port", fallback="auto").strip()
serial_baud_setting = config.get("serial", "baud", fallback="auto").strip().lower()
serial_auto_baud_candidates = config.get(
    "serial", "auto_baud_candidates", fallback="115200,9600,38400,57600,230400,460800"
)
serial_auto_probe_sec = config.getfloat("serial", "auto_probe_sec", fallback=3.0)
serial_read_timeout_sec = config.getfloat("serial", "read_timeout_sec", fallback=1.0)
startup_commands_file = Path(
    config.get("serial", "startup_commands_file", fallback="/etc/gps-logger/startup_commands.txt")
)
startup_command_delay_sec = config.getfloat(
    "serial", "startup_command_delay_sec", fallback=0.2
)
startup_command_terminator = config.get(
    "serial", "startup_command_terminator", fallback="CRLF"
).strip().upper()

reset_enabled = config.getboolean("reset", "enabled", fallback=True)
reset_gpio = config.getint("reset", "gpio_bcm", fallback=17)
reset_after_no_nmea_sec = config.getfloat(
    "reset", "after_no_valid_nmea_sec", fallback=300.0
)
reset_pulse_sec = config.getfloat("reset", "pulse_sec", fallback=0.2)
reset_reconnect_wait_sec = config.getfloat("reset", "reconnect_wait_sec", fallback=5.0)

upload_time = config.get("upload", "daily_at", fallback="00:10")
upload_retry_minutes = config.getint("upload", "retry_interval_minutes", fallback=60)
if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", upload_time):
    raise ValueError("upload.daily_at must be HH:MM (24-hour)")
if upload_retry_minutes < 1:
    raise ValueError("upload.retry_interval_minutes must be >= 1")
log_dir = Path(config.get("storage", "log_dir"))
nmea_logging = config.getboolean("storage", "nmea_logging", fallback=True)
raw_logging = config.getboolean("storage", "raw_logging", fallback=False)
if not (nmea_logging or raw_logging):
    raise ValueError("Enable at least one of nmea_logging or raw_logging")

file_format = config.get("storage", "file_format", fallback="legacy").lower()
site_id = config.get("device", "site_id", fallback="").lower()
compression = config.get("storage", "compression", fallback="gzip").lower()
compression_level = config.getint("storage", "compression_level", fallback=6)
nmea_subdir = config.get("storage", "nmea_subdir", fallback="nmea")
raw_subdir = config.get("storage", "raw_subdir", fallback="raw")
refl_remote_dir = config.get("ftp", "gnssrefl_remote_dir", fallback=config.get("ftp", "refl_remote_dir", fallback=ftp_remote_dir))
minimum_year = config.getint("time", "minimum_year", fallback=2020)
if file_format not in ("legacy", "gnssrefl", "both"):
    raise ValueError("invalid file_format")
if file_format != "legacy" and not re.fullmatch(r"[a-z0-9]{4}", site_id):
    raise ValueError("site_id must be four ASCII letters/digits")
if compression not in ("gzip", "none") or not 0 <= compression_level <= 9:
    raise ValueError("invalid compression settings")
if any(not re.fullmatch(r"[A-Za-z0-9_-]+", x) or x.lower() in ("uploaded", "pending") for x in (nmea_subdir, raw_subdir)) or nmea_subdir == raw_subdir:
    raise ValueError("invalid storage subdirectories")

max_storage_mb = config.getint("storage", "max_storage_mb", fallback=10240)
min_free_space_mb = config.getint("storage", "min_free_space_mb", fallback=2048)
delete_unuploaded_on_full = config.getboolean("storage", "delete_unuploaded_on_full", fallback=True)
if max_storage_mb < 1 or min_free_space_mb < 0:
    raise ValueError("invalid storage capacity limits")

storage_lock = threading.RLock()
upload_reserved = set()
sealed_paths = set()

class GNSSClock:
    def __init__(self):
        self.anchor = None
        self.tick = None
        self.spool = None

    def update(self, line, tick=None):
        tick = time.monotonic() if tick is None else tick
        try:
            body, checksum = line.strip().split("*")
            value = 0
            for c in body[1:]:
                value ^= ord(c)
            if len(checksum) != 2 or value != int(checksum, 16):
                return
            fields = body.split(",")
            if not re.fullmatch(r"\$[A-Z]{2}RMC", fields[0]):
                return
            stamp = datetime.strptime(fields[9] + fields[1][:6], "%d%m%y%H%M%S").replace(tzinfo=timezone.utc)
            if stamp.year < minimum_year or fields[2] not in ("A", "V") or not re.fullmatch(r"[0-9]{6}(?:\.[0-9]+)?", fields[1]) or not re.fullmatch(r"[0-9]{6}", fields[9]):
                return
            self.anchor, self.tick = stamp, tick
        except (ValueError, IndexError):
            return

    def now(self):
        if self.anchor is None:
            return None
        return self.anchor + timedelta(seconds=max(0, time.monotonic() - self.tick))

clock = GNSSClock()

def refl_path(stamp, raw=False):
    suffix = "bin" if raw else "A"
    return log_dir / f"{site_id}{stamp:%j}0.{stamp:%y}.{suffix}"

def refl_relative(path):
    """Canonical archive/server path for flat or older hierarchical logs."""
    relative = path.relative_to(log_dir)
    if len(relative.parts) != 1:
        return relative
    match = re.fullmatch(r"([a-z0-9]{4})([0-9]{3})0\.([0-9]{2})\.(A|bin)(?:\.gz)?", path.name)
    if not match:
        return relative
    year = 2000 + int(match[3])
    return Path(nmea_subdir if match[4] == "A" else raw_subdir) / match[1] / str(year) / path.name


def write_refl(path, data, durable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never overwrite an already finalized day if the clock moves backwards.
    archived = log_dir / "Uploaded" / refl_relative(path)
    old = log_dir / refl_relative(path)
    if old != path and (old.exists() or Path(str(old)+".gz").exists()):
        path = old  # finish an existing pre-2.3.3 day in place
        archived = log_dir / "Uploaded" / refl_relative(path)
    if any(x.exists() for x in (Path(str(path)+".gz"), archived, Path(str(archived)+".gz"))) or (path in sealed_paths or path in upload_reserved):
        path = path.with_name(path.name + ".late")
    with path.open("ab") as stream:
        stream.write(data)
        if durable:
            stream.flush()
            os.fsync(stream.fileno())

# Each process owns a unique journal; abandoned journals are never dated
# using a later process's monotonic clock.
PENDING_HEADER = struct.Struct("!dII")

def spool_chunk(tick, data, lines):
    if clock.spool is None:
        directory = log_dir / "pending" / site_id
        directory.mkdir(parents=True, exist_ok=True)
        clock.spool = directory / (uuid.uuid4().hex + ".journal")
    raw = data if raw_logging else b""
    nmea = "".join(lines).encode("utf-8") if nmea_logging else b""
    with clock.spool.open("ab") as stream:
        stream.write(PENDING_HEADER.pack(tick, len(raw), len(nmea)) + raw + nmea)
        stream.flush()
        os.fsync(stream.fileno())

def resolve_spool():
    if clock.spool is None:
        return
    # Rename before replay: interruption leaves a recovery journal, never
    # automatically replayed (which could duplicate already appended bytes).
    source = clock.spool
    replay = source.with_suffix(".recovery")
    source.rename(replay)
    clock.spool = None
    with replay.open("rb") as stream:
        while True:
            header = stream.read(PENDING_HEADER.size)
            if not header:
                break
            tick, nr, nn = PENDING_HEADER.unpack(header)
            raw, nmea = stream.read(nr), stream.read(nn)
            if len(raw) != nr or len(nmea) != nn:
                raise IOError("incomplete pending journal")
            stamp = clock.anchor + timedelta(seconds=tick-clock.tick)
            if raw:
                write_refl(refl_path(stamp, True), raw, durable=True)
            if nmea:
                write_refl(refl_path(stamp), nmea, durable=True)
    # Retain recovery source until output is durable.
    replay.unlink()


def compress_file(path):
    target = Path(str(path) + ".gz")
    if target.exists():
        raise RuntimeError(f"compression conflict: {target}")
    temp = Path(str(target) + ".partial")
    with path.open("rb") as src, temp.open("wb") as dst:
        with gzip.GzipFile(filename="", mode="wb", fileobj=dst, compresslevel=compression_level, mtime=0) as zipped:
            shutil.copyfileobj(src, zipped)
        dst.flush()
        os.fsync(dst.fileno())
    with storage_lock:
        if target.exists():
            raise RuntimeError(f"compression conflict: {target}")
        os.replace(temp, target)
        path.unlink()
    return target



class OptionalGPSReset:
    """Best-effort RESET_N control; GPIO failures must not stop logging."""

    def __init__(self, enabled: bool, gpio_bcm: int, pulse_sec: float) -> None:
        self.gpio_bcm = gpio_bcm
        self.pulse_sec = max(0.1, pulse_sec)
        self.output = None
        if not enabled:
            print("GNSS reset: disabled")
            return
        try:
            # RESET_N is inactive High and asserted Low.
            self.output = OutputDevice(gpio_bcm, active_high=True, initial_value=True)
            print(f"GNSS reset: BCM GPIO{gpio_bcm} initialized")
        except Exception as exc:
            print(f"GNSS reset unavailable; logger will continue: {exc}")

    def pulse(self) -> bool:
        if self.output is None:
            print("GNSS reset requested but GPIO is unavailable; continuing")
            return False
        try:
            print(f"Pulsing BCM GPIO{self.gpio_bcm} Low to reset the GNSS receiver")
            self.output.off()
            time.sleep(self.pulse_sec)
            self.output.on()
            print("GNSS reset pulse completed")
            return True
        except Exception as exc:
            print(f"GNSS reset failed; logger will continue: {exc}")
            try:
                self.output.on()
            except Exception:
                pass
            return False


gps_reset = OptionalGPSReset(reset_enabled, reset_gpio, reset_pulse_sec)


def baud_candidates() -> list[int]:
    """Return one configured baud or the ordered auto-detection list."""
    if serial_baud_setting != "auto":
        value = int(serial_baud_setting)
        if value <= 0:
            raise ValueError("serial baud must be positive")
        return [value]
    result = []
    for text in serial_auto_baud_candidates.split(","):
        if not text.strip():
            continue
        value = int(text.strip())
        if value <= 0:
            raise ValueError("auto baud candidates must be positive")
        if value not in result:
            result.append(value)
    if not result:
        raise ValueError("auto baud candidate list is empty")
    return result


def serial_port_candidates() -> list[str]:
    """Return a fixed port or discover likely USB serial ports."""
    if serial_port_setting.lower() != "auto":
        return [serial_port_setting]
    result = []
    # /dev/serial/by-id names normally remain stable if ttyACM numbers change.
    by_id_dir = Path("/dev/serial/by-id")
    if by_id_dir.is_dir():
        result.extend(str(path) for path in sorted(by_id_dir.iterdir()))
    resolved = set()
    for path in result:
        try:
            resolved.add(str(Path(path).resolve()))
        except OSError:
            pass
    # Fall back to pySerial discovery for receivers without a by-id link.
    for info in sorted(list_ports.comports(), key=lambda item: item.device):
        if not (info.device.startswith("/dev/ttyACM") or info.device.startswith("/dev/ttyUSB")):
            continue
        try:
            target = str(Path(info.device).resolve())
        except OSError:
            target = info.device
        if target not in resolved:
            result.append(info.device)
            resolved.add(target)
    if not result:
        raise serial.SerialException("no USB serial device found")
    return result


def command_terminator() -> bytes:
    values = {"CRLF": b"\r\n", "CR": b"\r", "LF": b"\n", "NONE": b""}
    if startup_command_terminator not in values:
        raise ValueError("startup_command_terminator must be CRLF, CR, LF, or NONE")
    return values[startup_command_terminator]


def load_startup_commands() -> list[str]:
    """Read one text serial command per non-empty, non-comment line."""
    if not startup_commands_file.exists():
        return []
    commands = []
    with startup_commands_file.open("r", encoding="utf-8") as file:
        for raw_line in file:
            line = raw_line.strip()
            if line and not line.startswith("#"):
                commands.append(line)
    return commands


def send_startup_commands(ser) -> None:
    """Send optional receiver-start commands after every serial connection."""
    commands = load_startup_commands()
    if not commands:
        return
    ending = command_terminator()
    print(f"sending {len(commands)} startup serial command(s)")
    for command in commands:
        ser.write(command.encode("utf-8") + ending)
        ser.flush()
        time.sleep(max(0.0, startup_command_delay_sec))


def decode_nmea_sentence(raw_line: bytes) -> str | None:
    """Decode only NMEA text and silently ignore binary receiver output."""
    if not raw_line.startswith(b"$"):
        return None
    try:
        return raw_line.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(f"serial decode error; NMEA line ignored: {exc}")
        return None


def crc24q(data: bytes) -> int:
    """RTCM 3 CRC, including the three-byte frame header."""
    crc = 0
    for byte in data:
        crc ^= byte << 16
        for _ in range(8):
            crc <<= 1
            if crc & 0x1000000:
                crc ^= 0x1864CFB
    return crc


def ubx_checksum(data: bytes) -> bytes:
    a = b = 0
    for byte in data:
        a = (a + byte) & 255
        b = (b + a) & 255
    return bytes((a, b))


class MixedStreamParser:
    """Incremental NMEA/RTCM3/UBX demultiplexer; raw logging is independent.

    Valid binary frames are consumed whole, including embedded '$' and LF.
    Bad checksums trigger resynchronization. NMEA checksums are deliberately
    not required, preserving the legacy logger's acceptance of text sentences.
    """

    def __init__(self):
        self.buffer = bytearray()
        self.binary_frames = 0

    def feed(self, data: bytes) -> list[str]:
        self.buffer.extend(data)
        lines = []
        buf = self.buffer
        while buf:
            first = buf[0]
            if first == 0xD3:
                if len(buf) < 3:
                    break
                if buf[1] & 0xFC:
                    del buf[0]
                    continue
                size = 6 + ((buf[1] & 3) << 8 | buf[2])
                if len(buf) < size:
                    break
                frame = bytes(buf[:size])
                valid = crc24q(frame[:-3]) == int.from_bytes(frame[-3:], "big")
            elif first == 0xB5:
                if len(buf) < 2:
                    break
                if buf[1] != 0x62:
                    del buf[0]
                    continue
                if len(buf) < 6:
                    break
                size = 8 + int.from_bytes(buf[4:6], "little")
                if len(buf) < size:
                    break
                frame = bytes(buf[:size])
                valid = ubx_checksum(frame[2:-2]) == frame[-2:]
            elif first == 0x24:
                # Stop at a new sync marker or a non-text byte. Never allow
                # an incomplete NMEA line to swallow an adjacent binary frame.
                end = None
                for i in range(1, min(len(buf), 4097)):
                    c = buf[i]
                    if c == 10:
                        end = i + 1
                        line = decode_nmea_sentence(bytes(buf[:end]))
                        if line is not None:
                            lines.append(line)
                        break
                    if c == 36 or (c != 13 and not 32 <= c <= 126):
                        end = i
                        break
                if end is None:
                    if len(buf) <= 4096:
                        break
                    end = 4096
                del buf[:end]
                continue
            else:
                # Drop uninterpreted bytes without losing a possible sync.
                # Those bytes remain intact in the separate raw file.
                del buf[0]
                continue
            if valid:
                self.binary_frames += 1
                del buf[:size]
            else:
                del buf[0]
        return lines


def read_serial_chunk(ser) -> bytes:
    """Drain available bytes without waiting for a newline in binary data."""
    return ser.read(max(1, min(65536, ser.in_waiting)))


def open_serial():
    """Open receiver; retain every byte read from the successful probe."""
    fixed_port = serial_port_setting.lower() != "auto"
    fixed_baud = serial_baud_setting != "auto"
    last_error = None
    for port in serial_port_candidates():
        for baud in baud_candidates():
            ser = None
            try:
                print(f"serial probe: {port} at {baud} baud")
                ser = serial.Serial(port, baud, timeout=serial_read_timeout_sec)
                send_startup_commands(ser)
                if fixed_port and fixed_baud:
                    return ser, None, port, baud
                deadline = time.monotonic() + max(1.0, serial_auto_probe_sec)
                parser = MixedStreamParser()
                pending = bytearray()
                while time.monotonic() < deadline:
                    chunk = read_serial_chunk(ser)
                    pending.extend(chunk)
                    lines = parser.feed(chunk)
                    if lines or (raw_logging and parser.binary_frames):
                        print(f"serial detected: {port} at {baud} baud")
                        return ser, bytes(pending), port, baud
            except Exception as exc:
                last_error = exc
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass
    message = "serial detection failed: no NMEA or enabled raw GNSS frame received"
    if last_error is not None:
        message += f"; last error: {last_error}"
    raise serial.SerialException(message)


def current_log_path(timestamp: datetime) -> Path:
    return log_dir / f"{device_name.lower()}_{timestamp:%Y-%m-%d}.log"


def append_sentence(line: str, timestamp: datetime) -> None:
    path = current_log_path(timestamp)
    is_new = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as file:
        file.write(line)
    if is_new:
        print(f"new log file created: {path}")


def current_raw_path(timestamp: datetime) -> Path:
    return current_log_path(timestamp).with_suffix(".bin")


def append_raw(data: bytes, timestamp: datetime) -> None:
    path = current_raw_path(timestamp)
    is_new = not path.exists()
    with path.open("ab") as file:
        file.write(data)
    if is_new:
        print(f"new raw log file created: {path}")


def record_chunk(parser: MixedStreamParser, data: bytes, timestamp: datetime) -> bool:
    """Save bytes before parsing; return whether watchdog activity occurred."""
    with storage_lock:
        if file_format in ("legacy", "both") and raw_logging:
            append_raw(data, timestamp)
        lines = parser.feed(data) if nmea_logging or file_format != "legacy" else []
        if file_format != "legacy":
            tick = time.monotonic()
            if clock.anchor is None:
                spool_chunk(tick, data, lines)
                for line in lines:
                    clock.update(line, tick)
                if clock.anchor is not None:
                    resolve_spool()
            else:
                for line in lines:
                    clock.update(line, tick)
                stamp = clock.anchor + timedelta(seconds=tick-clock.tick)
                if raw_logging:
                    write_refl(refl_path(stamp, True), data)
                if nmea_logging:
                    for line in lines:
                        write_refl(refl_path(stamp), line.encode("utf-8"))
        if nmea_logging and file_format in ("legacy", "both"):
            for line in lines:
                append_sentence(line, timestamp)
    # Preserve the existing NMEA watchdog in NMEA modes. In raw-only mode,
    # any received bytes count as activity (including unknown binary formats).
    return bool(lines) if nmea_logging else bool(data)


def GNSSlogger() -> None:
    """Continuously reconnect and record configured daily streams."""
    serial_error = 0
    last_activity = time.monotonic()
    log_dir.mkdir(parents=True, exist_ok=True)
    print(f"logging enabled: NMEA={nmea_logging}, raw={raw_logging}")
    while True:
        ser = None
        try:
            ser, pending_raw, selected_port, selected_baud = open_serial()
            print(f"serial connected: {selected_port} at {selected_baud} baud")
            serial_error = 0
            parser = MixedStreamParser()
            while True:
                chunk = pending_raw if pending_raw is not None else read_serial_chunk(ser)
                pending_raw = None
                if chunk and record_chunk(parser, chunk, datetime.now()):
                    last_activity = time.monotonic()
                if (reset_after_no_nmea_sec > 0 and time.monotonic() - last_activity
                        >= reset_after_no_nmea_sec):
                    kind = "NMEA sentence" if nmea_logging else "serial bytes"
                    print(f"no valid {kind} within the reset interval")
                    gps_reset.pulse()
                    last_activity = time.monotonic()
                    break
        except Exception as exc:
            print(f"serial connection failed (attempt {serial_error}): {exc}")
            serial_error += 1
            if (reset_after_no_nmea_sec > 0 and time.monotonic() - last_activity
                    >= reset_after_no_nmea_sec):
                gps_reset.pulse()
                last_activity = time.monotonic()
        finally:
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass
        time.sleep(max(1.0, reset_reconnect_wait_sec))


def pending_log_files(errors=None, reserve=False) -> list[Path]:
    """Reserve closed days under lock; compress outside it."""
    if errors is None:
        errors = []
    jobs = []
    with storage_lock:
        today = datetime.now().strftime("_%Y-%m-%d")
        result = sorted(path for ext in (".log", ".bin") for path in log_dir.glob("*" + ext)
                        if path.is_file() and refl_relative(path) == Path(path.name)
                        and not path.stem.endswith(today))
        if clock.anchor is not None:
            cutoff = clock.now().date()
            for subdir, suffix in ((nmea_subdir, "A"), (raw_subdir, "bin")):
                paths = list(log_dir.glob("*")) + list((log_dir / subdir).glob("*/*/*"))
                for path in sorted(paths):
                    match = re.fullmatch(r"([a-z0-9]{4})([0-9]{3})0\.([0-9]{2})\." + suffix + r"(\.gz)?", path.name)
                    if not match or not path.is_file():
                        continue
                    relative = refl_relative(path)
                    try:
                        year = int(relative.parent.name)
                        doy = int(match[2])
                        if relative.parts[0] != subdir or relative.parent.parent.name != match[1] or year % 100 != int(match[3]) or not 1 <= doy <= 365 + calendar.isleap(year):
                            continue
                        day = datetime(year, 1, 1).date() + timedelta(days=doy-1)
                    except ValueError:
                        continue
                    if day >= cutoff or path in upload_reserved:
                        continue
                    if match[4] and Path(str(path)[:-3]).exists():
                        continue
                    if len(path.relative_to(log_dir).parts) == 1:
                        old = log_dir / relative
                        if old.exists() or Path(str(old)+".gz").exists() or (path.suffix == ".gz" and Path(str(old)[:-3]).exists()):
                            errors.append(path)
                            print(f"FTP preparation conflict: flat and hierarchical copies of {path.name}; preserving both")
                            continue
                    else:
                        flat = log_dir / path.name.removesuffix(".gz")
                        if flat.exists() or Path(str(flat)+".gz").exists():
                            errors.append(path)
                            continue
                    sealed_paths.add(path)
                    # Also seal the flat name if an older hierarchical day is queued.
                    sealed_paths.add(log_dir / path.name.removesuffix(".gz"))
                    jobs.append((path, not match[4] and compression == "gzip"))
        result = [p for p in result if p not in upload_reserved]
        upload_reserved.update(result)
        for path, compress in jobs:
            upload_reserved.add(path)
            if compress:
                upload_reserved.update((Path(str(path)+".gz"), Path(str(path)+".gz.partial")))
    for path, compress in jobs:
        try:
            output = compress_file(path) if compress else path
            result.append(output)
        except Exception as exc:
            errors.append(path)
            print(f"FTP preparation failed for {path}: {exc}")
        finally:
            with storage_lock:
                for candidate in (path, Path(str(path)+".gz"), Path(str(path)+".gz.partial")):
                    if not reserve or candidate not in result:
                        upload_reserved.discard(candidate)
    if not reserve:
        with storage_lock:
            upload_reserved.difference_update(result)
    return result


def ensure_remote_directory(ftp: ftplib.FTP, remote_dir: str) -> None:
    """Enter the configured FTP path, creating only missing components."""
    path = PurePosixPath("/" + remote_dir.strip("/"))
    ftp.cwd("/")
    for part in path.parts[1:]:
        try:
            ftp.cwd(part)
        except ftplib.error_perm as exc:
            if not str(exc).startswith("550"):
                raise
            ftp.mkd(part)
            ftp.cwd(part)


def remote_size(ftp: ftplib.FTP, name: str):
    """Return remote size, or None if SIZE is unsupported or the file is absent."""
    try:
        return ftp.size(name)
    except ftplib.error_perm as exc:
        if str(exc)[:3] in ("500", "502", "550"):
            return None
        raise


def archive_uploaded(path: Path) -> None:
    with storage_lock:
        _archive_uploaded(path)

def _archive_uploaded(path: Path) -> None:
    archive_dir = log_dir / "Uploaded"
    archive_dir.mkdir(mode=0o755, exist_ok=True)
    destination = archive_dir / refl_relative(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if destination.stat().st_size == path.stat().st_size:
            path.unlink()
            return
        raise RuntimeError(f"local archive conflict: {destination}")
    shutil.move(str(path), str(destination))


def upload_one_file(ftp: ftplib.FTP, path: Path) -> None:
    """Upload through a temporary name, verify size, then publish."""
    local_size = path.stat().st_size
    existing_size = remote_size(ftp, path.name)
    if existing_size is not None:
        if existing_size == local_size:
            print(f"remote file already matches; archiving local file: {path.name}")
            archive_uploaded(path)
            return
        raise RuntimeError(
            f"remote file has a different size: {path.name} "
            f"(local {local_size}, remote {existing_size})"
        )
    temporary_name = f".{path.name}.partial"
    # Open locally before issuing STOR. A local read error during STOR can
    # desynchronize the control channel, so abort the session in that case.
    with path.open("rb") as file:
        try:
            ftp.delete(temporary_name)
        except ftplib.error_perm as exc:
            if not str(exc).startswith("550"):
                raise
        print(f"uploading {path.name}...")
        try:
            ftp.storbinary(f"STOR {temporary_name}", file)
        except (ftplib.error_perm, ftplib.error_temp) as exc:
            if str(exc)[:3] in ("450", "550", "551", "552", "553"):
                raise
            raise FTPConnectionLost(f"STOR interrupted: {exc}") from exc
        except Exception as exc:
            raise FTPConnectionLost(f"STOR interrupted: {exc}") from exc
    uploaded_size = remote_size(ftp, temporary_name)
    if uploaded_size != local_size:
        raise RuntimeError(
            f"FTP size verification failed for {path.name}: "
            f"local {local_size}, remote {uploaded_size}"
        )
    ftp.rename(temporary_name, path.name)
    archive_uploaded(path)
    print(f"upload completed: {path.name}")


class FTPConnectionLost(Exception):
    """The control channel may no longer be safe to reuse."""


def ftp_uploader() -> bool:
    """One connection per scan; isolate file failures, defer all retries."""
    errors = []
    files = pending_log_files(errors, reserve=True)
    if not files:
        print(f"FTP: nothing to upload; preparation failures={len(errors)}")
        return not errors
    ftp = None
    succeeded = failed = attempted = 0
    try:
        ftp = ftplib.FTP()
        ftp.connect(ftp_host, port=ftp_port, timeout=20)
        ftp.login(ftp_user, ftp_password)
        ftp.voidcmd("TYPE I")
        for path in files:
            attempted += 1
            try:
                relative = refl_relative(path)
                root = ftp_remote_dir if len(relative.parts) == 1 else refl_remote_dir
                ensure_remote_directory(ftp, str(PurePosixPath(root) / relative.parent.as_posix()))
                upload_one_file(ftp, path)
                succeeded += 1
            except (ftplib.error_perm, ftplib.error_temp) as exc:
                failed += 1
                if str(exc)[:3] not in ("450", "550", "551", "552", "553"):
                    raise
                print(f"FTP file failed; deferred {path}: {exc}")
            except (FileNotFoundError, PermissionError, RuntimeError) as exc:
                failed += 1
                print(f"FTP file failed; deferred {path}: {exc}")
        return not (errors or failed)
    except Exception as exc:
        print(f"FTP session stopped; will retry later: {exc}")
        return False
    finally:
        with storage_lock:
            upload_reserved.difference_update(files)
        if ftp is not None:
            # Close locally; do not issue more FTP commands on a broken session.
            try:
                ftp.close()
            except Exception:
                pass
        print(f"FTP summary: uploaded={succeeded}, file_failures={failed}, "
              f"preparation_failures={len(errors)}, deferred={len(files)-succeeded-failed}")


ftp_retry_needed = threading.Event()


def run_scheduled_upload() -> None:
    """Catch every FTP error so the uploader thread cannot silently die."""
    try:
        if ftp_uploader():
            ftp_retry_needed.clear()
        else:
            ftp_retry_needed.set()
    except Exception as exc:
        print(f"unexpected FTP error; will retry later: {exc}")
        ftp_retry_needed.set()


def retry_upload_if_needed() -> None:
    if ftp_retry_needed.is_set():
        run_scheduled_upload()


class UploadSchedule:
    """Daily gate in the selected clock; periodic scans use monotonic time."""
    def __init__(self, daily_at, interval_minutes):
        self.hour, self.minute = map(int, daily_at.split(":"))
        self.interval = interval_minutes * 60
        self.last_day = None
        self.last_tick = None

    def due(self, now, tick):
        if now is None or (now.hour, now.minute) < (self.hour, self.minute):
            return False
        return self.last_tick is None or tick - self.last_tick >= self.interval

    def mark(self, now, tick):
        self.last_day = now.date()
        self.last_tick = tick


def uploader_scheduler() -> None:
    if file_format == "legacy":
        # Preserve the legacy local-time schedule and startup catch-up.
        last_attempt = None
        def legacy_attempt():
            nonlocal last_attempt
            tick = time.monotonic()
            if last_attempt is not None and tick - last_attempt < upload_retry_minutes * 60:
                ftp_retry_needed.set()
                return
            run_scheduled_upload()
            last_attempt = time.monotonic()
        def legacy_retry():
            if ftp_retry_needed.is_set():
                legacy_attempt()
        legacy_attempt()
        schedule.every().day.at(upload_time).do(legacy_attempt)
        schedule.every(upload_retry_minutes).minutes.do(legacy_retry)
        while True:
            try:
                schedule.run_pending()
            except Exception as exc:
                print(f"upload scheduler error; continuing: {exc}")
            time.sleep(1)
    planner = UploadSchedule(upload_time, upload_retry_minutes)
    while True:
        try:
            with storage_lock:
                now = clock.now()
            tick = time.monotonic()
            if planner.due(now, tick):
                run_scheduled_upload()
                planner.mark(now, time.monotonic())
        except Exception as exc:
            print(f"upload scheduler error; continuing: {exc}")
        time.sleep(1)


def retention_kind(path):
    """Recognize only logger-owned file layouts, never arbitrary user files."""
    parts = path.relative_to(log_dir).parts
    if re.fullmatch(r"\.retention-[0-9a-f]{32}-[au]", path.name):
        return path.name.endswith("-a")
    archived = parts[0] == "Uploaded"
    if archived:
        parts = parts[1:]
    if not archived and len(parts) == 1 and re.fullmatch(r"[a-z0-9]{4}[0-9]{3}0\.[0-9]{2}\.(A|bin)(?:\.gz|\.late|\.gz\.partial)?", parts[0]):
        return False
    if len(parts) == 1 and re.fullmatch(r".+_[0-9]{4}-[0-9]{2}-[0-9]{2}\.(log|bin)", parts[0]):
        return archived
    if (len(parts) == 4 and parts[0] in (nmea_subdir, raw_subdir)
            and re.fullmatch(r"[a-z0-9]{4}", parts[1])
            and re.fullmatch(r"[0-9]{4}", parts[2])):
        suffix = "A" if parts[0] == nmea_subdir else "bin"
        if re.fullmatch(parts[1] + r"[0-9]{3}0\." + parts[2][-2:] + r"\." + suffix + r"(?:\.gz|\.late|\.gz\.partial)?", parts[3]):
            return archived
    if (not archived and len(parts) == 3 and parts[0] == "pending"
            and re.fullmatch(r"[a-z0-9]{4}", parts[1])
            and re.fullmatch(r"[0-9a-f]{32}\.(journal|recovery)", parts[2])):
        return False
    return None


def retention_protected():
    """Called under storage_lock; snapshot current writer and uploader paths."""
    protected = set(upload_reserved)
    if clock.spool is not None:
        protected.add(clock.spool)
    if file_format in ("legacy", "both"):
        now = datetime.now()
        protected.update((current_log_path(now), current_raw_path(now)))
    if file_format != "legacy" and clock.anchor is not None:
        for raw in (False, True):
            path = refl_path(clock.now(), raw)
            for active in (path, log_dir / refl_relative(path)):
                protected.update((active, Path(str(active) + ".late"), Path(str(active) + ".gz")))
    return protected


def enforce_storage_limits():
    """Scan outside the writer lock; atomically detach each eligible file."""
    log_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    candidates = []
    for root, dirs, names in os.walk(log_dir, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(root)/d).is_symlink()]
        for name in names:
            path = Path(root)/name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            total += stat.st_size
            kind = retention_kind(path)
            if kind is not None and (kind or delete_unuploaded_on_full):
                candidates.append((not kind, stat.st_mtime_ns, str(path), path, stat))
    limit = max_storage_mb * 1024**2
    reserve = min_free_space_mb * 1024**2
    def reasons():
        return [reason for condition, reason in ((total > limit, "log capacity"), (shutil.disk_usage(log_dir).free < reserve, "low free space")) if condition]
    for unuploaded, _, _, path, stat in sorted(candidates):
        why = reasons()
        if not why:
            break
        # Rename under lock so a writer cannot reopen the same inode before unlink.
        # A crash leaves a recognizable tombstone for the next retention pass.
        tomb = path.with_name(".retention-" + uuid.uuid4().hex + ("-u" if unuploaded else "-a"))
        try:
            with storage_lock:
                if path in retention_protected() or path.is_symlink():
                    continue
                current = path.stat()
                if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns):
                    continue
                path.rename(tomb)
            tomb.unlink()
            total -= stat.st_size
            print(f"retention deleted {path} ({stat.st_size} bytes; {'UNUPLOADED DATA LOSS' if unuploaded else 'uploaded'}; {', '.join(why)})", flush=True)
        except OSError as exc:
            print(f"retention deletion failed: {path}: {exc}", flush=True)
    if reasons():
        print(f"retention warning: limits unmet; no eligible files remain ({total} bytes)", flush=True)


def retention_worker():
    while True:
        try:
            enforce_storage_limits()
        except Exception as exc:
            print(f"retention error; continuing: {exc}", flush=True)
        time.sleep(300)


def main() -> None:
    logger_thread = threading.Thread(target=GNSSlogger, name="gnss-logger")
    uploader_thread = threading.Thread(target=uploader_scheduler, name="ftp-uploader", daemon=True)
    threading.Thread(target=retention_worker, name="storage-retention", daemon=True).start()
    logger_thread.start()
    uploader_thread.start()
    logger_thread.join()


if __name__ == "__main__":
    main()
