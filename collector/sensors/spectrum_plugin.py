#!/usr/bin/env python3
"""
Spectrum Analyzer Sensor Plugin
Full spectrum sweep using HackRF One (1 MHz - 6 GHz)
"""
import json
import os
import subprocess
import time
import shutil
from typing import Dict, Tuple
from .base import BaseSensor, HardwareRequirement


class SpectrumSensor(BaseSensor):
    """Full spectrum sweep analyzer using HackRF One"""

    name = "spectrum"
    description = "Full spectrum analyzer sweep (1 MHz - 6 GHz)"
    version = "2.1"
    resources = ['hackrf']

    hardware_requirements = [
        HardwareRequirement(
            device_type='sdr',
            capabilities=['rx', 'sweep'],
            preferred=['hackrf'],
            exclusive=True
        )
    ]

    default_config = {
        'enabled': True,
        'interval': 60,
        'priority': 4,
        'device': 'hackrf',
        'start_freq': 1.0e6,  # 1 MHz
        'end_freq': 6.0e9,    # 6 GHz
        'bin_width': 1.0e6,   # 1 MHz bins
        'duration': 10,
        # Front-end gains. Defaults are high enough that signals arriving over
        # the air clear the noise floor; the older implicit defaults were not.
        'sweeps': 5,          # passes per collect; per-bin max across them
        'lna_gain': 32,
        'vga_gain': 30,
        'amp': True,
        # Self-noise baseline (antenna off) recorded at these same gains with
        # analysis/hackrf_selfnoise_baseline.py. Without it the sweep's "strongest
        # signals" are dominated by the radio's and host's own clock harmonics.
        'baseline_file': '~/.config/data_logger/hackrf_selfnoise_lna32_vga30_amp1.json',
        'baseline_margin_db': 6,
    }

    def __init__(self, config, hardware=None):
        super().__init__(config, hardware)
        self._baseline_bins = None
        self._baseline_meta = {}

    def validate(self) -> Tuple[bool, str]:
        """Check if spectrum analysis is available"""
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

        return True, "HackRF available for spectrum sweep"

    def _baseline(self):
        """Self-noise baseline (antenna off) for these gains, or None.

        Recorded with analysis/hackrf_selfnoise_baseline.py. A baseline taken at
        different gains is ignored, since the numbers wouldn't be comparable.
        """
        if self._baseline_bins is not None or self._baseline_meta.get('state'):
            return self._baseline_bins
        path = self.config.get('baseline_file')
        if not path:
            self._baseline_meta = {'state': 'not configured'}
            return None
        path = os.path.expanduser(path)
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            self._baseline_meta = {'state': f'unreadable: {type(e).__name__}'}
            return None
        want = {'lna': self.config.get('lna_gain', 32), 'vga': self.config.get('vga_gain', 30),
                'amp': bool(self.config.get('amp', True))}
        if data.get('gains') != want:
            self._baseline_meta = {'state': 'gain mismatch', 'baseline_gains': data.get('gains'),
                                   'sweep_gains': want}
            return None
        # Prefer per-bin max: the sweep below reports a single pass's max.
        self._baseline_bins = data.get('bins_max_db') or data.get('bins_db') or {}
        self._baseline_meta = {'state': 'loaded', 'recorded': data.get('recorded'),
                               'statistic': 'max' if data.get('bins_max_db') else 'mean (old baseline)',
                               'floor_db': data.get('floor_max_db', data.get('floor_db')),
                               'bins': len(self._baseline_bins)}
        return self._baseline_bins

    def collect(self) -> Dict:
        """Perform spectrum sweep"""
        try:
            start_freq = self.config.get('start_freq', 1.0e6)
            if isinstance(start_freq, str):
                start_freq = float(start_freq)
            end_freq = self.config.get('end_freq', 6.0e9)
            if isinstance(end_freq, str):
                end_freq = float(end_freq)
            bin_width = self.config.get('bin_width', 1.0e6)
            if isinstance(bin_width, str):
                bin_width = float(bin_width)
            duration = self.config.get('duration', 10)

            cmd = [
                'timeout', str(duration),
                'hackrf_sweep',
                '-f', f'{int(start_freq/1e6)}:{int(end_freq/1e6)}',
                '-w', str(int(bin_width)),
                '-l', str(self.config.get('lna_gain', 32)),
                '-g', str(self.config.get('vga_gain', 30)),
                '-a', '1' if self.config.get('amp', True) else '0',
                # Several passes, then per-bin max: one pass dwells on each bin
                # for well under a millisecond, so bursty signals (WiFi, radar)
                # are hit or miss, and the comparison against a multi-pass
                # baseline would be unfair.
                '-N', str(int(self.config.get('sweeps', 5))),
            ]

            # Collect spectrum data, merging the passes bin by bin
            by_freq = {}
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True
            )

            try:
                for line in proc.stdout:
                    # Parse hackrf_sweep output
                    # Format: date, time, hz_low, hz_high, hz_bin_width, num_samples, dB, dB, dB...
                    if line.startswith('20'):  # Date line
                        parts = line.strip().split(',')
                        if len(parts) > 6:
                            freq_low = int(parts[2])
                            freq_high = int(parts[3])
                            power_values = [float(x) for x in parts[6:] if x]

                            key = round((freq_low + freq_high) / 2e6, 3)
                            prev = by_freq.get(key)
                            hi = max(power_values) if power_values else -100
                            avg = sum(power_values) / len(power_values) if power_values else -100
                            if prev is None:
                                by_freq[key] = {
                                    'freq_mhz': key,
                                    'bandwidth_mhz': (freq_high - freq_low) / 1e6,
                                    'max_power': hi, 'avg_power': avg, 'passes': 1,
                                }
                            else:
                                prev['max_power'] = max(prev['max_power'], hi)
                                prev['avg_power'] = (prev['avg_power'] * prev['passes'] + avg) / (prev['passes'] + 1)
                                prev['passes'] += 1

            finally:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    proc.kill()
            spectrum_data = list(by_freq.values())

            # Rank by excess over the self-noise baseline, not by raw power:
            # the radio's own peaks (2/14/20/1228/5162 MHz on the laptop) are
            # 20-44 dB above the floor and would otherwise fill the top of the
            # list in every sweep. See analysis/hackrf_selfnoise_baseline.py and
            # investigations/rf_selfnoise/.
            if spectrum_data:
                baseline = self._baseline()
                margin = float(self.config.get('baseline_margin_db', 6))
                for x in spectrum_data:
                    base = baseline.get(str(round(x['freq_mhz']))) if baseline else None
                    x['baseline_db'] = base
                    x['excess_db'] = round(x['max_power'] - base, 2) if base is not None else None
                    x['internal'] = bool(base is not None and x['max_power'] - base < margin)
                if baseline:
                    ranked = sorted(spectrum_data, key=lambda x: -(x['excess_db'] if x['excess_db'] is not None else -999))
                    above = [x for x in ranked if x['excess_db'] is not None and x['excess_db'] >= margin]
                else:
                    ranked = sorted(spectrum_data, key=lambda x: -x['max_power'])
                    above = []

                return self._create_result(
                    valid=True,
                    data={
                        'bands_scanned': len(spectrum_data),
                        'strongest_signals': ranked[:20],
                        'above_baseline_count': len(above) if baseline else None,
                        'frequency_range': {
                            'start_mhz': start_freq / 1e6,
                            'end_mhz': end_freq / 1e6
                        }
                    },
                    metadata={
                        'bin_width_mhz': bin_width / 1e6,
                        'duration': duration,
                        'gains': {'lna': self.config.get('lna_gain', 32),
                                  'vga': self.config.get('vga_gain', 30),
                                  'amp': bool(self.config.get('amp', True))},
                        'baseline': self._baseline_meta,
                    }
                )

            return self._create_result(
                valid=False,
                errors=['No spectrum data collected']
            )

        except Exception as e:
            return self._create_result(
                valid=False,
                errors=[str(e)]
            )

    def get_schema(self) -> Dict:
        """Describe spectrum data format"""
        return {
            'bands_scanned': 'integer - Number of frequency bands analyzed',
            'strongest_signals': [{
                'freq_mhz': 'float - Center frequency in MHz',
                'bandwidth_mhz': 'float - Bandwidth in MHz',
                'max_power': 'float - Maximum power in dB (relative)',
                'avg_power': 'float - Average power in dB (relative)',
                'baseline_db': 'float|None - self-noise level for this bin (antenna off, same gains)',
                'excess_db': 'float|None - max_power - baseline_db; the ranking key',
                'internal': 'bool - excess below baseline_margin_db, i.e. our own noise'
            }],
            'above_baseline_count': 'int|None - bins at least baseline_margin_db over the baseline',
            'frequency_range': {
                'start_mhz': 'float - Start frequency',
                'end_mhz': 'float - End frequency'
            }
        }


if __name__ == '__main__':
    """Test spectrum sensor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = SpectrumSensor({'enabled': True})

    # Validate
    is_valid, msg = sensor.validate()
    print(f"Validation: {is_valid} - {msg}\n")

    if is_valid:
        print("Performing spectrum sweep...")
        result = sensor.collect()
        print(json.dumps(result, indent=2))