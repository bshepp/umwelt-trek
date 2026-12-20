# The code, stage two: the collector

Part of **Silicon Dreaming**.

`collector/` is a scrubbed copy of the collector that makes the records the rest of this repository reads.
It is the code that runs every day on one laptop, with the hardware listed in the [README](README.md). It
is published so the method can be read and checked, not as a package that installs on another machine
without work.

## What is in `collector/`

| path | what it is |
|---|---|
| `collector_v3.py` | the collector: one worker thread per sensor, streaming sensors, a write lock and a policy lock |
| `collector_v2.py` | the older single-loop collector; v3 inherits its config, plugin loading, record format and quarantine |
| `scheduler.py` | sensor schedule and the named locks for shared devices |
| `hardware_discovery.py` | finds devices through sysfs and the usual tools, without opening serial ports |
| `geofence_policy.py` | pauses sensors inside a place that carries a restricted sensor list, and the manual restriction |
| `control_server.py` | optional signed HTTP and USB interface for a wrist display: status without coordinates, marks, restrict |
| `sensors/` | one plugin per sensor, all built on `sensors/base.py` |
| `nodes/` | firmware for the microcontroller nodes (light, light plate, IMU box, environment box, gas box) and a host test for the thermal camera packet code |
| `registry/` | the code of the append-only registry (`core.py`, the command line, the schema); no database |
| `analysis/events.py` | the reader for a session's record stream |
| `config.example.yaml` | one example configuration with placeholders |
| `test_*.py` | the tests that run without hardware |

The record format is described in [docs/RECORDS.md](docs/RECORDS.md).

## Running the tests

The tests need Python 3 with `pyyaml`, `pyserial`, `numpy` and `psutil`, and `opencv-python` for
`test_hue.py`. They use fake sensors, pseudo-terminals
and a fake gpsd. They open no real serial port, start no radio and send nothing on the network.

```
cd collector
for t in test_*.py; do python3 $t || break; done
```

Each one prints `ALL GOOD` at the end. `test_geofence_policy.py` builds a throwaway registry in a temporary
directory. `test_port_agnostic.py` reads `config.example.yaml`.

To run the collector itself, copy `config.example.yaml`, replace every placeholder with your own devices'
values, disable the sensors you do not have, and start `collector_v3.py -c your_config.yaml -o ~/data/NAME`.
Read the note about USB serial adapters at the top of `hardware_discovery.py` first.

## What was changed for release

Only what privacy required. Code and comments are otherwise as they are in the working repository,
including the dated notes that describe a bug and its fix.

- **Names.** Host names became "the laptop" or "the watch". Node names became `node-<n>`, in the plugins,
  the firmware and the tests alike. Names of places, networks and people were removed or replaced with
  neutral words.
- **Serials and addresses.** Device serial numbers, by-id paths that contain them and hardware addresses
  became placeholders such as `SERIAL_HERE`. Plugins that had one device's serial number or path as a built-in default now
  need `serial:` or `device:` set in the config. USB vendor and product IDs of commercial chips are public and stay.
- **Coordinates.** There are none. Test fixes sit around an invented origin.
- **Invented test tracks.** `test_geofence_policy.py` keeps every rule check, on invented tracks, and gained
  a check that reads its rule from a throwaway registry. The part that replayed recorded walks is removed.
- **Public network list.** The WiFi plugin's default list of public hotspot names lost its city-specific
  entries. Add your own in the config.
- **Two small test changes.** `test_control_server.py` now switches the USB bridge and the beacon off, so
  the test opens no port and broadcasts nothing. One plugin default path under a home directory became `~/`.

## What is not included, and why

- **Other host configurations.** They name machines, devices and networks. One example stands in for them.
- **The registry database and its text dump.** They hold places and people. The code and schema are here;
  the data is not. Without a database the geofence policy loads no rule and says so in the log.
- **Registry helpers that read recorded sessions** (`sync`, `sessions`, `visits`, `audit` on the command
  line) and the registry's own tests. Those commands fail here with an import error.
- **The status page and display endpoints** (`dashboard.py`, `display_api.py`). The example config leaves
  them off.
- **Analysis and investigation tools,** apart from the event reader. Many of them carry places in their
  defaults or their notes.
- **Recorded data.** None, ever. See [COLLECTION_POLICY.md](COLLECTION_POLICY.md).
- **Compiled firmware and calibration files** for the nodes. Calibration belongs to one physical box.

Comments in the code refer to documents (`docs/COLLECTOR_V3.md`, `docs/WATCH_CONTROL.md`, `docs/IMU_BOX.md`
and others) that are not in this repository yet.

Apache-2.0 licence.
