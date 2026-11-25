#!/usr/bin/env python3
"""
The hue plugin's arithmetic on made-up frames (no camera), and that nothing image-like comes out.

  venv/bin/python test_hue.py      -> ALL GOOD
"""
import json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import numpy as np
from sensors.hue_plugin import summarize, HueSensor, srgb_to_linear

FAILS = []


def check(name, cond, detail=''):
    print(('ok   ' if cond else 'FAIL ') + name + (f'  [{detail}]' if detail and not cond else ''))
    if not cond:
        FAILS.append(name)


def solid(b, g, r, h=240, w=320):
    f = np.zeros((h, w, 3), dtype='uint8'); f[:] = (b, g, r); return f


def main():
    red = summarize(solid(0, 0, 200))
    check('solid red: hue 0, saturation 1, all colour in the first hue bin', red['hue_deg'] == 0.0 and red['sat'] == 1.0
          and red['hue_hist'][0] == 1.0 and red['chroma'][0] == 1.0, red)
    grn = summarize(solid(0, 200, 0)); blu = summarize(solid(200, 0, 0))
    check('green at 120 degrees (bin 4), blue at 240 (bin 8)', grn['hue_deg'] == 120.0 and grn['hue_hist'][4] == 1.0
          and blu['hue_deg'] == 240.0 and blu['hue_hist'][8] == 1.0, (grn['hue_deg'], blu['hue_deg']))
    grey = summarize(solid(128, 128, 128))
    check('mid grey: no hue, no saturation, D65 white point, about 6500 K',
          grey['hue_deg'] is None and grey['sat'] == 0.0 and grey['hue_hist'] is None
          and abs(grey['xy'][0] - 0.3127) < 0.002 and abs(grey['xy'][1] - 0.3290) < 0.002 and 6300 < grey['cct_k'] < 6700, grey)
    check('the mean is taken in linear light (sRGB 128 is 0.216, not 0.5)', abs(grey['mean_rgb'][0] - 0.2158) < 0.001, grey['mean_rgb'])
    half = solid(0, 0, 200); half[:, 160:] = (0, 200, 0)                    # left red, right green
    hs = summarize(half)
    check('half red, half green: the mean is a yellow, the histogram still shows both',
          55 < hs['hue_deg'] < 65 and abs(hs['hue_hist'][0] - 0.5) < 0.01 and abs(hs['hue_hist'][4] - 0.5) < 0.01, hs)
    check('...and the 3x3 grid says which side is which', hs['grid'][1][0][0] > 0.5 and hs['grid'][1][0][1] == 0.0
          and hs['grid'][1][2][1] > 0.5 and hs['grid'][1][2][0] == 0.0, hs['grid'][1])
    warm = summarize(solid(90, 150, 220))
    check('a warm (orange) scene reads a low colour temperature', warm['cct_k'] is not None and warm['cct_k'] < 4000, warm['cct_k'])
    clip = solid(255, 255, 255); clip[:120] = (0, 0, 0)
    cs = summarize(clip)
    check('blown-out and black pixels are counted, and carry no hue', cs['clipped'] == {'bright': 0.5, 'dark': 0.5} and cs['hue_hist'] is None, cs)

    # nothing image-like: the output is a few hundred bytes whatever the frame size, and the grid is capped
    rng = np.random.default_rng(1)
    big = rng.integers(0, 255, (480, 640, 3), dtype='uint8')
    s = summarize(big, grid=3)
    n = sum(len(row) for row in s['grid'])
    check('output is small and fixed in size (9 grid cells, 12 hue bins), not a picture',
          len(json.dumps(s)) < 1200 and n == 9 and len(s['hue_hist']) == 12, len(json.dumps(s)))
    check('the grid is capped however large it is asked for', HueSensor.MAX_GRID <= 4)

    # the fine grid (4 x 8 = 32 cells): where a change is, and the 3 x 3 grid is untouched by it
    sf = summarize(big, grid=3, fine=(4, 8))
    check('fine grid: 4 rows of 8 colours, and the 3x3 grid is the same with or without it',
          sf['grid_fine_shape'] == [4, 8] and len(sf['grid_fine']) == 4 and all(len(r) == 8 for r in sf['grid_fine'])
          and sf['grid'] == s['grid'] and 'grid_fine' not in s, sf.get('grid_fine_shape'))
    spot = np.zeros((240, 320, 3), dtype='uint8'); spot[60:120, 280:320] = 255          # row 1, column 7
    g = summarize(spot, fine=(4, 8))['grid_fine']
    lit = [(i, j) for i in range(4) for j in range(8) if g[i][j][0] > 0.5]
    check('fine grid: a light in one corner of the view lands in its cell only', lit == [(1, 7)], lit)
    check('fine grid: still small (whole record under 3 kB)', len(json.dumps(sf)) < 3000, len(json.dumps(sf)))
    mk = lambda f: HueSensor({'enabled': True, 'grid_fine': f})._fine()
    check('fine grid: 32 cells allowed, more refused, off and nonsense give none',
          mk([4, 8]) == (4, 8) and mk([8, 8]) is None and mk(None) is None and mk('x') is None and mk([6, 5]) == (6, 5))
    h = HueSensor({'enabled': True, 'device': 'no-such-camera-xyz'})
    ok, msg = h.validate()
    r = h.collect()
    check('a camera that is not attached: not valid, no crash, found by name only', not ok and r['valid'] is False and 'not attached' in str(r['errors']), (msg, r))
    check("the plugin shares the 'camera' lock with the detector and never takes a /dev/video index by default",
          HueSensor.resources == ['camera'] and not str(HueSensor.default_config['device']).isdigit())
    print('\nALL GOOD' if not FAILS else f'\n{len(FAILS)} FAILED: {FAILS}')
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
