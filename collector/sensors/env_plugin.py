#!/usr/bin/env python3
"""
Environment box plugin: an ESP32 with a BMP280 and one or two SHT85 (sketch `nodes/env_box/`).

One JSON line per second with a block per sensor that is present:
    {"seq":12,"ms":13456,"bmp":{"p_pa":101320.4,"t_c":21.38},
     "sht0":{"t_raw":25310,"rh_raw":28900,"t_c":22.56,"rh":44.1},"loop_ms":31,"rst":1}
`bmp`: BMP280 pressure (Pa) and temperature, compensated by the chip's own calibration. `sht0` / `sht1`: the
SHT85 on I2C bus 0 / bus 1, raw 16-bit ticks plus the datasheet conversion. Blocks are named by bus; where each
sensor sits in the box is recorded with the box, not here. Blocks pass through as they come, so a sensor that
appears or drops mid-session appears or drops from the record.

Port and identity: the ESP32 devkits' CP2102 all carry the same USB serial ("0001"), so with the optical box
attached too there is one /dev/serial/by-id link for both boards. This plugin (and the optical one) therefore
looks on every port with the CP2102's USB ID and keeps the one that answers `ID <expect_id>`.
"""
from typing import Dict

from .light_plugin import LightSensor as _LightBase     # name sorts after EnvSensor: the loader takes the first subclass


class EnvSensor(_LightBase):
    name = "env"
    description = "Environment box: BMP280 pressure + SHT85 humidity/temperature raw blocks"
    version = "1.0"
    HELLO = b'BUS?\n'       # the node's I2C line check, recorded as a node_note at every stream start

    default_config = {
        **_LightBase.default_config,
        'device': '/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0',
        'usb_id': '10c4:ea60',                    # look on every CP2102 port; the ID answer decides
        'expect_id': 'node-23 env_box',
        'sensor': 'BMP280+SHT85',
        'id_timeout_s': 12,
        'en_resets': 4,                           # pulse EN when the board does not answer (start-up fault, 2026-11-23)
    }
    BLOCKS = ('bmp', 'sht0', 'sht1')

    def _fill(self, d: Dict, data: Dict, now: float) -> float:
        present = []
        for b in self.BLOCKS:
            blk = d.get(b)
            if isinstance(blk, dict):
                data[b] = blk
                present.append(b)
        data['present'] = present
        for k in ('loop_ms', 'rst'):
            if isinstance(d.get(k), int):
                data[k] = d[k]
        return now - (d.get('loop_ms') or 0) / 1000.0

    def get_schema(self) -> Dict:
        return {
            'seq': "int - the node's own reading counter",
            'node_ms': "int - the node's millis() at the reading",
            'loop_ms': 'int - how long the node took to make this record (its watchdog bites at 15 s)',
            'rst': "int - the node's esp_reset_reason() at boot (1 power-on, 3 software, 5 task watchdog)",
            'present': 'list - which sensor blocks this line carried',
            'bmp': 'dict - BMP280: p_pa (Pa), t_c (compensated)',
            'sht0': 'dict - SHT85 on bus 0: t_raw, rh_raw (16-bit ticks), t_c, rh',
            'sht1': 'dict - SHT85 on bus 1 (optional): t_raw, rh_raw, t_c, rh',
            'node_note': "str - a '#' line the node printed (boot report, 'NOT found', 'lost'); such a record has no reading",
            'missed': 'int - lines that did not arrive before this one', 'node_restart': 'bool - the node rebooted',
        }
