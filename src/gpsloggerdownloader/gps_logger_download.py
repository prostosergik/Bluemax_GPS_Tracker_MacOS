#!/usr/bin/env python3
"""
gps_logger_download.py
=======================

Downloads recorded tracks from a MediaTek-chipset ("MTK") USB/serial GPS
data logger (this particular unit identifies itself over the wire as a
Transystem / Qstarz "TSI_747A+", firmware AXN_1.30-B_1.3_C01) and writes
them out as GPX / CSV track files.

The command sequence and checksums used below were reverse engineered
from a Portmon capture of the vendor's own Windows tool talking to the
logger (handshake -> parameter queries -> raw flash dump), so this
script "speaks" the same protocol:

    $PTSI000,TSI*4C                     -> wake / hello
    $PTSI002,2*32 / $PTSI011,1*33       -> vendor init
    $PMTK182,2,<n>*CS                   -> "get parameter n" queries
       (2=log format, 8=flash bytes used, etc.)
    $PMTK605*31                         -> firmware/model query
    $PMTK182,7,<addr_hex>,<len_hex>*CS  -> read <len> bytes of flash
                                            starting at <addr>
    Device replies with one or more:
       $PMTK182,8,<addr_hex>,<hex bytes>*CS
    frames covering the requested range, followed by:
       $PMTK001,182,7,3*CS              -> "command OK" ack

The flash contents are the MTK binary log format: a stream of fixed
size fix records whose layout is described by a bitmask ("LOG_FORMAT")
that the logger itself reports. Verified against a real dump from this
exact device (checked field-by-field against the vendor app's own KML
export): each record is the LOG_FORMAT-described fields immediately
followed by a 2-byte trailer -- a fixed 0x2A marker byte, then an
XOR-8 checksum of the record's data bytes. That checksum makes it
possible to reliably find record boundaries by scanning forward
byte-by-byte and re-synchronizing on the next byte offset whose
trailer checksum matches, which is what this script does -- so it
transparently skips over the header sector at the start of flash and
whatever else the logger has interspersed (the device also seems to
keep some kind of internal change-log area that doesn't look like
fix records at all; it's simply skipped the same way). Individual
recording sessions/tracks are then told apart from each other purely
by elapsed time between consecutive fixes (--gap-minutes, default 60),
which reproduced the vendor app's own track boundaries almost exactly
on the sample dump used to build this.

USAGE
-----
Normal case -- the logger shows up as a serial port:
    pip install pyserial
    python3 gps_logger_download.py --list-ports
    python3 gps_logger_download.py --port /dev/cu.usbmodemXXXX

If it *doesn't* show up under /dev/cu.* at all (seen with this exact
MediaTek chip on some macOS versions -- it's a USB CDC-ACM device but
ships without a "union descriptor", which the OS's CDC-ACM class
driver needs in order to auto-bind and create a port), you can talk to
it directly over USB instead, bypassing the serial-port layer:
    pip install pyusb
    brew install libusb          # macOS
    python3 gps_logger_download.py --usb

--usb defaults to MediaTek's vendor/product ID (0e8d:3329, reported as
"GPS Receiver" -- covers the i-Blue 747/747A+, Qstarz BT-Q1000, Holux
M-241 and other loggers built on the same chip). Override with
--vendor-id/--product-id if `usb.core.find()` shows something
different for your unit.

NOTES
-----
UTC timestamps are decoded as standard Unix epoch seconds -- confirmed
correct against the vendor app's own export (matched its coordinates,
elevation and date on the same record). Track boundaries are decided
purely by elapsed time between fixes (--gap-minutes, default 60); a
"fix" record with valid < 2 (i.e. no GPS lock) is dropped by default,
pass --keep-no-fix to keep it. Only parsed track files are written
(default: a single GPX); use --format to also/instead get kml, kmz,
or csv, and --split-tracks to get one file per track.
"""

import argparse
import csv
import datetime
import struct
import sys
import time
import zipfile
from pathlib import Path

# pyserial and pyusb are both optional at import time -- you only need
# whichever one matches how you're talking to the logger (see --port vs
# --usb below). Each is imported lazily inside its transport class so
# that having only one of them installed doesn't break the other path.

DEFAULT_BAUD = 115200
DEFAULT_USB_VENDOR_ID = 0x0E8D   # MediaTek Inc.
DEFAULT_USB_PRODUCT_ID = 0x3329  # "GPS Receiver" (i-Blue 747/747A+, Qstarz BT-Q1000, Holux M-241, ...)
FLASH_CHUNK = 0x10000          # bytes requested per $PMTK182,7 command
LINE_READ_TIMEOUT = 5.0        # seconds to wait for one NMEA-ish line
DOWNLOAD_CHUNK_TIMEOUT = 30.0  # seconds to wait for one flash chunk

RECORD_TRAILER_MARKER = 0x2A   # fixed marker byte appended after every fix record

# Total flash capacity, used only to render the memory-used progress bar.
# The device never reports a percentage or total capacity directly --
# this is inferred from the flash chip's JEDEC ID (queried via
# PMTK182,2,9,9F -- 0x9F is literally the standard JEDEC "Read ID" SPI
# flash opcode, not a logger-specific command). The response "1C31161C"
# decodes as manufacturer 0x1C (EON Semiconductor), capacity code 0x16,
# which for EON's EN25 family denotes 32 Mbit (4 MiB). This matches
# published specs for later i-Blue 747-family units ("32 Mbit / 4 MiB
# memory") but hasn't been independently confirmed against an actual
# full device, so treat it as a good estimate rather than a verified fact.
FLASH_TOTAL_BYTES_ESTIMATE = 4 * 1024 * 1024


def format_memory_bar(used_bytes: int, total_bytes: int = FLASH_TOTAL_BYTES_ESTIMATE, width: int = 100) -> str:
    pct = 0.0 if total_bytes <= 0 else min(100.0, 100.0 * used_bytes / total_bytes)
    filled = max(0, min(width, round(width * pct / 100)))
    bar = "#" * filled + "." * (width - filled)
    return f"[{bar}] {pct:.0f}% of memory used (estimated capacity)"

# Bit -> (field name, struct fmt char, size in bytes)
# Order matters: fields are packed in ascending bit order in each record.
LOG_FIELDS = [
    (0x00000001, "utc", "I", 4),
    (0x00000002, "valid", "H", 2),
    (0x00000004, "lat", "d", 8),
    (0x00000008, "lon", "d", 8),
    (0x00000010, "height", "f", 4),
    (0x00000020, "speed", "f", 4),
    (0x00000040, "heading", "f", 4),
    (0x00000080, "dsta", "H", 2),
    (0x00000100, "dage", "f", 4),
    (0x00000200, "pdop", "H", 2),
    (0x00000400, "hdop", "H", 2),
    (0x00000800, "vdop", "H", 2),
    (0x00001000, "nsat", "H", 2),
    (0x00020000, "rcr", "H", 2),
    (0x00040000, "millisecond", "H", 2),
    (0x00080000, "distance", "d", 8),
]
# These bits form a variable-length "satellites in view" block appended
# after the fixed fields above; rarely enabled, handled best-effort.
SAT_ELEVATION_BIT = 0x00004000
SAT_AZIMUTH_BIT = 0x00008000
SAT_SNR_BIT = 0x00010000
SAT_ANY_BITS = 0x00002000 | SAT_ELEVATION_BIT | SAT_AZIMUTH_BIT | SAT_SNR_BIT

RCR_BITS = {
    0x0001: "TIME",
    0x0002: "SPEED",
    0x0004: "DISTANCE",
    0x0008: "BUTTON",
}


# --------------------------------------------------------------------------
# NMEA-style sentence helpers
# --------------------------------------------------------------------------

def nmea_checksum(payload: str) -> str:
    """XOR checksum of all characters, two uppercase hex digits."""
    c = 0
    for ch in payload:
        c ^= ord(ch)
    return f"{c:02X}"


