#!/usr/bin/env python3
"""
Data Logger Collector v2.0
Modular, configuration-driven data collection orchestrator
"""
import os
import sys
import time
import json
import yaml
import logging
import signal
import argparse
import importlib
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Tuple, Optional

from scheduler import ResourceScheduler
from hardware_discovery import HardwareDiscovery
from sensors.base import BaseSensor
from geofence_policy import GeofencePolicy


class DataCollector:
    """Main data collection orchestrator"""

    def __init__(self, config_path: str = 'config.yaml', output_dir: str = None):
        """
        Initialize collector with configuration

        Args:
            config_path: Path to config.yaml
            output_dir: Override output directory from config
        """
        # Load configuration
        self.config_path = config_path
        with open(config_path, 'r') as f:
            self.config = yaml.safe_load(f)

        # Setup logging
        self._setup_logging()

        # Session setup
        self.session_name = self._create_session_name()
        self.output_dir = output_dir or os.path.expanduser(
            self.config['session'].get('output_dir', '~/data')
        )
        self.session_dir = os.path.join(self.output_dir, self.session_name)
        os.makedirs(self.session_dir, exist_ok=True)

        self.logger.info(f"Session: {self.session_name}")
        self.logger.info(f"Output: {self.session_dir}")

        # Hardware discovery
        self.logger.info("Discovering hardware...")
        self.hardware = HardwareDiscovery.scan_all()
        self._log_hardware()

        # Initialize scheduler
        max_concurrent = self.config['scheduler'].get('max_concurrent', 5)
        self.scheduler = ResourceScheduler(max_concurrent)

        # Load sensor plugins
        self.sensors = {}
        self._load_sensors()

        # Data writing
        self.current_file = None
        self.current_file_handle = None
        self.last_rotation = time.time()

        # Post-event hooks (e.g. alert system). Each callable receives the
        # event dict that was just written.
        self._post_sample_hooks: list = []
        # Monotonically increasing per session, so events can be ordered even
        # when a long scan finishes after a later short one.
        self._seq = 0

        # Per-sensor failure tracking for the quarantine policy.
        self._failure_counts: Dict[str, int] = {}
        self._quarantine_until: Dict[str, float] = {}
        self._quarantine_max_failures = self.config.get('scheduler', {}).get(
            'quarantine_max_failures', 3
        )
        self._quarantine_base_seconds = self.config.get('scheduler', {}).get(
            'quarantine_base_seconds', 30
        )

        # Per-sensor watchdog state. If a sensor's collect() exceeds its
        # wall-clock budget, the worker thread is parked here so the next
        # cycle for that sensor is skipped until the orphan returns. Caps
        # blast radius to one stuck thread per sensor instead of freezing
        # the whole loop (2026-04-26 radiation-plugin hang).
        self._stuck: Dict[str, threading.Thread] = {}

        # Automatic work mode: pauses sensors a geofenced place's rule does not
        # allow (today: `work`, from the registry). Off unless the config's
        # geofence_policy.enabled or the live switch turns it on.
        self.policy = GeofencePolicy(self.config.get('geofence_policy'), self.logger, self._control)

        # Shutdown handling
        self.running = True
        signal.signal(signal.SIGTERM, self._handle_shutdown)
        signal.signal(signal.SIGINT, self._handle_shutdown)

    def register_post_sample_hook(self, handler):
        """Register a callable invoked once per event after it has been written."""
        self._post_sample_hooks.append(handler)

    def _setup_logging(self):
        """Configure logging"""
        log_config = self.config.get('logging', {})
        level = getattr(logging, log_config.get('level', 'INFO'))

        # Console handler
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(
            logging.Formatter('%(asctime)s [%(levelname)s] %(name)s: %(message)s')
        )

        # File handler if configured
        handlers = [console_handler]
        if log_config.get('file'):
            file_handler = logging.FileHandler(log_config['file'])
            file_handler.setFormatter(
                logging.Formatter('%(asctime)s [%(levelname)s] %(name)s: %(message)s')
            )
            handlers.append(file_handler)

        # Configure root logger
        logging.basicConfig(level=level, handlers=handlers, force=True)
        self.logger = logging.getLogger('collector')

    def _create_session_name(self) -> str:
        """Create unique session name"""
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        return f"session_{timestamp}"

    def _log_hardware(self):
        """Log discovered hardware"""
        if 'serial' in self.hardware:
            self.logger.info(f"Serial devices: {len(self.hardware['serial'])}")
        if 'sdr' in self.hardware:
            self.logger.info(f"SDR devices: {len(self.hardware['sdr'])}")
        if 'network' in self.hardware:
            wifi_count = sum(1 for d in self.hardware['network'] if d.get('type') == 'wifi')
            self.logger.info(f"WiFi interfaces: {wifi_count}")
        if 'gps' in self.hardware:
            self.logger.info(f"GPS sources: {len(self.hardware['gps'])}")

    def _load_sensors(self):
        """Dynamically load sensor plugins from config"""
        sensors_config = self.config.get('sensors', {})

        for sensor_name, sensor_config in sensors_config.items():
            if not sensor_config.get('enabled', False):
                self.logger.info(f"Sensor disabled: {sensor_name}")
                continue

            try:
                # Try multiple module naming conventions
                module_names = [
                    f"sensors.{sensor_name}_plugin",
                    f"sensors.{sensor_name}",
                ]

                module = None
                for module_name in module_names:
                    try:
                        module = importlib.import_module(module_name)
                        break
                    except ImportError:
                        continue

                if not module:
                    self.logger.warning(f"Could not find module for sensor: {sensor_name}")
                    continue

                # Find sensor class (assumes it inherits from BaseSensor)
                sensor_class = None
                for attr_name in dir(module):
                    attr = getattr(module, attr_name)
                    if (isinstance(attr, type) and
                        issubclass(attr, BaseSensor) and
                        attr != BaseSensor):
                        sensor_class = attr
                        break

                if not sensor_class:
                    self.logger.warning(f"No sensor class found in module: {sensor_name}")
                    continue

                # Pass the full hardware dict to every sensor. Plugins like
                # radiation/wifi index into typed subsections, so the previous
                # "only hand it out if hardware_requirements is declared" gate
                # silently broke their auto-detect paths.
                hardware = self.hardware

                # Create sensor instance
                sensor = sensor_class(sensor_config, hardware)

                # Initialize sensor
                if sensor.initialize():
                    # Validate sensor
                    is_valid, msg = sensor.validate()
                    if is_valid:
                        self.sensors[sensor_name] = sensor

                        # Resource declarations: prefer config override, else
                        # the class-level `resources` attribute. Anything
                        # listed becomes a scheduler lock so two plugins
                        # can't fight over the same physical device.
                        resources = sensor_config.get(
                            'resources',
                            list(getattr(sensor_class, 'resources', []))
                        )

                        # Add to scheduler
                        self.scheduler.add_task(
                            sensor_name=sensor_name,
                            priority=sensor_config.get('priority', 5),
                            interval=sensor_config.get('interval', 10),
                            resources=resources,
                            exclusive=bool(resources),
                            duration_estimate=sensor_config.get('duration_estimate', 5.0),
                            start_offset=0
                        )

                        if resources:
                            self.logger.info(
                                f"Loaded sensor: {sensor_name} - {msg} "
                                f"(locks: {', '.join(resources)})"
                            )
                        else:
                            self.logger.info(f"Loaded sensor: {sensor_name} - {msg}")
                    else:
                        self.logger.warning(f"Sensor validation failed: {sensor_name} - {msg}")
                else:
                    self.logger.warning(f"Sensor initialization failed: {sensor_name}")

            except Exception as e:
                self.logger.error(f"Error loading sensor '{sensor_name}': {e}")

        self.logger.info(f"Loaded {len(self.sensors)} sensor(s)")

    def _rotate_file(self):
        """Rotate output file based on config"""
        rotation = self.config['session'].get('rotation', 'hourly')
        current_time = time.time()

        should_rotate = False
        if rotation == 'hourly':
            should_rotate = (current_time - self.last_rotation) >= 3600
        elif rotation == 'daily':
            should_rotate = (current_time - self.last_rotation) >= 86400

        if should_rotate or self.current_file_handle is None:
            # Close current file
            if self.current_file_handle:
                self.current_file_handle.close()

            # Create new file
            timestamp = datetime.now().strftime('%Y-%m-%d_%H')
            filename = f"data_{timestamp}.jsonl"
            filepath = os.path.join(self.session_dir, filename)

            self.current_file = filepath
            self.current_file_handle = open(filepath, 'a')
            self.last_rotation = current_time

            self.logger.info(f"Writing to: {filename}")

    def _record_collection_success(self, sensor_name: str) -> None:
        """Reset quarantine counters once a sensor produces good data again."""
        if sensor_name in self._failure_counts:
            self._failure_counts.pop(sensor_name, None)
        if self._quarantine_until.pop(sensor_name, None):
            self._control('sensor_resumed', name=sensor_name)

    STREAM_QUARANTINE_MAX_S = 300   # longest quarantine for a streaming sensor (see below)

    def _record_collection_failure(self, sensor_name: str, current_time: float) -> None:
        """Increment the failure counter and apply exponential backoff if needed."""
        count = self._failure_counts.get(sensor_name, 0) + 1
        self._failure_counts[sensor_name] = count
        if count >= self._quarantine_max_failures:
            # Exponential backoff: base * 2^(extra_failures), capped to 1h.
            extra = count - self._quarantine_max_failures
            # Exponential backoff, capped at 1 h - but a streaming sensor is capped at
            # STREAM_QUARANTINE_MAX_S: a retry costs it ~30 s of an open port, and a node
            # that comes back on its own should be picked up within minutes, not an hour
            # (2026-11-05: the light plate's bridge went quiet at 23:58 PST, came back
            # around dawn, and the hourly retry only found it 29 min after sunrise).
            cap = 3600
            sensor = getattr(self, 'sensors', {}).get(sensor_name)
            if sensor is not None and getattr(sensor, 'is_streaming', lambda: False)():
                cap = self.STREAM_QUARANTINE_MAX_S
            cooldown = min(self._quarantine_base_seconds * (2 ** extra), cap)
            self._quarantine_until[sensor_name] = current_time + cooldown
            self.logger.warning(
                f"{sensor_name} quarantined for {cooldown}s after {count} consecutive failures"
            )
            self._control('sensor_quarantined', name=sensor_name,
                          cooldown_s=cooldown, consecutive_failures=count)

    def _collect_with_watchdog(self, sensor, sensor_name: str,
                               timeout: float) -> Tuple[Optional[Dict], Optional[Tuple[str, object]]]:
        """Run sensor.collect() under a wall-clock timeout.

        Returns ``(result, None)`` on success, ``(None, ('error', exc))`` if
        the sensor raised, or ``(None, ('timeout', thread))`` if the call
        exceeded ``timeout`` seconds. Python can't safely terminate a thread,
        so on timeout the worker is left running and the caller is expected
        to track it (see ``self._stuck``) to avoid stacking orphans.
        """
        holder: Dict = {}

        def target():
            try:
                holder['result'] = sensor.collect()
            except Exception as e:
                holder['error'] = e

        t = threading.Thread(target=target, daemon=True,
                             name=f"collect-{sensor_name}")
        t.start()
        t.join(timeout)
        if t.is_alive():
            return None, ('timeout', t)
        if 'error' in holder:
            return None, ('error', holder['error'])
        return holder.get('result'), None

    def _write_event(self, event: Dict):
        """Append one event to the JSONL stream.

        One record per MEASUREMENT, not per collection cycle. See
        docs/DEVELOPMENT_PLAN.md section 0 for why: cycle-shaped rows stamped a
        25 s scan and an instantaneous fix with the same time, forced the
        collector to choose between instruments, and made enabling or disabling
        a sensor change the shape of every other sensor's data.
        """
        self._rotate_file()
        self.current_file_handle.write(json.dumps(event) + '\n')
        self.current_file_handle.flush()

    def _emit(self, sensor_name: str, result: Dict, started_unix: float,
              instance: Optional[str] = None):
        """Build and write one measurement event."""
        now = time.time()
        self._seq += 1
        event = {
            'timestamp': datetime.fromtimestamp(now, timezone.utc)
                                 .replace(tzinfo=None).isoformat() + 'Z',
            'timestamp_unix': now,
            'started': datetime.fromtimestamp(started_unix, timezone.utc)
                               .replace(tzinfo=None).isoformat() + 'Z',
            'duration_s': round(now - started_unix, 4),
            'session': self.session_name,
            'seq': self._seq,
            'sensor': sensor_name,
            'valid': bool(result.get('valid')),
        }
        # A sensor owning several instruments (three GPS receivers) emits one
        # event per instrument. Nothing is selected or merged at this layer.
        inst = instance if instance is not None else result.get('instance')
        if inst is not None:
            event['instance'] = inst
        for key in ('data', 'metadata', 'errors'):
            if result.get(key):
                event[key] = result[key]
        self._write_event(event)
        for hook in self._post_sample_hooks:
            try:
                hook(event)
            except Exception as e:
                self.logger.error(f"post-sample hook {hook!r} raised: {e}")

    def _control(self, event_name: str, **fields):
        """Record a change in what is being collected, in the data stream itself.

        Collection state is part of the measurement record: a gap in a sensor's
        events means nothing unless the stream also says whether it was turned
        off, quarantined, or simply silent.
        """
        now = time.time()
        self._seq += 1
        self._write_event({
            'timestamp': datetime.fromtimestamp(now, timezone.utc)
                                 .replace(tzinfo=None).isoformat() + 'Z',
            'timestamp_unix': now,
            'session': self.session_name,
            'seq': self._seq,
            'sensor': '_control',
            'valid': True,
            'data': dict(event=event_name, **fields),
        })

    def collect_once(self):
        """Run one scheduler pass, emitting an event per measurement.

        Nothing is accumulated across sensors: each result is written as it
        completes, carrying its own start time and duration. Sensors with
        unrelated cadences no longer share a timestamp they cannot both own.
        """
        current_time = time.time()
        emitted = 0
        self.policy.tick()      # pick up the live on/off switch

        # Get ready tasks from scheduler
        ready_tasks = self.scheduler.get_next_tasks(current_time)

        # Collect from ready sensors
        for task in ready_tasks:
            sensor_name = task.sensor_name

            if sensor_name not in self.sensors:
                continue

            # Honor quarantine: if a sensor has been backed off, skip it
            # until the cooldown elapses without burning a scheduler slot.
            quarantine_until = self._quarantine_until.get(sensor_name, 0)
            if quarantine_until and current_time < quarantine_until:
                continue

            # Automatic work mode: a sensor the current place's rule does not allow is not run at all.
            if self.policy.blocks(sensor_name):
                continue

            sensor = self.sensors[sensor_name]

            # Skip dispatch if a prior call to this sensor is still running.
            # Cap orphans at one per sensor so a wedged device can't pile up
            # zombie threads over a long session.
            prev = self._stuck.get(sensor_name)
            if prev is not None:
                if prev.is_alive():
                    self.logger.warning(
                        f"{sensor_name}: previous collect() still hung — skipping cycle"
                    )
                    self._emit(sensor_name, {
                        'valid': False,
                        'errors': ['previous collect() still in flight'],
                    }, current_time)
                    emitted += 1
                    continue
                self._stuck.pop(sensor_name, None)
                self.logger.info(f"{sensor_name}: previously hung collect() recovered")

            # Per-sensor wall-clock budget. 2x interval is generous enough
            # for slow sensors (radiation, USB monitor) without letting a
            # wedged device freeze the loop. Floor at 4s for fast sensors.
            interval = float(getattr(task, 'interval', 0) or 4.0)
            watchdog_timeout = max(4.0, interval * 2.0)

            try:
                # Acquire resources
                if self.scheduler.acquire_resources(task):
                    # Collect data (under watchdog)
                    self.logger.debug(f"Collecting from {sensor_name}...")
                    started = time.time()
                    result, err = self._collect_with_watchdog(
                        sensor, sensor_name, watchdog_timeout
                    )

                    if err is not None and err[0] == 'timeout':
                        # Park the orphan; release scheduler resources so
                        # other sensors keep running. Count it as a failure
                        # so the quarantine policy eventually backs off.
                        self._stuck[sensor_name] = err[1]
                        self.logger.error(
                            f"{sensor_name}: collect() exceeded "
                            f"{watchdog_timeout:.1f}s — marking sensor stuck "
                            f"(orphan thread leaked, will retry after it returns)"
                        )
                        self._emit(sensor_name, {
                            'valid': False,
                            'errors': [f'collect() timeout >{watchdog_timeout:.1f}s'],
                        }, started)
                        emitted += 1
                        self.scheduler.mark_complete(sensor_name, current_time, success=False)
                        self._record_collection_failure(sensor_name, current_time)
                        continue

                    if err is not None:
                        # Sensor raised — same path as the original except branch.
                        raise err[1]

                    # A plugin may return one result or several — one per
                    # instrument it owns. Each becomes its own event.
                    results = result if isinstance(result, list) else [result]

                    # Never write what was measured across a restricted-place boundary.
                    discard = None
                    if self.policy.blocks(sensor_name):
                        discard = 'completed inside a restricted place'
                    elif self.policy.discard_after_resume(sensor_name):
                        discard = 'first result after leaving - may hold data buffered while inside'
                    if discard:
                        self._control('policy_discarded', name=sensor_name, reason=discard)
                        self.scheduler.mark_complete(sensor_name, current_time, success=True)
                        continue

                    for r in results:
                        self._emit(sensor_name, r, started)
                        emitted += 1
                    if sensor_name == 'gps':
                        self.policy.observe(results, list(self.sensors))

                    # Scheduler bookkeeping uses the first/only result.
                    result = results[0] if results else {}
                    valid = any(bool(r.get('valid')) for r in results)

                    # Mark complete (the scheduler also releases resources).
                    self.scheduler.mark_complete(sensor_name, current_time, success=valid)

                    if valid:
                        self.logger.debug(f"{sensor_name}: Success")
                        self._record_collection_success(sensor_name)
                    elif result.get('metadata', {}).get('no_fix'):
                        # Expected "nothing to report yet" (e.g. GPS without sky
                        # view): keep polling at the normal interval, no backoff.
                        self.logger.debug(f"{sensor_name}: no fix yet")
                    else:
                        errors = result.get('errors', [])
                        self.logger.warning(f"{sensor_name}: Failed - {errors}")
                        self._record_collection_failure(sensor_name, current_time)
            except Exception as e:
                self.logger.error(f"Error collecting from {sensor_name}: {e}")
                self.scheduler.mark_complete(sensor_name, current_time, success=False)
                self._record_collection_failure(sensor_name, current_time)

        return emitted > 0

        return False

    def run(self):
        """Main collection loop"""
        self.logger.info("Starting data collection...")
        self._control('session_start',
                      sensors=sorted(self.sensors.keys()),
                      config=os.path.basename(getattr(self, 'config_path', '') or ''))
        self.policy.start()

        sample_count = 0
        last_status = time.time()

        while self.running:
            try:
                # Collect data
                if self.collect_once():
                    sample_count += 1

                # Periodic status update
                if time.time() - last_status >= 30:
                    self.logger.info(f"Collected {sample_count} cycles")
                    last_status = time.time()

                # Brief sleep to prevent CPU spinning
                time.sleep(0.1)

            except KeyboardInterrupt:
                self.logger.info("Received interrupt signal")
                break
            except Exception as e:
                self.logger.error(f"Collection error: {e}")
                time.sleep(1)

        self.shutdown()

    def shutdown(self):
        """Clean shutdown"""
        self.logger.info("Shutting down...")
        try:
            self._control('session_stop', events_written=self._seq)
        except Exception:
            pass
        self.running = False

        # Close file
        if self.current_file_handle:
            self.current_file_handle.close()

        # Cleanup sensors
        for sensor in self.sensors.values():
            try:
                sensor.cleanup()
            except Exception:
                pass

        self.logger.info(f"Session complete: {self.session_name}")

    def _handle_shutdown(self, signum, frame):
        """Handle shutdown signals"""
        self.running = False


def main():
    """Main entry point"""
    parser = argparse.ArgumentParser(description='Data Logger v2.0')
    parser.add_argument(
        '-c', '--config',
        default='config.yaml',
        help='Configuration file path'
    )
    parser.add_argument(
        '-o', '--output',
        help='Output directory (overrides config)'
    )
    parser.add_argument(
        '-d', '--debug',
        action='store_true',
        help='Enable debug logging'
    )

    args = parser.parse_args()

    # Create collector
    collector = DataCollector(
        config_path=args.config,
        output_dir=args.output
    )

    # Run collection
    collector.run()


if __name__ == '__main__':
    main()
