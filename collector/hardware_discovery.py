#!/usr/bin/env python3
"""
Hardware Discovery Module
Automatically detects available GPS, SDR, WiFi, and serial devices
"""
import subprocess
import re
import os
import glob
from typing import List, Dict, Optional

# Empty Dell internal GPS module slot. Opening its tty hangs the kernel, and
# its ttyUSB index varies between boots (ttyUSB1 in 2025, ttyUSB0 on the 2026-09-13/14
# boots, ttyUSB1 again after the next reboot),
# so it must be matched by USB ID, never by path.
PL2303_EMPTY_SLOT_VID_PID = ('067b', '2303')


def usb_vid_pid(tty_device: str) -> Optional[tuple]:
    """Resolve a tty node to its USB (vid, pid) via sysfs without opening it."""
    path = os.path.realpath(f'/sys/class/tty/{os.path.basename(tty_device)}/device')
    for _ in range(6):
        try:
            with open(os.path.join(path, 'idVendor')) as f:
                vid = f.read().strip().lower()
            with open(os.path.join(path, 'idProduct')) as f:
                return vid, f.read().strip().lower()
        except OSError:
            path = os.path.dirname(path)
    return None


class HardwareDiscovery:
    """Auto-detect available hardware for data collection"""

    @staticmethod
    def scan_all() -> Dict[str, List[Dict]]:
        """Scan for all hardware types"""
        return {
            'gps': HardwareDiscovery.scan_gps_devices(),
            'sdr': HardwareDiscovery.scan_sdr_devices(),
            'network': HardwareDiscovery.scan_network_interfaces(),
            'serial': HardwareDiscovery.scan_serial_devices()
        }

    @staticmethod
    def scan_gps_devices() -> List[Dict]:
        """
        Find all GPS receivers
        Checks: gpsd, ModemManager, USB GPS devices
        """
        devices = []

        # Check gpsd
        try:
            result = subprocess.run(
                ['gpspipe', '-w', '-n', '1'],
                capture_output=True,
                text=True,
                timeout=2
            )
            if result.returncode == 0:
                devices.append({
                    'type': 'gps',
                    'source': 'gpsd',
                    'device': '/dev/gps0',
                    'interface': 'gpsd',
                    'available': True
                })
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

        # Check ModemManager for cellular GPS
        try:
            result = subprocess.run(
                ['mmcli', '-L'],
                capture_output=True,
                text=True
            )
            if 'modem' in result.stdout.lower():
                # Check if modem has GPS capability
                modem_match = re.search(r'/Modem/(\d+)', result.stdout)
                if modem_match:
                    modem_id = modem_match.group(1)
                    caps_result = subprocess.run(
                        ['mmcli', '-m', modem_id],
                        capture_output=True,
                        text=True
                    )
                    if 'location' in caps_result.stdout.lower() or 'gps' in caps_result.stdout.lower():
                        devices.append({
                            'type': 'gps',
                            'source': 'modemmanager',
                            'device': f'/Modem/{modem_id}',
                            'interface': 'qmi',
                            'chipset': 'mc7750',
                            'available': True
                        })
        except FileNotFoundError:
            pass

        # Scan for USB GPS devices (U-blox, etc.)
        for tty_device in glob.glob('/dev/ttyACM*') + glob.glob('/dev/ttyUSB*'):
            # Skip known problematic devices
            if usb_vid_pid(tty_device) == PL2303_EMPTY_SLOT_VID_PID:
                continue

            try:
                # Check udev info for GPS-related keywords
                result = subprocess.run(
                    ['udevadm', 'info', tty_device],
                    capture_output=True,
                    text=True
                )
                udev_info = result.stdout.lower()

                # Look for GPS indicators
                if any(keyword in udev_info for keyword in ['gps', 'u-blox', 'ublox', 'gnss', 'vk-172', 'vk172']):
                    chipset = 'u-blox' if 'u-blox' in udev_info or 'ublox' in udev_info else 'unknown'
                    devices.append({
                        'type': 'gps',
                        'source': 'serial',
                        'device': tty_device,
                        'interface': 'nmea',
                        'chipset': chipset,
                        'available': True
                    })
            except:
                pass

        return devices

    @staticmethod
    def scan_sdr_devices() -> List[Dict]:
        """
        Find all SDR (Software Defined Radio) devices
        Checks: RTL-SDR, HackRF One
        """
        devices = []

        # Check for RTL-SDR devices
        try:
            result = subprocess.run(
                ['rtl_test', '-t'],
                capture_output=True,
                text=True,
                timeout=3
            )

            # rtl_test outputs to stderr, not stdout
            output = result.stderr + result.stdout

            # Count devices first
            device_count = 0
            for line in output.split('\n'):
                if 'Found' in line and 'device(s)' in line:
                    match = re.search(r'Found (\d+) device', line)
                    if match:
                        device_count = int(match.group(1))
                    break

            # If we found devices, extract tuner info
            if device_count > 0:
                # Look for tuner type in the combined output
                tuner = 'Unknown'
                if 'E4000' in output:
                    tuner = 'E4000'
                elif 'R820T' in output or 'Rafael Micro R820T' in output:
                    tuner = 'R820T'
                elif 'FC0013' in output:
                    tuner = 'FC0013'
                elif 'FC0012' in output:
                    tuner = 'FC0012'

                # Check for hardware filters
                has_filter = 'FlightAware' in output or 'ADS-B' in output
                filter_type = 'ADS-B_1090MHz' if has_filter else None

                # Add device(s)
                for i in range(device_count):
                    devices.append({
                        'type': 'rtl-sdr',
                        'device': f'rtl-sdr-{i}',
                        'index': i,
                        'tuner': tuner,
                        'filter': filter_type,
                        'frequency_range': '24MHz-1766MHz' if tuner == 'E4000' else '24MHz-1766MHz',
                        'available': True
                    })
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass
        except subprocess.CalledProcessError:
            # rtl_test might fail if device is in use
            pass

        # Check for HackRF One
        try:
            result = subprocess.run(
                ['hackrf_info'],
                capture_output=True,
                text=True,
                timeout=3
            )

            if result.returncode == 0 and 'Serial number' in result.stdout:
                # Extract serial number
                serial_match = re.search(r'Serial number:\s*0x([0-9a-fA-F]+)', result.stdout)
                serial = serial_match.group(1) if serial_match else 'unknown'

                devices.append({
                    'type': 'hackrf',
                    'device': 'hackrf',
                    'serial': serial,
                    'frequency_range': '1MHz-6GHz',
                    'available': True
                })
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

        return devices

    @staticmethod
    def scan_network_interfaces() -> List[Dict]:
        """
        Find all network interfaces (WiFi, Ethernet, Cellular)
        Uses: nmcli, /sys/class/net/
        """
        devices = []

        # Use nmcli to get interface info
        try:
            result = subprocess.run(
                ['nmcli', 'device', 'status'],
                capture_output=True,
                text=True
            )

            for line in result.stdout.split('\n')[1:]:  # Skip header
                parts = line.split()
                if len(parts) >= 2:
                    interface = parts[0]
                    device_type = parts[1]
                    state = parts[2] if len(parts) >= 3 else 'unknown'

                    if device_type == 'wifi':
                        # Check if interface can scan
                        wireless_capable = os.path.exists(f'/sys/class/net/{interface}/wireless')
                        devices.append({
                            'type': 'wifi',
                            'interface': interface,
                            'device_type': device_type,
                            'state': state,
                            'can_scan': wireless_capable,
                            'available': wireless_capable
                        })
                    elif device_type == 'gsm':
                        devices.append({
                            'type': 'cellular',
                            'interface': interface,
                            'device_type': device_type,
                            'state': state,
                            'available': True
                        })
                    elif device_type == 'ethernet':
                        devices.append({
                            'type': 'ethernet',
                            'interface': interface,
                            'device_type': device_type,
                            'state': state,
                            'available': True
                        })
        except FileNotFoundError:
            # Fallback: scan /sys/class/net/
            for interface in os.listdir('/sys/class/net/'):
                if interface == 'lo':  # Skip loopback
                    continue

                wireless = os.path.exists(f'/sys/class/net/{interface}/wireless')
                if wireless:
                    devices.append({
                        'type': 'wifi',
                        'interface': interface,
                        'device_type': 'wifi',
                        'state': 'unknown',
                        'can_scan': True,
                        'available': True
                    })

        return devices

    @staticmethod
    def scan_serial_devices() -> List[Dict]:
        """
        Find serial devices (Geiger counters, etc.)
        Identifies: GMC-300E (CH340), PL2303, FTDI
        """
        devices = []

        for tty_device in glob.glob('/dev/ttyUSB*') + glob.glob('/dev/ttyACM*'):
            # Skip known problematic devices
            if usb_vid_pid(tty_device) == PL2303_EMPTY_SLOT_VID_PID:
                continue

            try:
                result = subprocess.run(
                    ['udevadm', 'info', tty_device],
                    capture_output=True,
                    text=True
                )
                udev_info = result.stdout

                # Identify device type by USB chip
                device_info = {
                    'device': tty_device,
                    'available': True
                }

                # CH340 - Common on GMC-300E Geiger counters
                if 'CH340' in udev_info or '1a86:7523' in udev_info:
                    device_info.update({
                        'type': 'geiger_counter',
                        'chip': 'CH340',
                        'model': 'GMC-300E',
                        'baud_rate': 57600
                    })
                    devices.append(device_info)

                # FTDI chips - Generic serial
                elif 'FTDI' in udev_info or '0403:6001' in udev_info:
                    device_info.update({
                        'type': 'serial',
                        'chip': 'FTDI',
                        'model': 'Generic'
                    })
                    devices.append(device_info)

                # Qcserial - Sierra Wireless MC7750 modem
                elif 'qcserial' in udev_info:
                    # This is the MC7750 modem - skip (handled by ModemManager)
                    continue

            except:
                pass

        return devices

    @staticmethod
    def get_device_by_type(device_type: str, devices: Optional[Dict] = None) -> Optional[Dict]:
        """
        Get first available device of specified type

        Args:
            device_type: 'gps', 'hackrf', 'rtl-sdr', 'wifi', 'geiger_counter', etc.
            devices: Pre-scanned devices dict, or None to scan now

        Returns:
            Device dict or None if not found
        """
        if devices is None:
            devices = HardwareDiscovery.scan_all()

        # Map device types to categories
        category_map = {
            'gps': 'gps',
            'hackrf': 'sdr',
            'rtl-sdr': 'sdr',
            'wifi': 'network',
            'geiger_counter': 'serial',
            'cellular': 'network'
        }

        category = category_map.get(device_type)
        if not category:
            return None

        # Find matching device
        for device in devices.get(category, []):
            if device.get('type') == device_type and device.get('available'):
                return device

        return None


if __name__ == '__main__':
    """Test hardware discovery"""
    import json

    print("Scanning for hardware devices...\n")
    devices = HardwareDiscovery.scan_all()

    for category, device_list in devices.items():
        print(f"\n=== {category.upper()} Devices ===")
        if device_list:
            print(json.dumps(device_list, indent=2))
        else:
            print("  No devices found")
