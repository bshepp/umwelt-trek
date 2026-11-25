#!/usr/bin/env python3
"""
ADS-B Sensor Plugin
Aircraft transponder decoder on 1090 MHz
Uses RTL-SDR with ADS-B filter (FlightAware dongle)

Since 3.0 the decoder is readsb, running continuously on the stick while the
collector runs; each collect() reads its JSON summary. rtl_adsb (5 s bursts,
no error correction, long frames only) is the fallback when readsb is not
built. Side by side on 2026-10-10 (90 s each, twice, same gain): readsb 269
and 25 messages, rtl_adsb 1 and 6 intact frames. Build: docs/ADSB.md.
"""
import json
import os
import re
import signal
import subprocess
import time
import shutil
from typing import Dict, Optional, Tuple
from .base import BaseSensor, HardwareRequirement


# FlightAware Pro Stick (Plus) ships with an SN whose hex literally
# encodes "1090" for ADS-B. Selecting by SN is plug-order-independent.
FLIGHTAWARE_SERIAL = 'SERIAL_HERE'   # set `serial:` in the config to your stick's serial

# Downlink formats whose first 24 bits after the format byte are the sender's
# address in the clear, and whose checksum is not overlaid with anything:
# 17 = ADS-B from a Mode S transponder, 18 = ADS-B/TIS-B from other equipment.
ADDRESSED_FORMATS = (17, 18)


def modes_crc(hex_data: str) -> int:
    """Mode S 24-bit checksum remainder of a whole frame; 0 = intact."""
    rem = 0
    for byte in bytes.fromhex(hex_data):
        rem ^= byte << 16
        for _ in range(8):
            rem <<= 1
            if rem & 0x1000000:
                rem ^= 0x1FFF409
    return rem & 0xFFFFFF


def summarise_frames(frames) -> Dict:
    """Sort (time, hex) frames from rtl_adsb into aircraft and noise.

    rtl_adsb prints every bit pattern that follows something preamble-like;
    it does not check the checksum. On 2026-10-10 at a window 275 of
    277 frames failed it (random bits: their "addresses" never repeated).
    Only frames with an intact checksum and a format that carries the address
    in the clear count as an aircraft; the rest are counted, not kept.
    """
    aircraft: Dict[str, Dict] = {}
    raw = rejected = other = 0
    for when, hex_data in frames:
        raw += 1
        try:
            intact = len(hex_data) == 28 and modes_crc(hex_data) == 0
        except ValueError:
            intact = False
        if not intact:
            rejected += 1
            continue
        if int(hex_data[:2], 16) >> 3 not in ADDRESSED_FORMATS:
            other += 1
            continue
        icao = hex_data[2:8].lower()
        entry = aircraft.setdefault(icao, {
            'icao': icao,
            'messages': 0,
            'first_seen': when,
            'last_seen': when,
            'raw_hex': hex_data,  # First message sample
        })
        entry['messages'] += 1
        entry['last_seen'] = when
    aircraft_list = sorted(aircraft.values(), key=lambda x: x['messages'], reverse=True)
    return {
        'aircraft_count': len(aircraft_list),
        'aircraft': aircraft_list[:20],  # Top 20 aircraft
        'total_messages': sum(a['messages'] for a in aircraft_list),
        'raw_frames': raw,
        'crc_failed': rejected,
        'other_format': other,
    }


