#!/usr/bin/env python3
"""
Data Logger Collector v3 - one worker thread per sensor.

collector_v2 runs every due sensor one after another in a single loop, so a
slow sensor delays every other one: on 2026-09-28 the radiation sensor
(0.01 s per read, interval 5 s) got a turn only every 6.4 s median, 15 s at
the 90th percentile, behind gps (2.5 s), the HackRF sweep (3.8 s) and the
mics. See docs/COLLECTOR_V3.md.

Here every sensor has its own worker with its own schedule, so a sensor only
ever waits for itself - or for a named hardware lock it shares (`resources`,
e.g. ais + spectrum on the HackRF). Everything else is inherited unchanged
from collector_v2.DataCollector: config, plugin loading, the JSONL record
format, the per-call watchdog, quarantine with backoff, and the work-mode
geofence semantics.

Concurrency rules:
  - one write lock: `seq` and the file (and hourly rotation) are only touched
    under it, so seq stays unique and lines never interleave;
  - one policy lock: GeofencePolicy is not thread-safe. The worker checks
    `blocks()` before collecting and again, under the same lock, while it
    writes the results, so nothing measured after entering a restricted place
    is written even if the collect started just before; gps fixes are fed to
    `observe()` under it too;
  - a blocked sensor is PAUSED, not just unlogged: plugins that scan in their own background thread
    (bluetooth, flipper) get `pause()` within a second of being blocked, so the device stops scanning.
    Found 2026-10-03: before this, a place or a manual restriction stopped the recording while the
    Bluetooth thread kept scanning. The supervisor loop does it (`_sync_pauses`), not the worker, because a
    worker only wakes once per interval. `device_paused` / `device_resumed` control events say when;
  - resource locks are taken in sorted order (no deadlock between sensors
    sharing two devices) and waited for, not skipped.

Scheduling: a run starts every `interval` seconds measured from the previous
start (as in v2); a run that overruns its interval starts the next one
immediately, never a burst of catch-up runs.

Streaming sensors (design step 2): a plugin whose is_streaming() is true is
not polled. Its worker calls plugin.stream(emit, should_stop), which blocks
and emits records as the device produces them (the GMC-300E heartbeat: one
per second). Each record goes through the same policy checks as a polled
result; a restricted place makes should_stop() true, so the device stream is
stopped, not merely unlogged. If stream() raises, the worker counts a failure
(quarantine applies) and restarts it after a backoff. If it goes silent for
`STREAM_SILENT_S` the supervisor records `stream_stalled` and calls the
plugin's abort() (closing its port unblocks a stuck read). Streamed gps
records are fed to the work-mode policy like polled ones. Plugins with
set_bulk_dir() get `<session>/bulk/` for bulk streams (raw NMEA); each new
file is announced as a `bulk_file` control event.

Control server (optional, `control_server:` in the config, off by default): a
signed HTTP API for the watch - status summary and markers. See
control_server.py and docs/WATCH_CONTROL.md.

  venv/bin/python collector_v3.py -c config.example.yaml -o ~/data/NAME
"""
import argparse
import os
import threading
import time
from contextlib import contextmanager

from collector_v2 import DataCollector


