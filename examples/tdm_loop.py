"""Two-path TDM loop: finite expansion, step runtime, pause and resume.

Run from the repository root with::

    uv run --no-sync python examples/tdm_loop.py
"""

from __future__ import annotations

import math
import time

import numpy as np

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig, Slice
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.network import (
    Connection,
    InputState,
    Network,
    beamsplitter,
    delay,
    homodyne,
    vacuum_source,
)
from cvsim.tdm.runtime import (
    RunState,
    initialize,
    resume,
    snapshot,
    step_event,
    step_slot,
)
from cvsim.tdm.state import TdmState

ATOL = 1e-10
AMP = 1.0 / math.sqrt(2.0)
HORIZON = 10
STAGES = ("pre_measure", "post_measure", "slot_end")


def _loop_network(d: int) -> Network:
    def wire(source: tuple[str, str], target: tuple[str, str]) -> Connection:
        return Connection(source=source, target=target)

    return Network(
        instances=(
            vacuum_source("src"),
            beamsplitter("bs", -math.pi / 4, 0.0),
            homodyne("hd", 0.0),
            delay("dly", d),
        ),
        connections=(
            wire(("src", "out"), ("bs", "in0")),
            wire(("bs", "out0"), ("hd", "in")),
            wire(("bs", "out1"), ("dly", "in")),
            wire(("dly", "out"), ("bs", "in1")),
        ),
        name="two_path_loop",
    )


def _aligned_slice(sl: Slice) -> tuple[tuple[object, ...], np.ndarray, np.ndarray]:
    order = tuple(sorted(sl.modes))
    indices = [sl.mode_index(mode) for mode in order]
    m = len(order)
    idx = indices + [i + m for i in indices]
    return order, sl.state.rbar[idx], sl.state.V[np.ix_(idx, idx)]


def _aligned_tdm(tdm: TdmState) -> tuple[tuple[object, ...], np.ndarray, np.ndarray]:
    order = tuple(sorted(tdm.mode_ids))
    indices = [tdm.physical(mode) for mode in order]
    phys = [int(index) for index in indices if index is not None]
    m = tdm.nmode
    idx = phys + [i + m for i in phys]
    return order, tdm.state.rbar[idx], tdm.state.V[np.ix_(idx, idx)]


def _max_diff(a: np.ndarray, b: np.ndarray) -> float:
    if a.size == 0:
        return 0.0
    return float(np.max(np.abs(a - b)))


def _completed(plan, state: RunState) -> bool:
    return not state.slot_open and state.event_index == len(plan.events)


def _advance_to(plan, state: RunState, target_slot: int) -> RunState:
    while not (_completed(plan, state) and state.slot >= target_slot):
        state = step_slot(plan, state).state
    return state


def _run_one(d: int) -> None:
    plan = compile_network(_loop_network(d))
    config = RunConfig(
        measurement_mode="mean",
        inputs={"src": {0: InputState.coherent(AMP)}},
    )
    started = time.perf_counter()
    expanded = run_expanded(plan, HORIZON, config)
    runtime = initialize(plan, config)
    for _ in range(HORIZON):
        runtime = step_slot(plan, runtime).state
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    slice_diff = 0.0
    readout_diff = 0.0
    for slot in range(HORIZON):
        for stage in STAGES:
            ids_e, r_e, v_e = _aligned_slice(expanded.slices[(slot, stage)])
            ids_r, r_r, v_r = _aligned_slice(runtime.slices[(slot, stage)])
            if ids_e != ids_r:
                raise RuntimeError(f"d={d} slot={slot} stage={stage}: mode ids differ")
            slice_diff = max(
                slice_diff, _max_diff(r_e, r_r), _max_diff(v_e, v_r)
            )
    if set(expanded.readouts) != set(runtime.readouts):
        raise RuntimeError(f"d={d}: readout keys differ")
    for key in expanded.readouts:
        readout_diff = max(
            readout_diff,
            abs(complex(expanded.readouts[key]) - complex(runtime.readouts[key])),
        )

    # Pause inside slot 2 after the first event, then resume two independent
    # copies to the same horizon.
    paused = initialize(plan, config)
    for _ in range(2):
        paused = step_slot(plan, paused).state
    paused = step_event(plan, paused).state
    if not paused.slot_open:
        raise RuntimeError(f"d={d}: pause point did not stay inside a slot")
    cursor = (paused.slot, paused.event_index, paused.slot_open)
    snap = snapshot(paused)
    first = _advance_to(plan, resume(plan, snap), HORIZON - 1)
    second = _advance_to(plan, resume(plan, snap), HORIZON - 1)

    resume_diff = 0.0
    for branch in (first, second):
        if set(branch.readouts) != set(runtime.readouts):
            raise RuntimeError(f"d={d}: resumed readout keys differ")
        for key in runtime.readouts:
            resume_diff = max(
                resume_diff,
                abs(complex(branch.readouts[key]) - complex(runtime.readouts[key])),
            )
        ids_b, r_b, v_b = _aligned_tdm(branch.tdm)
        ids_r, r_r, v_r = _aligned_tdm(runtime.tdm)
        if ids_b != ids_r:
            raise RuntimeError(f"d={d}: resumed mode ids differ")
        resume_diff = max(
            resume_diff, _max_diff(r_b, r_r), _max_diff(v_b, v_r)
        )

    slot_end_modes = [
        len(runtime.slices[(slot, "slot_end")].modes) for slot in range(HORIZON)
    ]
    return_slot = d
    return_readout = float(runtime.readouts[plan.readout_key(return_slot, "hd")])
    direct_readout = float(runtime.readouts[plan.readout_key(0, "hd")])
    resume_ok = resume_diff <= ATOL and slice_diff <= ATOL and readout_diff <= ATOL
    print(
        f"delay={d} "
        f"expanded_modes={expanded.metrics['total_modes']} "
        f"single_matrix_bytes={expanded.metrics['single_matrix_bytes']} "
        f"estimated_peak_bytes={expanded.metrics['estimated_peak_bytes']} "
        f"runtime_mode_peak={runtime.active_peak} "
        f"final_modes={runtime.tdm.nmode} "
        f"slot_end_modes={slot_end_modes} "
        f"return_slot={return_slot} "
        f"direct_readout={direct_readout:.12g} "
        f"return_readout={return_readout:.12g} "
        f"expanded_runtime_max_abs_diff={max(slice_diff, readout_diff):.3g} "
        f"resume_max_abs_diff={resume_diff:.3g} "
        f"pause_cursor={cursor} "
        f"resume_ok={resume_ok} "
        f"elapsed_ms={elapsed_ms:.3f}"
    )
    if not resume_ok:
        raise RuntimeError(
            f"d={d}: deviation exceeds tolerance "
            f"(slice={slice_diff}, readout={readout_diff}, resume={resume_diff})"
        )


def main() -> None:
    for d in (1, 3):
        _run_one(d)


if __name__ == "__main__":
    main()
