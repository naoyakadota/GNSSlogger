# GPS Logger 2.3.1

English | [日本語](README.ja.md)

A small Raspberry Pi service that records `$`-prefixed NMEA sentences from a
USB GNSS receiver into daily text files, optionally records the original serial
bytes, and uploads completed files to an FTP server.

Original author and maintainer: **Naoya Kadota** — https://nkadota.com

## 1. Main features

- daily NMEA (`.log`) and optional raw serial (`.bin`) files per device/site;
- automatic USB serial-port and baud-rate detection;
- optional text startup commands for receivers that do not output NMEA until
  commanded;
- automatic serial reconnection;
- optional best-effort GNSS reset through BCM GPIO17;
- daily FTP upload with hourly retry after failure;
- FTP path validation during installation;
- automatic startup and restart through systemd;
- device settings and FTP credentials stored outside the Git repository.

The logger extracts complete printable ASCII `$`-prefixed NMEA lines from
NMEA/RTCM3/UBX streams. RTCM3 CRC and UBX checksums are checked for frame
identification; NMEA checksum validation is not required.

## 2. Supported environment

The target is the current Raspberry Pi OS based on Debian 13 (Trixie):

- Raspberry Pi OS Lite or Desktop;
- 32-bit or 64-bit;
- a Raspberry Pi with network access during installation;
- a USB serial GNSS receiver (NMEA, RTCM3, UBX, or raw bytes with fixed port and baud).

The installer creates a dedicated Python virtual environment. It does not use
`sudo pip` to modify the system Python installation.

Official Raspberry Pi OS downloads:
https://www.raspberrypi.com/software/operating-systems/

## 3. Hardware

### Required

- Raspberry Pi;
- USB-connected GNSS receiver;
- local storage and power;
- network access when FTP upload is required.

### Optional GPIO reset

Some deployments connect **BCM GPIO17** (physical header pin 11) to the
receiver's active-low `RESET_N` input. The Raspberry Pi and receiver must share
ground.

If no `$`-prefixed sentence is observed for 300 seconds, the logger drives
GPIO17 Low for 200 ms, then returns it High and reconnects serial. The operation
is best-effort: missing wiring, unavailable GPIO, or a reset error is logged but
does not stop the program.

If GPIO17 is used by another circuit, set `enabled = false` in the `[reset]`
section of `config.ini` before operating the logger.

The u-blox ZED-F9P integration manual specifies active-low RESET_N and a minimum
100 ms Low pulse; this package uses 200 ms:
https://content.u-blox.com/sites/default/files/ZED-F9P_IntegrationManual_UBX-18010802.pdf

No external hardware watchdog HAT is required by version 2.3.0.

## 4. Installation from GitHub


```bash
sudo apt update
sudo apt install -y git python3-venv python3-lgpio
git clone https://github.com/naoyakadota/GNSSlogger
cd GNSSlogger
sudo ./setup.sh
```

`python3-lgpio` supplies the GPIO backend used by gpiozero on current
Raspberry Pi models. The installer exposes that system package to its dedicated
virtual environment.

The installer asks for device name, FTP credentials, storage format (1 legacy, 2 gnssrefl, 3 both), station ID only for modes 2/3, NMEA/raw logging, applicable FTP destinations, and local data directory. Legacy destination is the complete path; hierarchical destination is the base under which nmea/ and raw/ are created. No device name is appended. Existing installations retain storage settings and FTP paths. Advanced defaults are written to config.ini.

### FTP preflight

Before enabling the service, the installer:

1. connects and logs in;
2. enters each existing component of the remote path;
3. creates only missing components;
4. asks for confirmation if the final device/site folder already exists;
5. uploads a small randomized test file;
6. checks its remote size;
7. deletes the test file.

An existing parent directory does not require create permission. If a missing
directory cannot be created, or upload/size/delete validation fails, the
installer stops before enabling the service.

When the final directory already exists, a prompt similar to this appears:

```text
Remote directory already exists: /Naoya_FieldSensors/GPS/ELORA1
Existing .log files: 127; other entries: 2
Use this existing directory for this device? [y/N]:
```