def build_sentence(payload: str) -> bytes:
    return f"${payload}*{nmea_checksum(payload)}\r\n".encode("ascii")


class GPSLoggerError(Exception):
    pass


# --------------------------------------------------------------------------
# Transports
#
# Two ways to reach the logger:
#   SerialTransport - talks to a /dev/cu.* (or COM*) port via pyserial.
#     Use this if the logger enumerates as a normal serial/modem device.
#   USBTransport     - talks directly to the USB device via pyusb/libusb,
#     bypassing the OS serial-port layer entirely. Use this if the
#     logger's USB descriptors don't get picked up by any serial driver
#     (common with this MediaTek chip on modern macOS -- it's a CDC-ACM
#     device but ships without a "union descriptor", which the class
#     driver needs to auto-bind. See the interface/endpoint layout
#     below, taken straight from `usb.core.find()` on the real device).
#
# Both expose the same tiny interface the protocol layer needs:
#   .write(bytes)            -- send raw bytes
#   .read_line(timeout=...)  -- return the next \r\n-terminated line, or
#                                None on timeout
#   .close()
# --------------------------------------------------------------------------

class SerialTransport:
    def __init__(self, port: str, baud: int = DEFAULT_BAUD, verbose: bool = False):
        try:
            import serial
        except ImportError:
            sys.exit("This mode needs pyserial. Install it with:\n    pip3 install pyserial")
        self.verbose = verbose
        self.ser = serial.Serial(
            port=port,
            baudrate=baud,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.5,
        )
        # Mirrors the RTS/DTR lines set during the captured init sequence.
        self.ser.rts = True
        self.ser.dtr = False
        self._buf = b""

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def _log(self, *a):
        if self.verbose:
            print(*a, file=sys.stderr)

    def write(self, data: bytes):
        self._log("-->", data.strip())
        self.ser.write(data)
        self.ser.flush()

    def read_line(self, timeout: float = LINE_READ_TIMEOUT):
        """Read raw bytes until the next \\r\\n, or None on timeout."""
        deadline = time.time() + timeout
        while b"\r\n" not in self._buf:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            chunk = self.ser.read(4096)
            if chunk:
                self._buf += chunk
        line, self._buf = self._buf.split(b"\r\n", 1)
        return line


class USBTransport:
    """Talks directly to the logger's USB CDC-ACM interfaces via pyusb,
    without going through any OS serial-port abstraction.

    Layout observed on the real device (0e8d:3329, "GPS Receiver"):
      Interface 0 (CDC Data):          EP 0x81 bulk IN, EP 0x01 bulk OUT
      Interface 1 (CDC Communication): EP 0x82 interrupt IN
    We only need interface 0 for the actual NMEA/PMTK traffic; interface
    1 is used solely to send the standard CDC line-coding / control-line
    requests (baud rate, RTS/DTR), mirroring what Windows did during the
    captured session. The device tunnels raw bytes either way, so these
    are sent best-effort and failures there are not fatal.
    """

    def __init__(self, vendor_id: int = DEFAULT_USB_VENDOR_ID, product_id: int = DEFAULT_USB_PRODUCT_ID,
                 baud: int = DEFAULT_BAUD, data_interface: int = 0, comm_interface: int = 1,
                 ep_out: int = 0x01, ep_in: int = 0x81, verbose: bool = False):
        try:
            import usb.core
            import usb.util
        except ImportError:
            sys.exit(
                "This mode needs pyusb (and libusb). Install with:\n"
                "    pip3 install pyusb\n"
                "    brew install libusb"
            )
        self._usb_core = usb.core
        self._usb_util = usb.util
        self.verbose = verbose
        self.ep_out = ep_out
        self.ep_in = ep_in
        self.data_interface = data_interface
        self.comm_interface = comm_interface
        self._buf = b""

        dev = usb.core.find(idVendor=vendor_id, idProduct=product_id)
        if dev is None:
            raise GPSLoggerError(
                f"USB device {vendor_id:04x}:{product_id:04x} not found. "
                "Is the tracker plugged in and powered on (LOG or NAV mode)?"
            )
        self.dev = dev

        try:
            dev.set_configuration()
        except self._usb_core.USBError as exc:
            self._log(f"set_configuration: {exc} (often harmless if already configured)")

        for iface in (data_interface, comm_interface):
            try:
                usb.util.claim_interface(dev, iface)
            except Exception as exc:
                self._log(f"claim_interface({iface}): {exc}")

        self._configure_line(baud)

    def _log(self, *a):
        if self.verbose:
            print(*a, file=sys.stderr)

    def _configure_line(self, baud: int):
        # CDC-ACM SET_LINE_CODING: 4-byte baud, 1 stop bit, no parity, 8 data bits.
        try:
            line_coding = struct.pack("<LBBB", baud, 0, 0, 8)
            self.dev.ctrl_transfer(0x21, 0x20, 0, self.comm_interface, line_coding)
        except Exception as exc:
            self._log(f"SET_LINE_CODING failed (continuing): {exc}")
        # CDC-ACM SET_CONTROL_LINE_STATE: bit0=DTR, bit1=RTS. Capture showed
        # RTS set and DTR cleared, i.e. wValue = 0b10 = 0x02.
        try:
            self.dev.ctrl_transfer(0x21, 0x22, 0x02, self.comm_interface, None)
        except Exception as exc:
            self._log(f"SET_CONTROL_LINE_STATE failed (continuing): {exc}")

    def close(self):
        try:
            self._usb_util.release_interface(self.dev, self.data_interface)
            self._usb_util.release_interface(self.dev, self.comm_interface)
        except Exception:
            pass
        try:
            self._usb_util.dispose_resources(self.dev)
        except Exception:
            pass

    def write(self, data: bytes):
        self._log("-->", data.strip())
        self.dev.write(self.ep_out, data, timeout=5000)

    def _raw_read(self, size: int = 4096, timeout_ms: int = 500) -> bytes:
        try:
            data = self.dev.read(self.ep_in, size, timeout=timeout_ms)
            return bytes(data)
        except self._usb_core.USBError as exc:
            # libusb reports timeouts as a USBError; treat as "no data yet"
            # rather than a hard failure so the caller's own deadline logic
            # keeps working.
            msg = str(exc).lower()
            if "timeout" in msg or "timed out" in msg:
                return b""
            raise

    def read_line(self, timeout: float = LINE_READ_TIMEOUT):
        deadline = time.time() + timeout
        while b"\r\n" not in self._buf:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            chunk = self._raw_read(size=4096, timeout_ms=max(50, int(remaining * 1000)))
            if chunk:
                self._buf += chunk
        line, self._buf = self._buf.split(b"\r\n", 1)
        return line


# --------------------------------------------------------------------------
# Protocol (transport-agnostic)
# --------------------------------------------------------------------------

