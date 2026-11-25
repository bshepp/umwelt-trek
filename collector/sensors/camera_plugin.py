#!/usr/bin/env python3
"""
Camera Object Detection Plugin for Data Logger v2.0
Uses Coral Edge TPU for real-time inference
"""

import subprocess
import json
import time
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Tuple, Optional, List

from .base import BaseSensor

V4L_BY_ID = '/dev/v4l/by-id'


def resolve_camera(device, by_id=V4L_BY_ID):
    """-> the /dev/videoN index for a configured camera, or None if it is not attached.
    An int (or a digit string) is taken as the index itself; anything else is matched by name."""
    import glob, os, re
    if isinstance(device, int) or str(device).isdigit():
        return int(device)
    hits = sorted(glob.glob(os.path.join(by_id, f'*{device}*-video-index0')))
    if not hits:
        return None
    m = re.search(r'video(\d+)$', os.path.realpath(hits[0]))
    return int(m.group(1)) if m else None

logger = logging.getLogger(__name__)


DEFAULT_CORAL_DIR = Path.home() / 'Projects' / 'coral_projects'
DEFAULT_PYTHON39 = Path.home() / '.pyenv' / 'versions' / '3.9.18' / 'bin' / 'python3'


class CameraPlugin(BaseSensor):
    """Camera sensor with Coral Edge TPU object detection"""

    name = "camera"
    description = "Coral Edge TPU object detection from a USB camera"
    version = "1.1"
    resources = ['camera']

    def __init__(self, config: Dict, hardware=None):
        """Initialize camera sensor

        Args:
            config: Sensor configuration from config.yaml
            hardware: Optional hardware assignment (not used for camera)
        """
        super().__init__(config)

        # Paths are configurable; defaults match this machine's setup but the
        # plugin should also work on a fresh box where coral_projects lives
        # next to the data_logger checkout.
        self.coral_dir = Path(config.get('coral_dir', DEFAULT_CORAL_DIR)).expanduser()
        self.python39 = Path(config.get('python', DEFAULT_PYTHON39)).expanduser()
        self.detect_script = Path(
            config.get('detect_script', self.coral_dir / 'detect_single.py')
        ).expanduser()

        # Configuration
        self.threshold = float(config.get('threshold', 0.5))
        # Which camera: a name (preferred) or a /dev/videoN index (legacy). A name is matched against
        # /dev/v4l/by-id/*<name>*-video-index0, e.g. 'C920_SERIAL_HERE', so the camera is found whatever USB port
        # it is on and whatever else is plugged in; an index changes with plug order.
        self.device_cfg = config.get('device', 0)
        self.device_id = self.device_cfg  # resolved to an index when used (see camera_index)
        self.timeout = float(config.get('timeout', 10))
        self.model_type = config.get('model', 'coral')  # coral, cpu, or none

        # Statistics
        self.total_captures = 0
        self.successful_captures = 0
        self.total_objects_detected = 0
        self.last_inference_time = None

        # Object class tracking
        self.object_counts = {}

        logger.info(f"Camera sensor initialized: device={self.device_id}, "
                   f"threshold={self.threshold}, model={self.model_type}")

    def validate(self) -> Tuple[bool, str]:
        """Validate camera and Coral TPU availability

        Returns:
            Tuple of (is_valid, message)
        """
        errors = []

        # Check Python 3.9 environment
        if not self.python39.exists():
            errors.append(f"Python 3.9 not found at {self.python39}")

        # Check detection script
        if not self.detect_script.exists():
            errors.append(f"Detection script not found at {self.detect_script}")

        # Check Coral TPU device
        if self.model_type == 'coral':
            try:
                result = subprocess.run(
                    ['ls', '/dev/apex_0'],
                    capture_output=True,
                    text=True,
                    timeout=2
                )
                if result.returncode != 0:
                    errors.append("Coral TPU device /dev/apex_0 not found")
            except (subprocess.SubprocessError, OSError) as e:
                errors.append(f"Error checking Coral TPU: {e}")

        # Test camera availability
        try:
            import cv2
            idx = self.camera_index()
            if idx is None:
                errors.append(f"Camera {self.device_cfg!r} is not attached (nothing matches under {V4L_BY_ID})")
            else:
                cap = cv2.VideoCapture(idx)
                if not cap.isOpened():
                    errors.append(f"Cannot open camera device {idx} ({self.device_cfg!r})")
                else:
                    cap.release()
        except ImportError:
            # OpenCV not available in main environment, but that's OK
            # The coral environment has it
            logger.debug("OpenCV not in main environment (expected)")
        except (OSError, RuntimeError) as e:
            errors.append(f"Error checking camera: {e}")

        if errors:
            return False, "; ".join(errors)

        return True, "Camera and Coral TPU ready"

    def camera_index(self):
        return resolve_camera(self.device_cfg)

    # A deliberate recording (analysis/field_video.py) or its review holds the camera and the Coral; it leaves
    # this marker so the sensor stands aside instead of failing into quarantine (2026-09-27).
    PAUSE_FILE = Path.home() / '.config' / 'data_logger' / 'camera_pause'

    def _paused(self):
        try:
            p = json.loads(self.PAUSE_FILE.read_text())
            if float(p.get('until', 0)) > time.time():
                return p
        except (OSError, ValueError):
            pass
        return None

    def collect(self) -> Dict:
        """Collect object detection data from camera

        Returns:
            Dict containing detection results
        """
        paused = self._paused()
        if paused:
            return self._create_result(valid=True, data={'paused': True, 'by': paused.get('by'),
                                                         'until': paused.get('until')},
                                       metadata={'note': 'camera held by a deliberate recording or its review'})
        start_time = time.time()
        self.total_captures += 1

        try:
            # Build command
            cmd = [
                str(self.python39),
                str(self.detect_script),
                '--threshold', str(self.threshold)
            ]

            idx = self.camera_index()
            if idx is None:
                return self._create_result(valid=False, data={}, errors=[f'camera {self.device_cfg!r} is not attached'])
            self.device_id = idx
            if idx != 0:
                cmd.extend(['--camera', str(idx)])

            # Run detection
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                cwd=str(self.coral_dir)
            )

            if result.returncode != 0:
                logger.error(f"Detection failed: {result.stderr}")
                return self._error_response(f"Detection failed: {result.stderr}")

            # Parse JSON output
            try:
                detection_data = json.loads(result.stdout)
            except json.JSONDecodeError as e:
                logger.error(f"JSON parse error: {e}")
                logger.debug(f"Raw output: {result.stdout}")
                return self._error_response(f"JSON parse error: {e}")

            # Process results
            self.successful_captures += 1
            objects = detection_data.get('objects', [])

            # Update statistics
            self.total_objects_detected += len(objects)
            self.last_inference_time = detection_data.get('inference_time_ms')

            # Track object types
            for obj in objects:
                label = obj.get('label', 'unknown')
                self.object_counts[label] = self.object_counts.get(label, 0) + 1

            # Build response
            collection_time = time.time() - start_time

            data = {
                'object_count': len(objects),
                'objects': objects,
                'inference_time_ms': detection_data.get('inference_time_ms'),
                'image_size': detection_data.get('image_size', [640, 480]),
                'model': self.model_type,
                'threshold': self.threshold,
                'device_id': self.device_id,
            }
            metadata = {
                'collection_time_ms': collection_time * 1000,
                'capture_number': self.total_captures,
                'success_rate': self.successful_captures / self.total_captures,
                'total_objects_detected': self.total_objects_detected,
            }
            return self._create_result(valid=True, data=data, metadata=metadata)

        except subprocess.TimeoutExpired:
            logger.error(f"Detection timeout after {self.timeout}s")
            return self._error_response(f"Detection timeout after {self.timeout}s")
        except (OSError, ValueError) as e:
            logger.error(f"Unexpected error: {e}")
            return self._error_response(str(e))

    def _error_response(self, error_msg: str) -> Dict:
        """Create standardized error result."""
        metadata = {
            'capture_number': self.total_captures,
            'success_rate': self.successful_captures / max(1, self.total_captures),
        }
        return self._create_result(valid=False, errors=[error_msg], metadata=metadata)

    def get_statistics(self) -> Dict:
        """Get sensor statistics

        Returns:
            Dict with sensor statistics
        """
        return {
            'total_captures': self.total_captures,
            'successful_captures': self.successful_captures,
            'success_rate': self.successful_captures / max(1, self.total_captures),
            'total_objects_detected': self.total_objects_detected,
            'average_objects_per_capture': (
                self.total_objects_detected / max(1, self.successful_captures)
            ),
            'last_inference_time_ms': self.last_inference_time,
            'object_counts': dict(self.object_counts),
            'top_objects': self._get_top_objects(5)
        }

    def _get_top_objects(self, n: int = 5) -> List[Dict]:
        """Get top N most detected objects

        Args:
            n: Number of top objects to return

        Returns:
            List of top objects with counts
        """
        sorted_objects = sorted(
            self.object_counts.items(),
            key=lambda x: x[1],
            reverse=True
        )[:n]

        return [
            {'label': label, 'count': count}
            for label, count in sorted_objects
        ]

    def get_schema(self) -> Dict:
        """Get JSON schema for camera data

        Returns:
            Dict containing the JSON schema
        """
        return {
            'type': 'object',
            'properties': {
                'timestamp': {'type': 'string', 'format': 'date-time'},
                'sensor_type': {'type': 'string', 'const': 'camera'},
                'valid': {'type': 'boolean'},
                'data': {
                    'type': 'object',
                    'properties': {
                        'object_count': {'type': 'integer', 'minimum': 0},
                        'objects': {
                            'type': 'array',
                            'items': {
                                'type': 'object',
                                'properties': {
                                    'label': {'type': 'string'},
                                    'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
                                    'bbox': {
                                        'type': 'array',
                                        'items': {'type': 'number'},
                                        'minItems': 4,
                                        'maxItems': 4
                                    }
                                },
                                'required': ['label', 'confidence']
                            }
                        },
                        'inference_time_ms': {'type': 'number', 'minimum': 0},
                        'image_size': {
                            'type': 'array',
                            'items': {'type': 'integer'},
                            'minItems': 2,
                            'maxItems': 2
                        },
                        'model': {'type': 'string'},
                        'threshold': {'type': 'number'},
                        'device_id': {'type': 'integer'}
                    },
                    'required': ['object_count', 'objects']
                },
                'error': {'type': 'string'},
                'metadata': {'type': 'object'}
            },
            'required': ['timestamp', 'sensor_type', 'valid']
        }

    def cleanup(self):
        """Cleanup sensor resources"""
        logger.info(f"Camera sensor cleanup: {self.get_statistics()}")

    def __repr__(self) -> str:
        return (f"CameraPlugin(device={self.device_id}, "
                f"model={self.model_type}, "
                f"captures={self.total_captures})")