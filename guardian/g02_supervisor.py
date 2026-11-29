"""G02 TEST_ONLY: serial tick/lock and passive readiness observation."""

from .guardian_core import State
from .single_instance import InstanceLock


class Supervisor:
    """Run Guardian under one state-directory lock; no termination actions."""

    def __init__(self, guardian, backend, lock_path, emit, ports=None):
        self.guardian = guardian
        self.backend = backend
        self.lock_path = lock_path
        self.emit = emit
        self.ports = dict(ports or {})
        self.readiness = {}

    def tick(self):
        states = self.guardian.tick()
        for name, port in self.ports.items():
            pid = self.guardian.runtime[name].pid
            status = "NOT_OBSERVED"
            if states[name] == State.RUNNING and pid is not None:
                try:
                    status = self.backend.listener_status(port, pid)
                except Exception:  # noqa
                    status = "UNKNOWN"
            value = (status, pid if states[name] == State.RUNNING else None)
            if self.readiness.get(name) != value:
                self.readiness[name] = value
                self.emit("LISTENER_STATE", name, port=port, state=status, pid=value[1])
        return states

    def run(self, stop_event, interval=2):
        """External stop event ends monitoring, not supervised processes."""
        if interval <= 0:
            raise ValueError("Invalid polling interval")
        with InstanceLock(self.lock_path):
            while not stop_event.is_set():
                self.tick()
                stop_event.wait(interval)
