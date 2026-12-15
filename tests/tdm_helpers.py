"""Shared network builders for TDM tests (test-only support)."""

from __future__ import annotations

import math

import numpy as np

from cvsim.tdm.config import Slice
from cvsim.tdm.network import (
    Connection,
    EventKey,
    Network,
    ReadoutRef,
    beamsplitter,
    coherent_source,
    delay,
    discard,
    displacement,
    heterodyne,
    homodyne,
    keep,
    phase_shifter,
    squeezed_source,
    vacuum_source,
)


def mode_id(instance: str, port: str, slot: int, op: str = "source") -> EventKey:
    return EventKey(instance, port, slot, op)


def aligned_slice(sl: Slice) -> tuple[tuple[EventKey, ...], np.ndarray, np.ndarray]:
    """Return (sorted ids, rbar, V) in a canonical order independent of layout."""

    order = tuple(sorted(sl.modes))
    indices = [sl.modes.index(mode) for mode in order]
    m = len(order)
    idx = indices + [i + m for i in indices]
    return order, sl.state.rbar[idx].copy(), sl.state.V[np.ix_(idx, idx)].copy()


def tdm_aligned(tdm) -> tuple[tuple[EventKey, ...], np.ndarray, np.ndarray]:
    order = tuple(sorted(tdm.mode_ids))
    indices = [tdm.physical(mode) for mode in order]
    if any(index is None for index in indices):
        raise AssertionError("live mode has no physical index")
    phys = [int(index) for index in indices if index is not None]
    m = tdm.nmode
    idx = phys + [i + m for i in phys]
    return order, tdm.state.rbar[idx].copy(), tdm.state.V[np.ix_(idx, idx)].copy()


def assert_slices_close(a: Slice, b: Slice, *, atol: float = 1e-12) -> None:
    ids_a, r_a, v_a = aligned_slice(a)
    ids_b, r_b, v_b = aligned_slice(b)
    assert ids_a == ids_b
    np.testing.assert_allclose(r_a, r_b, atol=atol, rtol=0)
    np.testing.assert_allclose(v_a, v_b, atol=atol, rtol=0)
    assert set(a.readouts) == set(b.readouts)
    for key in a.readouts:
        assert complex(a.readouts[key]) == complex(
            b.readouts[key]
        ) or abs(complex(a.readouts[key]) - complex(b.readouts[key])) <= atol
    assert a.in_flight == b.in_flight
    assert dict(a.outputs) == dict(b.outputs)


def wire(source: tuple[str, str], target: tuple[str, str]) -> Connection:
    return Connection(source=source, target=target)


def two_path_loop(
    d: int = 3,
    *,
    theta: float = -math.pi / 4,
    alpha: complex = 0.7,
    source_kind: str = "coherent",
) -> Network:
    """Two-path loop: fresh input + delayed return into one BS."""

    src = (
        vacuum_source("src")
        if source_kind == "vacuum"
        else coherent_source("src", alpha)
    )
    instances = (
        src,
        beamsplitter("bs", theta, 0.0),
        homodyne("hd", 0.0),
        delay("dly", d),
    )
    connections = (
        wire(("src", "out"), ("bs", "in0")),
        wire(("bs", "out0"), ("hd", "in")),
        wire(("bs", "out1"), ("dly", "in")),
        wire(("dly", "out"), ("bs", "in1")),
    )
    return Network(instances=instances, connections=connections, name="two_path_loop")


def feedforward_measure_network(
    *,
    y_alpha: complex = 0.4 / math.sqrt(2.0),
    visible_after: int = 0,
    control_delay: int = 1,
    initial_angle: float = 0.0,
    initial_alpha: float = 0.0,
) -> Network:
    """Independent readout branch, controlled homodyne angle and displacement."""

    instances = (
        coherent_source("y_src", y_alpha),
        homodyne("hy", 0.0),
        coherent_source("i_src", 1j),
        homodyne(
            "hd_i",
            ReadoutRef(
                instance="hy",
                port="out",
                gain=2.0,
                visible_after=visible_after,
                control_delay=control_delay,
                initial=initial_angle,
            ),
        ),
        vacuum_source("v_src"),
        displacement(
            "disp",
            ReadoutRef(
                instance="hy",
                port="out",
                gain=0.5,
                visible_after=visible_after,
                control_delay=control_delay,
                initial=initial_alpha,
            ),
        ),
        homodyne("hd_v", 0.0),
    )
    connections = (
        wire(("y_src", "out"), ("hy", "in")),
        wire(("i_src", "out"), ("hd_i", "in")),
        wire(("v_src", "out"), ("disp", "in")),
        wire(("disp", "out"), ("hd_v", "in")),
    )
    return Network(instances=instances, connections=connections, name="feedforward_measure")


