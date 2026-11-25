#!/usr/bin/env python3
"""
Hue plugin: the webcam as a colour sensor. It looks, reduces what it sees to a handful of numbers,
and keeps nothing else.

**No image is stored or leaves this function.** A few frames are read into memory at 320x240,
averaged, summarised and dropped. What is recorded:

  mean_rgb        mean of the frame in *linear* light (sRGB decoded first: averaging gamma-encoded
                  values is biased toward dark), 0..1 per channel
  chroma          the same as fractions r, g, b of their sum - the colour without the brightness
  xy, cct_k       CIE chromaticity and correlated colour temperature computed from it. Camera-relative:
                  the white balance is pinned (see below) but this is not a calibrated colorimeter
  hue_deg, sat    hue and saturation of the mean colour
  hue_hist        12 bins of 30 degrees: how much of the picture's colour sits at each hue (pixels
                  weighted by saturation x value, clipped pixels left out). A mean alone loses this:
                  half red and half green averages to a dull yellow
  luma            mean and the 5/50/95 % points of luminance
  clipped         fraction of pixels too bright or too dark to carry colour
  grid            N x N means of linear RGB (default 3 x 3 = nine colours): where the colour is,
                  far too coarse to show a person or a thing
  grid_fine       rows x columns means of linear RGB (default 4 x 8 = 32 colours, owner's choice
                  2026-10-08): where in the view a change happens (dawn climbing the wall, a light
                  coming on to one side). Still no shape: 32 averages over a 320 x 240 frame
  exposure, gain  what the camera's auto-exposure chose, read back after the frames
  level           luminance divided by exposure time: a rough brightness that keeps working when
                  the auto-exposure has normalised the picture (provisional, uncalibrated)

Two things a webcam does that would make these meaningless, and what is done about them:
- **Auto white balance** re-tints every scene toward grey. It is switched off and pinned to
  `white_balance_k` for the measurement, then switched back on (`restore_auto_wb`), so the
  object detector and deliberate recordings get the camera as they expect it.
- **Auto exposure** holds the mean brightness constant. It is left on (it gives the range of a
  camera that works from lamplight to daylight) and its chosen exposure and gain are recorded.

The camera is found by name under /dev/v4l/by-id (any USB port). It shares the `camera` resource
with the object-detection plugin and honours the same pause file as deliberate recordings.

A better averager than arithmetic is optics: a diffuser over the lens (white tape, half a ping-pong
ball) makes the camera a wide-angle colour meter that cannot form an image at all. The numbers
here are the same either way; set `diffuser: true` in the config to say which it was.
"""
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Dict, Tuple

from .base import BaseSensor
from .camera_plugin import resolve_camera, V4L_BY_ID

HUE_BINS = 12


def srgb_to_linear(a):
    import numpy as np
    a = a.astype('float64') / 255.0
    return np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)


