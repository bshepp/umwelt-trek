#!/usr/bin/env python3
"""
Radiation Sensor Plugin
GMC-300E Geiger Counter data collection via serial port (CH340 USB-UART).

The Geiger uses a CH340 USB-serial bridge (1a86:7523). Pin it via udev to
/dev/geiger (see udev/99-geiger.rules) so the plugin never has to guess
between ttyUSB slots — the PL2303 module slot can lock up the kernel if
you poke it, so we never want to fall through to it by accident.

Reliability notes (learned the hard way 2026-04-26):
  - The GMC-300E sometimes wedges silently after a USB hub EMI event.
  - pyserial.read() with timeout=N does NOT always honour N on a wedged
    CH340 — kernel-level URB completion can stall longer than N.
  - This plugin therefore (1) opens the port with conservative termios
    flags, (2) tears the serial handle down on ANY read/write error so
    the next cycle reopens fresh, and (3) keeps the per-cycle blocking
    budget well under the configured collection interval.

Two modes (config `mode`):
  - `poll` (default): collect() asks <GETCPM>> and <GETCPS>> every interval.
    CPM is the counter's own rolling 60-s count; CPS is ONE second's count
    out of every interval, so most seconds are never seen.
  - `heartbeat` (collector_v3 streaming): <HEARTBEAT1>> makes the counter
    send every second's count unasked (GQ-RFC1201), and stream() emits one
    record per second: `cps`, a running `heartbeat_n` (gaps are visible),
    and `cpm` = the sum of the last 60 heartbeat seconds - the same
    definition as the counter's own CPM - once 60 s have been seen. Frame
    size is 2 bytes (14-bit count + 2 status bits) on the GMC-300E - verified
    on fw 4.81 (2026-09-29: one frame every 1.002 s, bit 15 always set);
    `heartbeat_bytes: 4` exists for newer firmware.

Identity check (v2.3, 2026-10-01): the CH340 bridge has no USB serial number, so
any other serial-less CH340 can take over the by-id name (the watch, a CH340K
`1a86:7522`, did on 2026-10-01), and the Arduino Nano clones (node-7/8/9) use the
very same `1a86:7523`. With `verify_identity: true` (default) every fresh open
first asks the candidate `<GETVER>>` and only accepts a reply starting "GMC";
`<GETSERIAL>>` then reads the counter's own 7-byte serial (which the GMC has even
though its USB bridge doesn't). Optional `serial:` pins one unit. Only ports whose
sysfs USB ID is 1a86:7523 are ever opened - never the PL2303, never the watch -
and opening a Nano's port resets it (Arduino auto-reset), only at (re)open time.
"""
import collections
import threading
import os
import serial
import glob
import time
from typing import Dict, Optional, Tuple
from .base import BaseSensor

# CH340 USB IDs used by every GMC-3xx unit we've encountered.
CH340_VID_PID = ('1a86', '7523')
GEIGER_SYMLINK = '/dev/geiger'


