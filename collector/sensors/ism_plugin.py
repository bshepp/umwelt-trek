#!/usr/bin/env python3
"""
ISM Band Sensor Plugin
315 / 433.92 MHz ISM band device decoding with rtl_433: weather stations,
tire-pressure sensors, meters, remotes, etc. Receive-only.

- The RTL-SDR is selected by **serial** (`serial`, passed as `-d :<serial>`);
  `device_index` is only a fallback when no serial is configured, since
  indices change with plug order.
- `frequencies` are visited in turn, one per collect (US tire sensors and many
  remotes are on 315 MHz; weather stations mostly on 433.92).
- Privacy: rtl_433 `id` fields identify individual devices. Tire-pressure
  sensor IDs in particular identify cars, whose owners don't know they
  broadcast. They are stored as salted hashes (`salt_file`), in line with the
  Bluetooth plugin. Set `hash_ids: false` to keep raw IDs.
- rtl_433's default decoder set is used. (v2.0 passed `-R 0`, which per
  `rtl_433 -h` *disables all decoders*, so it could never decode anything.)
"""
import hashlib
import os
import re
import secrets
import subprocess
import json
import time
import shutil
from typing import Dict, Tuple, List, Optional
from .base import BaseSensor, HardwareRequirement


class ISMSensor(BaseSensor):
    """ISM band (433 MHz) device detection using rtl_433"""

    name = "ism"
    description = "315/433 MHz ISM band decoding via rtl_433 (weather stations, TPMS, remotes, ...)"
    version = "2.1"
    # Lock name for the dongle this plugin uses; override per host in config
    # (`resources:`) to match whichever SDR `serial` points at.
    resources = ['rtl-sdr-flightaware']

    # Hardware requirements
    hardware_requirements = [
        HardwareRequirement(
            device_type='sdr',
            capabilities=['rx', 'freq_433_MHz'],
            preferred=['rtl-sdr'],
            exclusive=True
        )
    ]

    default_config = {
        'enabled': True,
        'interval': 30,
        'priority': 3,
        'device': 'rtl-sdr',
        'serial': None,             # RTL-SDR serial (preferred); e.g. 'SERIAL_HERE'
        'device_index': 0,          # fallback only when serial is unset
        'frequencies': [433.92e6],  # visited in turn, one per collect
        'duration': 5,
        'hash_ids': True,
        'salt_file': '~/.config/data_logger/device_salt',
    }

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.device_index = self.config.get('device_index', 0)
        self.serial = self.config.get('serial')
        freqs = self.config.get('frequencies') or [self.config.get('frequency', 433.92e6)]
        self.frequencies = [float(f) for f in freqs]
        self._freq_i = 0
        self._salt: Optional[str] = None

    def _device_arg(self) -> str:
        return f':{self.serial}' if self.serial else str(self.device_index)

    def _hash(self, value) -> Optional[str]:
        if value is None or not self.config.get('hash_ids', True):
            return value
        if self._salt is None:
            path = os.path.expanduser(self.config['salt_file'])
            try:
                with open(path) as f:
                    self._salt = f.read().strip()
            except OSError:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                self._salt = secrets.token_hex(16)
                with open(path, 'w') as f:
                    f.write(self._salt)
                os.chmod(path, 0o600)
        return 'h:' + hashlib.sha256((self._salt + 'ism:' + str(value)).encode()).hexdigest()[:12]

    def validate(self) -> Tuple[bool, str]:
        """Check if ISM band scanning is available"""
        # Check for rtl_433
        if not shutil.which('rtl_433'):
            return False, "rtl_433 not found (install with: sudo apt install rtl-433)"

        # List RTL-SDRs (rtl_test prints the device list before opening one)
        try:
            result = subprocess.run(['rtl_test', '-d', '999'], capture_output=True, text=True, timeout=5)
            output = result.stderr + result.stdout
        except subprocess.TimeoutExpired as e:
            output = (e.stderr or b'').decode(errors='replace') if isinstance(e.stderr, bytes) else (e.stderr or '')
        except Exception:
            return False, "Cannot access RTL-SDR"
        if 'Found 0 device' in output or 'Found' not in output:
            return False, "No RTL-SDR device found"
        if self.serial:
            if not re.search(rf'SN:\s*{re.escape(str(self.serial))}\b', output):
                return False, f"RTL-SDR with serial {self.serial} not attached"
            return True, f"RTL-SDR SN {self.serial}, {', '.join(f'{f / 1e6:g}' for f in self.frequencies)} MHz"
        return True, f"RTL-SDR device index {self.device_index} (no serial configured)"

    # rtl_433 reports these on stderr and then exits without decoding.
    _FAILURE_MARKERS = (
        'usb_claim_interface error',
        'No supported devices found',
        'Failed to open rtlsdr device',
        'unable to open',
        'Unable to open',
        'No device matching',
        'rtlsdr_open failed',
    )

    @classmethod
    def _radio_failed(cls, stderr_text):
        return any(m.lower() in (stderr_text or '').lower() for m in cls._FAILURE_MARKERS)

    @staticmethod
    def _first_error_line(stderr_text):
        for line in (stderr_text or '').splitlines():
            line = line.strip()
            if line and not line.startswith('rtl_433 version') and 'Use "-F log"' not in line:
                return line[:200]
        return ''

    def collect(self) -> Dict:
        """Scan for ISM band devices on 433 MHz"""
        try:
            duration = self.config.get('duration', 5)
            freq = self.frequencies[self._freq_i % len(self.frequencies)]
            self._freq_i += 1

            # Use rtl_433 to decode ISM band signals
            cmd = [
                'timeout', str(duration),
                'rtl_433',
                '-d', self._device_arg(),
                '-f', str(int(freq)),
                '-F', 'json',   # JSON output
                '-M', 'level',  # include signal level (rssi/snr)
            ]

            devices = []
            device_types = set()

            # stderr is CAPTURED, not discarded. Until 2026-09-23 it went to
            # DEVNULL, which meant an rtl_433 that never started -- busy device,
            # bad arguments, driver conflict -- produced a clean
            # {"device_count": 0} record indistinguishable from "listened
            # carefully and heard nothing". The plugin could not report its own
            # failure, so a silent radio and a quiet band looked identical for
            # the whole history of this project.
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True
            )

            try:
                for line in proc.stdout:
                    if not line.strip():
                        continue

                    try:
                        # Parse JSON output from rtl_433
                        data = json.loads(line)

                        # Extract device information
                        device = {
                            'time': data.get('time'),
                            'model': data.get('model', 'Unknown'),
                            'id': self._hash(data.get('id')),
                            'channel': data.get('channel'),
                            'protocol': data.get('protocol')
                        }

                        # Add sensor data if available
                        if 'temperature_C' in data:
                            device['temperature'] = data['temperature_C']
                        if 'humidity' in data:
                            device['humidity'] = data['humidity']
                        if 'pressure_hPa' in data:
                            device['pressure'] = data['pressure_hPa']
                        if 'wind_avg_km_h' in data:
                            device['wind_speed'] = data['wind_avg_km_h']
                        if 'rain_mm' in data:
                            device['rain'] = data['rain_mm']
                        if 'battery_ok' in data:
                            device['battery_ok'] = data['battery_ok']
                        if 'pressure_kPa' in data:  # TPMS
                            device['tire_pressure_kpa'] = data['pressure_kPa']

                        # Signal strength
                        if 'rssi' in data:
                            device['rssi'] = data['rssi']
                        if 'snr' in data:
                            device['snr'] = data['snr']

                        devices.append(device)
                        device_types.add(device['model'])

                    except json.JSONDecodeError:
                        continue

            finally:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    proc.kill()

            stderr_text = ''
            try:
                stderr_text = (proc.stderr.read() or '') if proc.stderr else ''
            except Exception:
                pass
            finally:
                try:
                    proc.stderr.close()
                except Exception:
                    pass

            # `timeout` kills rtl_433 with SIGTERM at the end of a normal dwell,
            # so 124 and the negative signal codes are the expected exits.
            rc = proc.returncode
            expected_exit = rc in (0, 124, -15, 143, None)
            failed = self._radio_failed(stderr_text) or not expected_exit
            if failed:
                detail = self._first_error_line(stderr_text) or f'rtl_433 exited {rc}'
                return self._create_result(
                    valid=False,
                    errors=[f'rtl_433 did not run: {detail}'],
                    metadata={
                        'frequency_mhz': freq / 1e6,
                        'duration': duration,
                        'device': self._device_arg(),
                        'returncode': rc,
                        'stderr_tail': stderr_text.strip()[-300:],
                    }
                )

            # Summarize findings
            summary = {
                'device_count': len(devices),
                'unique_models': list(device_types),
                'devices': devices[:10]  # Limit to 10 devices
            }

            # Count device categories
            categories = {
                'weather_stations': 0,
                'temperature_sensors': 0,
                'remote_controls': 0,
                'motion_sensors': 0,
                'tpms': 0,
                'other': 0
            }

            for device in devices:
                model = device.get('model', '').lower()
                if 'tpms' in model or 'tire_pressure_kpa' in device:
                    categories['tpms'] += 1
                elif any(x in model for x in ['weather', 'ws', 'wh']):
                    categories['weather_stations'] += 1
                elif any(x in model for x in ['temp', 'thermo', 'th']):
                    categories['temperature_sensors'] += 1
                elif any(x in model for x in ['remote', 'rc', 'btn', 'button']):
                    categories['remote_controls'] += 1
                elif any(x in model for x in ['motion', 'pir']):
                    categories['motion_sensors'] += 1
                else:
                    categories['other'] += 1

            summary['categories'] = categories

            return self._create_result(
                valid=True,
                data=summary,
                metadata={
                    'frequency_mhz': freq / 1e6,
                    'duration': duration,
                    'device': self._device_arg(),
                    # Present and zero means the radio really did listen. An
                    # absent/invalid result means it did not.
                    'radio_ok': True,
                    'listened_seconds': duration,
                }
            )

        except subprocess.TimeoutExpired:
            return self._create_result(
                valid=True,
                data={'device_count': 0, 'devices': []},
                metadata={'timeout': True}
            )
        except Exception as e:
            return self._create_result(
                valid=False,
                errors=[str(e)]
            )

    def get_schema(self) -> Dict:
        """Describe ISM data format"""
        return {
            'device_count': 'integer - Number of devices detected',
            'unique_models': ['string - List of unique device models'],
            'devices': [{
                'time': 'string - Detection timestamp',
                'model': 'string - Device model/type',
                'id': 'string - salted hash of the rtl_433 device ID (raw if hash_ids is false)',
                'tire_pressure_kpa': 'float - TPMS pressure (optional)',
                'channel': 'integer - RF channel (optional)',
                'temperature': 'float - Temperature in Celsius (optional)',
                'humidity': 'float - Humidity percentage (optional)',
                'pressure': 'float - Pressure in hPa (optional)',
                'rssi': 'float - Signal strength',
                'battery_ok': 'boolean - Battery status (optional)'
            }],
            'categories': {
                'weather_stations': 'integer',
                'temperature_sensors': 'integer',
                'remote_controls': 'integer',
                'motion_sensors': 'integer',
                'tpms': 'integer',
                'other': 'integer'
            }
        }


if __name__ == '__main__':
    """Test ISM sensor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = ISMSensor({'enabled': True, 'device_index': 0})

    # Validate
    is_valid, msg = sensor.validate()
    print(f"Validation: {is_valid} - {msg}\n")

    if is_valid:
        print("Scanning ISM band (433 MHz) for 5 seconds...")
        result = sensor.collect()
        print(json.dumps(result, indent=2))