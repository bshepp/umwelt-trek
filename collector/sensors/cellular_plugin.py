#!/usr/bin/env python3
"""
Cellular Tower Sensor Plugin
Detects cellular base stations and towers using HackRF One
Scans common cellular bands (850/1900 MHz for US)
"""
import subprocess
import time
import shutil
from typing import Dict, Tuple, List
from .base import BaseSensor, HardwareRequirement


class CellularSensor(BaseSensor):
    """Cellular tower detection using HackRF One"""

    name = "cellular"
    description = "Cellular tower detection (850/1900 MHz bands)"
    version = "2.0"
    resources = ['hackrf']

    hardware_requirements = [
        HardwareRequirement(
            device_type='sdr',
            capabilities=['rx', 'cellular_bands'],
            preferred=['hackrf'],
            exclusive=True
        )
    ]

    default_config = {
        'enabled': True,
        'interval': 120,
        'priority': 5,
        'device': 'hackrf',
        'bands': [850, 1900],  # MHz - US bands
        'duration': 10
    }

    def validate(self) -> Tuple[bool, str]:
        """Check if cellular scanning is available"""
        if not shutil.which('hackrf_sweep'):
            return False, "hackrf_sweep not found"

        try:
            result = subprocess.run(
                ['hackrf_info'],
                capture_output=True,
                text=True,
                timeout=2
            )
            if result.returncode != 0:
                return False, "No HackRF device found"
        except Exception:
            return False, "Cannot access HackRF"

        return True, "HackRF available for cellular scanning"

    def collect(self) -> Dict:
        """Scan for cellular towers"""
        try:
            bands = self.config.get('bands', [850, 1900])
            duration = self.config.get('duration', 10)
            duration_per_band = duration // len(bands) if bands else 5

            all_towers = []

            for band in bands:
                # Define frequency range for band
                if band == 850:
                    # 850 MHz band (824-894 MHz)
                    start_freq = 824e6
                    end_freq = 894e6
                elif band == 1900:
                    # 1900 MHz band (1850-1990 MHz)
                    start_freq = 1850e6
                    end_freq = 1990e6
                else:
                    continue

                # Scan band
                towers = self._scan_band(start_freq, end_freq, duration_per_band)
                all_towers.extend(towers)

            # Summarize findings
            summary = {
                'tower_count': len(all_towers),
                'bands_scanned': bands,
                'towers': all_towers[:10],  # Top 10 strongest
                'activity_detected': len(all_towers) > 0
            }

            return self._create_result(
                valid=True,
                data=summary,
                metadata={
                    'bands': bands,
                    'duration': duration
                }
            )

        except Exception as e:
            return self._create_result(
                valid=False,
                errors=[str(e)]
            )

    def _scan_band(self, start_freq: float, end_freq: float, duration: int) -> List[Dict]:
        """Scan specific frequency band for cellular signals"""
        towers = []

        try:
            cmd = [
                'timeout', str(duration),
                'hackrf_sweep',
                '-f', f'{int(start_freq/1e6)}:{int(end_freq/1e6)}',
                '-w', '200000',  # 200 kHz bins (GSM channel width)
                '-1'
            ]

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True
            )

            # Parse output
            for line in proc.stdout:
                if line.startswith('20'):  # Date line
                    parts = line.strip().split(',')
                    if len(parts) > 6:
                        freq_low = int(parts[2])
                        freq_high = int(parts[3])
                        power_values = [float(x) for x in parts[6:] if x]

                        if power_values:
                            max_power = max(power_values)
                            # Threshold for cellular signal detection
                            if max_power > -60:  # Strong signal
                                towers.append({
                                    'frequency_mhz': (freq_low + freq_high) / 2e6,
                                    'power_dbm': max_power,
                                    'band': self._identify_band(freq_low)
                                })

            proc.terminate()

        except Exception:
            pass

        # Sort by signal strength
        towers.sort(key=lambda x: x['power_dbm'], reverse=True)
        return towers

    def _identify_band(self, freq_hz: int) -> str:
        """Identify cellular band from frequency"""
        freq_mhz = freq_hz / 1e6

        if 824 <= freq_mhz <= 849:
            return '850_uplink'
        elif 869 <= freq_mhz <= 894:
            return '850_downlink'
        elif 1850 <= freq_mhz <= 1910:
            return '1900_uplink'
        elif 1930 <= freq_mhz <= 1990:
            return '1900_downlink'
        else:
            return 'unknown'

    def get_schema(self) -> Dict:
        """Describe cellular data format"""
        return {
            'tower_count': 'integer - Number of cellular signals detected',
            'bands_scanned': ['integer - Frequency bands scanned (MHz)'],
            'towers': [{
                'frequency_mhz': 'float - Frequency in MHz',
                'power_dbm': 'float - Signal power in dBm',
                'band': 'string - Cellular band identifier'
            }],
            'activity_detected': 'boolean - Whether cellular activity was detected'
        }


if __name__ == '__main__':
    """Test cellular sensor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = CellularSensor({'enabled': True, 'bands': [850, 1900]})

    # Validate
    is_valid, msg = sensor.validate()
    print(f"Validation: {is_valid} - {msg}\n")

    if is_valid:
        print("Scanning for cellular towers...")
        result = sensor.collect()
        print(json.dumps(result, indent=2))