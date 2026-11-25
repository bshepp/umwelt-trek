#!/usr/bin/env python3
"""
AIS Sensor Plugin
Marine vessel transponder decoder using HackRF One
Monitors 161.975 MHz and 162.025 MHz for AIS transponders

3.0 (2026-10-11): the decoder is AIS-catcher, which takes the HackRF directly
and both channels at once. Up to 2.0 raw samples were piped into gnuais, a
sound-card decoder that read the frequency as a file name and exited at once;
the plugin wrote valid zero-vessel records regardless (all 34,203 of them,
2026-09-24 to 10-10). A decoder that fails now gives an invalid record.
Build and details: docs/AIS.md.
"""
import json
import os
import re
import subprocess
import shutil
from typing import Dict, Tuple, List
from .base import BaseSensor, HardwareRequirement


KEEP = ('type', 'channel', 'lat', 'lon', 'speed', 'course', 'heading', 'status',
        'shipname', 'callsign', 'shiptype', 'destination', 'signalpower', 'ppm')


def summarise_messages(lines) -> Dict:
    """Turn AIS-catcher's JSON lines (-o 5) into one record's data."""
    messages = []
    for line in lines:
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            messages.append(json.loads(line))
        except ValueError:
            pass
    vessels: Dict = {}
    for m in messages:
        mmsi = m.get('mmsi')
        if mmsi is None:
            continue
        v = vessels.setdefault(mmsi, {'mmsi': mmsi, 'messages': 0})
        v['messages'] += 1
        for key in KEEP:
            if m.get(key) is not None:
                v[key] = m[key]
    vessels_list = sorted(vessels.values(), key=lambda v: v['messages'], reverse=True)
    return {
        'vessel_count': len(vessels_list),
        'vessels': vessels_list[:40],
        'nmea_count': len(messages),
        'activity_detected': bool(messages),
    }