class MTKLogger:
    def __init__(self, transport, verbose: bool = False):
        self.transport = transport
        self.verbose = verbose

    def close(self):
        self.transport.close()

    def _log(self, *a):
        if self.verbose:
            print(*a, file=sys.stderr)

    def send(self, payload: str):
        self.transport.write(build_sentence(payload))

    def read_line(self, timeout: float = LINE_READ_TIMEOUT):
        return self.transport.read_line(timeout=timeout)

    def wait_for(self, prefix: bytes, timeout: float = LINE_READ_TIMEOUT, max_lines: int = 500):
        """Read (and discard) lines until one starting with `prefix` shows
        up. Interleaved standard NMEA chatter ($GPGGA etc.) is ignored."""
        deadline = time.time() + timeout
        for _ in range(max_lines):
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            line = self.read_line(timeout=remaining)
            if line is None:
                return None
            self._log("<--", line)
            if line.startswith(prefix):
                return line
        return None

    def query(self, payload: str, response_prefix: bytes, timeout: float = 3.0):
        self.send(payload)
        return self.wait_for(response_prefix, timeout=timeout)

    # -- handshake -------------------------------------------------------

    def init_device(self):
        self.send("PTSI000,TSI")
        self.wait_for(b"$PTSI001", timeout=3.0)
        self.send("PTSI002,2")
        time.sleep(0.05)
        self.send("PTSI011,1")
        time.sleep(0.05)
        # Drain anything left over from the handshake before we start
        # issuing PMTK queries.
        self._buf = b""

    def get_model(self):
        line = self.query("PMTK605", b"$PMTK705,")
        if not line:
            return None
        return line.decode("ascii", "replace")

    def get_param(self, param: int, extra: str = ""):
        """Send $PMTK182,2,<param>[,<extra>] and return the raw hex value
        reported back in the matching $PMTK182,3,<param>,<value> reply."""
        cmd = f"PMTK182,2,{param}" + (f",{extra}" if extra else "")
        prefix = f"$PMTK182,3,{param},".encode("ascii")
        line = self.query(cmd, prefix, timeout=3.0)
        if not line:
            raise GPSLoggerError(f"No response querying parameter {param}")
        text = line.decode("ascii", "replace")
        body = text.split("*")[0]
        value = body.split(",")[3]
        return value

    def get_log_format(self) -> int:
        return int(self.get_param(2), 16)

    def get_flash_used_bytes(self) -> int:
        return int(self.get_param(8), 16)

    OVERFLOW_MODES = {"overwrite": 1, "stop": 2}
    OVERFLOW_MODES_REV = {v: k for k, v in OVERFLOW_MODES.items()}

    def get_log_settings(self) -> dict:
        """Read back the current LOG_TIME/LOG_DISTANCE/LOG_SPEED trigger
        settings (params 3/4/5) and the memory-full behavior (param 6,
        RCD_METHOD), converted to real-world units / a plain string.

        Intervals: on the wire these are plain decimal integers in units
        of 0.1 (deciseconds/decimeters/deci-km/h) -- confirmed against a
        real device: the factory-default LOG_TIME value ("50") only
        lines up with the actually-measured 5-second logging interval
        seen in a real flash dump under a decimal-with-0.1-scale
        reading (a hex reading would imply 8 seconds, which doesn't
        match). This is a different convention from flash addresses/
        lengths elsewhere in this protocol, which genuinely are hex.

        Overflow mode: 1 = "overwrite" (wrap and keep logging once
        memory is full), 2 = "stop" (stop logging once memory is full,
        the factory default) -- confirmed via a real capture showing an
        explicit set to 1 followed by a later session's independent
        startup query reading back 1 (and correspondingly for 2).
        """
        raw_overflow = int(self.get_param(6))
        return {
            "time_seconds": int(self.get_param(3)) / 10.0,
            "distance_meters": int(self.get_param(4)) / 10.0,
            "speed_kph": int(self.get_param(5)) / 10.0,
            "overflow_mode": self.OVERFLOW_MODES_REV.get(raw_overflow, f"unknown({raw_overflow})"),
        }

    # -- change logging trigger settings --------------------------------

    def write_log_settings(self, time_seconds=None, distance_meters=None,
                            speed_kph=None, overflow_mode=None, timeout: float = 10.0) -> bool:
        """Change on-device logging settings: the LOG_TIME / LOG_DISTANCE /
        LOG_SPEED triggers (real-world units: seconds / meters / km/h; 0
        disables that trigger) and/or the memory-full behavior
        (overflow_mode: "overwrite" or "stop").

        Distance, speed, and overflow_mode are all verified against real
        protocol captures of the vendor app doing exactly this (including,
        for overflow_mode, an independent before/after readback across
        two separate device sessions). Time is inferred by symmetry with
        the read side (PMTK182,2,3) and the equivalent set sub-command
        PMTK182,1,3 wasn't directly observed being sent by the vendor
        app, so treat that one as best-effort (confirmed working on real
        hardware since, just not checksum-verified against a capture).

        Values are written to the wire as plain decimal integers, the
        intervals scaled by 10 (0.1 unit resolution) -- see
        get_log_settings() for how that scale/base was confirmed.

        Sequence, taken verbatim from the capture: a vendor "begin write"
        sentence, then one PMTK182,1,<param>,<value> per changed setting
        (no ack read in between -- the device doesn't appear to respond
        to these individually), then a commit command. The authoritative
        success signal is the $PMTK001,182,1,3 ack; the vendor's own
        $PTSI002,3,WriteOK sentence is treated as a bonus confirmation
        when present, but isn't required -- observed on real hardware to
        not always accompany a time-only interval change even though the
        setting still takes effect. Call get_log_settings() afterwards
        to confirm what actually took effect on your device.
        """
        if overflow_mode is not None and overflow_mode not in self.OVERFLOW_MODES:
            raise ValueError(f"overflow_mode must be one of {list(self.OVERFLOW_MODES)}")
        if (time_seconds is None and distance_meters is None
                and speed_kph is None and overflow_mode is None):
            raise ValueError("write_log_settings() needs at least one setting to change")

        self.send("PTSI002,1, ")
        if time_seconds is not None:
            self.send(f"PMTK182,1,3,{round(time_seconds * 10)}")
        if distance_meters is not None:
            self.send(f"PMTK182,1,4,{round(distance_meters * 10)}")
        if speed_kph is not None:
            self.send(f"PMTK182,1,5,{round(speed_kph * 10)}")
        if overflow_mode is not None:
            self.send(f"PMTK182,1,6,{self.OVERFLOW_MODES[overflow_mode]}")
        self.send("PMTK182,4")

        deadline = time.time() + timeout
        got_write_ok = False
        got_ack = False
        while time.time() < deadline and not got_ack:
            line = self.read_line(timeout=max(0.1, deadline - time.time()))
            if line is None:
                break
            if line.startswith(b"$PTSI002,3,WriteOK"):
                got_write_ok = True
            elif line.startswith(b"$PMTK001,182,1,"):
                result = line.decode("ascii", "replace").split("*")[0].split(",")[3]
                got_ack = result == "3"

        if not got_ack:
            raise GPSLoggerError(
                "No $PMTK001,182,1,3 acknowledgement received for settings write"
                + (" (got the vendor WriteOK sentence but not the PMTK ack)" if got_write_ok else "")
            )
        return True

    # -- flash download ---------------------------------------------------

    def download_flash(self, size: int, chunk: int = FLASH_CHUNK, progress_cb=None) -> bytes:
        data = bytearray(size)
        addr = 0
        while addr < size:
            length = min(chunk, size - addr)
            self.send(f"PMTK182,7,{addr:X},{length:X}")
            deadline = time.time() + DOWNLOAD_CHUNK_TIMEOUT
            got_ack = False
            while time.time() < deadline:
                line = self.read_line(timeout=max(0.1, deadline - time.time()))
                if line is None:
                    raise GPSLoggerError(
                        f"Timed out waiting for flash data at address 0x{addr:X}"
                    )
                if line.startswith(b"$PMTK182,8,"):
                    try:
                        text = line.decode("ascii", "replace")
                        body = text[1:].rsplit("*", 1)[0]
                        parts = body.split(",")
                        frame_addr = int(parts[2], 16)
                        hexdata = parts[3]
                        raw = bytes.fromhex(hexdata)
                        end = min(frame_addr + len(raw), size)
                        data[frame_addr:end] = raw[: end - frame_addr]
                    except Exception as exc:
                        self._log(f"!! could not parse flash frame: {exc}: {line!r}")
                elif line.startswith(b"$PMTK001,182,7"):
                    got_ack = True
                    break
                # anything else (leftover NMEA, etc.) is ignored
            if not got_ack:
                raise GPSLoggerError(
                    f"Did not receive completion ack for chunk at 0x{addr:X}"
                )
            addr += length
            if progress_cb:
                progress_cb(addr, size)
        return bytes(data)

    # -- erase --------------------------------------------------------------

    def erase_flash(self, timeout: float = 15.0, settle_seconds: float = 3.0):
        """Send the logger's $PMTK182,5 "erase" command.

        NOTE: repeated real-device testing shows this command gets
        acknowledged ($PMTK001,182,5,3) but does *not* actually reduce
        flash usage -- the byte-used counter just keeps growing normally
        from continued logging, even after waiting 90+ seconds. Kept
        here for reference/completeness, but do_erase() below uses
        reset_device() instead, which a real capture confirmed actually
        clears the flash (a ~99% drop in a real before/after test)."""
        self.send("PMTK182,5")
        line = self.wait_for(b"$PMTK001,182,5,", timeout=timeout)
        if not line:
            raise GPSLoggerError("No acknowledgement for erase command")
        text = line.decode("ascii", "replace")
        result = text.split("*")[0].split(",")[3]
        if result != "3":
            raise GPSLoggerError(f"Erase command was not acknowledged as successful (result={result})")
        if settle_seconds:
            time.sleep(settle_seconds)
        return True

    def reset_device(self, timeout: float = 45.0):
        """Full device reset -- verified against a real capture to be
        what actually clears the flash (before/after test showed a 99.3%
        drop in flash-used bytes, 76062 -> 544). Sequence taken from the
        capture: $PMTK182,6,1 (reset) -> ack $PMTK001,182,6,3, then
        $PMTK182,9 -> ack $PMTK001,182,9,3, then a $PMTK182,4 commit.

        This genuinely takes a while: cross-checking the capture's GPS
        timestamps (a reliable clock, unlike Portmon's own relative
        timings) shows the device goes completely silent -- no NMEA
        output at all -- for about 28 real seconds between the reset
        command and its ack. The vendor app spends that whole window
        sending dozens of $PMTK182,2,1 queries, always getting back the
        same value (1) every time; that isn't a busy/ready signal (the
        value never changes), more likely just a "connection still
        alive" heartbeat while its own reset dialog is up, so it isn't
        replicated here -- but the default timeout does need to safely
        clear that ~28s real delay, hence 45s.

        Resetting puts logging-trigger settings back to firmware
        defaults, so callers that care about the current LOG_TIME/
        LOG_DISTANCE/LOG_SPEED/overflow-mode settings should read them
        with get_log_settings() first and restore with
        write_log_settings() afterwards -- see do_erase() below.
        """
        self.send("PMTK182,6,1")
        line = self.wait_for(b"$PMTK001,182,6,", timeout=timeout)
        if not line:
            raise GPSLoggerError("No acknowledgement for reset command")
        result = line.decode("ascii", "replace").split("*")[0].split(",")[3]
        if result != "3":
            raise GPSLoggerError(f"Reset command was not acknowledged as successful (result={result})")

        self.send("PMTK182,9")
        line2 = self.wait_for(b"$PMTK001,182,9,", timeout=timeout)
        if not line2:
            raise GPSLoggerError("No acknowledgement for post-reset command (PMTK182,9)")
        result2 = line2.decode("ascii", "replace").split("*")[0].split(",")[3]
        if result2 != "3":
            raise GPSLoggerError(f"Post-reset command (PMTK182,9) was not acknowledged as successful (result={result2})")

        self.send("PMTK182,4")
        # Best-effort: the capture doesn't show a cleanly separable ack
        # for this specific commit, so a missing one here isn't fatal.
        self.wait_for(b"$PMTK001,182,", timeout=2.0)
        return True


