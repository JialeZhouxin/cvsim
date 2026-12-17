"""Single-slot compute gate shared by transient runs and persistent experiments."""

from __future__ import annotations

import threading

__all__ = ["ComputeGate", "gate_busy_error"]


class ComputeGate:
    """Thread-safe single-owner gate; owners are opaque identifiers."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owner: str | None = None
        self._event = threading.Event()
        self._event.set()

    def try_acquire(
        self, owner: str, *, blocking: bool = False, timeout: float | None = None
    ) -> bool:
        if not isinstance(owner, str) or not owner:
            raise ValueError("owner must be a non-empty string")
        if not blocking:
            with self._lock:
                if self._owner is not None:
                    return False
                self._owner = owner
                self._event.clear()
                return True
        acquired = self._event.wait(timeout)
        if not acquired:
            return False
        with self._lock:
            if self._owner is not None:
                return False
            self._owner = owner
            self._event.clear()
            return True

    def release(self, owner: str) -> bool:
        with self._lock:
            if self._owner != owner:
                return False
            self._owner = None
            self._event.set()
            return True

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner

    def is_busy(self) -> bool:
        with self._lock:
            return self._owner is not None


def gate_busy_error(owner: str | None, wanted: str) -> dict[str, object]:
    return {
        "code": "compute_busy",
        "message": "计算名额已被其它任务占用",
        "details": {"owner": owner, "requested_owner": wanted},
    }
