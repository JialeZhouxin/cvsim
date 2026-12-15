"""Shared scalar-domain checks for TDM validation."""

from __future__ import annotations

import cmath
import math
from typing import Any


def is_int(value: Any) -> bool:
    """Return whether ``value`` is a Python integer and not a ``bool``."""

    return isinstance(value, int) and not isinstance(value, bool)


def is_finite_real(value: Any) -> bool:
    """Return whether ``value`` is a finite Python int/float, excluding ``bool``."""

    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def is_finite_complex(value: Any) -> bool:
    """Return whether ``value`` is a finite Python real/complex number."""

    return (
        isinstance(value, (int, float, complex))
        and not isinstance(value, bool)
        and cmath.isfinite(complex(value))
    )
