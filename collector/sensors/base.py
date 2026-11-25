#!/usr/bin/env python3
"""
Base Sensor Class
Abstract class that all sensor plugins must inherit from
"""
from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone
import time


class BaseSensor(ABC):
    """
    Abstract base class for all sensor plugins

    All sensors must implement:
    - name: Unique sensor identifier
    - description: Human-readable description
    - collect(): Perform data collection and return standardized dict
    - validate(): Check if sensor can run
    - get_schema(): Describe output format

    Optional overrides:
    - initialize(): Setup sensor (called once at startup)
    - cleanup(): Cleanup resources (called on shutdown)
    """

    # Class-level metadata (must be overridden)
    name: str = "base"
    description: str = "Base sensor class"
    version: str = "1.0"

    # Default configuration (can be overridden)
    default_config = {
        'enabled': False,
        'interval': 10,
        'priority': 5,
        'timeout': 30
    }

    def __init__(self, config: Dict, hardware: Optional[Dict] = None):
        """
        Initialize sensor with configuration

        Args:
            config: Sensor configuration from config.yaml
            hardware: Hardware devices assigned by scheduler (optional)
        """
        # Merge default config with provided config
        self.config = {**self.default_config, **config}

        # Hardware assignment (managed by scheduler)
        self.hardware = hardware

        # Tracking
        self.last_collection_time = 0
        self.collection_count = 0
        self.error_count = 0
        self.last_error = None

    @abstractmethod
    def collect(self) -> Dict:
        """
        Perform one data collection cycle

        Returns:
            Dict with standardized format:
            {
                'sensor': 'sensor_name',
                'timestamp': '2025-10-27T12:34:56Z',
                'timestamp_unix': 1234567890.123,
                'valid': True/False,
                'data': {...},           # Sensor-specific data
                'metadata': {...},        # Collection metadata
                'errors': []             # Optional errors
            }
        """
        pass

    @abstractmethod
    def validate(self) -> Tuple[bool, str]:
        """
        Check if sensor can run

        Returns:
            Tuple of (is_valid, message)
            - is_valid: True if sensor can collect data
            - message: Status message or error description
        """
        pass

    @abstractmethod
    def get_schema(self) -> Dict:
        """
        Describe the sensor's output data format

        Returns:
            Dict describing the 'data' field structure
            Used for documentation and validation
        """
        pass

    def initialize(self) -> bool:
        """
        Initialize sensor (called once at startup)

        Override this to perform one-time setup:
        - Open connections
        - Configure hardware
        - Allocate resources

        Returns:
            True if initialization successful, False otherwise
        """
        return True

    def cleanup(self):
        """
        Cleanup sensor resources (called on shutdown)

        Override this to:
        - Close connections
        - Release hardware
        - Free resources
        """
        pass

    def should_collect(self, current_time: float) -> bool:
        """
        Check if sensor should collect data now

        Args:
            current_time: Current time (time.time())

        Returns:
            True if interval has elapsed since last collection
        """
        interval = self.config.get('interval', 10)
        return (current_time - self.last_collection_time) >= interval

    def _create_result(self, valid: bool, data: Optional[Dict] = None,
                      metadata: Optional[Dict] = None, errors: Optional[List[str]] = None) -> Dict:
        """
        Create standardized result dict

        Args:
            valid: Whether collection was successful
            data: Sensor-specific data
            metadata: Collection metadata
            errors: List of error messages

        Returns:
            Standardized result dict
        """
        timestamp = datetime.now(timezone.utc)

        result = {
            'sensor': self.name,
            'timestamp': timestamp.replace(tzinfo=None).isoformat() + 'Z',
            'timestamp_unix': time.time(),
            'valid': valid,
            'data': data or {},
            'metadata': metadata or {},
            'errors': errors or []
        }

        # Update tracking
        self.last_collection_time = time.time()
        self.collection_count += 1

        if not valid:
            self.error_count += 1
            if errors:
                self.last_error = errors[0]

        return result

    def get_stats(self) -> Dict:
        """
        Get sensor statistics

        Returns:
            Dict with collection stats
        """
        return {
            'sensor': self.name,
            'collections': self.collection_count,
            'errors': self.error_count,
            'last_error': self.last_error,
            'last_collection': self.last_collection_time,
            'interval': self.config.get('interval'),
            'priority': self.config.get('priority')
        }

    def get_info(self) -> Dict:
        """
        Get sensor information

        Returns:
            Dict with sensor metadata
        """
        return {
            'name': self.name,
            'description': self.description,
            'version': self.version,
            'enabled': self.config.get('enabled', False),
            'interval': self.config.get('interval'),
            'priority': self.config.get('priority')
        }

    def __repr__(self) -> str:
        """String representation"""
        return f"<{self.__class__.__name__} name={self.name} enabled={self.config.get('enabled')}>"


class HardwareRequirement:
    """
    Describes hardware requirements for a sensor

    Used by scheduler to assign appropriate hardware devices
    """

    def __init__(self, device_type: str, capabilities: Optional[List[str]] = None,
                 preferred: Optional[List[str]] = None, exclusive: bool = False):
        """
        Define hardware requirement

        Args:
            device_type: Type of device needed ('sdr', 'gps', 'wifi', 'serial')
            capabilities: Required capabilities (e.g., ['rx', 'freq_161_975_MHz'])
            preferred: Preferred device models (e.g., ['hackrf', 'rtl-sdr'])
            exclusive: Whether device must be used exclusively (True for SDR)
        """
        self.device_type = device_type
        self.capabilities = capabilities or []
        self.preferred = preferred or []
        self.exclusive = exclusive

    def matches(self, device: Dict) -> bool:
        """
        Check if device meets requirements

        Args:
            device: Device dict from hardware_discovery

        Returns:
            True if device matches requirements
        """
        # Check type
        if device.get('type') != self.device_type:
            return False

        # Check preferred models
        if self.preferred:
            device_model = device.get('device', '').lower()
            if not any(pref.lower() in device_model for pref in self.preferred):
                return False

        # Check capabilities (future expansion)
        # Could check frequency range, tuner type, etc.

        return True

    def __repr__(self) -> str:
        return f"<HardwareRequirement type={self.device_type} exclusive={self.exclusive}>"