class AISSensor(BaseSensor):
    """AIS (Automatic Identification System) marine vessel tracking"""

    name = "ais"
    description = "AIS marine vessel transponder decoder (161.975 MHz)"
    version = "3.1"
    resources = ['hackrf']

    # Hardware requirements
    hardware_requirements = [
        HardwareRequirement(
            device_type='sdr',
            capabilities=['rx', 'freq_161_975_MHz'],
            preferred=['hackrf'],
            exclusive=True
        )
    ]

    default_config = {
        'enabled': True,
        'interval': 60,
        'priority': 3,
        'device': 'hackrf',
        'frequency': 161.975e6,
        'sample_rate': 2.0e6,
        'duration': 20,
        'decoder': 'AIS-catcher',
        'decoder_path': '~/tools/AIS-catcher/build/AIS-catcher',
        'lna_gain': 32,
        'vga_gain': 32,
        'amp_enable': True
    }

    def _decoder(self) -> str:
        return os.path.expanduser(
            self.config.get('decoder_path', self.default_config['decoder_path']))

    def _hackrf_serial(self) -> str:
        """The HackRF's serial number, without holding the device open."""
        try:
            out = subprocess.run(['hackrf_info'], capture_output=True, text=True, timeout=5)
        except (subprocess.SubprocessError, FileNotFoundError):
            return ''
        match = re.search(r'Serial number:\s*([0-9a-fA-F]+)', out.stdout + out.stderr)
        return match.group(1) if match else ''

    def _rtl_present(self, serial: str) -> bool:
        """Is the RTL-SDR with this serial attached? Lists without opening any."""
        try:
            out = subprocess.run(['rtl_test', '-d', '999'], capture_output=True, text=True, timeout=10)
        except (subprocess.SubprocessError, FileNotFoundError):
            return False
        return f'SN: {serial}' in (out.stderr + out.stdout)

    def _device_args(self) -> Tuple[List[str], str]:
        """AIS-catcher arguments selecting the receiver by serial, or ([], reason).

        Always a serial number: AIS-catcher also lists every serial port as a
        possible input (the PL2303 among them) and must never be left to choose
        a device by itself.
        """
        if str(self.config.get('device', 'hackrf')).lower().startswith('rtl'):
            serial = str(self.config.get('serial') or '')
            if not serial:
                return [], 'ais on an RTL-SDR needs `serial` in the config'
            if not self._rtl_present(serial):
                return [], f'RTL-SDR with serial {serial} not attached'
            return ['-d', serial, '-gr', 'TUNER', str(self.config.get('tuner_gain', 'auto')),
                    'RTLAGC', 'off'], f'RTL-SDR {serial}'
        serial = self._hackrf_serial()
        if not serial:
            return [], 'HackRF One not detected'
        return ['-d', serial,
                '-gf', 'LNA', str(self.config.get('lna_gain', 32)),
                'VGA', str(self.config.get('vga_gain', 32)),
                'PREAMP', 'on' if self.config.get('amp_enable', True) else 'off'], 'HackRF'

    def validate(self) -> Tuple[bool, str]:
        """Check if AIS decoding is available"""
        if not os.access(self._decoder(), os.X_OK):
            return False, f"AIS-catcher not built at {self._decoder()} (docs/AIS.md)"
        args, what = self._device_args()
        if not args:
            return False, what
        return True, f"{what} and AIS-catcher available"

    def collect(self) -> Dict:
        """Listen on both AIS channels for `duration` seconds"""
        duration = int(self.config.get('duration', 20))
        device_args, what = self._device_args()
        if not device_args:
            return self._create_result(valid=False, errors=[what])
        cmd = [self._decoder()] + device_args + ['-T', str(duration), '-o', '5']
        try:
            run = subprocess.run(cmd, capture_output=True, text=True, timeout=duration + 20)
        except subprocess.TimeoutExpired:
            return self._create_result(valid=False, errors=['AIS-catcher did not stop in time'])
        except OSError as e:
            return self._create_result(valid=False, errors=[str(e)])

        # AIS-catcher ends a -T run with a non-zero exit code; what tells a
        # real listen from a failure is that it ran out the time (a missing
        # or busy device ends it at once with an error instead).
        listened = 'Stop triggered by timeout' in run.stderr
        if not listened:
            tail = ' | '.join((run.stderr or run.stdout).strip().splitlines()[-3:])
            return self._create_result(
                valid=False,
                errors=[f'AIS-catcher exit {run.returncode}: {tail[:300]}'])

        return self._create_result(
            valid=True,
            data=summarise_messages(run.stdout.splitlines()),
            metadata={
                'frequency_mhz': [161.975, 162.025],
                'duration': duration,
                'decoder': 'AIS-catcher',
                'receiver': what,
            }
        )

    def get_schema(self) -> Dict:
        """Describe AIS data format"""
        return {
            'vessel_count': 'integer - Distinct transmitters (MMSI) heard in this listen',
            'vessels': [{
                'mmsi': 'integer - the transmitter\'s identity (ships, base stations, buoys)',
                'messages': 'integer - messages from it in this listen',
                'type': 'integer - AIS message type of its last message',
                'channel': 'string - A (161.975 MHz) or B (162.025 MHz)',
                'lat/lon/speed/course/heading': 'as broadcast, when present',
                'shipname/callsign/destination': 'as broadcast (static messages only)',
                'signalpower': 'float - dB, AIS-catcher\'s level estimate',
                'ppm': 'float - frequency offset',
            }],
            'nmea_count': 'integer - Messages decoded in this listen',
            'activity_detected': 'boolean - Whether any message was decoded'
        }


if __name__ == '__main__':
    """Test AIS sensor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = AISSensor({'enabled': True})

    # Validate
    is_valid, msg = sensor.validate()
    print(f"Validation: {is_valid} - {msg}\n")

    if is_valid:
        print("Listening for AIS (both channels)...")
        result = sensor.collect()
        print(json.dumps(result, indent=2))