def feedforward_kept_network(
    *,
    visible_after: int = 1,
    control_delay: int = 1,
    initial_alpha: float = 0.25,
) -> Network:
    """Replay-only readout branch driving a retained displacement."""

    instances = (
        vacuum_source("y_src"),
        homodyne("hy", 0.0),
        vacuum_source("v_src"),
        displacement(
            "disp",
            ReadoutRef(
                instance="hy",
                port="out",
                gain=0.5,
                visible_after=visible_after,
                control_delay=control_delay,
                initial=initial_alpha,
            ),
        ),
        keep("kept"),
    )
    connections = (
        wire(("y_src", "out"), ("hy", "in")),
        wire(("v_src", "out"), ("disp", "in")),
        wire(("disp", "out"), ("kept", "in")),
    )
    return Network(instances=instances, connections=connections, name="feedforward_kept")


def conditional_network(*, measurement_kind: str = "heterodyne") -> Network:
    """Squeezed/vacuum beam splitter with a conditioned kept output."""

    measure = (
        heterodyne("meas")
        if measurement_kind == "heterodyne"
        else homodyne("meas", 0.35)
    )
    instances = (
        squeezed_source("s0", 0.4, 0.15),
        vacuum_source("s1"),
        beamsplitter("bs", 0.6, 0.2),
        measure,
        keep("kept"),
    )
    connections = (
        wire(("s0", "out"), ("bs", "in0")),
        wire(("s1", "out"), ("bs", "in1")),
        wire(("bs", "out0"), ("meas", "in")),
        wire(("bs", "out1"), ("kept", "in")),
    )
    return Network(instances=instances, connections=connections, name="conditional")


def six_path_network() -> Network:
    """Six independent sources, three pairwise BS, one cross-pair mix,
    one delayed branch, and explicit measure/keep/discard terminals.
    """

    instances = (
        coherent_source("s0", 0.31 + 0.11j),
        coherent_source("s1", -0.27 + 0.19j),
        coherent_source("s2", 0.23 - 0.29j),
        coherent_source("s3", 0.41 + 0.07j),
        coherent_source("s4", -0.17 - 0.23j),
        coherent_source("s5", 0.29 - 0.13j),
        beamsplitter("bs01", -math.pi / 4, 0.0),
        beamsplitter("bs23", -math.pi / 4, 0.0),
        beamsplitter("bs45", -math.pi / 4, 0.0),
        beamsplitter("mix", -math.pi / 4, 0.3),
        delay("dly", 2),
        phase_shifter("ph", 0.37),
        homodyne("hd_a", 0.2),
        homodyne("hd_b", -0.15),
        discard("dis_a"),
        discard("dis_b"),
        keep("keep_a"),
        keep("keep_b"),
    )
    connections = (
        wire(("s0", "out"), ("bs01", "in0")),
        wire(("s1", "out"), ("bs01", "in1")),
        wire(("s2", "out"), ("bs23", "in0")),
        wire(("s3", "out"), ("bs23", "in1")),
        wire(("s4", "out"), ("bs45", "in0")),
        wire(("s5", "out"), ("bs45", "in1")),
        wire(("bs01", "out0"), ("mix", "in0")),
        wire(("bs23", "out0"), ("mix", "in1")),
        wire(("bs01", "out1"), ("hd_a", "in")),
        wire(("bs23", "out1"), ("dis_a", "in")),
        wire(("bs45", "out0"), ("dly", "in")),
        wire(("bs45", "out1"), ("ph", "in")),
        wire(("dly", "out"), ("hd_b", "in")),
        wire(("ph", "out"), ("keep_b", "in")),
        wire(("mix", "out0"), ("dis_b", "in")),
        wire(("mix", "out1"), ("keep_a", "in")),
    )
    return Network(instances=instances, connections=connections, name="six_path")
