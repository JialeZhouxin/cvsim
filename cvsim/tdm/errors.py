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
    """Instantaneous dependency cycle (no strictly positive delay on the loop)."""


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