# --------------------------------------------------------------------------
# Binary log parsing
# --------------------------------------------------------------------------

def build_record_layout(log_format: int):
    """Return (struct_format, field_names, record_size, has_sat_block)."""
    fmt = "<"
    names = []
    size = 0
    for bit, name, code, nbytes in LOG_FIELDS:
        if log_format & bit:
            fmt += code
            names.append(name)
            size += nbytes
    has_sat_block = bool(log_format & SAT_ANY_BITS)
    return fmt, names, size, has_sat_block


def parse_sat_block(data: bytes, offset: int, log_format: int):
    """Best-effort parse of the variable-length satellites-in-view block.
    Returns (new_offset, sat_list). Rarely used by loggers in practice,
    and -- unlike the fixed-size path below -- not verified against a
    real device, since the unit this was built against doesn't enable
    these fields."""
    if offset >= len(data):
        return offset, []
    count = data[offset]
    offset += 1
    sats = []
    for _ in range(count):
        if offset >= len(data):
            break
        sid = data[offset]
        offset += 1
        entry = {"sid": sid}
        if log_format & SAT_ELEVATION_BIT:
            entry["elevation"] = struct.unpack_from("<h", data, offset)[0]
            offset += 2
        if log_format & SAT_AZIMUTH_BIT:
            entry["azimuth"] = struct.unpack_from("<h", data, offset)[0]
            offset += 2
        if log_format & SAT_SNR_BIT:
            entry["snr"] = struct.unpack_from("<h", data, offset)[0]
            offset += 2
        sats.append(entry)
    return offset, sats


def decode_utc(raw_utc: int) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(raw_utc, tz=datetime.timezone.utc)


def _xor8(buf: bytes) -> int:
    c = 0
    for b in buf:
        c ^= b
    return c


def _record_is_valid(data: bytes, i: int, rec_size: int, field_size: int) -> bool:
    """A record is exactly `field_size` bytes of fields followed by a
    2-byte trailer: a fixed 0x2A marker, then an XOR-8 checksum of the
    field bytes. Verified against a real dump from this exact logger."""
    if i + rec_size > len(data):
        return False
    if data[i + field_size] != RECORD_TRAILER_MARKER:
        return False
    return data[i + field_size + 1] == _xor8(data[i : i + field_size])


def extract_waypoints(points, burst_gap_seconds: float = 60):
    """Pull user-marked waypoints out of a flat, time-ordered list of
    points: records with the BUTTON bit set in RCR and a real GPS fix.
    Bursts of button records fired within `burst_gap_seconds` of each
    other collapse down to just the first one (this, plus requiring a
    real fix, is what's needed to exactly reproduce the vendor app's
    own waypoint list on a real device export -- the raw log otherwise
    also contains BUTTON-flagged records with no fix, which are stale
    repeats of the last known position rather than real marks)."""
    candidates = [p for p in points if p.get("rcr", 0) & 0x0008 and p.get("valid", 0) >= 2]
    waypoints = []
    last_utc = None
    for p in candidates:
        if last_utc is not None and "utc" in p and p["utc"] - last_utc <= burst_gap_seconds:
            continue
        waypoints.append(p)
        if "utc" in p:
            last_utc = p["utc"]
    return waypoints


def parse_binary_log(data: bytes, log_format: int, gap_minutes: float = 60,
                      keep_no_fix: bool = False, verbose: bool = False):
    """Parse the raw flash dump into (tracks, waypoints).

    `tracks` is a list of tracks, each a list of point dicts. Records
    are located by scanning for byte offsets whose trailer checksum
    validates (see `_record_is_valid`), which transparently skips the
    header sector at the start of flash and anything else the logger
    has interspersed -- no need to separately understand every
    non-fix byte sequence the device might write. Consecutive valid
    records are then grouped into tracks purely by elapsed time (a new
    track starts whenever the gap to the previous fix exceeds
    `gap_minutes`), which is what the vendor's own app appears to do
    too.

    `waypoints` is a flat list of user-marked waypoints (see
    `extract_waypoints`).
    """
    fmt, names, field_size, has_sat_block = build_record_layout(log_format)
    if has_sat_block:
        print("Warning: LOG_FORMAT includes the variable-length satellite "
              "block, which isn't covered by the checksum-based record "
              "finder below; falling back to a plain sequential parse. "
              "This path is unverified against real hardware.", file=sys.stderr)
        return _parse_binary_log_sequential(data, log_format, gap_minutes, keep_no_fix)

    rec_size = field_size + 2  # + trailer (marker byte, xor-8 checksum)
    n = len(data)

    # Only the true tail of unwritten flash (erased NAND reads as 0xFF)
    # marks the actual end of data; anything else that doesn't look like
    # a record is just skipped over while resyncing.
    end = n
    while end > 0 and data[end - 1] == 0xFF:
        end -= 1

    points = []
    i = 0
    while i < end:
        if _record_is_valid(data, i, rec_size, field_size):
            values = struct.unpack_from(fmt, data, i)
            point = dict(zip(names, values))
            if "utc" in point:
                point["time"] = decode_utc(point["utc"])
            valid_ok = point.get("valid", 2) >= 2  # MTK VALID: 1 = no fix, 2+ = fix
            if valid_ok or keep_no_fix:
                points.append(point)
            i += rec_size
        else:
            i += 1

    if verbose:
        print(f"[parse] {len(points)} valid fix records found in {n} bytes")

    waypoints = extract_waypoints(points)

    tracks = []
    current = []
    last_utc = None
    gap_seconds = gap_minutes * 60 if gap_minutes else None
    for p in points:
        if gap_seconds and last_utc is not None and "utc" in p and p["utc"] - last_utc > gap_seconds:
            if current:
                tracks.append(current)
            current = []
        current.append(p)
        if "utc" in p:
            last_utc = p["utc"]
    if current:
        tracks.append(current)
    return tracks, waypoints