The default is No to reduce the risk of mixing two devices into one folder.

## 5. Installed files and generated files

The files are separated by purpose so an update does not overwrite settings or
observations:

```text
Git clone (source)       ~/GNSSlogger/
Installed program       /opt/gps-logger/GPSlogger.py
Python environment      /opt/gps-logger/.venv/
Private configuration   /etc/gps-logger/config.ini
Startup commands        /etc/gps-logger/startup_commands.txt
systemd unit            /etc/systemd/system/gps-logger.service
Generated GNSS logs     ~/GPS_data/<device-name>/
```

There are no symlinks. The exact local data path is printed at the end of
installation.

Generated files look like:

```text
/home/pi/GPS_data/ELORA1/
├── elora1_2026-09-26.log        # current day; still being written
├── elora1_2026-09-26.bin        # optional raw serial stream
└── Uploaded/
    └── elora1_2026-09-25.log    # uploaded and locally archived
```

Current-day files are never uploaded. Files from completed dates move to
`Uploaded/` only after successful remote verification.

## 6. Confirm that files are being generated

The installer prints commands containing the actual selected path. They can
also be run manually:

```bash
ls -lh /home/pi/GPS_data/ELORA1/
tail -f /home/pi/GPS_data/ELORA1/elora1_$(date +%F).log
systemctl status gps-logger.service
journalctl -u gps-logger.service -f
```

Expected signs of normal operation:

- `systemctl status` shows `active (running)`;
- the file for today's date exists;
- `tail -f` prints new `$...` sentences;
- file size increases while the receiver is active.

Press `Ctrl+C` to exit `tail` or `journalctl -f`; this does not stop the
service.

## 7. Configuration

Edit the configuration as root:

```bash
sudo nano /etc/gps-logger/config.ini
```

Save in nano with `Ctrl+O`, Enter, then exit with `Ctrl+X`. Apply changes:

```bash
sudo systemctl restart gps-logger.service
```

The file is owned by root with mode `0600`. Root can read and edit it, while
other users cannot read the FTP password.

### Important settings

```ini
[device]
name = ELORA1

[ftp]
host = ftp.example.org
port = 21
user = gps-logger
password = local-secret
legacy_remote_dir = /Naoya_FieldSensors/GPS/XXXX1

[serial]
port = auto
baud = auto
auto_baud_candidates = 115200,9600,38400,57600,230400,460800
auto_probe_sec = 3.0
read_timeout_sec = 1.0
startup_commands_file = /etc/gps-logger/startup_commands.txt
startup_command_delay_sec = 0.2
startup_command_terminator = CRLF

[reset]
enabled = true
gpio_bcm = 17
after_no_valid_nmea_sec = 300
pulse_sec = 0.2
reconnect_wait_sec = 5

[upload]
daily_at = 00:10
retry_interval_minutes = 60

[storage]
log_dir = /home/pi/GPS_data/ELORA1
nmea_logging = true
raw_logging = false
```

Do not copy a real password into Git, README files, screenshots, or issue
reports.

## 8. Serial-port and baud detection

At installation, `/dev/serial/by-id/` is preferred because its names are more
stable than `/dev/ttyACM0`. One detected device is selected automatically. If
multiple devices exist, the installer asks which one is the GNSS receiver. If
none is connected, `port = auto` is saved.

At runtime, `port = auto` checks:

1. `/dev/serial/by-id/*`;
2. USB serial devices reported by pySerial under `/dev/ttyACM*` and
   `/dev/ttyUSB*`.

For `baud = auto`, each configured baud is tried until a complete NMEA line
or (if raw logging is enabled) a checksum-valid RTCM3/UBX frame is received. A known configuration may instead use a fixed path and/or fixed
integer baud.

## 9. Startup serial commands

Edit the optional command file:

```bash
sudo nano /etc/gps-logger/startup_commands.txt
sudo systemctl restart gps-logger.service
```

Rules:

- one text serial message per line;
- blank lines are ignored;
- lines beginning with `#` are comments;
- CRLF is appended by default;
- commands are sent after every serial connection or reconnection;
- a 0.2-second delay is used between commands.

