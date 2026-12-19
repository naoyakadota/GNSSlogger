## 2.3.3

- Flat active and queued gnssrefl files; canonical hierarchical FTP and Uploaded paths.
- Reserve closed files and compress outside storage lock.
- Retention scans and unlinks outside the shared lock; revalidate and atomically detach candidates under lock.
- Preserve older hierarchical queues and active files; retain ambiguous duplicates.

# Changelog
## 2.3.2

- Isolate per-file compression and FTP failures; keep failed files for later scans.
- One FTP connection per scan, no immediate reconnect or retry; stop on unsafe control-channel errors.
- Enforce monotonic minimum retry interval across daily boundaries.
- Enable unbuffered systemd logs and session summaries.
- Preserve configuration aliases and storage formats.

## 2.3.1

- Added format-aware interactive installation and FTP destination checks; preserve existing storage settings and paths.

- Added optional hierarchical GNSS UTC storage, four-character site IDs, gzip and hierarchical FTP archives.
- Added persistent pre-anchor journals, monotonic UTC backdating and per-RMC updates without host clock fallback.
- Preserved legacy defaults and configurable initialization.
- Removed fixed ten-minute UTC cutoff; hierarchical upload scheduling follows configured daily_at and monotonic periodic rescans.


## 2.3.0 - 2026-12-16

- Added optional lossless-as-received raw serial logging (`.bin`) alongside NMEA (`.log`).
- Added configurable `[storage] nmea_logging` and `raw_logging` with legacy-compatible defaults.
- Replaced line-based serial reads with incremental NMEA/RTCM3/UBX framing; validates binary checksums and preserves successful probe bytes.
- Added binary-aware auto detection and byte-activity watchdog for raw-only mode.
- Upload and archive both daily formats, excluding current-day files.
- Installer preserves logging options on update and restarts the installed service to activate changes.

## 2.2.0 - 2026-09-26

- Made `port = auto` the default for new installations so replacement GNSS
  receivers are rediscovered at startup and after disconnects.
- Ignore non-`$` binary receiver output before UTF-8 decoding, avoiding warning
  spam from mixed RTCM/UBX and NMEA streams.
- Made rather radical changes to the codebase. The aim of this update is to increase usability and simplifying system setup by adding further automations to the setup/config processes. 
- The pakcage now have setup.sh to help you set up the system with help of command-line interface(CLI). The code will be uploaded to GitHub so installation and future software updates can be done through `git clone https://github.com/naoyakadota/GNSSlogger`.
- Moved device, serial, storage, reset, and FTP settings into `/etc/gps-logger/config.ini`.
- Fixed the installed program path is now at `/opt/gps-logger/GPSlogger.py`.
- Changed the default observed GPS NMEA data location to the installing user's
  `/home/<user>/GPS_data/<device>/` directory.
- Added USB serial discovery using stable `/dev/serial/by-id/` paths first,
  with pySerial `ttyACM`/`ttyUSB` fallback and multi-device selection during
  installation.
- Added automatic baud probing based on a `$`-prefixed NMEA sentence while
  retaining fixed port and fixed baud configuration.
- Added optional `/etc/gps-logger/startup_commands.txt`: one text command per
  line, comments and blank lines ignored, CRLF terminator by default, sent on
  every startup.
- Added optional, non-fatal ZED-F9P RESET_N recovery on BCM GPIO17 after a
  configurable interval without a `$`-prefixed NMEA sentence. The default is
  300 seconds and a 200 ms Low pulse.
- Made the installer expose Raspberry Pi OS system packages inside the virtual
  environment so gpiozero can use the `python3-lgpio` backend, this "should" also make the code deployable to Pi5s.
- Added a per-device FTP path prompt and installation preflight that traverses
  or recursively creates path components, confirms an existing final folder,
  and proves upload, remote-size check, and delete permissions.
- Simplified the FTP prompt to request only the parent directory. The installer
  appends the validated device/site name and stores the resulting complete
  per-device path in `config.ini`; updates migrate earlier complete paths
  without appending the device name twice.
- Changed the default daily upload time to 00:10 and added hourly retries after
  failure, including an immediate attempt for pending logs at service startup.
- Made FTP errors non-fatal to both GNSS logging and the uploader scheduler.
- Added `.partial` upload scheme for ongoing upload, byte-size verification, final rename, and
  name conflict handling before moving local files into `Uploaded/`.
- Added [English](README.md) and [Japanese](README.ja.md) documentations; Release history will be in
  this separate changelog.md.

## 2.1.0

- Restored the FTP uploader. No Google Drive anymore!

## 2.0.0

- Simplified the program for data acquisition in an offline environment.

## 1.3.1

- Added `Pic_logger` and GNSS device reconnection support.

## 1.2.1

- Added multi-day upload support.

## 1.2.0

- Added concurrent logger and uploader operation.

## 1.1.0

- Initial GPS logger release.

### v2.3.1 — Storage retention update

- Add five-minute capacity checks with 10 GiB log limit and 2 GiB free-space reserve.
- Delete uploaded logs first, then inactive unuploaded logs by default; protect active and FTP-reserved files.
- Preserve retention settings on installer upgrades.

- Clarify FTP configuration keys: `legacy_remote_dir` and `gnssrefl_remote_dir`; old keys remain accepted as fallbacks.
