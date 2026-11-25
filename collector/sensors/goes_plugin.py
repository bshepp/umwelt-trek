#!/usr/bin/env python3
"""
GOES Satellite Sensor Plugin
GOES weather satellite signal detection on 1694.1 MHz
Note: Often detects local interference instead of satellite
"""
import subprocess
import time
import shutil
import statistics
from typing import Dict, Tuple
from .base import BaseSensor, HardwareRequirement


class GOESSensor(BaseSensor):
    """GOES weather satellite signal detection"""

    name = "goes"
    resources = ['rtl-sdr-smartee']
    description = "GOES weather satellite signal detection (1694.1 MHz)"
    version = "2.0"

    hardware_requirements = [
        HardwareRequirement(
            device_type='sdr',
            capabilities=['rx', 'freq_1694_MHz'],
            preferred=['rtl-sdr'],
            exclusive=True
        )
    ]

    default_config = {
        'enabled': True,
        'interval': 60,
        'priority': 5,
        'device': 'rtl-sdr',
        'device_index': 1,
        'frequency': 1694.1e6,  # GOES-16/17 downlink
        'duration': 10
    }

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        # rtl_* tools take a serial number for -d as well as an index; a serial does not depend on plug order
        self.device_index = config.get('serial') or config.get('device_index', 1)

    def validate(self) -> Tuple[bool, str]:
        """Check if GOES reception is available"""
        if not shutil.which('rtl_power'):
            return False, "rtl_power not found (install rtl-sdr package)"

        try:
            result = subprocess.run(
                ['rtl_test'],
                capture_output=True,
                text=True,
                timeout=1
            )
            output = result.stderr + result.stdout
            if 'Found' not in output:
                return False, "No RTL-SDR device found"
            if 'Found 0 device' in output:
                return False, "No RTL-SDR device found"
        except subprocess.TimeoutExpired:
            # Timeout is OK - device found
            pass
        except (subprocess.SubprocessError, OSError):
            return False, "Cannot access RTL-SDR"

        return True, f"RTL-SDR device {self.device_index} available"

    def collect(self) -> Dict:
        """Detect GOES satellite signal or interference"""
        try:
            freq = self.config.get('frequency', 1694.1e6)
            if isinstance(freq, str):
                freq = float(freq)
            duration = self.config.get('duration', 10)

            # Use rtl_power to measure signal strength
            cmd = [
                'rtl_power',
                '-d', str(self.device_index),
                '-f', f'{freq-1e6}:{freq+1e6}:10k',  # ±1 MHz around center
                '-i', '1',  # 1 second integration
                '-1',  # Single pass
                '-g', '40'  # Gain
            ]

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True
            )

            # Collect power measurements
            measurements = []
            center_power = None
            noise_floor = None

            try:
                start_time = time.time()
                while time.time() - start_time < duration:
                    line = proc.stdout.readline()
                    if not line:
                        break

                    # Parse rtl_power output
                    # Format: date, time, Hz low, Hz high, Hz step, samples, dB, dB, ...
                    parts = line.strip().split(',')
                    if len(parts) > 6:
                        try:
                            freq_low = float(parts[2])
                            freq_high = float(parts[3])
                            power_values = [float(x) for x in parts[6:] if x]

                            if power_values:
                                # Check if this includes our center frequency
                                if freq_low <= freq <= freq_high:
                                    center_idx = int((freq - freq_low) / 10000)
                                    if 0 <= center_idx < len(power_values):
                                        center_power = power_values[center_idx]

                                measurements.extend(power_values)

                        except (ValueError, IndexError):
                            continue

            finally:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)

            # Analyze signal
            if measurements:
                avg_power = statistics.mean(measurements)
                max_power = max(measurements)
                min_power = min(measurements)
                noise_floor = statistics.median(sorted(measurements)[:len(measurements)//4])

                # Determine if signal is present
                signal_detected = False
                signal_type = 'none'

                if center_power and noise_floor:
                    snr = center_power - noise_floor
                    if snr > 10:  # 10 dB above noise
                        signal_detected = True
                        # GOES signal is typically steady
                        # Local interference often varies more
                        if max_power - min_power < 5:
                            signal_type = 'steady_carrier'
                        else:
                            signal_type = 'variable_interference'

                return self._create_result(
                    valid=True,
                    data={
                        'signal_detected': signal_detected,
                        'signal_type': signal_type,
                        'center_power_dbm': center_power,
                        'noise_floor_dbm': noise_floor,
                        'snr_db': center_power - noise_floor if center_power and noise_floor else None,
                        'avg_power_dbm': avg_power,
                        'max_power_dbm': max_power,
                        'measurement_count': len(measurements)
                    },
                    metadata={
                        'frequency_mhz': freq / 1e6,
                        'duration': duration,
                        'device_index': self.device_index,
                        'note': 'Often detects local 1.7GHz interference instead of GOES'
                    }
                )

            return self._create_result(
                valid=False,
                errors=['No measurements collected']
            )

        except Exception as e:
            return self._create_result(
                valid=False,
                errors=[str(e)]
            )

    def get_schema(self) -> Dict:
        """Describe GOES data format"""
        return {
            'signal_detected': 'boolean - Whether signal detected at 1694.1 MHz',
            'signal_type': 'string - Type of signal (steady_carrier, variable_interference, none)',
            'center_power_dbm': 'float - Power at center frequency',
            'noise_floor_dbm': 'float - Noise floor estimate',
            'snr_db': 'float - Signal-to-noise ratio',
            'avg_power_dbm': 'float - Average power across band',
            'max_power_dbm': 'float - Maximum power measured',
            'measurement_count': 'integer - Number of measurements'
        }


if __name__ == '__main__':
    """Test GOES sensor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = GOESSensor({'enabled': True, 'device_index': 1})

    # Validate
    is_valid, msg = sensor.validate()
    print(f"Validation: {is_valid} - {msg}\n")

    if is_valid:
        print("Scanning for GOES satellite signal (1694.1 MHz)...")
        result = sensor.collect()
        print(json.dumps(result, indent=2))