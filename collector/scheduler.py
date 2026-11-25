#!/usr/bin/env python3
"""
Priority-Based Resource Scheduler
Manages sensor execution and hardware resource allocation
"""
import time
import logging
from typing import List, Dict, Optional, Set, Tuple
from dataclasses import dataclass, field
from collections import defaultdict
import threading


@dataclass
class ScheduledTask:
    """Represents a scheduled sensor collection task"""
    sensor_name: str
    priority: int
    interval: float
    last_run: float = 0
    next_run: float = 0
    duration_estimate: float = 5.0  # Estimated collection duration
    resources: List[str] = field(default_factory=list)  # Required hardware resources
    exclusive: bool = False  # Requires exclusive resource access

    def is_due(self, current_time: float) -> bool:
        """Check if task is due to run"""
        return current_time >= self.next_run

    def update_schedule(self, current_time: float):
        """Update next run time after execution"""
        self.last_run = current_time
        self.next_run = current_time + self.interval


class ResourceScheduler:
    """
    Priority-based scheduler with resource arbitration

    Manages:
    - Task scheduling based on priority and intervals
    - Hardware resource allocation (exclusive/shared)
    - Concurrent execution limiting
    """

    def __init__(self, max_concurrent: int = 5):
        """
        Initialize scheduler

        Args:
            max_concurrent: Maximum number of concurrent sensor collections
        """
        self.max_concurrent = max_concurrent
        self.tasks: Dict[str, ScheduledTask] = {}
        self.resource_locks: Dict[str, threading.Lock] = defaultdict(threading.Lock)
        self.resource_owners: Dict[str, Optional[str]] = {}  # resource -> sensor_name
        self.running_tasks: Set[str] = set()
        self.logger = logging.getLogger('scheduler')

    def add_task(self, sensor_name: str, priority: int, interval: float,
                 resources: Optional[List[str]] = None, exclusive: bool = False,
                 duration_estimate: float = 5.0, start_offset: float = 0):
        """
        Add sensor task to scheduler

        Args:
            sensor_name: Unique sensor identifier
            priority: Priority (1=highest, 10=lowest)
            interval: Collection interval in seconds
            resources: List of required hardware resources (e.g., ['hackrf'])
            exclusive: Whether resources must be exclusively locked
            duration_estimate: Estimated collection duration in seconds
            start_offset: Initial delay before first run
        """
        current_time = time.time()

        task = ScheduledTask(
            sensor_name=sensor_name,
            priority=priority,
            interval=interval,
            last_run=0,
            next_run=current_time + start_offset,
            duration_estimate=duration_estimate,
            resources=resources or [],
            exclusive=exclusive
        )

        self.tasks[sensor_name] = task
        self.logger.debug(f"Added task: {sensor_name} (priority={priority}, interval={interval}s)")

    def can_run(self, task: ScheduledTask, current_time: float) -> Tuple[bool, str]:
        """
        Check if task can run now

        Args:
            task: Task to check
            current_time: Current time

        Returns:
            Tuple of (can_run, reason)
        """
        # Check if task is due
        if not task.is_due(current_time):
            return False, "Not due yet"

        # Check concurrent limit
        if len(self.running_tasks) >= self.max_concurrent:
            return False, f"Max concurrent tasks ({self.max_concurrent}) reached"

        # Check resource availability
        for resource in task.resources:
            if resource in self.resource_owners and self.resource_owners[resource] is not None:
                if self.resource_owners[resource] != task.sensor_name:
                    return False, f"Resource '{resource}' in use by {self.resource_owners[resource]}"

        return True, "OK"

    def acquire_resources(self, task: ScheduledTask) -> bool:
        """
        Acquire resources for task

        Args:
            task: Task requesting resources

        Returns:
            True if resources acquired successfully
        """
        acquired = []

        try:
            # Try to acquire all required resources
            for resource in task.resources:
                lock = self.resource_locks[resource]

                # Try to acquire lock (non-blocking)
                if lock.acquire(blocking=False):
                    self.resource_owners[resource] = task.sensor_name
                    acquired.append(resource)
                    self.logger.debug(f"{task.sensor_name} acquired resource: {resource}")
                else:
                    # Failed to acquire - rollback
                    for res in acquired:
                        self.resource_locks[res].release()
                        self.resource_owners[res] = None
                    return False

            # Mark task as running
            self.running_tasks.add(task.sensor_name)
            return True

        except Exception as e:
            # Rollback on error
            self.logger.error(f"Error acquiring resources for {task.sensor_name}: {e}")
            for res in acquired:
                try:
                    self.resource_locks[res].release()
                    self.resource_owners[res] = None
                except:
                    pass
            return False

    def release_resources(self, task: ScheduledTask):
        """
        Release resources held by task

        Args:
            task: Task releasing resources
        """
        for resource in task.resources:
            if resource in self.resource_owners and self.resource_owners[resource] == task.sensor_name:
                try:
                    self.resource_locks[resource].release()
                    self.resource_owners[resource] = None
                    self.logger.debug(f"{task.sensor_name} released resource: {resource}")
                except:
                    pass

        # Mark task as no longer running
        if task.sensor_name in self.running_tasks:
            self.running_tasks.remove(task.sensor_name)

    def get_next_tasks(self, current_time: float) -> List[ScheduledTask]:
        """
        Get tasks ready to run, sorted by priority

        Args:
            current_time: Current time

        Returns:
            List of tasks that can run, sorted by priority (highest first)
        """
        ready_tasks = []

        # Find tasks that are due and can run
        for task in self.tasks.values():
            can_run, reason = self.can_run(task, current_time)
            if can_run:
                ready_tasks.append(task)
            elif task.is_due(current_time):
                self.logger.debug(f"Task {task.sensor_name} is due but cannot run: {reason}")

        # Sort by priority (lower number = higher priority)
        ready_tasks.sort(key=lambda t: (t.priority, t.next_run))

        return ready_tasks

    def mark_complete(self, sensor_name: str, current_time: float, success: bool = True):
        """
        Mark task as complete and update schedule

        Args:
            sensor_name: Sensor that completed
            current_time: Current time
            success: Whether collection was successful
        """
        if sensor_name in self.tasks:
            task = self.tasks[sensor_name]

            # Release resources
            self.release_resources(task)

            # Update schedule
            task.update_schedule(current_time)

            self.logger.debug(f"Task {sensor_name} completed (success={success}), next run at {task.next_run}")

    def get_status(self) -> Dict:
        """
        Get scheduler status

        Returns:
            Dict with scheduler state information
        """
        current_time = time.time()

        return {
            'running_tasks': list(self.running_tasks),
            'task_count': len(self.tasks),
            'max_concurrent': self.max_concurrent,
            'resource_usage': {
                resource: owner for resource, owner in self.resource_owners.items() if owner is not None
            },
            'next_tasks': [
                {
                    'sensor': task.sensor_name,
                    'priority': task.priority,
                    'next_run_in': max(0, task.next_run - current_time)
                }
                for task in sorted(self.tasks.values(), key=lambda t: t.next_run)[:5]
            ]
        }

    def get_task(self, sensor_name: str) -> Optional[ScheduledTask]:
        """Get task by sensor name"""
        return self.tasks.get(sensor_name)