class ThreadedCollector(DataCollector):

    STREAM_SILENT_S = 20.0      # a streaming sensor with no record for this long is aborted and restarted
    STREAM_BACKOFF_S = 5.0      # wait before restarting a stream that failed

    def __init__(self, *a, **kw):
        # The locks must exist before the parent constructor, which may already
        # write control events (through the policy) while loading.
        self._write_lock = threading.RLock()
        self._policy_lock = threading.RLock()
        self._stop = threading.Event()
        self._workers = {}
        self._events = 0
        self._stream_last = {}      # streaming sensor -> time of its last record (or stream start)
        self.control_server = None
        super().__init__(*a, **kw)

    # ---------- writing ----------

    def _write_event(self, event):
        with self._write_lock:
            super()._write_event(event)
            self._events += 1

    def _emit(self, sensor_name, result, started_unix, instance=None):
        # seq is assigned inside the parent's _emit; hold the write lock across
        # it so numbering and file order agree.
        with self._write_lock:
            super()._emit(sensor_name, result, started_unix, instance)

    def _control(self, event_name, **fields):
        with self._write_lock:
            super()._control(event_name, **fields)

    # ---------- shared hardware ----------

    @contextmanager
    def _resources(self, name, resources):
        """Hold every named hardware lock this sensor needs, in sorted order."""
        held = []
        try:
            for r in sorted(resources):
                lock = self.scheduler.resource_locks[r]
                while not lock.acquire(timeout=0.5):
                    if self._stop.is_set():
                        raise _Stopping()
                self.scheduler.resource_owners[r] = name
                held.append(r)
            yield
        finally:
            for r in reversed(held):
                self.scheduler.resource_owners[r] = None
                self.scheduler.resource_locks[r].release()

    # ---------- one sensor ----------

    def _worker(self, name, task, offset):
        sensor = self.sensors[name]
        if getattr(sensor, 'is_streaming', None) and sensor.is_streaming():
            return self._stream_worker(name, sensor, offset)
        interval = float(task.interval or 4.0)
        watchdog_timeout = max(4.0, interval * 2.0)
        next_run = time.time() + offset
        while not self._stop.is_set():
            if self._stop.wait(max(0.0, next_run - time.time())):
                break
            started = time.time()
            next_run = max(started + interval, time.time())
            try:
                self._run_once(name, sensor, task, started, watchdog_timeout)
            except _Stopping:
                break
            except Exception as e:           # a bug here must not kill the worker
                self.logger.error(f"{name}: worker error: {e}")
                self._record_collection_failure(name, started)
            task.last_run, task.next_run = started, next_run

    def _run_once(self, name, sensor, task, started, watchdog_timeout):
        q = self._quarantine_until.get(name, 0)
        if q and started < q:
            return
        with self._policy_lock:
            if self.policy.blocks(name):
                return
        if name in getattr(self, '_paused_devices', ()):
            return                           # blocked a moment ago; the supervisor has not released it yet

        prev = self._stuck.get(name)
        if prev is not None:
            if prev.is_alive():
                self.logger.warning(f"{name}: previous collect() still hung - skipping cycle")
                self._emit(name, {'valid': False, 'errors': ['previous collect() still in flight']}, started)
                return
            self._stuck.pop(name, None)
            self.logger.info(f"{name}: previously hung collect() recovered")

        with self._resources(name, task.resources):
            started = time.time()            # after any wait for a shared device
            result, err = self._collect_with_watchdog(sensor, name, watchdog_timeout)

        if err is not None and err[0] == 'timeout':
            self._stuck[name] = err[1]
            self.logger.error(f"{name}: collect() exceeded {watchdog_timeout:.1f}s - marking sensor stuck "
                              f"(orphan thread leaked, will retry after it returns)")
            self._emit(name, {'valid': False, 'errors': [f'collect() timeout >{watchdog_timeout:.1f}s']}, started)
            self._record_collection_failure(name, started)
            return
        if err is not None:
            self.logger.error(f"Error collecting from {name}: {err[1]}")
            self._record_collection_failure(name, started)
            return

        results = result if isinstance(result, list) else [result]
        results = [r for r in results if r is not None]
        with self._policy_lock:
            discard = None
            if self.policy.blocks(name):
                discard = 'completed inside a restricted place'
            elif self.policy.discard_after_resume(name):
                discard = 'first result after leaving - may hold data buffered while inside'
            if discard:
                self._control('policy_discarded', name=name, reason=discard)
                return
            for r in results:
                self._emit(name, r, started)
            if name == 'gps':
                self.policy.observe(results, list(self.sensors))

        first = results[0] if results else {}
        if any(bool(r.get('valid')) for r in results):
            self._record_collection_success(name)
        elif (first.get('metadata') or {}).get('no_fix'):
            pass                             # "nothing to report yet" - no backoff
        else:
            self.logger.warning(f"{name}: Failed - {first.get('errors', [])}")
            self._record_collection_failure(name, started)

    # ---------- one streaming sensor ----------

    def _blocked(self, name):
        with self._policy_lock:
            return self.policy.blocks(name)

    def _stream_emit(self, name, result, started):
        self._stream_last[name] = time.time()
        with self._policy_lock:
            if self.policy.blocks(name):
                return                       # should_stop() is about to end the stream
            if self.policy.discard_after_resume(name):
                self._control('policy_discarded', name=name,
                              reason='first result after leaving - may hold data buffered while inside')
                return
            self._emit(name, result, started)
            if name == 'gps':                # work mode needs every fix, streamed or polled
                self.policy.observe([result], list(self.sensors))
        if result.get('valid') and self._failure_counts.get(name):
            self._record_collection_success(name)

    def _stream_worker(self, name, sensor, offset):
        if self._stop.wait(offset):
            return
        while not self._stop.is_set():
            now = time.time()
            q = self._quarantine_until.get(name, 0)
            if (q and now < q) or self._blocked(name):
                self._stop.wait(1.0)
                continue
            self._stream_last[name] = now
            self._control('stream_start', name=name)
            try:
                sensor.stream(lambda r, started: self._stream_emit(name, r, started),
                              lambda: self._stop.is_set() or self._blocked(name))
                reason = 'stopped' if self._stop.is_set() else 'paused by policy' if self._blocked(name) else 'returned'
                self._control('stream_end', name=name, reason=reason)
            except Exception as e:
                self.logger.error(f"{name}: stream failed: {type(e).__name__}: {e}")
                self._emit(name, {'valid': False, 'errors': [f'stream: {type(e).__name__}: {e}']}, now)
                self._record_collection_failure(name, time.time())
                self._stop.wait(self.STREAM_BACKOFF_S)
            finally:
                self._stream_last.pop(name, None)

    def _sync_pauses(self):
        """Pause the device of every blocked sensor that can be paused; note when it is free again."""
        state = getattr(self, '_paused_devices', None)
        if state is None:
            state = self._paused_devices = set()
        for name, sensor in self.sensors.items():
            pause = getattr(sensor, 'pause', None)
            if pause is None:
                continue
            blocked = self._blocked(name)
            if blocked and name not in state:
                try:
                    pause()
                except Exception as e:
                    self.logger.error(f"{name}: pause() raised: {e}")
                state.add(name)
                self._control('device_paused', name=name)
            elif not blocked and name in state:
                state.discard(name)
                self._control('device_resumed', name=name)      # its next collect() restarts the scan

    def _check_streams(self):
        """Supervisor: abort a stream that has gone silent (its worker then restarts it)."""
        now = time.time()
        for name, last in list(self._stream_last.items()):
            if now - last > self.STREAM_SILENT_S:
                self.logger.warning(f"{name}: stream silent for {now - last:.0f} s - aborting it")
                self._control('stream_stalled', name=name, silent_s=round(now - last, 1))
                self._stream_last[name] = now          # one abort per silence, not one per second
                abort = getattr(self.sensors[name], 'abort', None)
                if abort:
                    try:
                        abort()
                    except Exception as e:
                        self.logger.error(f"{name}: abort() raised: {e}")

    def _watch_devices(self):
        """Supervisor: plug-and-play for streaming sensors. A sensor whose config names a device path is
        watched every second; when the path appears (replug, node reset) its quarantine and failure count are
        cleared so the worker reopens it at once instead of waiting out the backoff (2026-11-06: the light
        plate was replugged six minutes after an hourly retry and would have sat idle for 54 min)."""
        seen = getattr(self, '_device_seen', None)
        if seen is None:
            seen = self._device_seen = {}
        for name, sensor in self.sensors.items():
            dev = (getattr(sensor, 'config', None) or {}).get('device')
            if not dev or not str(dev).startswith('/dev/'):
                continue
            present = os.path.exists(dev)
            was = seen.get(name)
            seen[name] = present
            if was is None or present == was:
                continue
            if present:
                self.logger.info(f"{name}: device appeared ({os.path.basename(dev)}) - clearing quarantine")
                self._quarantine_until.pop(name, None)
                self._failure_counts.pop(name, None)
                self._control('device_appeared', name=name, device=os.path.basename(dev))
            else:
                self.logger.warning(f"{name}: device gone ({os.path.basename(dev)})")
                self._control('device_gone', name=name, device=os.path.basename(dev))

    # ---------- lifecycle ----------

    def run(self):
        self.logger.info("Starting data collection (v3: one worker per sensor)...")
        self._control('session_start', sensors=sorted(self.sensors.keys()),
                      config=os.path.basename(getattr(self, 'config_path', '') or ''),
                      collector='v3-workers')
        with self._policy_lock:
            self.policy.start()
        self.control_server = None
        cs_cfg = self.config.get('control_server') or {}
        if cs_cfg.get('enabled'):
            from control_server import ControlServer
            try:
                self.control_server = ControlServer(self, cs_cfg)
                self._post_sample_hooks.append(self.control_server.on_event)
                port = self.control_server.start()
                self.logger.info(f"control server on {cs_cfg.get('host', '127.0.0.1')}:{port}")
            except Exception as e:                # the watch is optional; collection is not
                self.logger.error(f"control server not started: {type(e).__name__}: {e}")
                self._control('control_server_failed', error=f'{type(e).__name__}: {e}')
                self.control_server = None
        # Bulk streams (e.g. raw NMEA) live next to the JSONL; the JSONL points at each file.
        bulk = os.path.join(self.session_dir, 'bulk')
        for name, sensor in self.sensors.items():
            if hasattr(sensor, 'set_bulk_dir'):
                sensor.set_bulk_dir(bulk, lambda p, n=name: self._control(
                    'bulk_file', name=n, path=os.path.relpath(p, self.session_dir)))
        names = sorted(self.sensors, key=lambda n: (self.scheduler.tasks[n].priority, n))
        for i, name in enumerate(names):
            # stagger first runs a little so everything does not start in the same instant; a sensor's own
            # `start_offset` (seconds, in its config) shifts its whole schedule against the others
            own = float(((self.config.get('sensors') or {}).get(name) or {}).get('start_offset') or 0)
            t = threading.Thread(target=self._worker, args=(name, self.scheduler.tasks[name], 0.05 * i + own),
                                 daemon=True, name=f"worker-{name}")
            self._workers[name] = t
            t.start()
        last_status = time.time()
        try:
            while self.running and not self._stop.is_set():
                with self._policy_lock:
                    self.policy.tick()
                self._sync_pauses()
                self._check_streams()
                self._watch_devices()
                if time.time() - last_status >= 30:
                    alive = sum(t.is_alive() for t in self._workers.values())
                    self.logger.info(f"Collected {self._events} events ({alive}/{len(self._workers)} workers alive)")
                    last_status = time.time()
                time.sleep(1.0)
        except KeyboardInterrupt:
            self.logger.info("Received interrupt signal")
        self._stop.set()
        if self.control_server:
            self.control_server.stop()
        for name, t in self._workers.items():
            t.join(timeout=5)
            if t.is_alive():
                self.logger.warning(f"{name}: worker still busy at shutdown (collect in flight)")
        self.shutdown()

    def _handle_shutdown(self, signum, frame):
        self.running = False
        self._stop.set()


class _Stopping(Exception):
    """Raised inside a worker when shutdown interrupts a wait for a shared device."""


def main():
    parser = argparse.ArgumentParser(description='Data Logger v3 (one worker per sensor)')
    parser.add_argument('-c', '--config', default='config.yaml', help='Configuration file path')
    parser.add_argument('-o', '--output', help='Output directory (overrides config)')
    args = parser.parse_args()
    ThreadedCollector(config_path=args.config, output_dir=args.output).run()


if __name__ == '__main__':
    main()