Leave the file with comments only if the receiver outputs NMEA automatically.
This file supports UTF-8/ASCII text commands, not binary command packets.

### 9.1. Parallel NMEA and raw observation logging (v2.3.0)

Edit `/etc/gps-logger/config.ini` and restart the service:

```ini
[storage]
log_dir = /home/pi/GPS_data/ELORA1
nmea_logging = true
raw_logging = true
```

Keep the existing `log_dir`. Missing keys default to `true` / `false` respectively.
Either output can be disabled, but not both. `.log` remains NMEA-only; `.bin`
contains **all received serial bytes**, including NMEA, RTCM, UBX, command
responses and unrecognized bytes. It is neither a RINEX file nor an RTCM-only
file. Both formats are rotated by host local date and uploaded independently.

Configure receiver output locally using the optional startup command file. Raw data can be decoded using appropriate decoders (e.g. RTKLIB).

The existing `after_no_valid_nmea_sec` timeout watches NMEA when NMEA logging
is enabled, and watches received bytes in raw-only mode. Auto detection in raw
mode recognizes valid RTCM3 or UBX frames (or NMEA); for other binary formats,
set both port and baud explicitly. Only RTCM3 and UBX framing are recognized
for NMEA separation; raw capture itself does not depend on the parser.

## 10. FTP upload behavior

- Daily attempt: configured `daily_at` (default 00:10), local time in legacy mode and GNSS UTC in gnssrefl/both modes.
- Legacy startup attempts previous-day logs immediately. In gnssrefl/both, wait for valid RMC and the configured daily time; if already past that time, scan immediately.
- In gnssrefl/both, rescan after `retry_interval_minutes` (default 60) using monotonic time, even after success or an empty scan, while the daily time gate is open. Legacy retries after failure.
- Current-day file: never uploaded.
- Upload name: hidden `.partial` file first.
- Verification: local and remote byte sizes must match.
- Publication: verified partial file is renamed to the final `.log` or `.bin` name.
- Local archive: moved into `Uploaded/` only after verification.

If the final remote file already exists with the same size, it is treated as a
completed prior upload and the local file is archived. A different size is a
conflict: the local file is retained and the error is logged.

FTP failures do not stop GNSS logging or terminate the upload scheduler.

## 11. Service operation

```bash
sudo systemctl start gps-logger.service
sudo systemctl stop gps-logger.service
sudo systemctl restart gps-logger.service
systemctl status gps-logger.service
journalctl -u gps-logger.service -f
```

The service runs as root to access the root-only configuration and optional
GPIO. It uses `Restart=always` and waits 10 seconds before restarting after an
exit.

## 12. Updating

From the original clone directory:

```bash
cd ~/GNSSlogger
git pull
sudo ./setup.sh
```

Existing values are offered again or retained. The startup command file is not
overwritten. The FTP preflight runs again, including confirmation of the
existing final directory.

## 13. Migration from version 2.1.0

Automatic detection or removal of old service units is intentionally not
implemented. Before installing 2.3.0, list likely units and manually disable
the old one:

```bash
systemctl list-unit-files | grep -i gps
sudo systemctl disable --now <old-service-name>
```

Do not run the old and new logger services simultaneously. They may compete
for the same serial port and write duplicate files.

The installer does not delete or move old logs automatically. Enter the old
data directory during setup if that location should continue to be used, or
move the files manually after stopping the old service.

## 14. Troubleshooting

### Service repeatedly restarts

```bash
systemctl status gps-logger.service
journalctl -u gps-logger.service -n 100 --no-pager
```

Check configuration syntax and file paths first.

### No serial device is found

```bash
ls -l /dev/serial/by-id/ 2>/dev/null
ls -l /dev/ttyACM* /dev/ttyUSB* 2>/dev/null
```

Reconnect USB, check receiver power, and review the journal. If necessary, set
`port` to the correct `/dev/serial/by-id/...` path.

### Serial connects but no log appears

