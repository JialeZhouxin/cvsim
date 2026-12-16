"""Exceptions shared by the TDM package."""

from __future__ import annotations


class TdmError(ValueError):
    """Base error for the P1 TDM kernel."""


class NetworkError(TdmError):
    """Invalid network declaration.

    ``instance`` and ``port`` identify the failing site; ``reason`` is a short
    stable token used by tests and diagnostics.
    """

    def __init__(
        self,
        message: str,
        *,
        instance: str | None = None,
        port: str | None = None,
        reason: str | None = None,
    ) -> None:
        self.instance = instance
        self.port = port
        self.reason = reason
        super().__init__(message)


class UnsupportedDeviceError(NetworkError):
    """Device cannot be executed by P1 (declaration may still be inspectable)."""


class CausalCycleError(TdmError):
    """Instantaneous dependency cycle (no strictly positive delay on the loop).

    ``path`` is the ordered instance cycle (first and last entries repeat the
    closing node).  ``edges`` stores one ``(src_instance, src_port,
    dst_instance, dst_port)`` tuple per hop and ``labels`` the matching
    ``"src.port -> dst.port"`` strings, so the canvas can highlight the exact
    bound ports without parsing the message.
    """

    def __init__(
        self,
        message: str,
        *,
        path: tuple[str, ...] | list[str] = (),
        edges: tuple[tuple[str, str, str, str], ...] | list[tuple[str, str, str, str]] = (),
        labels: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.path = tuple(path)
        self.edges = tuple(tuple(edge) for edge in edges)
        self.labels = tuple(labels)
        super().__init__(message)


class StateError(TdmError):
    """Invalid mode lifecycle or state operation."""


class BudgetError(TdmError):
    """Pre-flight memory budget refused an allocation."""


class RunError(TdmError):
    """Runtime execution error."""


class MissingReadoutError(RunError):
    """A replay mode needs a measurement record that is absent."""


class UnavailableReadoutError(RunError):
    """A consumer tried to read a record before its controller-visible time."""


class DuplicateEventError(RunError):
    """The same event or record was consumed more than once."""


class AmbiguousReadoutError(NetworkError):
    """A readout reference did not name a unique classical output."""


class ConfigMismatchError(RunError):
    """Run state does not belong to this plan/config."""