class RadiationSensor(BaseSensor):
    """GMC-300E Geiger counter radiation monitoring"""

    name = "radiation"
    description = "GMC-300E Geiger counter radiation monitoring (CPM, CPS, µSv/h)"
    version = "2.4"

    default_config = {
        'enabled': True,
        'mode': 'poll',            # 'poll' or 'heartbeat' (streaming, collector_v3)
        'heartbeat_bytes': 2,
        'usv_per_cpm': 0.0065,     # the unit's stored conversion (GETCFG, 2026-06-13)
        'interval': 5,
        'priority': 2,
        'device': 'auto',  # 'auto' or specific port like '/dev/geiger' (tried first)
        'verify_identity': True,   # ask <GETVER>> before using a port; scan all 1a86:7523 ports if needed
        'serial': None,            # optional: only accept the GMC whose <GETSERIAL>> matches (hex)
        'baud_rate': 57600,
        'timeout': 2
    }

    # GMC-300E packs status bits into the high two bits of the 16-bit count
    # response (GQ-RFC1201). Mask to the low 14 bits to recover the actual
    # count — without this you can see "CPS = 32769" (0x8001) for a single
    # detected count.
    _COUNT_MASK = 0x3FFF

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.serial = None
        self.port = None
        self._serial_lock = threading.Lock()
        self.identity = None          # {'port', 'version', 'serial'} from the last successful probe
        self._probed = False          # a probe just verified self.port; the next open may skip it

    def initialize(self) -> bool:
        """Initialize sensor and detect GMC-300E"""
        device_config = self.config.get('device', 'auto')

        if self.config.get('verify_identity', True):
            self.port = self._find_by_identity()
            self._probed = self.port is not None
            if self.port is None and device_config != 'auto':
                self.port = device_config     # not there yet: keep trying it (and the scan) at each open
        elif device_config == 'auto':
            self.port = self._find_gmc300e()
        else:
            self.port = device_config

        return self.port is not None

    # ---------- identity ----------

    def _candidates(self):
        """Configured device, /dev/geiger, then every ttyUSB that is a 1a86:7523 - as real paths, deduplicated."""
        out, seen = [], set()
        dev = self.config.get('device', 'auto')
        names = ([dev] if dev and dev != 'auto' else []) + [GEIGER_SYMLINK] + sorted(glob.glob('/dev/ttyUSB*'))
        for name in names:
            if not os.path.exists(name):
                continue
            real = os.path.realpath(name)
            if real not in seen and self._is_ch340(real):
                seen.add(real)
                out.append(real)
        return out

    def _find_by_identity(self) -> Optional[str]:
        want = self.config.get('serial')
        want = str(want).lower() if want else None
        for port in self._candidates():
            info = self._identify(port)
            if info and (want is None or info.get('serial') == want):
                self.identity = info
                return port
        return None

    @staticmethod
    def _read_upto(ser, n: int, budget: float) -> bytes:
        out, end = b'', time.time() + budget
        while len(out) < n and time.time() < end:
            out += ser.read(n - len(out))
        return out

    @staticmethod
    def _read_quiet(ser, budget: float, quiet: float = 0.25, limit: int = 64) -> bytes:
        """Read until nothing has arrived for `quiet` s (or budget/limit is reached)."""
        out, end, last = b'', time.time() + budget, time.time()
        while len(out) < limit and time.time() < end:
            chunk = ser.read(1)
            if chunk:
                out, last = out + chunk, time.time()
            elif out and time.time() - last >= quiet:
                break
        return out

    def _identify(self, port: str) -> Optional[Dict]:
        """Read-only probe: is this port a GMC? <HEARTBEAT0>> (in case a heartbeat was left on),
        <GETVER>> must answer "GMC...", then <GETSERIAL>> (7 bytes). None if not a GMC."""
        if not self._is_ch340(port):
            return None                   # sysfs check again: never open anything but a 1a86:7523
        try:
            ser = serial.Serial(port, baudrate=self.config.get('baud_rate', 57600), timeout=0.3,
                                write_timeout=0.5, rtscts=False, dsrdtr=False, xonxoff=False)
        except (serial.SerialException, OSError, ValueError):
            return None
        try:
            time.sleep(0.1)
            ser.write(b'<HEARTBEAT0>>')
            time.sleep(0.3)
            ser.reset_input_buffer()
            ser.write(b'<GETVER>>')
            # the spec says 14 bytes, but fw 4.81 answers "GMC-300E+V4Re 4.81" (18): read until quiet
            ver = self._read_quiet(ser, 1.0).decode('ascii', 'replace').strip('\x00 \r\n')
            if not ver.startswith('GMC'):
                return None
            ser.reset_input_buffer()
            ser.write(b'<GETSERIAL>>')
            sn = self._read_upto(ser, 7, 1.0)
            return {'port': port, 'version': ver, 'serial': sn.hex() if len(sn) == 7 else None}
        except (serial.SerialException, OSError):
            return None
        finally:
            try:
                ser.close()
            except Exception:
                pass

    def _find_gmc300e(self) -> Optional[str]:
        """Locate the GMC-300E without enumerating dangerous ttyUSB nodes.

        Order:
          1. /dev/geiger (udev symlink, the right answer in production)
          2. The hardware-discovery payload, if it tagged the device
          3. ttyUSB nodes whose USB metadata reports CH340 (1a86:7523)
        """
        if os.path.exists(GEIGER_SYMLINK):
            return GEIGER_SYMLINK

        # hardware is the full discovery dict; the typed list of serial
        # devices lives under 'serial'.
        if self.hardware and 'serial' in self.hardware:
            for device in self.hardware['serial']:
                if device.get('type') == 'geiger_counter' and device.get('chip') == 'CH340':
                    return device.get('device')

        for port in sorted(glob.glob('/dev/ttyUSB*')):
            if not self._is_ch340(port):
                continue
            try:
                ser = serial.Serial(port, self.config.get('baud_rate', 57600), timeout=0.5)
                ser.close()
                return port
            except (serial.SerialException, OSError):
                continue

        return None

    @staticmethod
    def _is_ch340(port: str) -> bool:
        """Resolve a ttyUSB node to its USB vid/pid via sysfs without opening it.

        Opening the wrong ttyUSB (e.g. the PL2303 empty-slot module) can hang
        the kernel — touching only sysfs is safe.
        """
        node = os.path.basename(port)
        sysfs = f'/sys/class/tty/{node}/device'
        try:
            real = os.path.realpath(sysfs)
        except OSError:
            return False

        # Walk up to the parent USB interface to find idVendor / idProduct.
        path = real
        for _ in range(6):
            vid_path = os.path.join(path, 'idVendor')
            pid_path = os.path.join(path, 'idProduct')
            if os.path.exists(vid_path) and os.path.exists(pid_path):
                try:
                    with open(vid_path) as f:
                        vid = f.read().strip().lower()
                    with open(pid_path) as f:
                        pid = f.read().strip().lower()
                    return (vid, pid) == CH340_VID_PID
                except OSError:
                    return False
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent
        return False

    def validate(self) -> Tuple[bool, str]:
        """Check if GMC-300E is available"""
        if not self.port:
            return False, "No GMC-300E device found"

        try:
            ser = serial.Serial(
                self.port,
                baudrate=self.config.get('baud_rate', 57600),
                timeout=0.5
            )
            ser.close()
            return True, f"GMC-300E on {self.port}"
        except Exception as e:
            return False, f"Cannot access {self.port}: {e}"

    def collect(self) -> Dict:
        """Collect radiation data from GMC-300E.

        Per-cycle behavior:
          - Opens the port lazily; tears down on any error so next call retries.
          - Total blocking budget = 2 * (response_timeout + 0.2s settle).
            Keep response_timeout strictly less than the collection interval.
        """
        # Cap per-call timeout so we can't ever exceed the configured interval.
        interval = float(self.config.get('interval', 5))
        max_per_read = max(0.5, min(float(self.config.get('timeout', 2)),
                                    (interval - 0.5) / 2.0))

        if not self._open_serial(timeout=max_per_read):
            return self._create_result(
                valid=False,
                errors=[f'Cannot open {self.port}']
            )

        try:
            cpm = self._get_cpm()
            cps = self._get_cps()
            battery_v = self._read_volt(self.serial)
        except Exception as e:
            # Any unexpected error: drop the handle so the next cycle gets a fresh one.
            self._close_serial()
            return self._create_result(
                valid=False,
                errors=[f'{type(e).__name__}: {e}']
            )

        if cpm is None:
            # Suspect device-wedged state — force reopen on next cycle.
            self._close_serial()
            return self._create_result(
                valid=False,
                errors=['No response to <GETCPM>>; reopening on next cycle']
            )

        usv_h = round(cpm * float(self.config.get('usv_per_cpm', 0.0065)), 4) if cpm else 0.0
        return self._create_result(
            valid=True,
            data={
                'cpm': cpm,
                'cps': cps,
                'usv_h': usv_h,
                'unit': 'µSv/h',
                'battery_v': battery_v
            },
            metadata={
                'device': self.port,
                'model': 'GMC-300E',
                **self._id_meta()
            }
        )

    def _id_meta(self) -> Dict:
        i = self.identity or {}
        return {k: v for k, v in (('gmc_version', i.get('version')), ('gmc_serial', i.get('serial'))) if v}

    # ---------- heartbeat (streaming) mode ----------

    STALL_S = 5.0          # no frame for this long -> the stream is broken, raise and let the collector restart it

    @staticmethod
    def _parse_volt(raw: bytes) -> Optional[float]:
        """<GETVOLT>> reply: one byte, tenths of a volt (GQ-RFC1201, GMC-300 series), or ASCII like '4.2v' on
        newer firmware. This is the counter's own battery voltage; the protocol has no readout of the tube's
        high voltage."""
        if not raw:
            return None
        if len(raw) == 1:
            return raw[0] / 10.0
        try:
            return float(raw.decode('ascii', 'ignore').lower().rstrip('v\r\n '))
        except ValueError:
            return None

    def _read_volt(self, ser) -> Optional[float]:
        """Ask for the battery voltage on an open, quiet port (heartbeat off)."""
        try:
            ser.reset_input_buffer()
            ser.write(b'<GETVOLT>>')
            return self._parse_volt(self._read_quiet(ser, 0.6, quiet=0.15, limit=8))
        except (serial.SerialException, OSError):
            return None

    def is_streaming(self) -> bool:
        return self.config.get('mode', 'poll') == 'heartbeat'

    def stream(self, emit, should_stop):
        """Run the heartbeat stream until should_stop() is true or the device fails.

        emit(result, started_unix) is called once per second of counts.
        Raises on device errors or a stall so the caller can back off and restart;
        always tries to turn the heartbeat off again before returning.
        """
        frame = int(self.config.get('heartbeat_bytes', 2))
        mask = self._COUNT_MASK if frame == 2 else 0x3FFFFFFF
        factor = float(self.config.get('usv_per_cpm', 0.0065))
        if not self._open_serial(timeout=0.25):
            raise IOError(f'cannot open {self.port}')
        window = collections.deque(maxlen=60)
        buf, n, last_rx, prev_t = bytearray(), 0, time.time(), None
        # the counter's battery voltage (owner, 2026-10-14): read once before the heartbeat starts and then every
        # volt_interval_s, pausing the heartbeat for ~1 s each time (a reply byte inside the 2-byte frame stream
        # would misalign it). The pause shows as a larger rx_gap_s on the next record.
        volt_every = float(self.config.get('volt_interval_s', 600))
        battery_v, volt_at = None, 0.0
        try:
            self._live().write(b'<HEARTBEAT0>>')   # a previous run may have left it on
            time.sleep(0.3)
            battery_v, volt_at = self._read_volt(self._live()), time.time()
            self._live().reset_input_buffer()
            self._live().write(b'<HEARTBEAT1>>')
            last_rx = time.time()
            while not should_stop():
                ser = self._live()
                if volt_every > 0 and time.time() - volt_at >= volt_every and not buf:
                    ser.write(b'<HEARTBEAT0>>')
                    time.sleep(0.3)
                    v = self._read_volt(ser)
                    if v is not None:
                        battery_v = v
                    volt_at = time.time()
                    ser.reset_input_buffer()
                    ser.write(b'<HEARTBEAT1>>')
                    continue
                chunk = ser.read(max(1, ser.in_waiting or 0))
                now = time.time()
                if chunk:
                    buf += chunk
                while len(buf) >= frame:
                    raw = int.from_bytes(bytes(buf[:frame]), 'big')
                    del buf[:frame]
                    n += 1
                    cps = raw & mask
                    window.append(cps)
                    cpm = sum(window) if len(window) == 60 else None
                    data = {'cps': cps, 'cpm': cpm, 'usv_h': round(cpm * factor, 4) if cpm is not None else None,
                            'unit': 'µSv/h', 'heartbeat_n': n,
                            'rx_gap_s': None if prev_t is None else round(now - prev_t, 3),
                            'battery_v': battery_v}
                    # GQ-RFC1201's two status bits; on this GMC-300E (fw 4.81) bit 15 is always set
                    data['status_bits'] = raw >> (frame * 8 - 2)
                    emit(self._create_result(valid=True, data=data,
                                             metadata={'device': self.port, 'model': 'GMC-300E', 'mode': 'heartbeat',
                                                       'cpm_source': 'sum of the last 60 heartbeat seconds',
                                                       **self._id_meta()}),
                         now - 1.0)
                    prev_t = last_rx = now
                if now - last_rx > self.STALL_S:
                    raise TimeoutError(f'no heartbeat frame for {now - last_rx:.1f} s')
        finally:
            ser = self.serial
            if ser is not None:
                try:
                    ser.write(b'<HEARTBEAT0>>')
                    ser.flush()
                except Exception:
                    pass
            self._close_serial()

    def _live(self):
        """The open port, or IOError if abort() closed it (possibly from another thread)."""
        ser = self.serial
        if ser is None or not ser.is_open:
            raise IOError('serial port closed (aborted)')
        return ser

    def abort(self):
        """Called from another thread when the stream has gone silent: closing the
        port makes a blocked read return with an error."""
        self._close_serial()

    def _open_serial(self, timeout: float) -> bool:
        """Lazy-open the serial port with conservative termios flags.

        We disable hardware/software flow control because the GMC-300E ignores
        them, and stale RTS/DTR can wedge a CH340 mid-session. Returns True
        if the port is ready to use.
        """
        if self.serial and self.serial.is_open:
            # Update timeout in case caller wants a tighter bound this cycle
            try:
                self.serial.timeout = timeout
                self.serial.write_timeout = timeout
            except Exception:
                self._close_serial()
                return False
            return True

        if self.config.get('verify_identity', True):
            # Every fresh open re-checks what is behind the port (a replug can hand the node or
            # by-id name to another CH340 device); skipped only right after initialize() probed it.
            if self._probed and self.port and os.path.exists(self.port):
                self._probed = False
            else:
                self._probed = False
                port = self._find_by_identity()
                if port is None:
                    return False
                self.port = port
        if not self.port or not os.path.exists(self.port):
            return False
        if not self._is_ch340(os.path.realpath(self.port)):
            return False                  # never open a non-CH340 node (the PL2303 freezes)

        try:
            self.serial = serial.Serial(
                self.port,
                baudrate=self.config.get('baud_rate', 57600),
                timeout=timeout,
                write_timeout=timeout,
                rtscts=False,
                dsrdtr=False,
                xonxoff=False,
            )
            time.sleep(0.1)  # Allow device to stabilize
            if not self.is_streaming():
                # A heartbeat left on (collector killed mid-stream) would corrupt every poll reply.
                # (stream() turns it off itself.)
                self.serial.write(b'<HEARTBEAT0>>')
                time.sleep(0.2)
                self.serial.reset_input_buffer()
            return True
        except Exception:
            self.serial = None
            return False

    def _close_serial(self):
        with self._serial_lock:
            ser, self.serial = self.serial, None
        if ser:
            try:
                ser.close()
            except Exception:
                pass

    def _send_command(self, command: str) -> bool:
        """Send command to device per GQ-RFC1201 protocol. Returns True on success."""
        if not (self.serial and self.serial.is_open):
            return False
        try:
            self.serial.reset_input_buffer()
            self.serial.write(command.encode('ascii'))
            return True
        except (serial.SerialException, OSError):
            return False

    def _get_cpm(self) -> Optional[int]:
        """Get current CPM (Counts Per Minute)"""
        if not self._send_command('<GETCPM>>'):
            return None
        try:
            data = self.serial.read(2)
            if len(data) == 2:
                return ((data[0] << 8) | data[1]) & self._COUNT_MASK
            return None
        except (serial.SerialException, OSError):
            return None

    def _get_cps(self) -> Optional[int]:
        """Get current CPS (Counts Per Second)"""
        if not self._send_command('<GETCPS>>'):
            return None
        try:
            data = self.serial.read(2)
            if len(data) == 2:
                return ((data[0] << 8) | data[1]) & self._COUNT_MASK
            return None
        except (serial.SerialException, OSError):
            return None

    def cleanup(self):
        """Close serial connection"""
        self._close_serial()

    def get_schema(self) -> Dict:
        """Describe radiation data format"""
        return {
            'cpm': 'integer - Counts Per Minute',
            'cps': 'integer - Counts Per Second',
            'usv_h': 'float - Radiation level in microsieverts per hour',
            'battery_v': "float - the counter's own battery voltage (<GETVOLT>>; not the tube voltage, which the "
                         "protocol does not expose); null if no reply",
            'volt_interval_s': 'config - seconds between voltage reads in heartbeat mode (default 600, 0 = never)',
            'heartbeat_n': 'integer - heartbeat mode only: running second number (gaps = missed seconds)',
            'rx_gap_s': 'float - heartbeat mode only: host time since the previous frame',
            'unit': 'string - Measurement unit (µSv/h)'
        }


if __name__ == '__main__':
    """Test radiation sensor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = RadiationSensor({'enabled': True, 'device': 'auto'})

    if sensor.initialize():
        print(f"Found device: {sensor.port}")

        is_valid, msg = sensor.validate()
        print(f"Validation: {is_valid} - {msg}\n")

        if is_valid:
            result = sensor.collect()
            print(json.dumps(result, indent=2))
            sensor.cleanup()
    else:
        print("No GMC-300E device found")