class ADSBSensor(BaseSensor):
    """ADS-B aircraft transponder tracking on 1090 MHz"""

    name = "adsb"
    description = "ADS-B aircraft tracking (1090 MHz)"
    version = "3.0"
    resources = ['rtl-sdr-flightaware']

    # Hardware requirements
    hardware_requirements = [
        HardwareRequirement(
            device_type='sdr',
            capabilities=['rx', 'freq_1090_MHz'],
            preferred=['rtl-sdr'],
            exclusive=True
        )
    ]

    default_config = {
        'enabled': True,
        'interval': 10,
        'priority': 2,
        'device': 'rtl-sdr',
        'device_index': 'auto',  # 'auto' or specific index
        'frequency': 1090.0e6,
        'duration': 5,             # rtl_adsb fallback only
        'gain': 40,                # rtl_adsb fallback only
        'decoder': 'readsb',       # 'readsb' (continuous) or 'rtl_adsb' (bursts)
        'readsb_path': '~/tools/readsb/readsb',
        'readsb_gain': 'auto',     # readsb adjusts it to the strong-signal share
    }

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.flightaware_serial = config.get('serial', FLIGHTAWARE_SERIAL)
        self.device_index: Optional[int] = None
        self.readsb_path = os.path.expanduser(
            config.get('readsb_path', self.default_config['readsb_path']))
        self.decoder = config.get('decoder', 'readsb')
        if self.decoder == 'readsb' and not os.access(self.readsb_path, os.X_OK):
            self.decoder = 'rtl_adsb'
        self._proc: Optional[subprocess.Popen] = None
        self._json_dir = os.path.join(
            os.environ.get('XDG_RUNTIME_DIR', '/tmp'), 'data_logger_readsb')
        self._last_total: Optional[int] = None
        self._last_read: Optional[float] = None
        self._starts = 0

    # ---- readsb, running continuously -------------------------------------

    def _stop_stale(self):
        """Stop a readsb left behind by a collector that was killed hard.

        Only the PID this plugin recorded, and only if that process still
        runs our readsb binary (never a search by name).
        """
        pid_file = os.path.join(self._json_dir, 'readsb.pid')
        try:
            pid = int(open(pid_file).read().strip())
            exe = os.readlink(f'/proc/{pid}/exe')
        except (OSError, ValueError):
            return
        if os.path.realpath(exe) != os.path.realpath(self.readsb_path):
            return
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(30):
                os.kill(pid, 0)
                time.sleep(0.1)
        except OSError:
            pass

    def _start_readsb(self) -> bool:
        os.makedirs(self._json_dir, mode=0o700, exist_ok=True)
        self._stop_stale()
        for name in ('aircraft.json', 'stats.json'):
            try:
                os.unlink(os.path.join(self._json_dir, name))
            except OSError:
                pass

        # No PR_SET_PDEATHSIG here: it follows the thread that forked, and the
        # collector runs each collect() in a short-lived thread, so readsb died
        # after every read. cleanup() stops it; _stop_stale() covers a hard kill.
        cmd = [self.readsb_path, '--device-type', 'rtlsdr',
               '--device', str(self.flightaware_serial),
               '--gain', str(self.config.get('readsb_gain', 'auto')),
               '--quiet', '--write-json', self._json_dir, '--write-json-every', '1']
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL,
                                          start_new_session=True)
        except OSError:
            self._proc = None
            return False
        with open(os.path.join(self._json_dir, 'readsb.pid'), 'w') as f:
            f.write(str(self._proc.pid))
        self._starts += 1
        self._last_total = None
        self._last_read = None
        return True

    def _collect_readsb(self) -> Dict:
        if self._proc is None or self._proc.poll() is not None:
            started = self._start_readsb()
            return self._create_result(
                valid=False,
                errors=['readsb started, first summary on the next read' if started
                        else 'readsb could not be started'])
        try:
            with open(os.path.join(self._json_dir, 'aircraft.json')) as f:
                summary = json.load(f)
        except (OSError, ValueError) as e:
            return self._create_result(valid=False, errors=[f'no readsb summary yet: {e}'])
        try:
            with open(os.path.join(self._json_dir, 'stats.json')) as f:
                stats = json.load(f)
        except (OSError, ValueError):
            stats = {}

        now = summary.get('now', time.time())
        if time.time() - now > 30:
            return self._create_result(valid=False, errors=['readsb summary is stale'])
        window = now - self._last_read if self._last_read else self.config.get('interval', 10)
        self._last_read = now
        total = summary.get('messages', 0)
        new_messages = total - self._last_total if self._last_total is not None else None
        self._last_total = total

        keep = ('type', 'flight', 'alt_baro', 'alt_geom', 'gs', 'track', 'baro_rate',
                'squawk', 'category', 'lat', 'lon', 'seen_pos', 'messages', 'seen', 'rssi')
        heard = []
        for a in summary.get('aircraft', []):
            if a.get('seen', 1e9) > window:
                continue
            entry = {'icao': a.get('hex')}
            for key in keep:
                if key in a:
                    entry[key] = a[key].strip() if key == 'flight' else a[key]
            heard.append(entry)
        heard.sort(key=lambda x: x.get('rssi', -99), reverse=True)

        minute = (stats.get('last1min') or {}).get('local') or {}
        return self._create_result(
            valid=True,
            data={
                'aircraft_count': len(heard),
                'aircraft': heard[:40],
                'with_position': sum(1 for a in heard if 'lat' in a),
                'total_messages': new_messages,
                'tracked': len(summary.get('aircraft', [])),
                'window_s': round(window, 1),
                'gain_db': stats.get('gain_db'),
                'signal_dbfs': minute.get('signal'),
                'noise_dbfs': minute.get('noise'),
                'strong_signals_1min': minute.get('strong_signals'),
            },
            metadata={
                'frequency_mhz': 1090.0,
                'decoder': 'readsb',
                'serial': self.flightaware_serial,
                'readsb_starts': self._starts,
            }
        )

    def cleanup(self):
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    def initialize(self) -> bool:
        """Find the FlightAware RTL-SDR (or whatever device_index says)."""
        device_config = self.config.get('device_index', 'auto')

        if device_config == 'auto':
            self.device_index = self._find_adsb_rtlsdr()
        else:
            self.device_index = device_config

        return self.device_index is not None

    def _find_adsb_rtlsdr(self) -> Optional[int]:
        """Locate the FlightAware Pro Stick by USB serial number.

        The Pro Stick (Plus) ships with the SN encoding "1090" (e.g.
        ``SERIAL_HERE``); falling back, we accept any explicit
        FlightAware/E4000 hint. Only with `allow_any_rtlsdr: true` does it
        fall back to device 0 (degraded: no 1090 MHz filter). Otherwise it
        returns None: a missing Pro Stick must not grab another plugin's
        dongle (on the laptop 2026-09-22 device 0 was the ISM NESDR).
        `rtl_test -d 999` lists the dongles without opening any of them.
        """
        try:
            result = subprocess.run(
                ['rtl_test', '-d', '999'],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (subprocess.SubprocessError, FileNotFoundError):
            return None

        output = result.stderr + '\n' + result.stdout
        index_re = re.compile(r'^\s*(\d+):\s')
        sn_token = f'SN: {self.flightaware_serial}'

        current_index: Optional[int] = None
        fallback_index: Optional[int] = None
        for line in output.splitlines():
            match = index_re.match(line)
            if match:
                current_index = int(match.group(1))
            if current_index is None:
                continue
            if sn_token in line:
                return current_index
            if 'E4000' in line or 'flightaware' in line.lower():
                fallback_index = current_index

        if fallback_index is not None:
            return fallback_index
        return 0 if self.config.get('allow_any_rtlsdr', False) else None

    def validate(self) -> Tuple[bool, str]:
        """Check if ADS-B reception is available"""
        # Check for rtl_adsb
        if self.decoder != 'readsb' and not shutil.which('rtl_adsb'):
            return False, "rtl_adsb not found (install rtl-sdr package)"

        # List RTL-SDRs without opening one (plain `rtl_test` would grab device 0)
        try:
            result = subprocess.run(
                ['rtl_test', '-d', '999'],
                capture_output=True,
                text=True,
                timeout=5
            )
            # Check stderr since rtl_test outputs there
            output = result.stderr + result.stdout
            if 'Found' not in output:
                return False, "No RTL-SDR device found"
            if 'Found 0 device' in output:
                return False, "No RTL-SDR device found"
        except subprocess.TimeoutExpired:
            # Timeout is OK - means device was found and started sampling
            pass
        except Exception:
            return False, "Cannot access RTL-SDR"

        if self.device_index is None:
            self.initialize()
        if self.device_index is None:
            return False, f"FlightAware RTL-SDR (SN {self.flightaware_serial}) not attached"

        return True, (f"RTL-SDR device {self.device_index} (SN {self.flightaware_serial}) "
                      f"available, decoder {self.decoder}")

    def collect(self) -> Dict:
        """Aircraft heard since the last read (readsb) or in a 5 s burst (rtl_adsb)"""
        if self.decoder == 'readsb':
            return self._collect_readsb()
        try:
            duration = self.config.get('duration', 5)
            gain = self.config.get('gain', 40)

            # Use rtl_adsb to receive 1090 MHz ADS-B messages
            cmd = [
                'rtl_adsb',
                '-d', str(self.device_index),
                '-g', str(gain)
            ]

            frames = []

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True
            )

            try:
                start_time = time.time()
                while time.time() - start_time < duration:
                    line = proc.stdout.readline()
                    if not line:
                        break

                    # Mode-S frames, format: *hexdata;
                    if line.startswith('*') and line.endswith(';\n'):
                        frames.append((time.time(), line[1:-2]))

            finally:
                # Clean up process
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    proc.kill()

            return self._create_result(
                valid=True,
                data=summarise_frames(frames),
                metadata={
                    'frequency_mhz': 1090.0,
                    'decoder': 'rtl_adsb',
                    'duration': duration,
                    'device_index': self.device_index,
                    'gain': gain
                }
            )

        except subprocess.TimeoutExpired:
            return self._create_result(
                valid=False,
                errors=['Capture timeout']
            )
        except Exception as e:
            return self._create_result(
                valid=False,
                errors=[str(e)]
            )

    def get_schema(self) -> Dict:
        """Describe ADS-B data format"""
        return {
            'aircraft_count': 'integer - Aircraft heard since the previous read (readsb) / in the burst (rtl_adsb)',
            'with_position': 'integer - of those, how many with a decoded position (readsb)',
            'tracked': 'integer - aircraft readsb currently tracks (heard in the last 60 s)',
            'window_s': 'float - seconds since the previous read (readsb)',
            'gain_db': 'float - tuner gain readsb chose',
            'signal_dbfs': 'float - mean message level, last minute',
            'noise_dbfs': 'float - noise level, last minute',
            'aircraft': [{
                'icao': 'string - ICAO 24-bit aircraft address (hex)',
                'messages': 'integer - Number of messages received',
                'first_seen': 'float - Unix timestamp of first detection',
                'last_seen': 'float - Unix timestamp of last detection',
                'raw_hex': 'string - Sample Mode-S message (hex)'
            }],
            'total_messages': 'integer - Checksum-verified ADS-B messages (before 2.2: every frame, noise included)',
            'raw_frames': 'integer - Every frame rtl_adsb printed',
            'crc_failed': 'integer - Frames with a bad checksum (noise or damaged)',
            'other_format': 'integer - Intact frames of a format without a clear address'
        }


if __name__ == '__main__':
    """Test ADS-B sensor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = ADSBSensor({'enabled': True, 'device_index': 'auto'})

    # Initialize
    sensor.initialize()

    # Validate
    is_valid, msg = sensor.validate()
    print(f"Validation: {is_valid} - {msg}\n")

    if is_valid:
        print("Scanning for aircraft (5 seconds)...")
        result = sensor.collect()
        print(json.dumps(result, indent=2))