def _parse_binary_log_sequential(data: bytes, log_format: int, gap_minutes: float, keep_no_fix: bool):
    """Fallback parser for LOG_FORMATs that include the variable-length
    satellite block, where record size isn't fixed so the checksum-scan
    approach above doesn't apply. Simple sequential walk, stops at the
    first run of unwritten (0xFF) flash. Unverified against real data
    (this device's own format, 0x0002003F, never enables the satellite
    fields, so this path has never actually been exercised)."""
    fmt, names, field_size, _ = build_record_layout(log_format)
    tracks, current, last_utc = [], [], None
    all_points = []
    gap_seconds = gap_minutes * 60 if gap_minutes else None
    i, n = 0, len(data)
    while i < n:
        if data[i:i + 4] == b"\xFF\xFF\xFF\xFF":
            break
        if field_size == 0 or i + field_size > n:
            break
        values = struct.unpack_from(fmt, data, i)
        i += field_size
        point = dict(zip(names, values))
        i, point["satellites"] = parse_sat_block(data, i, log_format)
        # Every fixed-format record on this device ends with a 2-byte
        # trailer (marker + xor-8 checksum, see _record_is_valid); best
        # guess is that holds here too, though it's unverified for this
        # rarely-used satellite-block format.
        i += 2
        if "utc" in point:
            point["time"] = decode_utc(point["utc"])
        valid_ok = point.get("valid", 2) >= 2
        if not (valid_ok or keep_no_fix):
            continue
        all_points.append(point)
        if gap_seconds and last_utc is not None and "utc" in point and point["utc"] - last_utc > gap_seconds:
            if current:
                tracks.append(current)
            current = []
        current.append(point)
        if "utc" in point:
            last_utc = point["utc"]
    if current:
        tracks.append(current)
    return tracks, extract_waypoints(all_points)


# --------------------------------------------------------------------------
# Track colors
#
# Cycled by track index so each track gets a distinct, consistent color --
# including when --split-tracks writes each one to its own file, since the
# color is keyed off the real track number (start_index), not position
# within whatever list happens to be passed to the writer.
# --------------------------------------------------------------------------

TRACK_COLORS_RGB = [
    "e6194b",  # red
    "4363d8",  # blue
    "3cb44b",  # green
    "f58231",  # orange
    "911eb4",  # purple
    "42d4f4",  # cyan
    "f032e6",  # magenta
    "bfef45",  # lime
    "469990",  # teal
    "9a6324",  # brown
]

# GPX has no standard track-color field; Garmin's widely-recognized
# extension uses a fixed palette of named colors instead of arbitrary hex.
GPX_DISPLAY_COLORS = [
    "Red", "Blue", "Green", "DarkOrange", "Magenta",
    "Cyan", "DarkMagenta", "DarkYellow", "DarkGreen", "DarkBlue",
]


def track_color_rgb(idx: int) -> str:
    return TRACK_COLORS_RGB[(idx - 1) % len(TRACK_COLORS_RGB)]


def track_color_gpx(idx: int) -> str:
    return GPX_DISPLAY_COLORS[(idx - 1) % len(GPX_DISPLAY_COLORS)]


def rgb_to_kml_color(rgb_hex: str, alpha: str = "ff") -> str:
    # KML wants aabbggrr, not rrggbb.
    r, g, b = rgb_hex[0:2], rgb_hex[2:4], rgb_hex[4:6]
    return f"{alpha}{b}{g}{r}"


# --------------------------------------------------------------------------
# Output writers
# --------------------------------------------------------------------------

def track_time_span(points) -> str:
    """Compact 'startdate_starttime-enddate_endtime' label from a list of
    points (or points across multiple tracks), for use in filenames so
    tracks/downloads are distinguishable by when they were actually
    recorded rather than an opaque download timestamp. Returns None if
    none of the points have a decoded time."""
    times = [p["time"] for p in points if p.get("time") is not None]
    if not times:
        return None
    start, end = min(times), max(times)
    return f"{start:%Y%m%d_%H%M%S}-{end:%Y%m%d_%H%M%S}"


def write_gpx(tracks, path: Path, name_prefix="Track", start_index=1, waypoints=None):
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="gps_logger_download.py" '
        'xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxx="http://www.garmin.com/xmlschemas/GpxExtensions/v3">',
    ]
    for widx, w in enumerate(waypoints or [], start=1):
        lat, lon = w.get("lat"), w.get("lon")
        if lat is None or lon is None:
            continue
        lines.append(f'  <wpt lat="{lat:.7f}" lon="{lon:.7f}">')
        if w.get("height") is not None:
            lines.append(f'    <ele>{w["height"]:.2f}</ele>')
        if w.get("time") is not None:
            lines.append(f'    <time>{w["time"].strftime("%Y-%m-%dT%H:%M:%SZ")}</time>')
        lines.append(f"    <name>Waypoint {widx}</name>")
        lines.append("  </wpt>")
    for idx, track in enumerate(tracks, start=start_index):
        lines.append(f"  <trk><name>{name_prefix} {idx}</name>")
        lines.append("    <extensions><gpxx:TrackExtension>"
                      f"<gpxx:DisplayColor>{track_color_gpx(idx)}</gpxx:DisplayColor>"
                      "</gpxx:TrackExtension></extensions>")
        lines.append("    <trkseg>")
        for p in track:
            lat = p.get("lat")
            lon = p.get("lon")
            if lat is None or lon is None:
                continue
            lines.append(f'    <trkpt lat="{lat:.7f}" lon="{lon:.7f}">')
            if p.get("height") is not None:
                lines.append(f'      <ele>{p["height"]:.2f}</ele>')
            if p.get("time") is not None:
                lines.append(f'      <time>{p["time"].strftime("%Y-%m-%dT%H:%M:%SZ")}</time>')
            if p.get("speed") is not None:
                # GPX has no standard speed tag on trkpt; stash it in a comment.
                lines.append(f'      <cmt>speed_kmh={p["speed"]:.2f}</cmt>')
            lines.append("    </trkpt>")
        lines.append("  </trkseg></trk>")
    lines.append("</gpx>")
    path.write_text("\n".join(lines), encoding="utf-8")