if __name__ == '__main__':
    """Test scheduler"""
    logging.basicConfig(level=logging.DEBUG)

    scheduler = ResourceScheduler(max_concurrent=3)

    # Add tasks
    scheduler.add_task('gps', priority=1, interval=1.0, resources=[], start_offset=0)
    scheduler.add_task('wifi', priority=2, interval=10.0, resources=[], start_offset=0)
    scheduler.add_task('ais', priority=3, interval=30.0, resources=['hackrf'], exclusive=True, duration_estimate=5.0, start_offset=15)
    scheduler.add_task('spectrum', priority=4, interval=60.0, resources=['hackrf'], exclusive=True, duration_estimate=10.0, start_offset=30)
    scheduler.add_task('adsb', priority=2, interval=10.0, resources=['rtl-sdr-2'], exclusive=True, duration_estimate=5.0, start_offset=10)

    # Simulate scheduling
    print("=== Scheduler Test ===\n")
    current_time = time.time()

    for i in range(20):
        print(f"\n--- Iteration {i+1} (t={i}) ---")

        # Get next tasks
        ready = scheduler.get_next_tasks(current_time)
        print(f"Ready tasks: {[t.sensor_name for t in ready]}")

        # Try to run tasks
        for task in ready[:scheduler.max_concurrent]:
            if scheduler.acquire_resources(task):
                print(f"  ✓ Running {task.sensor_name} (priority={task.priority}, resources={task.resources})")

                # Simulate task completion
                time.sleep(0.1)
                scheduler.mark_complete(task.sensor_name, current_time, success=True)
            else:
                print(f"  ✗ Cannot acquire resources for {task.sensor_name}")

        # Show status
        status = scheduler.get_status()
        print(f"Status: {status['running_tasks']}, Resources: {status['resource_usage']}")

        current_time += 1
        time.sleep(0.5)
