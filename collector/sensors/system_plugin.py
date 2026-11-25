#!/usr/bin/env python3
"""
System Health Monitoring Plugin for Data Logger v2.0
Tracks CPU, memory, disk, battery, temperature, and Coral TPU status
"""

import psutil
import os
import logging
from typing import Dict, Tuple
from .base import BaseSensor

logger = logging.getLogger(__name__)


class SystemHealthSensor(BaseSensor):
    """System health monitoring sensor"""

    name = "system"
    description = "System health monitoring (CPU, memory, disk, battery, temperature)"
    version = "2.1"

    default_config = {
        'enabled': True,
        'interval': 10,  # Check every 10 seconds
        'priority': 7,   # Low priority - don't interfere with data collection
        'timeout': 5
    }

    def __init__(self, config: Dict, hardware: Dict = None):
        super().__init__(config, hardware)
        self.last_disk_io = None
        self.last_net_io = None

    def initialize(self) -> bool:
        """Initialize sensor - always succeeds"""
        # Capture initial disk I/O stats for delta calculations
        try:
            self.last_disk_io = psutil.disk_io_counters()
            self.last_net_io = psutil.net_io_counters()
        except Exception as e:
            logger.warning(f"Could not initialize I/O counters: {e}")
        return True

    def validate(self) -> Tuple[bool, str]:
        """Check if system health monitoring is available"""
        try:
            # Test basic psutil functions
            psutil.cpu_percent(interval=0.1)
            psutil.virtual_memory()
            return True, "System health monitoring available"
        except Exception as e:
            return False, f"psutil error: {e}"

    def collect(self) -> Dict:
        """Collect system health metrics"""
        try:
            health = {}

            # CPU metrics
            health['cpu_percent'] = psutil.cpu_percent(interval=0.1)
            health['cpu_load_1m'], health['cpu_load_5m'], health['cpu_load_15m'] = os.getloadavg()
            health['cpu_cores'] = psutil.cpu_count()

            # CPU temperature (if available)
            try:
                temps = psutil.sensors_temperatures()
                if 'coretemp' in temps and temps['coretemp']:
                    # Average all core temps
                    core_temps = [t.current for t in temps['coretemp'] if 'Core' in t.label or 'Package' in t.label]
                    if core_temps:
                        health['cpu_temp_c'] = round(sum(core_temps) / len(core_temps), 1)
                    else:
                        health['cpu_temp_c'] = temps['coretemp'][0].current
                elif temps:
                    # Use first available sensor
                    first_sensor = list(temps.values())[0]
                    if first_sensor:
                        health['cpu_temp_c'] = first_sensor[0].current
            except (AttributeError, KeyError):
                health['cpu_temp_c'] = None

            # Fan speed and the other thermometers (owner, 2026-10-14: computer physics for the dawn model).
            # On the E6420: dell_smm 'Processor Fan' + CPU/GPU, acpitz (the chassis sensor), nouveau (the GPU die).
            health['fan_rpm'] = None
            try:
                fans = getattr(psutil, 'sensors_fans', lambda: {})() or {}
                fan = next((f for v in fans.values() for f in v), None)
                if fan is not None:
                    health['fan_rpm'] = fan.current
            except (AttributeError, OSError):
                pass
            health['gpu_temp_c'] = health['chassis_temp_c'] = None
            try:
                temps = psutil.sensors_temperatures()
                for t in temps.get('dell_smm', []):
                    if t.label == 'GPU':
                        health['gpu_temp_c'] = t.current
                if health['gpu_temp_c'] is None and temps.get('nouveau'):
                    health['gpu_temp_c'] = temps['nouveau'][0].current
                for k in ('acpitz_0', 'acpitz'):
                    if temps.get(k):
                        health['chassis_temp_c'] = temps[k][0].current
                        break
            except (AttributeError, KeyError, OSError):
                pass

            # Memory metrics
            mem = psutil.virtual_memory()
            swap = psutil.swap_memory()
            health['memory_total_mb'] = round(mem.total / 1024 / 1024)
            health['memory_available_mb'] = round(mem.available / 1024 / 1024)
            health['memory_used_mb'] = round(mem.used / 1024 / 1024)
            health['memory_percent'] = mem.percent
            health['swap_used_mb'] = round(swap.used / 1024 / 1024)
            health['swap_percent'] = swap.percent

            # Disk I/O (delta since last collection)
            disk_io = psutil.disk_io_counters()
            if disk_io and self.last_disk_io:
                health['disk_read_mb'] = round((disk_io.read_bytes - self.last_disk_io.read_bytes) / 1024 / 1024, 2)
                health['disk_write_mb'] = round((disk_io.write_bytes - self.last_disk_io.write_bytes) / 1024 / 1024, 2)
                health['disk_read_ops'] = disk_io.read_count - self.last_disk_io.read_count
                health['disk_write_ops'] = disk_io.write_count - self.last_disk_io.write_count
                self.last_disk_io = disk_io
            elif disk_io:
                # First collection - just store for next time
                health['disk_read_mb'] = 0
                health['disk_write_mb'] = 0
                health['disk_read_ops'] = 0
                health['disk_write_ops'] = 0
                self.last_disk_io = disk_io

            # Disk space for main data partition
            disk_usage = psutil.disk_usage(os.path.expanduser('~'))
            health['disk_total_gb'] = round(disk_usage.total / 1024 / 1024 / 1024, 1)
            health['disk_used_gb'] = round(disk_usage.used / 1024 / 1024 / 1024, 1)
            health['disk_free_gb'] = round(disk_usage.free / 1024 / 1024 / 1024, 1)
            health['disk_percent'] = disk_usage.percent

            # Battery status
            battery = psutil.sensors_battery()
            if battery:
                health['battery_percent'] = battery.percent
                health['battery_plugged_in'] = battery.power_plugged
                health['battery_time_left_min'] = round(battery.secsleft / 60) if battery.secsleft > 0 else None
            else:
                health['battery_percent'] = None
                health['battery_plugged_in'] = True
                health['battery_time_left_min'] = None

            # Battery temperature (if available)
            try:
                temps = psutil.sensors_temperatures()
                if 'BAT0' in temps and temps['BAT0']:
                    health['battery_temp_c'] = round(temps['BAT0'][0].current, 1)
                else:
                    health['battery_temp_c'] = None
            except (AttributeError, KeyError):
                health['battery_temp_c'] = None

            # Network I/O (delta since last collection)
            net_io = psutil.net_io_counters()
            if self.last_net_io:
                health['net_sent_mb'] = round((net_io.bytes_sent - self.last_net_io.bytes_sent) / 1024 / 1024, 2)
                health['net_recv_mb'] = round((net_io.bytes_recv - self.last_net_io.bytes_recv) / 1024 / 1024, 2)
                health['net_packets_sent'] = net_io.packets_sent - self.last_net_io.packets_sent
                health['net_packets_recv'] = net_io.packets_recv - self.last_net_io.packets_recv
                self.last_net_io = net_io
            else:
                # First collection
                health['net_sent_mb'] = 0
                health['net_recv_mb'] = 0
                health['net_packets_sent'] = 0
                health['net_packets_recv'] = 0
                self.last_net_io = net_io

            # Coral Edge TPU metrics (if available)
            try:
                coral_temp = int(open('/sys/class/apex/apex_0/temp').read())
                coral_status = open('/sys/class/apex/apex_0/power/runtime_status').read().strip()
                coral_owned = int(open('/sys/class/apex/apex_0/is_device_owned').read())
                coral_pages = int(open('/sys/class/apex/apex_0/node_0_num_mapped_pages').read())

                # Read interrupt counts and sum them
                interrupt_data = open('/sys/class/apex/apex_0/interrupt_counts').read()
                total_interrupts = sum(
                    int(line.split(':')[1].strip())
                    for line in interrupt_data.strip().split('\n')
                    if ':' in line
                )

                health['coral_temp_c'] = round(coral_temp / 1000.0, 1)
                health['coral_power_state'] = coral_status
                health['coral_in_use'] = coral_owned > 0
                health['coral_mapped_pages'] = coral_pages
                health['coral_total_interrupts'] = total_interrupts
                health['coral_available'] = True
            except (FileNotFoundError, IOError):
                # Coral not present or not accessible
                health['coral_available'] = False
            except Exception as e:
                health['coral_available'] = False
                logger.debug(f"Coral TPU error: {e}")

            return self._create_result(
                valid=True,
                data=health,
                metadata={
                    'hostname': os.uname().nodename,
                    'platform': os.uname().sysname
                }
            )

        except Exception as e:
            return self._create_result(
                valid=False,
                errors=[str(e)]
            )

    def get_schema(self) -> Dict:
        """Describe system health data format"""
        return {
            'cpu_percent': 'float - CPU usage percentage',
            'cpu_load_1m': 'float - 1-minute load average',
            'cpu_load_5m': 'float - 5-minute load average',
            'cpu_load_15m': 'float - 15-minute load average',
            'cpu_cores': 'int - Number of CPU cores',
            'cpu_temp_c': 'float - CPU temperature in Celsius (null if unavailable)',
            'fan_rpm': 'int - first fan reported by the kernel (E6420: the processor fan, dell_smm); null if none',
            'gpu_temp_c': 'float - GPU temperature (dell_smm GPU, else nouveau); null if none',
            'chassis_temp_c': 'float - ACPI thermal zone (acpitz) temperature; null if none',
            'memory_total_mb': 'int - Total RAM in MB',
            'memory_available_mb': 'int - Available RAM in MB',
            'memory_used_mb': 'int - Used RAM in MB',
            'memory_percent': 'float - RAM usage percentage',
            'swap_used_mb': 'int - Swap space used in MB',
            'swap_percent': 'float - Swap usage percentage',
            'disk_read_mb': 'float - MB read since last collection',
            'disk_write_mb': 'float - MB written since last collection',
            'disk_read_ops': 'int - Read operations since last collection',
            'disk_write_ops': 'int - Write operations since last collection',
            'disk_total_gb': 'float - Total disk space in GB',
            'disk_used_gb': 'float - Used disk space in GB',
            'disk_free_gb': 'float - Free disk space in GB',
            'disk_percent': 'float - Disk usage percentage',
            'battery_percent': 'int - Battery percentage (null if no battery)',
            'battery_plugged_in': 'bool - AC power connected',
            'battery_time_left_min': 'int - Estimated battery time remaining in minutes',
            'battery_temp_c': 'float - Battery temperature in Celsius (null if unavailable)',
            'net_sent_mb': 'float - MB sent since last collection',
            'net_recv_mb': 'float - MB received since last collection',
            'net_packets_sent': 'int - Packets sent since last collection',
            'net_packets_recv': 'int - Packets received since last collection',
            'coral_temp_c': 'float - Coral TPU temperature in Celsius',
            'coral_power_state': 'string - Coral TPU power state',
            'coral_in_use': 'bool - Coral TPU currently in use',
            'coral_mapped_pages': 'int - Coral TPU mapped memory pages',
            'coral_total_interrupts': 'int - Coral TPU total interrupts',
            'coral_available': 'bool - Coral TPU device available'
        }

    def cleanup(self):
        """Cleanup - nothing to do"""
        pass


if __name__ == '__main__':
    """Test system health sensor plugin"""
    import json
    import logging
    logging.basicConfig(level=logging.DEBUG)

    sensor = SystemHealthSensor({'enabled': True})

    # Initialize
    if sensor.initialize():
        print("System health sensor initialized\n")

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
        print("Failed to initialize system health sensor")
