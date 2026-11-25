#!/usr/bin/env python3
"""
USB and Kernel Error Monitoring Plugin for Data Logger v2.0
Monitors USB errors, device disconnections, and kernel messages
"""

import subprocess
import re
import logging
from typing import Dict, Tuple, List
from collections import defaultdict
from .base import BaseSensor

logger = logging.getLogger(__name__)


class USBMonitorSensor(BaseSensor):
    """USB and kernel error monitoring sensor"""

    name = "usb_monitor"
    description = "USB device and kernel error monitoring"
    version = "2.0"

    default_config = {
        'enabled': True,
        'interval': 30,  # Check every 30 seconds
        'priority': 8,   # Very low priority
        'timeout': 10,
        'lookback_lines': 100  # Number of recent kernel log lines to check
    }

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.last_journal_cursor = None
        self.error_patterns = {
            'usb_disconnect': re.compile(r'usb (\d+-\d+(?:\.\d+)*): USB disconnect', re.IGNORECASE),
            'usb_reset': re.compile(r'usb (\d+-\d+(?:\.\d+)*): reset \w+ USB device', re.IGNORECASE),
            'usb_error': re.compile(r'usb.*error', re.IGNORECASE),
            'io_error': re.compile(r'I/O error', re.IGNORECASE),
            'timeout': re.compile(r'timeout', re.IGNORECASE),
            'device_not_responding': re.compile(r'device not responding', re.IGNORECASE),
            'firmware_failed': re.compile(r'firmware.*failed', re.IGNORECASE),
            'rtl_sdr_error': re.compile(r'rtl_\w+.*(?:error|fail|trap)', re.IGNORECASE),
            'hackrf_error': re.compile(r'hackrf.*(?:error|fail)', re.IGNORECASE),
            'divide_error': re.compile(r'trap divide error', re.IGNORECASE),
            'segfault': re.compile(r'segfault', re.IGNORECASE),
            'oom': re.compile(r'Out of memory', re.IGNORECASE),
            'drm_error': re.compile(r'\[drm\] \*ERROR\*', re.IGNORECASE)
        }

        # Device name patterns for identifying which device had errors
        self.device_patterns = {
            'rtl-sdr': re.compile(r'rtl_(?:sdr|fm|power|tcp|adsb|433)', re.IGNORECASE),
            'hackrf': re.compile(r'hackrf', re.IGNORECASE),
            'geiger': re.compile(r'ttyUSB\d+.*(?:CH340|GMC)', re.IGNORECASE),
            'gps': re.compile(r'ttyACM\d+.*(?:u-blox|GPS|VK-172)', re.IGNORECASE),
            'modem': re.compile(r'(?:cdc-wdm|wwp|MC7750)', re.IGNORECASE),
            'camera': re.compile(r'video\d+|uvcvideo', re.IGNORECASE),
            'coral': re.compile(r'apex|gasket', re.IGNORECASE),
            'wifi': re.compile(r'wl[px]\d+\w+|iwlwifi', re.IGNORECASE)
        }

    def initialize(self) -> bool:
        """Initialize sensor - get current journal position"""
        try:
            # Get current journal cursor to track new entries
            result = subprocess.run(
                ['journalctl', '-k', '-n', '1', '--output=json'],
                capture_output=True,
                text=True,
                timeout=5
            )
            if result.returncode == 0:
                import json
                try:
                    entry = json.loads(result.stdout)
                    self.last_journal_cursor = entry.get('__CURSOR')
                except Exception:
                    pass
        except Exception as e:
            logger.warning(f"Could not initialize journal cursor: {e}")

        return True

    def validate(self) -> Tuple[bool, str]:
        """Check if journalctl is available"""
        try:
            result = subprocess.run(
                ['journalctl', '--version'],
                capture_output=True,
                text=True,
                timeout=2
            )
            if result.returncode == 0:
                return True, "journalctl available for kernel log monitoring"
            else:
                return False, "journalctl not available"
        except Exception as e:
            return False, f"journalctl error: {e}"

    def collect(self) -> Dict:
        """Collect USB and kernel error information"""
        try:
            errors_found = []
            error_counts = defaultdict(int)
            affected_devices = defaultdict(int)

            # Get recent kernel messages
            cmd = ['journalctl', '-k', '--no-pager', '-n',
                   str(self.config.get('lookback_lines', 100))]

            # If we have a cursor, get only new entries
            if self.last_journal_cursor:
                cmd = ['journalctl', '-k', '--no-pager',
                       '--after-cursor', self.last_journal_cursor]

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.config.get('timeout', 10)
            )

            if result.returncode != 0:
                return self._create_result(
                    valid=False,
                    errors=['Failed to read kernel log']
                )

            log_lines = result.stdout.strip().split('\n')

            # Update cursor to latest entry
            if log_lines:
                cursor_result = subprocess.run(
                    ['journalctl', '-k', '-n', '1', '--output=json'],
                    capture_output=True,
                    text=True,
                    timeout=2
                )
                if cursor_result.returncode == 0:
                    import json
                    try:
                        entry = json.loads(cursor_result.stdout)
                        self.last_journal_cursor = entry.get('__CURSOR')
                    except Exception:
                        pass

            # Analyze each line for errors
            for line in log_lines:
                if not line.strip():
                    continue

                # Check each error pattern
                for error_type, pattern in self.error_patterns.items():
                    if pattern.search(line):
                        error_counts[error_type] += 1

                        # Try to identify affected device
                        matched_device = None
                        for device_name, device_pattern in self.device_patterns.items():
                            if device_pattern.search(line):
                                affected_devices[device_name] += 1
                                matched_device = device_name
                                break

                        # Store error details (limit to prevent huge data)
                        if len(errors_found) < 50:
                            errors_found.append({
                                'type': error_type,
                                'message': line[-200:],  # Last 200 chars
                                'device': matched_device or 'unknown'
                            })

            # Get current USB device list
            usb_devices = self._get_usb_devices()

            # Calculate summary stats
            total_errors = sum(error_counts.values())
            has_critical_errors = any(
                error_counts.get(t, 0) > 0
                for t in ['usb_disconnect', 'io_error', 'firmware_failed', 'oom']
            )

            return self._create_result(
                valid=True,
                data={
                    'total_errors': total_errors,
                    'has_critical_errors': has_critical_errors,
                    'error_counts': dict(error_counts),
                    'affected_devices': dict(affected_devices),
                    'recent_errors': errors_found[-10:],  # Last 10 errors
                    'usb_device_count': len(usb_devices),
                    'usb_devices': usb_devices
                },
                metadata={
                    'lines_checked': len(log_lines),
                    'cursor_tracking': self.last_journal_cursor is not None
                }
            )

        except Exception as e:
            return self._create_result(
                valid=False,
                errors=[str(e)]
            )

    def _get_usb_devices(self) -> List[Dict]:
        """Get list of currently connected USB devices"""
        try:
            result = subprocess.run(
                ['lsusb'],
                capture_output=True,
                text=True,
                timeout=5
            )

            if result.returncode != 0:
                return []

            devices = []
            for line in result.stdout.strip().split('\n'):
                # Parse lsusb output: Bus 002 Device 003: ID 1d50:604b OpenMoko, Inc. HackRF One SDR
                match = re.match(r'Bus (\d+) Device (\d+): ID ([0-9a-f]{4}):([0-9a-f]{4}) (.*)', line)
                if match:
                    bus, device, vendor, product, name = match.groups()
                    devices.append({
                        'bus': bus,
                        'device': device,
                        'vendor_id': vendor,
                        'product_id': product,
                        'name': name.strip()
                    })

            return devices

        except Exception as e:
            logger.debug(f"Error getting USB devices: {e}")
            return []

    def get_schema(self) -> Dict:
        """Describe USB monitor data format"""
        return {
            'total_errors': 'int - Total errors found in this collection interval',
            'has_critical_errors': 'bool - Whether critical errors were detected',
            'error_counts': 'dict - Count of each error type',
            'affected_devices': 'dict - Devices that had errors',
            'recent_errors': 'list - Last 10 error entries with type, message, device',
            'usb_device_count': 'int - Number of USB devices currently connected',
            'usb_devices': 'list - Connected USB devices with bus, vendor/product IDs, names'
        }

    def cleanup(self):
        """Cleanup - nothing to do"""
        pass


if __name__ == '__main__':
    """Test USB monitor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = USBMonitorSensor({'enabled': True, 'lookback_lines': 200})

    # Initialize
    if sensor.initialize():
        print("USB monitor sensor initialized\n")

        # Validate
        is_valid, msg = sensor.validate()
        print(f"Validation: {is_valid} - {msg}\n")

        if is_valid:
            # Collect data
            result = sensor.collect()
            print(json.dumps(result, indent=2))

            # Cleanup
            sensor.cleanup()
    else:
        print("Failed to initialize USB monitor sensor")