def _kml_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def build_kml_document(tracks, name_prefix="Track", start_index=1, waypoints=None) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<kml xmlns="http://www.opengis.net/kml/2.2">',
        "<Document>",
        '  <Style id="waypoint"><IconStyle><color>ff00aaff</color></IconStyle></Style>',
    ]
    for widx, w in enumerate(waypoints or [], start=1):
        lat, lon = w.get("lat"), w.get("lon")
        if lat is None or lon is None:
            continue
        name = _kml_escape(f"Waypoint {widx}")
        lines.append("  <Placemark>")
        lines.append(f"    <name>{name}</name>")
        if w.get("time") is not None:
            lines.append(f'    <TimeStamp><when>{w["time"].strftime("%Y-%m-%dT%H:%M:%SZ")}</when></TimeStamp>')
        lines.append("    <styleUrl>#waypoint</styleUrl>")
        lines.append(f'    <Point><coordinates>{lon:.7f},{lat:.7f},{w.get("height", 0.0):.2f}</coordinates></Point>')
        lines.append("  </Placemark>")
    for idx, track in enumerate(tracks, start=start_index):
        coords = " ".join(
            f'{p["lon"]:.7f},{p["lat"]:.7f},{p.get("height", 0.0):.2f}'
            for p in track if p.get("lat") is not None and p.get("lon") is not None
        )
        if not coords:
            continue
        name = _kml_escape(f"{name_prefix} {idx}")
        start_time = track[0].get("time")
        end_time = track[-1].get("time")
        kml_color = rgb_to_kml_color(track_color_rgb(idx))
        lines.append("  <Placemark>")
        lines.append(f"    <name>{name}</name>")
        if start_time is not None and end_time is not None:
            lines.append("    <TimeSpan>")
            lines.append(f'      <begin>{start_time.strftime("%Y-%m-%dT%H:%M:%SZ")}</begin>')
            lines.append(f'      <end>{end_time.strftime("%Y-%m-%dT%H:%M:%SZ")}</end>')
            lines.append("    </TimeSpan>")
        lines.append(f"    <Style><LineStyle><color>{kml_color}</color><width>4</width></LineStyle></Style>")
        lines.append("    <LineString>")
        lines.append("      <altitudeMode>clampToGround</altitudeMode>")
        lines.append(f"      <coordinates>{coords}</coordinates>")
        lines.append("    </LineString>")
        lines.append("  </Placemark>")
    lines.append("</Document>")
    lines.append("</kml>")
    return "\n".join(lines)


def write_kml(tracks, path: Path, name_prefix="Track", start_index=1, waypoints=None):
    path.write_text(build_kml_document(tracks, name_prefix, start_index, waypoints), encoding="utf-8")


def write_kmz(tracks, path: Path, name_prefix="Track", start_index=1, waypoints=None):
    kml_str = build_kml_document(tracks, name_prefix, start_index, waypoints)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", kml_str)


def write_csv(tracks, path: Path, start_index=1, waypoints=None):
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["type", "track", "time_utc", "lat", "lon", "height_m", "speed_kmh",
                    "heading_deg", "rcr", "rcr_reasons", "valid"])
        for idx, track in enumerate(tracks, start=start_index):
            for p in track:
                rcr = p.get("rcr")
                reasons = ""
                if isinstance(rcr, int):
                    reasons = "|".join(name for bit, name in RCR_BITS.items() if rcr & bit)
                w.writerow([
                    "track",
                    idx,
                    p["time"].strftime("%Y-%m-%dT%H:%M:%SZ") if p.get("time") else "",
                    p.get("lat", ""),
                    p.get("lon", ""),
                    p.get("height", ""),
                    p.get("speed", ""),
                    p.get("heading", ""),
                    rcr if rcr is not None else "",
                    reasons,
                    p.get("valid", ""),
                ])
        for widx, wpt in enumerate(waypoints or [], start=1):
            rcr = wpt.get("rcr")
            reasons = ""
            if isinstance(rcr, int):
                reasons = "|".join(name for bit, name in RCR_BITS.items() if rcr & bit)
            w.writerow([
                "waypoint",
                widx,
                wpt["time"].strftime("%Y-%m-%dT%H:%M:%SZ") if wpt.get("time") else "",
                wpt.get("lat", ""),
                wpt.get("lon", ""),
                wpt.get("height", ""),
                wpt.get("speed", ""),
                wpt.get("heading", ""),
                rcr if rcr is not None else "",
                reasons,
                wpt.get("valid", ""),
            ])


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def list_ports():
    try:
        import serial.tools.list_ports
    except ImportError:
        sys.exit("--list-ports needs pyserial. Install it with:\n    pip3 install pyserial")
    ports = list(serial.tools.list_ports.comports())
    if not ports:
        print("No serial ports found.")
        return
    print("Available serial ports:")
    for p in ports:
        print(f"  {p.device}   {p.description}")


def confirm_erase(args) -> bool:
    if args.yes:
        return True
    resp = input("This will permanently erase all recorded tracks on the logger. Continue? [y/N] ")
    return resp.strip().lower() in ("y", "yes")


def do_erase(logger: "MTKLogger", log=print):
    """Erase via a full device reset -- confirmed against a real capture
    to actually clear the flash (a 99.3% drop in a real before/after
    test), unlike the $PMTK182,5 "erase" command, which repeated
    real-device tests showed does not reduce flash usage at all.

    Since a reset also puts the logger's LOG_TIME/LOG_DISTANCE/LOG_SPEED/
    overflow-mode settings back to firmware defaults, this reads them
    first and restores them afterwards, so the net effect is "erase the
    data, keep your settings" -- matching the vendor app's own capture,
    which does the same reset+restore around every erase.

    `log` defaults to plain print() for CLI use; pass a different
    callable (e.g. from a GUI) to route progress messages elsewhere.
    """
    before = logger.get_flash_used_bytes()
    log(f"Flash data used before: {before} bytes")

    settings = logger.get_log_settings()
    log(f"Saved current settings: time={settings['time_seconds']:g}s "
        f"distance={settings['distance_meters']:g}m speed={settings['speed_kph']:g}kph "
        f"on_full={settings['overflow_mode']}")

    log("Resetting device (this genuinely takes up to ~30-45s, device goes silent) ...")
    logger.reset_device()

    log("Restoring saved settings ...")
    overflow_mode = settings["overflow_mode"]
    if overflow_mode not in MTKLogger.OVERFLOW_MODES:
        log(f"Note: device reported an unrecognized overflow mode ({overflow_mode!r}); "
            f"leaving that one on its post-reset default rather than guessing.")
        overflow_mode = None
    logger.write_log_settings(
        time_seconds=settings["time_seconds"],
        distance_meters=settings["distance_meters"],
        speed_kph=settings["speed_kph"],
        overflow_mode=overflow_mode,
    )

    after = logger.get_flash_used_bytes()
    if after == 0 or after < max(2000, before * 0.1):
        log(f"Erase complete -- flash data used: {after} bytes.")
    else:
        log(f"Reset completed, but flash data used is still {after} bytes "
            f"(0x{after:X}) -- memory does not appear to be empty.")


# --------------------------------------------------------------------------
# Live position (standard NMEA 0183 -- not reverse-engineered, unlike the
# rest of this file. The device streams $GPGGA/$GPRMC/$GPVTG/etc. on its
# own, unprompted, the whole time it's connected -- visible as "noise"
# interleaved throughout every protocol capture used to build the rest of
# this script. No PTSI/PMTK handshake is needed to see it.
# --------------------------------------------------------------------------

NMEA_FIX_QUALITY = {
    0: "NO FIX", 1: "GPS", 2: "DGPS", 3: "PPS",
    4: "RTK", 5: "Float RTK", 6: "Estimated",
}

# Rough base pseudorange error (UERE, meters) per fix type, used only to
# turn HDOP into an estimated horizontal accuracy: accuracy ~= HDOP x UERE.
# This is a standard rule-of-thumb (sometimes called EPE), not something
# the device reports -- actual accuracy depends on atmospheric conditions,
# multipath, etc., so treat the result as a ballpark, not a guarantee.
UERE_BY_FIX_QUALITY = {
    1: 4.0,    # plain autonomous GPS
    2: 2.5,    # DGPS/SBAS-corrected
    3: 3.0,    # PPS
    4: 0.02,   # RTK (cm-level)
    5: 0.5,    # Float RTK
    6: 10.0,   # dead-reckoning/estimated, unreliable
}
UERE_DEFAULT = 5.0


