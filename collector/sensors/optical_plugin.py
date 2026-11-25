#!/usr/bin/env python3
"""
Optical box plugin: node-21 (ESP32, sketch `nodes/optical_box/`), the successor of the node-6 light node.

One JSON line per second with a block per sensor that is present (only the light plate so far):
    {"seq":12,"ms":13456,
     "tsl":{"full":1234,"ir":310,"gain":25,"it_ms":100,"lux":18.431},
     "as7341":{"raw":[120,145,210,330,410,290,180,95],"clear":1500,"nir":80,"gain":64,"astep":599,"atime":29},
     "ltr":{"uv":220,"als":5400,"gain":9,"res":18,"uvi":0.21,"lux":44.2}}
plus, when wired, "bmp" (p_pa, t_c), "sht_in" and "sht_ex" (t_raw, rh_raw, t_c, rh). Raw counts with the gain and
integration they were taken at are the ground truth; the lux/uvi figures are the libraries' estimates. "sat":1 marks a
railed block, "settle":1 the first line after a range change. Blocks are passed through as they come, under their
node names, so a sensor that appears or drops mid-session simply appears or drops from the record.

Same port handling and identity check as the light plugin (ID? -> "ID node-21 optical_box <fw>"); the ESP32's
CP2102 has no unique serial, so the by-id path is the chip's generic one. 2026-11-04: first used on the bench with
TSL2591 + AS7341 + LTR390 on the light plate ("build it, then make it nice").
"""
from typing import Dict

from .light_plugin import LightSensor as _LightBase     # name sorts after OpticalSensor: the loader takes the first subclass


class OpticalSensor(_LightBase):
    name = "optical"
    description = "Optical box (node-21): TSL2591 + AS7341 + LTR390 [+ BMP280, SHT85 x2] raw blocks"
    version = "1.0"
    HELLO = b'BUS?\n'       # the node's I2C line check (float/pull-up per pin), recorded as a node_note at every stream start

    default_config = {
        **_LightBase.default_config,
        'device': '/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0',
        'expect_id': 'node-21 optical_box',
        'sensor': 'TSL2591+AS7341+LTR390',
        'id_timeout_s': 12,                       # the ESP32 takes a moment longer than an Uno after the port reset
        'en_resets': 4,                           # pulse EN when the board does not answer (start-up fault, 2026-11-23)
    }
    BLOCKS = ('tsl', 'as7341', 'ltr', 'bmp', 'sht_in', 'sht_ex')

    def _fill(self, d: Dict, data: Dict, now: float) -> float:
        present = []
        for b in self.BLOCKS:
            blk = d.get(b)
            if isinstance(blk, dict):
                data[b] = blk
                present.append(b)
        data['present'] = present
        for k in ('loop_ms', 'rst', 'as_timeouts'):        # firmware 2026-11-07a: record time, reset reason, AS7341 timeouts
            if isinstance(d.get(k), int):
                data[k] = d[k]
        if d.get('sat') or any(isinstance(d.get(b), dict) and d[b].get('sat') for b in self.BLOCKS):
            data['saturated'] = True
        if d.get('settle') or any(isinstance(d.get(b), dict) and d[b].get('settle') for b in self.BLOCKS):
            data['settling'] = True
        it_ms = (d.get('tsl') or {}).get('it_ms') or 0
        return now - it_ms / 1000.0

    def get_schema(self) -> Dict:
        return {
            'seq': "int - the node's own reading counter",
            'node_ms': 'int - the node\'s millis() at the reading',
            'loop_ms': 'int - how long the node took to make this record (fw 2026-11-07a; its watchdog bites at 15 s)',
            'rst': 'int - the node\'s esp_reset_reason() at boot (1 power-on, 3 software, 5 task watchdog)',
            'as_timeouts': 'int - AS7341 reads that timed out since boot (only when > 0)',
            'present': 'list - which sensor blocks this line carried',
            'tsl': 'dict - TSL2591: full, ir (raw counts), gain, it_ms, lux (estimate)',
            'as7341': 'dict - AS7341: raw[8] (F1..F8 415..680 nm), clear, nir, gain, astep, atime',
            'ltr': 'dict - LTR390: uv, als (raw), gain, res (bits), uvi, lux (estimates)',
            'bmp': 'dict - BMP280: p_pa, t_c (compensated)',
            'sht_in': 'dict - SHT85 inside the box: t_raw, rh_raw, t_c, rh',
            'sht_ex': 'dict - SHT85 external probe: t_raw, rh_raw, t_c, rh',
            'saturated': 'bool - a block railed', 'settling': 'bool - first line after a range change',
            'missed': 'int - lines that did not arrive before this one', 'node_restart': 'bool - the node rebooted',
        }