- confirm that the receiver emits text NMEA lines beginning with `$`;
- check baud detection messages in the journal;
- add required text commands to `startup_commands.txt`;
- verify that binary-only output is not being used.

### Repeated GPIO warnings

An unwired reset pin is not fatal. If BCM17 belongs to another circuit, set
`enabled = false` under `[reset]` and restart the service.

### FTP fails

Review the journal for login, path, permission, size-check, or filename-conflict
errors. Confirm that the complete `legacy_remote_dir` is correct. The logger retains
unverified local files and retries hourly.ss

## 15. Security 

- FTP transmits credentials and data without encryption. Use only on an
  appropriate trusted/network-controlled deployment. SFTP is not implemented.
- `config.ini` contains the recoverable FTP password and must remain mode
  `0600`.
- The service runs as root.

## 16. Others

### 2.3.1: gnssrefl-compatible storage

Edit `/etc/gps-logger/config.ini` (stop the service first). Existing installations default to `legacy`; `both` writes both layouts. Set `[device] site_id = ex01`, `[storage] file_format = gnssrefl`, `nmea_logging = true`, `raw_logging = true`, `compression = gzip`, `compression_level = 6`, `nmea_subdir = nmea`, `raw_subdir = raw`, and `[ftp] gnssrefl_remote_dir = /REFL_CODE` (the shared root, not the station directory). Restart the service. The legacy FTP root remains `legacy_remote_dir`. Setup preserves these settings on upgrades.

Files: `nmea/ex01/2026/ex013510.26.A.gz` and `raw/ex01/2026/ex013510.26.bin.gz`. The raw tree is a logger extension, not a gnssrefl input. Active files are uncompressed; closed days are compressed before upload. Legacy files retain their original format and local-date naming. Hierarchical uploads retain relative paths in the server and local Uploaded archive. `compression = none` disables compression for hierarchical files. In hierarchical modes the upload schedule is UTC.

UTC is established and updated by every checksum-valid RMC (A or V) with a valid date/time and year >= minimum_year. Hierarchical files become eligible at UTC midnight; the configured daily upload time controls when scanning begins. Incorrect but plausible RMC dates can still misclassify data. Before confirmation, a per-process binary journal under pending/site stores monotonic timestamps and raw/NMEA chunks; it is not uploaded. After confirmation, chunks are assigned by extrapolated UTC and replayed. Abandoned .journal and interrupted .recovery files are retained for manual recovery, never automatically replayed. Journal records use big-endian double monotonic seconds, two unsigned 32-bit lengths, then raw and NMEA bytes. Day boundaries are chunk-granular, not frame-granular. Pending storage can grow without limit if UTC never confirms. Legacy mode retains host dates; hierarchical uploads require an anchor even after switching to legacy. Late data is retained in .late files.

For gnssrefl set REFL_CODE to the shared root and run `nmea2snr ex01 2026 351`. For raw conversion use `gzip -dk ex013510.26.bin.gz` then `convbin -r rtcm3 ex013510.26.bin` (or `-r ubx` for UBX). Raw is the exact mixed serial stream, not a pure RTCM file; use a protocol extractor if your decoder cannot skip other bytes. Direct gzip input and actual gnssrefl/RTKLIB execution have not been tested here.

### Automatic storage retention

At startup and every five minutes, the logger checks total regular-file size under `log_dir` and free space on its filesystem. Defaults: `max_storage_mb = 10240` (10 GiB), `min_free_space_mb = 2048` (2 GiB), `delete_unuploaded_on_full = true` in `[storage]`. Uploaded logs are deleted oldest modification time first, then inactive unuploaded logs (including abandoned journals and late files). Active daily logs, the current journal, and reserved FTP files are protected; compression and replay share the storage lock. Unrecognized files count toward capacity but are never deleted. Deletions and unmet limits are logged. Set `delete_unuploaded_on_full = false` to prevent deletion of unuploaded data. Limits are best effort, not a guarantee against disk exhaustion; checks can wait for compression/replay, and active files alone can exceed limits. Applies to all storage modes.


See [CHANGELOG.md](CHANGELOG.md) for release history.