def estimate_accuracy_m(fix_quality: int, hdop):
    if not hdop or fix_quality not in NMEA_FIX_QUALITY or fix_quality == 0:
        return None
    return hdop * UERE_BY_FIX_QUALITY.get(fix_quality, UERE_DEFAULT)


def _nmea_to_decimal(value: str, hemisphere: str):
    if not value or not hemisphere:
        return None
    dot = value.index(".")
    deg_len = dot - 2
    degrees = float(value[:deg_len])
    minutes = float(value[deg_len:])
    dec = degrees + minutes / 60.0
    if hemisphere in ("S", "W"):
        dec = -dec
    return dec


def parse_nmea_line(text: str):
    """Parse one standard NMEA 0183 sentence into a dict of the fields
    relevant to a live position display. Returns None for sentence types
    not handled here, or malformed input. Standard, publicly documented
    format -- unrelated to this device's proprietary PTSI/PMTK commands."""
    if not text.startswith("$") or "*" not in text:
        return None
    body = text[1:].split("*")[0]
    parts = body.split(",")
    if len(parts) < 2 or len(parts[0]) < 5:
        return None
    sentence = parts[0][2:5]
    try:
        if sentence == "GGA" and len(parts) >= 10:
            return {
                "type": "GGA",
                "time": parts[1],
                "lat": _nmea_to_decimal(parts[2], parts[3]),
                "lon": _nmea_to_decimal(parts[4], parts[5]),
                "fix_quality": int(parts[6]) if parts[6] else 0,
                "num_sats": int(parts[7]) if parts[7] else None,
                "hdop": float(parts[8]) if parts[8] else None,
                "altitude": float(parts[9]) if parts[9] else None,
            }
        if sentence == "RMC" and len(parts) >= 10:
            speed_knots = float(parts[7]) if parts[7] else None
            return {
                "type": "RMC",
                "status": parts[2],
                "date": parts[9] or None,  # ddmmyy
                "speed_kph": speed_knots * 1.852 if speed_knots is not None else None,
                "course": float(parts[8]) if parts[8] else None,
            }
        if sentence == "VTG" and len(parts) >= 8:
            speed_kph = None
            if parts[7]:
                speed_kph = float(parts[7])
            elif parts[5]:
                speed_kph = float(parts[5]) * 1.852
            return {"type": "VTG", "speed_kph": speed_kph, "course": float(parts[1]) if parts[1] else None}
    except (ValueError, IndexError):
        return None
    return None


def gps_datetime_str(state: dict):
    """Combine GGA's time-of-day with RMC's date (NMEA has no single
    sentence with both) into one satellite-derived UTC timestamp string.
    Returns None until both pieces have actually been seen."""
    t, d = state.get("time"), state.get("date")
    if not t or not d or len(t) < 6 or len(d) != 6:
        return None
    try:
        year = 2000 + int(d[4:6])
        return f"{year:04d}-{d[2:4]}-{d[0:2]} {t[0:2]}:{t[2:4]}:{t[4:6]} UTC"
    except ValueError:
        return None


def format_live_status(state: dict, elapsed_seconds=None) -> str:
    fix_quality = state.get("fix_quality", 0)
    fix_label = NMEA_FIX_QUALITY.get(fix_quality, f"fix={fix_quality}")
    sats = state.get("num_sats")
    sats_str = str(sats) if sats is not None else "?"

    if not fix_quality or state.get("lat") is None or state.get("lon") is None:
        prefix = f"T+{elapsed_seconds}s" if elapsed_seconds is not None else (state.get("time") or "--:--:--")
        line = f"[{prefix}] {fix_label}  (satellites in view: {sats_str})"
    else:
        when = gps_datetime_str(state) or state.get("time") or "--:--:--"
        speed = state.get("speed_kph")
        speed_str = f"{speed:.1f} km/h" if speed is not None else "n/a"
        alt = state.get("altitude")
        alt_str = f"{alt:.1f}m" if alt is not None else "n/a"
        hdop = state.get("hdop")
        hdop_str = f"{hdop:.1f}" if hdop is not None else "n/a"
        accuracy = estimate_accuracy_m(fix_quality, hdop)
        accuracy_str = f"~{accuracy:.1f}m (est.)" if accuracy is not None else "n/a"
        line = (f"[{when}] {fix_label}  lat={state['lat']:.6f}  lon={state['lon']:.6f}  "
                f"alt={alt_str}  speed={speed_str}  sats={sats_str}  hdop={hdop_str}  accuracy={accuracy_str}")
    return line.ljust(110)


def run_live_mode(transport, verbose: bool = False):
    print("Listening for live GPS position (Ctrl+C to stop) ...")
    print("No GPS fix will show until the device has a clear view of the sky.")
    state = {}
    start = time.time()
    had_fix = False
    try:
        while True:
            line = transport.read_line(timeout=2.0)
            if line is None:
                continue
            try:
                text = line.decode("ascii", "replace").strip()
            except Exception:
                continue
            if verbose:
                print(f"\n<-- {text}")
            parsed = parse_nmea_line(text)
            if not parsed:
                continue
            state.update(parsed)
            if parsed["type"] != "GGA":
                continue
            fix_quality = state.get("fix_quality", 0)
            if fix_quality and not had_fix:
                had_fix = True
                print(f"\nFix acquired after {int(time.time() - start)}s.")
            elapsed = None if fix_quality else int(time.time() - start)
            print("\r" + format_live_status(state, elapsed_seconds=elapsed), end="", flush=True)
    except KeyboardInterrupt:
        print("\nStopped.")


