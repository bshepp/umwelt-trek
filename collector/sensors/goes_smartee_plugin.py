#!/usr/bin/env python3
"""
GOES Weather Satellite Monitoring Plugin
Dedicated to Nooelec NESDR SMArtee (Device 0)
Monitors 1694.1 MHz for GOES-16/17/18 signals
"""

import subprocess
import numpy as np
import time
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Tuple, Optional

from .base import BaseSensor

logger = logging.getLogger(__name__)


SMARTEE_SERIAL = 'SERIAL_HERE'   # set `serial:` in the config to your dongle's serial


class GOESSMArteePlugin(BaseSensor):
    """Dedicated GOES satellite monitor using Nooelec SMArtee SDR"""

    name = "goes_smartee"
    description = "GOES satellite monitor on Nooelec NESDR SMArtee SDR"
    version = "1.1"
    resources = ['rtl-sdr-smartee']

    def __init__(self, config: Dict, hardware=None):
        """Initialize GOES sensor

        Args:
            config: Sensor configuration from config.yaml
            hardware: Optional hardware assignment (not used for GOES)
        """
        super().__init__(config)

        # GOES frequencies (MHz)
        self.frequencies = {
            'GOES-16': 1694.1,  # Primary
            'GOES-17': 1694.1,  # Same frequency, different timing
            'GOES-18': 1694.1,  # Operational West
        }

        # SDR configuration — resolved by serial number, not raw device index.
        self.smartee_serial = config.get('serial', SMARTEE_SERIAL)
        self._cached_device_index: Optional[int] = None
        self.sample_rate = 2.048e6  # 2.048 MHz sample rate
        self.gain = config.get('gain', 30.0)  # Reduced gain since SAWbird+ adds ~30dB
        self.ppm_correction = float(config.get('ppm', 0.5))  # SMArtee has 0.5 PPM accuracy
        self.bias_t = config.get('bias_t', True)  # Enable Bias-T to power SAWbird+

        # Detection parameters
        self.detection_threshold = config.get('threshold', -30)  # dBm
        self.integration_time = config.get('integration_time', 5)  # seconds
        self.capture_on_detect = config.get('capture_on_detect', True)
        self.capture_duration = config.get('capture_duration', 10)  # seconds of IQ data

        # File paths for captures
        self.capture_dir = Path(config.get('capture_dir', '~/data/goes_captures')).expanduser()
        self.capture_dir.mkdir(parents=True, exist_ok=True)

        # Statistics
        self.total_scans = 0
        self.detections = 0
        self.peak_power = -100.0
        self.last_detection_time = None
        self.captures_saved = 0

        logger.info(f"GOES monitor initialized on SMArtee SDR (serial {self.smartee_serial})")

    @property
    def device_index(self) -> int:
        """Look up the rtl_sdr index for the SMArtee by serial number."""
        if self._cached_device_index is None:
            self._cached_device_index = self._find_smartee_index()
        # Fall back to 0 only if discovery failed; validate() will already have
        # surfaced that case to the operator.
        return self._cached_device_index if self._cached_device_index is not None else 0

    def _find_smartee_index(self) -> Optional[int]:
        """Scan rtl_test output and return the device index whose serial matches."""
        try:
            result = subprocess.run(
                ['rtl_test', '-d', '999'],
                capture_output=True,
                text=True,
                timeout=10
            )
        except (subprocess.SubprocessError, FileNotFoundError) as exc:
            logger.warning("rtl_test failed during SMArtee discovery: %s", exc)
            return None

        # rtl_test prints one device per line, e.g.
        #   "  0:  Nooelec, NESDR SMArt v5, SN: SERIAL_HERE"
        # The index, name, and SN can all be on the same line, so we have to
        # check the index header line for the SN too — not just subsequent lines.
        current_index: Optional[int] = None
        index_re = re.compile(r'^\s*(\d+):\s')
        sn_token = f'SN: {self.smartee_serial}'
        for line in (result.stderr + '\n' + result.stdout).splitlines():
            match = index_re.match(line)
            if match:
                current_index = int(match.group(1))
            if current_index is not None and sn_token in line:
                return current_index
        return None

    def validate(self) -> Tuple[bool, str]:
        """Validate SDR availability

        Returns:
            Tuple of (is_valid, message)
        """
        idx = self._find_smartee_index()
        if idx is None:
            return False, f"Nooelec SMArtee (SN {self.smartee_serial}) not enumerated"
        self._cached_device_index = idx
        return True, f"Nooelec SMArtee SDR at index {idx} ready for GOES monitoring"

    def measure_signal_power(self) -> Tuple[float, bool, Optional[np.ndarray]]:
        """Measure signal power at GOES frequency

        Returns:
            Tuple of (power_dbm, detected, spectrum_data)
        """
        try:
            # Use rtl_power for power measurement
            freq_mhz = self.frequencies['GOES-16']

            cmd = [
                'rtl_power',
                '-d', str(self.device_index),
                '-f', f'{freq_mhz}M:{freq_mhz}M:1k',  # 1 kHz bins around center
                '-i', str(self.integration_time),
                '-1',  # Exit after one measurement
                '-c', '50%',  # 50% crop of time for cleaner data
                '-g', str(self.gain)
            ]

            if self.ppm_correction != 0:
                cmd.extend(['-p', str(int(self.ppm_correction))])

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.integration_time + 5
            )

            if result.returncode != 0:
                logger.error(f"rtl_power failed: {result.stderr}")
                return -100.0, False, None

            # Parse rtl_power output
            # Format: date, time, Hz_low, Hz_high, Hz_step, samples, dB, dB, dB, ...
            lines = result.stdout.strip().split('\n')
            if not lines:
                return -100.0, False, None

            last_line = lines[-1]
            parts = last_line.split(',')

            if len(parts) < 7:
                return -100.0, False, None

            # Extract power values (everything after the 6th comma)
            power_values = [float(p) for p in parts[6:] if p.strip()]

            if not power_values:
                return -100.0, False, None

            # Calculate statistics
            peak_power = max(power_values)
            avg_power = np.mean(power_values)
            spectrum = np.array(power_values)

            # Detection logic
            detected = peak_power > self.detection_threshold

            logger.debug(f"GOES power: peak={peak_power:.1f} dBm, avg={avg_power:.1f} dBm, detected={detected}")

            return peak_power, detected, spectrum

        except subprocess.TimeoutExpired:
            logger.error("Power measurement timeout")
            return -100.0, False, None
        except (OSError, ValueError) as e:
            logger.error(f"Power measurement error: {e}")
            return -100.0, False, None

    def capture_iq_data(self, duration_sec: int = 10) -> Optional[str]:
        """Capture raw IQ data when signal detected

        Args:
            duration_sec: Duration to capture in seconds

        Returns:
            Path to captured file or None
        """
        timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
        filename = self.capture_dir / f"goes_capture_{timestamp}.iq"

        try:
            logger.info(f"Capturing {duration_sec}s of GOES IQ data to {filename}")

            # Calculate number of samples
            num_samples = int(self.sample_rate * duration_sec)

            cmd = [
                'rtl_sdr',
                '-d', str(self.device_index),
                '-f', str(int(self.frequencies['GOES-16'] * 1e6)),
                '-s', str(int(self.sample_rate)),
                '-g', str(self.gain),
                '-n', str(num_samples),
                filename.as_posix()
            ]

            if self.ppm_correction != 0:
                cmd.extend(['-p', str(int(self.ppm_correction))])

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=duration_sec + 10
            )

            if result.returncode == 0 and filename.exists():
                file_size_mb = filename.stat().st_size / (1024 * 1024)
                logger.info(f"Captured {file_size_mb:.1f} MB of IQ data")
                self.captures_saved += 1

                # Save metadata
                meta_file = filename.with_suffix('.json')
                metadata = {
                    'timestamp': timestamp,
                    'frequency_mhz': self.frequencies['GOES-16'],
                    'sample_rate': self.sample_rate,
                    'gain': self.gain,
                    'duration_sec': duration_sec,
                    'num_samples': num_samples,
                    'file_size_bytes': filename.stat().st_size,
                    'device': 'Nooelec NESDR SMArtee',
                    'serial': '00000001',
                    'ppm_correction': self.ppm_correction
                }

                with open(meta_file, 'w') as f:
                    json.dump(metadata, f, indent=2)

                return filename.as_posix()
            else:
                logger.error(f"IQ capture failed: {result.stderr}")
                return None

        except (subprocess.SubprocessError, OSError) as e:
            logger.error(f"IQ capture error: {e}")
            return None

    def collect(self) -> Dict:
        """Collect GOES monitoring data

        Returns:
            Dict containing monitoring results
        """
        start_time = time.time()
        self.total_scans += 1

        # Measure signal power
        power_dbm, detected, spectrum = self.measure_signal_power()

        # Update statistics
        if power_dbm > self.peak_power:
            self.peak_power = power_dbm

        capture_file = None
        if detected:
            self.detections += 1
            self.last_detection_time = datetime.now(timezone.utc)
            logger.info(f"🛰️ GOES SIGNAL DETECTED! Power: {power_dbm:.1f} dBm")

            # Capture IQ data if enabled
            if self.capture_on_detect:
                capture_file = self.capture_iq_data(self.capture_duration)

        # Build response
        collection_time = time.time() - start_time

        data = {
            'frequency_mhz': self.frequencies['GOES-16'],
            'power_dbm': float(power_dbm),
            'signal_detected': detected,
            'threshold_dbm': self.detection_threshold,
            'integration_time_sec': self.integration_time,
            'gain': self.gain,
            'device_index': self.device_index,
            'capture_file': capture_file,
            'spectrum_bins': len(spectrum) if spectrum is not None else 0,
            'spectrum_peak': float(spectrum.max()) if spectrum is not None else None,
            'spectrum_mean': float(spectrum.mean()) if spectrum is not None else None,
            'spectrum_std': float(spectrum.std()) if spectrum is not None else None,
        }

        # Add spectrum data if available (limit to 100 points for JSON)
        if spectrum is not None and len(spectrum) <= 100:
            data['spectrum'] = spectrum.tolist()

        metadata = {
            'collection_time_ms': collection_time * 1000,
            'total_scans': self.total_scans,
            'total_detections': self.detections,
            'detection_rate': self.detections / self.total_scans,
            'peak_power_seen': self.peak_power,
            'captures_saved': self.captures_saved,
            'last_detection': self.last_detection_time.isoformat() if self.last_detection_time else None,
            'sdr': 'Nooelec NESDR SMArtee',
            'sdr_serial': self.smartee_serial,
            'tcxo_accuracy_ppm': 0.5,
        }

        return self._create_result(valid=True, data=data, metadata=metadata)

    def get_statistics(self) -> Dict:
        """Get sensor statistics

        Returns:
            Dict with sensor statistics
        """
        return {
            'total_scans': self.total_scans,
            'total_detections': self.detections,
            'detection_rate': self.detections / max(1, self.total_scans),
            'peak_power_dbm': self.peak_power,
            'captures_saved': self.captures_saved,
            'last_detection': self.last_detection_time.isoformat() if self.last_detection_time else None,
            'capture_dir': str(self.capture_dir),
            'capture_files': list(self.capture_dir.glob('*.iq'))
        }

    def get_schema(self) -> Dict:
        """Get JSON schema for GOES data

        Returns:
            Dict containing the JSON schema
        """
        return {
            'type': 'object',
            'properties': {
                'timestamp': {'type': 'string', 'format': 'date-time'},
                'sensor_type': {'type': 'string', 'const': 'goes_smartee'},
                'valid': {'type': 'boolean'},
                'data': {
                    'type': 'object',
                    'properties': {
                        'frequency_mhz': {'type': 'number'},
                        'power_dbm': {'type': 'number'},
                        'signal_detected': {'type': 'boolean'},
                        'threshold_dbm': {'type': 'number'},
                        'integration_time_sec': {'type': 'integer'},
                        'gain': {'type': 'number'},
                        'device_index': {'type': 'integer'},
                        'capture_file': {'type': ['string', 'null']},
                        'spectrum_bins': {'type': 'integer'},
                        'spectrum_peak': {'type': ['number', 'null']},
                        'spectrum_mean': {'type': ['number', 'null']},
                        'spectrum_std': {'type': ['number', 'null']},
                        'spectrum': {
                            'type': 'array',
                            'items': {'type': 'number'}
                        }
                    },
                    'required': ['frequency_mhz', 'power_dbm', 'signal_detected']
                },
                'metadata': {'type': 'object'}
            },
            'required': ['timestamp', 'sensor_type', 'valid', 'data']
        }

    def cleanup(self):
        """Cleanup sensor resources"""
        logger.info(f"GOES monitor cleanup: {self.get_statistics()}")