def summarize(frame_bgr, grid=3, fine=None):
    """frame_bgr: HxWx3 uint8 (or float 0..255). -> dict of numbers; no pixel data survives."""
    import numpy as np
    f = np.asarray(frame_bgr, dtype='float64')
    raw_max, raw_min = f.max(axis=2), f.min(axis=2)
    lin = srgb_to_linear(f[..., ::-1])                       # -> linear RGB
    R, G, B = lin[..., 0], lin[..., 1], lin[..., 2]
    mean = lin.reshape(-1, 3).mean(axis=0)
    tot = float(mean.sum())
    out = {'mean_rgb': [round(float(x), 5) for x in mean],
           'chroma': [round(float(x / tot), 4) for x in mean] if tot > 0 else None}
    # CIE XYZ (sRGB primaries, D65) of the mean colour
    X = 0.4124 * mean[0] + 0.3576 * mean[1] + 0.1805 * mean[2]
    Y = 0.2126 * mean[0] + 0.7152 * mean[1] + 0.0722 * mean[2]
    Z = 0.0193 * mean[0] + 0.1192 * mean[1] + 0.9505 * mean[2]
    if X + Y + Z > 0:
        x, y = X / (X + Y + Z), Y / (X + Y + Z)
        out['xy'] = [round(float(x), 4), round(float(y), 4)]
        n = (x - 0.3320) / (0.1858 - y) if abs(0.1858 - y) > 1e-9 else None      # McCamy
        cct = 449 * n ** 3 + 3525 * n ** 2 + 6823.3 * n + 5520.33 if n is not None else None
        out['cct_k'] = round(float(cct)) if cct is not None and 1500 <= cct <= 25000 else None
    else:
        out['xy'], out['cct_k'] = None, None
    mx, mn = float(mean.max()), float(mean.min())
    out['sat'] = round((mx - mn) / mx, 4) if mx > 0 else 0.0
    out['hue_deg'] = round(float(_hue(float(mean[0]), float(mean[1]), float(mean[2]))), 1) if mx - mn > 1e-9 else None
    luma = 0.2126 * R + 0.7152 * G + 0.0722 * B
    out['luma'] = {'mean': round(float(luma.mean()), 5), 'p5': round(float(np.percentile(luma, 5)), 5),
                   'p50': round(float(np.percentile(luma, 50)), 5), 'p95': round(float(np.percentile(luma, 95)), 5)}
    hi, lo = raw_max >= 250, raw_max <= 5
    out['clipped'] = {'bright': round(float(hi.mean()), 4), 'dark': round(float(lo.mean()), 4)}
    # hue histogram: where the colour is, weighted by how much colour there is
    v = lin.max(axis=2)
    c = v - lin.min(axis=2)
    ok = ~(hi | lo) & (c > 1e-6)
    s = np.where(v > 0, c / np.where(v > 0, v, 1), 0)
    h = np.zeros_like(v)
    with np.errstate(divide='ignore', invalid='ignore'):
        cs = np.where(c > 0, c, 1)
        h = np.where(v == R, ((G - B) / cs) % 6, np.where(v == G, (B - R) / cs + 2, (R - G) / cs + 4)) * 60.0
    w = (s * v)[ok]
    if w.size and w.sum() > 0:
        hist, _ = np.histogram(h[ok], bins=HUE_BINS, range=(0, 360), weights=w)
        out['hue_hist'] = [round(float(x), 4) for x in hist / hist.sum()]
        out['colorfulness'] = round(float((s * ok).sum() / max(ok.sum(), 1)), 4)
    else:
        out['hue_hist'], out['colorfulness'] = None, 0.0
    if grid and grid > 0:
        Hh, Ww = lin.shape[:2]
        g = []
        for i in range(grid):
            row = []
            for j in range(grid):
                cell = lin[i * Hh // grid:(i + 1) * Hh // grid, j * Ww // grid:(j + 1) * Ww // grid].reshape(-1, 3).mean(axis=0)
                row.append([round(float(x), 4) for x in cell])
            g.append(row)
        out['grid'] = g
    if fine and fine[0] > 0 and fine[1] > 0:
        Hh, Ww = lin.shape[:2]
        R, C = int(fine[0]), int(fine[1])
        out['grid_fine'] = [[[round(float(x), 4) for x in
                              lin[i * Hh // R:(i + 1) * Hh // R, j * Ww // C:(j + 1) * Ww // C].reshape(-1, 3).mean(axis=0)]
                             for j in range(C)] for i in range(R)]
        out['grid_fine_shape'] = [R, C]
    return out


def _hue(r, g, b):
    mx, mn = max(r, g, b), min(r, g, b)
    c = mx - mn
    if c <= 0:
        return 0.0
    if mx == r:
        h = ((g - b) / c) % 6
    elif mx == g:
        h = (b - r) / c + 2
    else:
        h = (r - g) / c + 4
    return (h * 60.0) % 360


class HueSensor(BaseSensor):
    name = "hue"
    description = "Webcam as a colour sensor: mean colour, hue histogram, coarse grid - no image kept"
    version = "1.1"
    resources = ['camera']

    default_config = {
        'enabled': False,
        'interval': 30,
        'priority': 6,
        'device': 'C920_SERIAL_HERE',        # name under /dev/v4l/by-id, never a /dev/video index
        'width': 320, 'height': 240,
        'settle_frames': 8,               # thrown away while exposure settles after opening
        'average_frames': 3,
        'white_balance_k': 5500,          # pinned for the measurement
        'restore_auto_wb': True,
        'grid': 3,                        # N x N cells of mean colour; 0 = none; capped at MAX_GRID
        'grid_fine': [4, 8],              # rows x columns of mean colour next to `grid`; null = none
        'diffuser': False,                # is there a diffuser over the lens? (recorded, not detected)
    }
    MAX_GRID = 4                          # a grid is not an image only while it stays this coarse
    MAX_FINE_CELLS = 32                   # the owner's limit for the fine grid (2026-10-08); more is refused
    PAUSE_FILE = Path.home() / '.config' / 'data_logger' / 'camera_pause'

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.cfg = {**self.default_config, **(config or {})}

    # -- the device
    def _node(self):
        import glob
        hits = sorted(glob.glob(os.path.join(V4L_BY_ID, f"*{self.cfg['device']}*-video-index0")))
        return hits[0] if hits else None

    def _ctl(self, *args):
        node = self._node()
        if not node:
            return None
        try:
            r = subprocess.run(['v4l2-ctl', '-d', node, *args], capture_output=True, text=True, timeout=5)
            return r.stdout if r.returncode == 0 else None
        except Exception:
            return None

    def _get(self, name):
        out = self._ctl('--get-ctrl', name)
        try:
            return int(out.split(':', 1)[1].strip()) if out else None
        except (ValueError, IndexError):
            return None

    def validate(self) -> Tuple[bool, str]:
        try:
            import cv2, numpy  # noqa: F401
        except ImportError as e:
            return False, f'hue: {e}'
        if resolve_camera(self.cfg['device']) is None:
            return False, f"camera {self.cfg['device']!r} not attached"
        return True, f"camera {self.cfg['device']} found by name"

    def _fine(self):
        """The configured fine grid as (rows, columns), or None when it is off, malformed or over the limit."""
        f = self.cfg.get('grid_fine')
        try:
            r, c = int(f[0]), int(f[1])
        except (TypeError, ValueError, IndexError):
            return None
        return (r, c) if r > 0 and c > 0 and r * c <= self.MAX_FINE_CELLS else None

    def _paused(self):
        try:
            p = json.loads(self.PAUSE_FILE.read_text())
            if float(p.get('until', 0)) > time.time():
                return p
        except (OSError, ValueError):
            pass
        return None

    def grab(self):
        """-> (mean frame as a float array, error). The array never leaves collect()."""
        import cv2
        import numpy as np
        idx = resolve_camera(self.cfg['device'])
        if idx is None:
            return None, f"camera {self.cfg['device']!r} not attached"
        cap = cv2.VideoCapture(idx, cv2.CAP_V4L2)
        try:
            if not cap.isOpened():
                return None, 'camera busy or cannot be opened'
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'YUYV'))      # uncompressed: no JPEG artefacts
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.cfg['width'])
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.cfg['height'])
            for _ in range(int(self.cfg['settle_frames'])):
                cap.read()
            acc, n = None, 0
            for _ in range(max(1, int(self.cfg['average_frames']))):
                ok, fr = cap.read()
                if ok and fr is not None:
                    acc = fr.astype('float64') if acc is None else acc + fr
                    n += 1
            if not n:
                return None, 'no frame from the camera'
            return acc / n, None
        finally:
            cap.release()

    def collect(self) -> Dict:
        p = self._paused()
        if p:
            return self._create_result(valid=False, data={'paused_for': p.get('purpose')},
                                       errors=['camera paused for a deliberate recording'])
        wb = int(self.cfg['white_balance_k'])
        wb_set = self._ctl('--set-ctrl', 'white_balance_automatic=0') is not None and \
            self._ctl('--set-ctrl', f'white_balance_temperature={wb}') is not None
        try:
            frame, err = self.grab()
            exposure, gain = self._get('exposure_time_absolute'), self._get('gain')
        finally:
            if wb_set and self.cfg['restore_auto_wb']:
                self._ctl('--set-ctrl', 'white_balance_automatic=1')
        if frame is None:
            return self._create_result(valid=False, data={}, errors=[err])
        data = summarize(frame, min(int(self.cfg['grid'] or 0), self.MAX_GRID), self._fine())
        del frame
        data.update(exposure_time=exposure, gain=gain, white_balance_k=wb if wb_set else None,
                    white_balance_pinned=wb_set, diffuser=bool(self.cfg['diffuser']),
                    frame=[self.cfg['width'], self.cfg['height']], frames_averaged=int(self.cfg['average_frames']))
        if exposure:
            data['level'] = round(data['luma']['mean'] / exposure * 1000, 5)
        return self._create_result(valid=True, data=data,
                                   metadata={'camera': self.cfg['device'], 'image_stored': False})

    def get_schema(self) -> Dict:
        return {'type': 'object', 'description': self.description,
                'properties': {'mean_rgb': {'type': 'array'}, 'chroma': {'type': 'array'}, 'hue_hist': {'type': 'array'},
                               'grid': {'type': 'array'}, 'grid_fine': {'type': 'array'}, 'luma': {'type': 'object'}, 'exposure_time': {'type': 'integer'},
                               'gain': {'type': 'integer'}, 'cct_k': {'type': 'integer'}}}