def main():
    ap = argparse.ArgumentParser(
        description="Download tracks from an MTK-protocol USB GPS logger.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--port", help="Serial device, e.g. /dev/cu.usbmodemXXXX (macOS). "
                                    "Use this OR --usb, not both.")
    ap.add_argument("--usb", action="store_true",
                     help="Talk to the logger directly over USB (pyusb/libusb) instead of "
                          "through a serial port. Use this if the device never shows up "
                          "under /dev/cu.* -- see --vendor-id/--product-id to override the "
                          "defaults for MediaTek's 'GPS Receiver' (0e8d:3329).")
    ap.add_argument("--vendor-id", type=lambda s: int(s, 0), default=DEFAULT_USB_VENDOR_ID,
                     help=f"USB vendor ID for --usb mode (default 0x{DEFAULT_USB_VENDOR_ID:04X})")
    ap.add_argument("--product-id", type=lambda s: int(s, 0), default=DEFAULT_USB_PRODUCT_ID,
                     help=f"USB product ID for --usb mode (default 0x{DEFAULT_USB_PRODUCT_ID:04X})")
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD, help=f"Baud rate (default {DEFAULT_BAUD})")
    ap.add_argument("--list-ports", action="store_true", help="List serial ports and exit")
    ap.add_argument("--output-dir", default="gps_tracks", help="Directory to write output files into")
    ap.add_argument("--format", default="gpx",
                     help="Comma-separated list of output format(s) to write: "
                          "gpx, kml, kmz, csv (default: gpx)")
    ap.add_argument("--split-tracks", action="store_true",
                     help="Write each track to its own file instead of one combined file")
    ap.add_argument("--ignore-short", type=int, nargs="?", const=100, default=None,
                     help="Drop tracks with fewer than N points. With no value, N=100. "
                          "Omit this flag entirely to keep every track (default).")
    ap.add_argument("--gap-minutes", type=float, default=60,
                     help="Start a new track when the time between two consecutive "
                          "fixes exceeds this many minutes (default 60; 0 disables "
                          "splitting and puts everything in one track)")
    ap.add_argument("--keep-no-fix", action="store_true",
                     help="Include points recorded without a GPS fix")
    ap.add_argument("--erase", action="store_true",
                     help="Erase the logger's memory after a successful download "
                          "(prompts for confirmation unless --yes is also given)")
    ap.add_argument("--erase-only", action="store_true",
                     help="Erase the logger's memory and exit -- skips downloading/"
                          "parsing entirely (prompts for confirmation unless --yes)")
    ap.add_argument("--set-time-interval", type=float, default=None,
                     help="Set the time-based logging trigger, in seconds (e.g. 5 for "
                          "every 5s). Sent as PMTK182,1,3 -- confirmed working on real "
                          "hardware, but not checksum-verified against a vendor-app "
                          "capture the way distance/speed are. 0 disables it.")
    ap.add_argument("--set-distance-interval", type=float, default=None,
                     help="Set the distance-based logging trigger, in meters (e.g. 5 for "
                          "every 5m). Verified against a real vendor-app capture. "
                          "0 disables it.")
    ap.add_argument("--set-speed-interval", type=float, default=None,
                     help="Set the speed-based logging trigger, in km/h (e.g. 3 for "
                          "every 3kph). Verified against a real vendor-app capture. "
                          "0 disables it.")
    ap.add_argument("--on-full", choices=["overwrite", "stop"], default=None,
                     help="Set behavior when the logger's memory fills up: 'overwrite' "
                          "wraps and keeps logging over the oldest data, 'stop' halts "
                          "logging (factory default). Verified against a real vendor-app "
                          "capture, including an independent before/after readback.")
    ap.add_argument("--settings-only", action="store_true",
                     help="Apply any --set-*-interval/--on-full options and exit -- skips "
                          "downloading/parsing entirely")
    ap.add_argument("--show-settings", action="store_true",
                     help="Print the logger's current LOG_TIME/LOG_DISTANCE/LOG_SPEED "
                          "intervals and memory-full behavior (after applying any "
                          "--set-*-interval/--on-full options, if given)")
    ap.add_argument("--yes", "-y", action="store_true",
                     help="Don't prompt for confirmation before erasing")
    ap.add_argument("--live", action="store_true",
                     help="Show live GPS position (standard NMEA output the device streams "
                          "on its own; no log download or handshake needed). Ctrl+C to stop. "
                          "All other options are ignored in this mode.")
    ap.add_argument("--verbose", "-v", action="store_true", help="Print protocol traffic")
    args = ap.parse_args()

    if args.list_ports:
        list_ports()
        return

    if not args.port and not args.usb:
        ap.error("Either --port or --usb is required (use --list-ports to see available serial devices)")
    if args.port and args.usb:
        ap.error("Use --port or --usb, not both")

    valid_formats = {"gpx", "kml", "kmz", "csv"}
    formats = [f.strip().lower() for f in args.format.split(",") if f.strip()]
    bad = [f for f in formats if f not in valid_formats]
    if bad:
        ap.error(f"Unknown format(s) {bad}; choose from {sorted(valid_formats)}")
    if not formats:
        ap.error("--format needs at least one format")
    if args.erase and args.erase_only:
        ap.error("Use --erase or --erase-only, not both")
    set_settings = {
        "time_seconds": args.set_time_interval,
        "distance_meters": args.set_distance_interval,
        "speed_kph": args.set_speed_interval,
        "overflow_mode": args.on_full,
    }
    any_setting_set = any(v is not None for v in set_settings.values())
    if args.settings_only and not any_setting_set and not args.show_settings:
        ap.error("--settings-only needs at least one --set-*-interval/--on-full option (or --show-settings)")

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        if args.usb:
            print(f"Connecting to USB device {args.vendor_id:04x}:{args.product_id:04x} @ {args.baud} baud ...")
            transport = USBTransport(vendor_id=args.vendor_id, product_id=args.product_id,
                                      baud=args.baud, verbose=args.verbose)
        else:
            print(f"Connecting to {args.port} @ {args.baud} baud ...")
            transport = SerialTransport(args.port, baud=args.baud, verbose=args.verbose)
    except Exception as exc:
        print(f"Error connecting to logger: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.live:
        try:
            run_live_mode(transport, verbose=args.verbose)
        finally:
            transport.close()
        return

    logger = MTKLogger(transport, verbose=args.verbose)
    try:
        logger.init_device()

        model = logger.get_model()
        if model:
            print(f"Device: {model}")

        log_format = logger.get_log_format()
        print(f"Log format bitmask: 0x{log_format:08X}")
        _, field_names, rec_size, has_sat = build_record_layout(log_format)
        print(f"Fields logged: {', '.join(field_names)} (record size {rec_size} bytes"
              + (", + satellite block" if has_sat else "") + ")")

        used_bytes = logger.get_flash_used_bytes()
        print(f"Flash data used: {used_bytes} bytes (0x{used_bytes:X})")
        print(format_memory_bar(used_bytes))

        if any_setting_set:
            parts = []
            if args.set_time_interval is not None:
                parts.append(f"time={args.set_time_interval:g}s")
            if args.set_distance_interval is not None:
                parts.append(f"distance={args.set_distance_interval:g}m")
            if args.set_speed_interval is not None:
                parts.append(f"speed={args.set_speed_interval:g}kph")
            if args.on_full is not None:
                parts.append(f"on_full={args.on_full}")
            print(f"Setting log setting(s): {', '.join(parts)} ...")
            logger.write_log_settings(**set_settings)
            print("Settings write acknowledged by device.")

        if args.show_settings:
            settings = logger.get_log_settings()
            print(f"Current settings: time={settings['time_seconds']:g}s "
                  f"distance={settings['distance_meters']:g}m speed={settings['speed_kph']:g}kph "
                  f"on_full={settings['overflow_mode']}")

        if args.settings_only:
            return

        if args.erase_only:
            if not confirm_erase(args):
                print("Aborted; logger memory not erased.")
                return
            do_erase(logger)
            return

        if used_bytes == 0:
            print("Logger reports no recorded data.")
            if args.erase and confirm_erase(args):
                do_erase(logger)
            return

        def progress(done, total):
            pct = 100 * done / total
            print(f"\rDownloading flash: {done}/{total} bytes ({pct:5.1f}%)", end="", flush=True)

        raw = logger.download_flash(used_bytes, progress_cb=progress)
        print()

        tracks, waypoints = parse_binary_log(
            raw,
            log_format=log_format,
            gap_minutes=args.gap_minutes,
            keep_no_fix=args.keep_no_fix,
            verbose=args.verbose,
        )
        tracks = [t for t in tracks if t]  # drop any empty tracks
        print(f"Parsed {len(tracks)} track(s), {sum(len(t) for t in tracks)} points total, "
              f"{len(waypoints)} waypoint(s).")

        if args.ignore_short is not None:
            before = len(tracks)
            tracks = [t for t in tracks if len(t) >= args.ignore_short]
            dropped = before - len(tracks)
            if dropped:
                print(f"Dropped {dropped} track(s) with fewer than {args.ignore_short} points.")

        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")  # fallback only, if points have no time
        writers = {"gpx": write_gpx, "kml": write_kml, "kmz": write_kmz, "csv": write_csv}

        if args.split_tracks:
            for idx, track in enumerate(tracks, start=1):
                span = track_time_span(track) or ts
                for fmt in formats:
                    path = out_dir / f"gps_track_{idx}_{span}.{fmt}"
                    writers[fmt]([track], path, start_index=idx)
                    print(f"Wrote {fmt.upper()}: {path}")
            if waypoints:
                for fmt in formats:
                    path = out_dir / f"gps_waypoints_{ts}.{fmt}"
                    writers[fmt]([], path, waypoints=waypoints)
                    print(f"Wrote {fmt.upper()}: {path}")
        else:
            span = track_time_span([p for t in tracks for p in t]) or ts
            for fmt in formats:
                path = out_dir / f"gps_tracks_{span}.{fmt}"
                writers[fmt](tracks, path, waypoints=waypoints)
                print(f"Wrote {fmt.upper()}: {path}")

        if args.erase:
            if confirm_erase(args):
                do_erase(logger)
            else:
                print("Skipped erase; logger memory left as-is.")

    except GPSLoggerError as exc:
        print(f"\nError talking to logger: {exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        logger.close()


if __name__ == "__main__":
    main()
