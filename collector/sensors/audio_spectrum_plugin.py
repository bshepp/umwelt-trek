#!/usr/bin/env python3
"""
Audio Spectrum Analysis Plugin for Data Logger v2.0
Privacy-preserving frequency spectrum capture WITHOUT recording playable audio

Any number of microphones: `devices:` is a list of {label, device}; every capture
records them all at the same moment and returns one result per mic (`instance` =
label), like the GPS plugin's receivers. `device:` (one mic) still works.

Name devices explicitly (the PipeWire source name, or a unique part of it). On
2026-09-27 a USB mic was plugged in, PipeWire made it the default source, and a
`device: default` sensor silently switched microphones mid-session. Each result
now records the device it actually read.
"""

import numpy as np
import sounddevice as sd
import logging
import time
from datetime import datetime, timezone
from typing import Dict, Tuple, Optional
from pathlib import Path

from .base import BaseSensor

logger = logging.getLogger(__name__)


class AudioSpectrumSensor(BaseSensor):
    """Audio spectrum analysis sensor - captures frequency characteristics only"""

    name = "audio_spectrum"
    description = "Privacy-preserving audio spectrum analysis"
    version = "3.0"
    resources = ['audio']

    def __init__(self, config: Dict, hardware=None):
        """Initialize audio spectrum sensor

        Args:
            config: Sensor configuration from config.yaml
            hardware: Optional hardware assignment (not used for audio)
        """
        super().__init__(config)

        # Audio capture configuration: a list of mics, or one `device`
        devs = config.get('devices')
        if devs:
            self.mics = [(d.get('label') or str(d['device']), d['device']) for d in devs]
        else:
            self.mics = [(None, config.get('device', 3))]
        self.device_id = self.mics[0][1]
        self.sample_rate = config.get('sample_rate', 32000)  # Hz
        self.duration = config.get('duration', 1.0)  # seconds per sample
        self.fft_size = config.get('fft_size', 4096)
        self.window = config.get('window', 'hann')  # hann, hamming, blackman

        # Frequency analysis bands (octave bands for acoustic analysis)
        self.frequency_bands = [
            (20, 63, 'sub_bass'),
            (63, 125, 'bass'),
            (125, 250, 'low_mid'),
            (250, 500, 'mid'),
            (500, 1000, 'upper_mid'),
            (1000, 2000, 'presence'),
            (2000, 4000, 'brilliance'),
            (4000, 8000, 'high'),
            (8000, 16000, 'very_high')
        ]

        # Spectral feature extraction enabled
        self.extract_features = config.get('extract_features', True)

        # Statistics
        self.total_captures = 0
        self.failed_captures = 0
        self._missing = False        # a configured mic was not found at the last capture
        self._last_rescan = 0.0
        self.total_samples = 0

        logger.info(f"Audio spectrum sensor initialized: device={self.device_id}, "
                   f"sample_rate={self.sample_rate} Hz, duration={self.duration}s, "
                   f"fft_size={self.fft_size}")

    RESCAN_S = 60.0

    @staticmethod
    def _resolve(device):
        """Device name (or unique part) -> (index, name). Indices shift as devices come and go, so resolve
        at every capture."""
        if isinstance(device, int):
            d = sd.query_devices(device)
            return device, d['name']
        devs = [(i, d) for i, d in enumerate(sd.query_devices()) if d['max_input_channels'] > 0]
        exact = [(i, d) for i, d in devs if d['name'] == device]
        hits = exact or [(i, d) for i, d in devs if device in d['name']]
        if len(hits) != 1:
            raise ValueError(f"input '{device}': {len(hits)} matches")
        return hits[0][0], hits[0][1]['name']

    def validate(self) -> Tuple[bool, str]:
        """At least one configured microphone must be usable; the others may come and go."""
        ok, notes = [], []
        for label, device in self.mics:
            try:
                idx, name = self._resolve(device)
                sd.check_input_settings(device=idx, samplerate=self.sample_rate, channels=1)
                ok.append(label or name)
            except Exception as e:
                notes.append(f"{label or device}: {e}")
        if not ok:
            return False, 'no usable microphone: ' + '; '.join(notes)
        return True, f"microphones ok: {', '.join(ok)}" + (f" (not now: {'; '.join(notes)})" if notes else '')

    def get_schema(self) -> Dict:
        """Describe sensor output format

        Returns:
            Schema dictionary
        """
        return {
            'sample_rate': 'int - Audio sample rate in Hz',
            'duration': 'float - Recording duration in seconds',
            'samples': 'int - Number of audio samples captured',
            'rms': 'float - RMS level (0.0-1.0)',
            'peak': 'float - Peak level (0.0-1.0)',
            'bands': {
                'sub_bass': {'avg_db': 'float', 'max_db': 'float', 'avg_power': 'float'},
                'bass': {'avg_db': 'float', 'max_db': 'float', 'avg_power': 'float'},
                'low_mid': {'avg_db': 'float', 'max_db': 'float', 'avg_power': 'float'},
                'mid': {'avg_db': 'float', 'max_db': 'float', 'avg_power': 'float'},
                'upper_mid': {'avg_db': 'float', 'max_db': 'float', 'avg_power': 'float'},
                'presence': {'avg_db': 'float', 'max_db': 'float', 'avg_power': 'float'},
                'brilliance': {'avg_db': 'float', 'max_db': 'float', 'avg_power': 'float'},
                'high': {'avg_db': 'float', 'max_db': 'float', 'avg_power': 'float'},
                'very_high': {'avg_db': 'float', 'max_db': 'float', 'avg_power': 'float'}
            },
            'features': {
                'centroid_hz': 'float - Spectral centroid frequency',
                'bandwidth_hz': 'float - Spectral bandwidth',
                'rolloff_hz': 'float - 85% energy rolloff frequency',
                'flatness': 'float - Spectral flatness (0=tonal, 1=noisy)'
            }
        }

    @staticmethod
    def _reinit_portaudio():
        """PortAudio caches its device list; when a USB mic disappears mid-session it can end up
        'not initialized' and every later stream fails - all mics, not just the missing one
        (2026-09-27 20:36Z: the C920 dropped on a walk and audio was lost until a restart).
        Terminating and re-initializing refreshes it."""
        try:
            sd._terminate()
        except Exception:
            pass
        sd._initialize()

    def collect(self):
        """Capture every configured mic at the same moment; one result per mic (a dict if only one)."""
        try:
            return self._collect()
        except Exception as e:
            logger.warning(f"audio capture failed ({e}); re-initializing PortAudio and retrying once")
            self._reinit_portaudio()
            return self._collect()

    def _collect(self):
        self.total_captures += 1
        n = int(self.duration * self.sample_rate)
        streams, bufs, errors = [], {}, {}
        # PortAudio's device list is a snapshot: a mic plugged in after it was taken stays invisible while the
        # other mics keep working (2026-10-08: the USB mic came back and was "0 matches" until a restart).
        # No stream is open between captures, so re-reading the list here is safe; at most once a minute.
        if self._missing and time.monotonic() - self._last_rescan >= self.RESCAN_S:
            self._last_rescan = time.monotonic()
            self._reinit_portaudio()
        for label, device in self.mics:
            key = label or str(device)
            try:
                idx, name = self._resolve(device)
                bufs[key] = ([], name, idx)
                streams.append((key, sd.InputStream(device=idx, samplerate=self.sample_rate, channels=1, dtype='float32',
                                              callback=(lambda k: (lambda data, *_: bufs[k][0].append(data.copy())))(key))))
            except Exception as e:
                errors[key] = str(e)
        self._missing = any('matches' in m for m in errors.values())
        if errors and not streams and any('not initialized' in m or 'PortAudio' in m for m in errors.values()):
            raise RuntimeError('; '.join(errors.values()))          # PortAudio itself is broken: re-init in collect()
        try:
            started = []
            for key, st in streams:
                try:
                    st.start()
                    started.append((key, st))
                except Exception as e:
                    errors[key] = f'stream start: {e}'
            if not started and streams:
                raise RuntimeError('; '.join(errors.values()))      # nothing started: let collect() re-init PortAudio
            streams = started
            sd.sleep(int(self.duration * 1000) + 50)
        finally:
            for _, st in streams:
                try:
                    st.stop(); st.close()
                except Exception:
                    pass
        results = []
        for label, device in self.mics:
            key = label or str(device)
            if key in errors or key not in bufs:
                errors.setdefault(key, 'no stream')
                self.failed_captures += 1
                r = self._create_result(valid=False, errors=[errors[key]], metadata={'device': device})
            else:
                chunks, name, idx = bufs[key]
                audio = np.concatenate(chunks).flatten()[:n] if chunks else np.zeros(0, dtype=np.float32)
                if len(audio) < n * 0.9:
                    self.failed_captures += 1
                    r = self._create_result(valid=False, errors=[f'short capture: {len(audio)} of {n} samples'],
                                            metadata={'device': name})
                else:
                    self.total_samples += len(audio)
                    r = self._analyse(audio, name, idx)
            if label is not None:
                r['instance'] = label
            results.append(r)
        return results[0] if len(results) == 1 else results

    def _analyse(self, audio, device_name, device_index):
        rms = float(np.sqrt(np.mean(audio ** 2)))
        peak = float(np.max(np.abs(audio)))
        if peak < 1e-6:
            logger.warning(f"Audio capture is silent (peak < 1e-6) on {device_name}")
        window_func = {'hann': np.hanning, 'hamming': np.hamming, 'blackman': np.blackman}.get(
            self.window, np.ones)(len(audio))
        magnitude = np.abs(np.fft.rfft(audio * window_func, n=self.fft_size))
        freqs = np.fft.rfftfreq(self.fft_size, 1 / self.sample_rate)
        band_powers = {}
        for low, high, name in self.frequency_bands:
            mask = (freqs >= low) & (freqs < high)
            if np.any(mask):
                band_mag = magnitude[mask]
                avg_power, max_power = float(np.mean(band_mag)), float(np.max(band_mag))
                band_powers[name] = {'avg_db': round(20 * np.log10(avg_power + 1e-10), 1),
                                     'max_db': round(20 * np.log10(max_power + 1e-10), 1),
                                     'avg_power': round(avg_power, 6)}
        data = {'sample_rate': self.sample_rate, 'duration': self.duration, 'samples': len(audio),
                'rms': round(rms, 6), 'peak': round(peak, 6), 'dc': round(float(np.mean(audio)), 6),
                'bands': band_powers}
        if self.extract_features:
            data['features'] = self._extract_spectral_features(magnitude, freqs)
        metadata = {'device': device_name, 'device_index': device_index, 'fft_size': self.fft_size,
                    'window': self.window, 'total_captures': self.total_captures, 'total_samples': self.total_samples}
        return self._create_result(valid=True, data=data, metadata=metadata)

    def _extract_spectral_features(self, magnitude: np.ndarray, freqs: np.ndarray) -> Dict:
        """Extract spectral features from FFT magnitude

        Args:
            magnitude: FFT magnitude spectrum
            freqs: Frequency bins

        Returns:
            Dictionary of spectral features
        """
        # Normalize magnitude
        mag_sum = np.sum(magnitude)
        if mag_sum < 1e-10:
            # Silent audio - return zeros
            return {
                'centroid_hz': 0.0,
                'bandwidth_hz': 0.0,
                'rolloff_hz': 0.0,
                'flatness': 0.0
            }

        mag_norm = magnitude / mag_sum

        # Spectral centroid (center of mass of spectrum)
        centroid = float(np.sum(freqs * mag_norm))

        # Spectral bandwidth (weighted standard deviation)
        bandwidth = float(np.sqrt(np.sum(((freqs - centroid) ** 2) * mag_norm)))

        # Spectral rolloff (frequency below which 85% of energy is contained)
        cumsum = np.cumsum(mag_norm)
        rolloff_idx = np.where(cumsum >= 0.85)[0]
        if len(rolloff_idx) > 0:
            rolloff = float(freqs[rolloff_idx[0]])
        else:
            rolloff = float(freqs[-1])

        # Spectral flatness (measure of noisiness vs tonality)
        # Geometric mean / arithmetic mean
        geometric_mean = np.exp(np.mean(np.log(magnitude + 1e-10)))
        arithmetic_mean = np.mean(magnitude)
        flatness = float(geometric_mean / (arithmetic_mean + 1e-10))

        return {
            'centroid_hz': round(centroid, 1),
            'bandwidth_hz': round(bandwidth, 1),
            'rolloff_hz': round(rolloff, 1),
            'flatness': round(flatness, 4)
        }

    def get_status(self) -> Dict:
        """Get sensor status and statistics

        Returns:
            Status dictionary
        """
        return {
            'total_captures': self.total_captures,
            'failed_captures': self.failed_captures,
            'total_samples': self.total_samples,
            'success_rate': round(
                (self.total_captures - self.failed_captures) / max(self.total_captures, 1) * 100,
                1
            ),
            'microphones': [label or str(dev) for label, dev in self.mics],
            'sample_rate': self.sample_rate
        }
