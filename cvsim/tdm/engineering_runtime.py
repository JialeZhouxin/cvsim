"""Engineering runtime: sub-slot delay schedules and slot-level propagation.

The first version represents a rectangular slot mode with a sub-slot residual
as a lossless split into two sub-segments (delayed ``N`` and ``N±1`` slots) and
recombination with the overlap-length coefficients.  Only the declared output
projection is taken; complementary orthogonal modes are completed with
independent vacuum.  A slot-internal control that would cut the rectangular
mode requires explicit subdivision support and is rejected by
:func:`compile_delays` when the configuration asks for it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.engineering import EngineeringError, EngineeringSpec
from cvsim.tdm.errors import TdmError
from cvsim.tdm.temporal_delay import (
    DelayBoundary,
    DelayProjection,
    SlotWindowBasis,
    project_delay,
)

DELAY_SCHEDULE_VERSION = "delay_schedule_v1"


class EngineeringRuntimeError(TdmError):
    """Raised for unsupported delay schedules or causal violations."""


@dataclass(frozen=True)
class DelaySchedule:
    """Compiled sub-slot delay schedule for all declared delays.

    Attributes:
        templates: Delay id -> template projection for output slot ``k=0``.
            For output slot ``k`` the source slots shift by ``+k``.
        period_s: Slot period.
        width_s: Slot window width.
        delay_ids: Declared delay ids.
        in_flight_segments: Number of in-flight sub-segments per delay counted
            in the mode budget (one per nonzero overlap coefficient).
        mode_budget: Total extra in-flight sub-modes across delays.
        assumptions: Declared assumptions.
        version: Schedule version.
    """

    templates: dict[str, DelayProjection]
    period_s: float
    width_s: float
    delay_ids: tuple[str, ...]
    in_flight_segments: dict[str, int]
    mode_budget: int
    assumptions: tuple[str, ...]
    version: str = DELAY_SCHEDULE_VERSION

    def source_row(self, delay_id: str, slot: int) -> dict[int, float]:
        """Return ``{source_slot: amplitude}`` for output ``slot``."""
        if delay_id not in self.templates:
            raise EngineeringRuntimeError(f"unknown delay {delay_id!r}")
        proj = self.templates[delay_id]
        row = proj.K[0]
        out: dict[int, float] = {}
        for col, coeff in enumerate(row):
            if abs(coeff) > 0.0:
                out[proj.source_slots[col] + slot] = float(coeff)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "period_s": self.period_s,
            "width_s": self.width_s,
            "delay_ids": list(self.delay_ids),
            "in_flight_segments": self.in_flight_segments,
            "mode_budget": self.mode_budget,
            "templates": {k: v.to_dict() for k, v in self.templates.items()},
            "assumptions": list(self.assumptions),
        }


@dataclass
class DelayStreamState:
    """Streaming state of sub-slot delays with mode-identity queues.

    Attributes:
        slot: Next slot to produce outputs for.
        input_history: Mapping slot index -> single-mode input state.
        outputs: Mapping ``(delay_id, slot) -> GaussianState`` output modes.
        output_meta: Mapping ``(delay_id, slot)`` -> metadata (sources/weights).
        drained: True after the last allowed output slot.
        max_slot: Optional last output slot (inclusive) for finite drain.
    """

    slot: int = 0
    input_history: dict[int, GaussianState] = field(default_factory=dict)
    outputs: dict[tuple[str, int], GaussianState] = field(default_factory=dict)
    output_meta: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    drained: bool = False
    max_slot: int | None = None

    def copy(self) -> DelayStreamState:
        return DelayStreamState(
            slot=self.slot,
            input_history={k: v.copy() for k, v in self.input_history.items()},
            outputs={k: v.copy() for k, v in self.outputs.items()},
            output_meta={k: dict(v) for k, v in self.output_meta.items()},
            drained=self.drained,
            max_slot=self.max_slot,
        )


def compile_delays(
    plan: Any,
    engineering: EngineeringSpec | Mapping[str, Any],
    *,
    subdivision_supported: bool = False,
) -> DelaySchedule:
    """Compile declarative delay deviations into a streaming schedule.

    Args:
        plan: Bound engineering plan or mapping providing time base/clock.
        engineering: :class:`EngineeringSpec` or raw engineering mapping.
        subdivision_supported: Whether the downstream readout model can resolve
            slot-internal phase controls.

    Returns:
        A :class:`DelaySchedule`.

    Raises:
        EngineeringRuntimeError: for missing time base, negative delays,
            slot-internal controls without subdivision, or unsupported loops.
    """

    if isinstance(engineering, EngineeringSpec):
        spec = engineering
    elif isinstance(engineering, Mapping):
        from cvsim.tdm.engineering import parse_engineering

        try:
            spec = parse_engineering(engineering)
        except EngineeringError as exc:
            raise EngineeringRuntimeError(str(exc)) from exc
    else:
        raise EngineeringRuntimeError("engineering must be EngineeringSpec or mapping")

    # Slot period comes from the engineering time base or the design clock.
    period = spec.time_base.get("slot_period_s")
    if period is None:
        if hasattr(plan, "spec"):
            period = plan.spec.time_base.get("slot_period_s")
        elif isinstance(plan, Mapping):
            period = plan.get("slot_period_s") or plan.get("clock_period_s")
    if period is None:
        raise EngineeringRuntimeError(
            "缺少 slot period_s，无法编译延时子槽投影（不得默认按 40 ns）"
        )
    period = float(period)
    if not math.isfinite(period) or period <= 0.0:
        raise EngineeringRuntimeError("slot_period_s must be positive and finite")

    # Slot-internal control without subdivision capability is explicitly rejected.
    raw = spec.raw or {}
    controls_raw = raw.get("slot_controls") if isinstance(raw, Mapping) else None
    if controls_raw and not subdivision_supported:
        raise EngineeringRuntimeError(
            "槽内控制会切开矩形时间模，需要显式细分模式支持；当前路径不支持细分，已拒绝"
        )
    if spec.delays and raw.get("feedback_topology") in {"series", "loop", "recoupling"}:
        raise EngineeringRuntimeError(
            "串联/环路延时可能重新耦合被遗漏的互补模式，需要扩大基底后另行评审，已拒绝"
        )

    templates: dict[str, DelayProjection] = {}
    segments: dict[str, int] = {}
    for delay_id, item in spec.delays.items():
        residual = float(item["deviation_s"])
        nominal = int(item["nominal_slots"])
        boundary = DelayBoundary(kind="vacuum", description="cold-start vacuum")
        # Validate against slot 0 (cold start) with explicit reject as a check,
        # then build the cold-start vacuum projection.
        try:
            proj = project_delay(
                SlotWindowBasis(period, nominal, width_s=period),
                [0],
                residual,
                boundary,
            )
        except Exception as exc:  # TemporalDelayError propagates as runtime error
            raise EngineeringRuntimeError(f"delay {delay_id!r}: {exc}") from exc
        templates[delay_id] = proj
        nonzero = int(np.count_nonzero(proj.K[0]))
        segments[delay_id] = nonzero
    total_budget = int(sum(segments.values()))
    return DelaySchedule(
        templates=templates,
        period_s=period,
        width_s=period,
        delay_ids=tuple(sorted(templates)),
        in_flight_segments=segments,
        mode_budget=total_budget,
        assumptions=(
            "矩形窗、恒功率、正交时间模；槽内子段按重叠长度平方根合并",
            "未覆盖正交输入按独立真空补齐（Y=(I−XXᵀ)/2）",
            "每个 ADC 样本不沿整个光纤历史展开；只保留在途子段",
        ),
    )


def _input_state(
    state: DelayStreamState,
    schedule: DelaySchedule,
    slot: int,
) -> GaussianState:
    if slot in state.input_history:
        return state.input_history[slot]
    if slot < 0:
        return GaussianState.vacuum(1)
    # Input slot not yet supplied for a future slot is an explicit error.
    if slot >= state.slot:
        raise EngineeringRuntimeError(
            f"delay output at slot {state.slot} would read future input slot {slot}"
        )
    # Missing past slot under declared vacuum boundary: vacuum.
    return GaussianState.vacuum(1)


def compute_delay_output(
    state: DelayStreamState,
    schedule: DelaySchedule,
    delay_id: str,
    slot: int,
) -> tuple[GaussianState, dict[str, Any]]:
    """Compute the output mode and metadata for one delay and slot."""
    row = schedule.source_row(delay_id, slot)
    if not row:
        raise EngineeringRuntimeError(f"delay {delay_id!r} has empty row at slot {slot}")
    max_source = max(row)
    if max_source > slot:
        raise EngineeringRuntimeError(
            f"delay {delay_id!r} at slot {slot} reads future input slot {max_source}; "
            "early arrival/future read is not allowed"
        )
    sources = sorted(row)
    # Build joint input state from the contributing source modes in order.
    means = []
    blocks = []
    for s in sources:
        st = _input_state(state, schedule, s)
        means.append(st.rbar.copy())
        blocks.append((st.V, s))
    V = np.zeros((2 * len(sources), 2 * len(sources)), dtype=float)
    for i, (vi, _) in enumerate(blocks):
        for j, _unused in enumerate(blocks):
            # Independent input slots have no cross covariance.
            if i == j:
                V[i, i] = vi[0, 0]
                V[i, len(sources) + i] = vi[0, 1]
                V[len(sources) + i, i] = vi[1, 0]
                V[len(sources) + i, len(sources) + i] = vi[1, 1]
    rbar = (
        np.concatenate([means[i] for i in range(len(sources))])
        if False
        else np.array([means[i][q] for q in range(2) for i in range(len(sources))])
    )
    input_state = GaussianState(V=V, rbar=rbar)
    K_row = np.asarray([row[s] for s in sources], dtype=float)[None, :]
    n_in = len(sources)
    zero = np.zeros((1, n_in))
    X = np.block([[K_row, zero], [zero, K_row]])
    Y = 0.5 * (np.eye(2) - X @ X.T)
    # Apply rectangular channel manually (apply_delay_channel expects a projection).
    V_out = X @ V @ X.T + Y
    V_out = 0.5 * (V_out + V_out.T)
    r_out = X @ rbar
    out = GaussianState(V=V_out, rbar=r_out)
    meta = {
        "delay_id": delay_id,
        "slot": slot,
        "source_slots": sources,
        "weights": [float(row[s]) for s in sources],
        "period_s": schedule.period_s,
        "width_s": schedule.width_s,
    }
    return out, meta


def advance_delays(
    state: DelayStreamState,
    schedule: DelaySchedule,
    slot: int,
    *,
    inputs: Mapping[int, GaussianState] | None = None,
) -> None:
    """Advance all declared delays by one output slot in place.

    Args:
        state: Streaming delay state (mutated in place).
        schedule: Compiled delay schedule.
        slot: Absolute output slot to produce.
        inputs: Optional input states keyed by absolute slot to register
            before computing outputs.

    Raises:
        EngineeringRuntimeError: for out-of-order slots, future reads, negative
            physical delay or drain past ``max_slot``.
    """

    if inputs:
        for input_slot, input_state in inputs.items():
            if not isinstance(input_slot, int) or isinstance(input_slot, bool) or input_slot < 0:
                raise EngineeringRuntimeError("input slots must be non-negative integers")
            if not isinstance(input_state, GaussianState) or input_state.nmode != 1:
                raise EngineeringRuntimeError("input states must be single-mode GaussianState")
            if input_slot in state.input_history:
                existing = state.input_history[input_slot]
                if not (
                    np.allclose(existing.V, input_state.V, atol=1e-14)
                    and np.allclose(existing.rbar, input_state.rbar, atol=1e-14)
                ):
                    raise EngineeringRuntimeError(
                        f"input slot {input_slot} already registered with different state"
                    )
            state.input_history[input_slot] = input_state.copy()
    if slot < state.slot:
        raise EngineeringRuntimeError(f"delay stream slot {slot} is behind cursor {state.slot}")
    if state.drained or (state.max_slot is not None and slot > state.max_slot):
        raise EngineeringRuntimeError(f"delay stream drained; cannot advance to slot {slot}")
    for delay_id in schedule.delay_ids:
        out, meta = compute_delay_output(state, schedule, delay_id, slot)
        state.outputs[(delay_id, slot)] = out
        state.output_meta[(delay_id, slot)] = meta
    state.slot = slot + 1
    if state.max_slot is not None and state.slot > state.max_slot:
        state.drained = True
    # Bounded runs may set max_slot; input history is otherwise retained so
    # joint cross-slot moments can be queried without a second pass.  The mode
    # budget counts only in-flight sub-segments (see DelaySchedule.mode_budget).


def delay_output_joint(
    state: DelayStreamState,
    schedule: DelaySchedule,
    delay_id: str,
    slots: list[int],
) -> GaussianState:
    """Joint Gaussian state of several output slots of one delay (incl. cross-cov)."""
    rows = []
    source_all: set[int] = set()
    for k in slots:
        row = schedule.source_row(delay_id, k)
        rows.append(row)
        source_all.update(row)
    sources = sorted(source_all)
    col = {s: i for i, s in enumerate(sources)}
    K = np.zeros((len(slots), len(sources)), dtype=float)
    for r, row in enumerate(rows):
        for s, c in row.items():
            K[r, col[s]] = c
    n_in = len(sources)
    V_in = np.zeros((2 * n_in, 2 * n_in), dtype=float)
    r_in = np.zeros(2 * n_in, dtype=float)
    for i, s in enumerate(sources):
        st = _input_state(state, schedule, s)
        V_in[i, i] = st.V[0, 0]
        V_in[i, n_in + i] = st.V[0, 1]
        V_in[n_in + i, i] = st.V[1, 0]
        V_in[n_in + i, n_in + i] = st.V[1, 1]
        r_in[i] = st.rbar[0]
        r_in[n_in + i] = st.rbar[1]
    zero = np.zeros((len(slots), n_in))
    X = np.block([[K, zero], [zero, K]])
    Y = 0.5 * (np.eye(2 * len(slots)) - X @ X.T)
    V_out = X @ V_in @ X.T + Y
    r_out = X @ r_in
    return GaussianState(V=0.5 * (V_out + V_out.T), rbar=r_out)


def slot_control_overlap(
    slot_start_s: float,
    slot_stop_s: float,
    effective_s: float,
) -> dict[str, float]:
    """Overlap coefficients when a control switches inside a rectangular slot.

    The slot mode is split at ``effective_s``: the part before keeps phase and
    the part after flips by π.  Returns the overlap amplitude with the original
    rectangular mode and with the orthogonal complement mode.
    """
    duration = float(slot_stop_s) - float(slot_start_s)
    if duration <= 0.0:
        raise EngineeringRuntimeError("slot_stop_s must exceed slot_start_s")
    if effective_s <= slot_start_s:
        # The whole slot is after the control flips the phase by π.
        return {"original": -1.0, "complement": 0.0, "before_fraction": 0.0, "after_fraction": 1.0}
    if effective_s >= slot_stop_s:
        return {"original": 1.0, "complement": 0.0, "before_fraction": 1.0, "after_fraction": 0.0}
    before = (float(effective_s) - float(slot_start_s)) / duration
    after = 1.0 - before
    original = before - after
    complement = math.sqrt(max(0.0, 1.0 - original * original))
    return {
        "original": original,
        "complement": complement,
        "before_fraction": before,
        "after_fraction": after,
    }


# ---------------------------------------------------------------------------
# B5: causal engineering step with public delivery and visible update
# ---------------------------------------------------------------------------


class CausalityError(TdmError):
    """Raised when a controller would use undelivered information or a direct loop."""


@dataclass(frozen=True)
class EngineeringRunPlan:
    """Slot-level engineering run plan for the P5 causal pipeline.

    Attributes:
        slot_period_s: Physical slot period.
        receiver: Optional receiver map used for normalization.
        response: Optional analog response plan for the readout path.
        delay_schedule: Optional compiled delay schedule.
        delay_id: Delay id used by the schedule.
        delivery_latency_s: Delay from window end to public availability.
        control_latency_s: Delay from public availability to control effect.
        control_enabled: Whether delivered records drive a control instruction.
        control_gain / control_offset: Control law ``gain * value + offset``.
        control_kind: ``"phase"`` (supported sub-slot values 0 or π) or
            ``"displacement"``.
        quadrature_phi: Readout quadrature angle.
        seed / repeat: Random stream addressing for internal samples.
        device: Device identifier used in event seeds.
        delivery_quantized: Mark delivered records as finite-bit quantized
            (forces ``posterior_unavailable``).
        theory_moments: Whether exact unconditional moments are requested.
        nonlinear_control: Whether the control law is nonlinear.
        feedback_loop: Whether a feedback loop closes the readout to input.
        initial_inputs: Optional mapping slot -> input GaussianState; vacuum by
            default.
        visible_prior: Optional GaussianState for a one-mode visible posterior.
        visible_H: Optional H matrix matching ``visible_prior``.
    """

    slot_period_s: float
    receiver: Any | None = None
    response: Any | None = None
    delay_schedule: DelaySchedule | None = None
    delay_id: str | None = None
    delivery_latency_s: float = 3e-9
    control_latency_s: float = 7e-9
    control_enabled: bool = False
    control_gain: float = 1.0
    control_offset: float = 0.0
    control_kind: str = "phase"
    quadrature_phi: float = 0.0
    seed: int = 0
    repeat: int = 0
    device: str = "hd"
    delivery_quantized: bool = False
    theory_moments: bool = False
    nonlinear_control: bool = False
    feedback_loop: bool = False
    initial_inputs: Mapping[int, GaussianState] = field(default_factory=dict)
    visible_prior: GaussianState | None = None
    visible_H: np.ndarray | None = None
    # Optional per-slot external samples (e.g. from the optical TDM kernel).
    # When present for a slot the simulator uses that value instead of drawing
    # an independent sample, while delivery/control/visible semantics remain.
    external_samples: Mapping[int, float] = field(default_factory=dict)
    external_meta: Mapping[int, Mapping[str, Any]] = field(default_factory=dict)
    version: str = "engineering_run_plan_v1"


@dataclass
class EngineeringRunState:
    """Committed engineering run state (slot cursor, records, controls, visible).

    Attributes:
        slot: Next slot index to advance.
        time_s: Last committed physical time (seconds).
        delay_state: Delay streaming state (if delays present).
        internal_samples: Hidden simulator samples (never public).
        pending_delivery: Records sampled but not yet available to controllers.
        public_records: Delivered public records keyed by record id.
        delivered_order: Delivery order record ids.
        pending_controls: Control instructions not yet effective.
        effective_controls: Controls already applied with their effective time.
        visible: Optional :class:`VisibleState` with delivered-only updates.
        rng_cursor: Number of random draws consumed.
        last_random_key: Last random event address.
        events: Committed event detail log.
        cancelled: Cancellation flag.
        waveform_blocks: Committed public waveform blocks (references only).
        delivered_ids: Set of delivered record ids.
    """

    slot: int = 0
    time_s: float = 0.0
    delay_state: DelayStreamState = field(default_factory=DelayStreamState)
    internal_samples: list[dict[str, Any]] = field(default_factory=list)
    pending_delivery: list[dict[str, Any]] = field(default_factory=list)
    public_records: dict[str, dict[str, Any]] = field(default_factory=dict)
    delivered_order: list[str] = field(default_factory=list)
    pending_controls: list[dict[str, Any]] = field(default_factory=list)
    effective_controls: list[dict[str, Any]] = field(default_factory=list)
    visible: Any | None = None
    rng_cursor: int = 0
    last_random_key: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    cancelled: bool = False
    waveform_blocks: list[dict[str, Any]] = field(default_factory=list)
    delivered_ids: set[str] = field(default_factory=set)

    def copy(self) -> EngineeringRunState:
        return EngineeringRunState(
            slot=self.slot,
            time_s=self.time_s,
            delay_state=self.delay_state.copy(),
            internal_samples=[dict(x) for x in self.internal_samples],
            pending_delivery=[dict(x) for x in self.pending_delivery],
            public_records={k: dict(v) for k, v in self.public_records.items()},
            delivered_order=list(self.delivered_order),
            pending_controls=[dict(x) for x in self.pending_controls],
            effective_controls=[dict(x) for x in self.effective_controls],
            visible=self.visible.copy() if self.visible is not None else None,
            rng_cursor=self.rng_cursor,
            last_random_key=self.last_random_key,
            events=[dict(e) for e in self.events],
            cancelled=self.cancelled,
            waveform_blocks=[dict(b) for b in self.waveform_blocks],
            delivered_ids=set(self.delivered_ids),
        )


@dataclass
class EngineeringStep:
    """Result of one engineering advance (slot with grouped event details)."""

    state: EngineeringRunState
    committed: bool
    events: tuple[dict[str, Any], ...]
    public_records: tuple[dict[str, Any], ...]
    control_events: tuple[dict[str, Any], ...]
    visible_status: str
    internal_summary: dict[str, Any]


def initialize_engineering_state(
    plan: EngineeringRunPlan, *, max_slot: int | None = None
) -> EngineeringRunState:
    """Create the cold-start engineering state, validating causality."""
    validate_engineering_plan(plan)
    state = EngineeringRunState(slot=0, time_s=0.0, delay_state=DelayStreamState(max_slot=max_slot))
    if plan.visible_prior is not None:
        from cvsim.tdm.visible import predict_visible

        H: np.ndarray
        if plan.visible_H is None:
            H = np.zeros((1, 2 * plan.visible_prior.nmode))
            H[0, 0] = 1.0
        else:
            H = np.asarray(plan.visible_H, dtype=float)
        state.visible = predict_visible(
            plan.visible_prior,
            {
                "H": H,
                "R": np.zeros((H.shape[0], H.shape[0])),
                "output_ids": [f"record{i}" for i in range(H.shape[0])],
                "output_available_s": [0.0] * H.shape[0],
            },
        )
    return state


def response_has_direct_term(response: Any) -> bool:
    """Whether the response lets the current input affect the current output."""
    if response is None:
        return False
    kind = getattr(response, "kind", None)
    delay = int(getattr(response, "delay_samples", 0))
    if delay > 0:
        return False
    if kind == "identity":
        return True
    if kind == "fir":
        coeffs = tuple(getattr(response, "fir_coeffs", ()))
        return bool(coeffs) and abs(coeffs[0]) > 0.0
    if kind == "single_pole":
        return True
    return True


def validate_engineering_plan(plan: EngineeringRunPlan) -> None:
    """Reject causality violations and unsupported closed-loop theory settings.

    Raises:
        CausalityError: for negative latencies, direct-path zero-delay loop or
            theoretical moments requested for a nonlinear closed loop.
    """
    if plan.slot_period_s <= 0.0 or not math.isfinite(plan.slot_period_s):
        raise CausalityError("slot_period_s must be positive and finite")
    if plan.delivery_latency_s < 0.0 or plan.control_latency_s < 0.0:
        raise CausalityError("delivery and control latencies must be non-negative")
    if plan.delay_schedule is not None and plan.delay_id not in plan.delay_schedule.templates:
        raise CausalityError(f"delay_id {plan.delay_id!r} not in schedule")
    if plan.control_kind not in {"phase", "displacement"}:
        raise CausalityError(f"unsupported control kind {plan.control_kind!r}")
    if (
        plan.theory_moments
        and (plan.nonlinear_control or plan.control_enabled)
        and plan.nonlinear_control
    ):
        # Only fixed linear settings or interpretable sampled results open.
        raise CausalityError("无条件理论矩只开放固定线性设置；非线性闭环只开放采样结果")
    if plan.feedback_loop and response_has_direct_term(plan.response):
        total_delay = plan.delivery_latency_s + plan.control_latency_s
        if total_delay <= 0.0:
            raise CausalityError(
                "direct-path response (b0 ≠ 0) with zero-delay feedback forms an "
                "instantaneous algebraic loop; add a strict positive delay"
            )
    if plan.delay_schedule is not None:
        for proj in plan.delay_schedule.templates.values():
            if proj.residual_s + proj.nominal_slots * proj.period_s < 0.0:
                raise CausalityError("negative physical delay rejected")


def _quadrature_vector(phi: float) -> np.ndarray:
    # Single mode xxpp: x_phi = x cosφ + p sinφ.
    return np.array([math.cos(phi), math.sin(phi)], dtype=float)


def _rotate_state_phase(state: GaussianState, theta: float) -> GaussianState:
    from cvsim.gaussian.gates import phase

    return phase(state, theta, mode=0)


def _apply_complex_overlap(state: GaussianState, c: complex) -> GaussianState:
    """Apply a complex temporal-mode overlap ``a_out = c a + vacuum complement``.

    For one mode in xxpp, multiplication by ``c`` acts on ``(x, p)`` as
    ``[[Re c, -Im c], [Im c, Re c]]``; the orthogonal complement (vacuum) gives
    ``Y = (1 − |c|²) I / 2``.  This preserves the uncertainty relation and
    reduces to phase rotation when ``|c| = 1``.
    """
    re, im = c.real, c.imag
    M = np.array([[re, -im], [im, re]], dtype=float)
    mod_sq = re * re + im * im
    if mod_sq > 1.0 + 1e-10:
        raise CausalityError("temporal mode overlap exceeds unit norm")
    mod_sq = min(1.0, mod_sq)
    V = M @ state.V @ M.T + 0.5 * (1.0 - mod_sq) * np.eye(2)
    V = 0.5 * (V + V.T)
    r = M @ state.rbar
    return GaussianState(V=V, rbar=r)


def _apply_control_to_slot(
    plan: EngineeringRunPlan,
    state: EngineeringRunState,
    slot: int,
    input_state: GaussianState,
) -> tuple[GaussianState, list[dict[str, Any]]]:
    t_start = slot * plan.slot_period_s
    t_end = t_start + plan.slot_period_s
    effects: list[dict[str, Any]] = []
    result = input_state
    if plan.control_kind != "phase":
        # Displacement controls are not part of the first causal slot model.
        if any(c["effective_s"] <= t_end for c in state.pending_controls):
            raise CausalityError(
                f"control kind {plan.control_kind!r} is not supported by the slot model"
            )
        return result, effects
    # Controls effective at/before slot start apply to the entire slot.
    # Duplicate control ids (for example a retried legacy flip_phase delivery)
    # are applied once; the same guard is used when scheduling new controls.
    seen_whole: set[str] = set()
    due_whole: list[dict[str, Any]] = []
    for c in state.pending_controls:
        if c["effective_s"] <= t_start:
            cid = str(c.get("id"))
            if cid in seen_whole:
                continue
            seen_whole.add(cid)
            due_whole.append(c)
    for ctrl in due_whole:
        theta = float(ctrl["value"])
        coeff_whole = complex(math.cos(theta), math.sin(theta))
        result = _apply_complex_overlap(result, coeff_whole)
        effects.append(
            {
                "control_id": ctrl["id"],
                "whole_slot": True,
                "theta": theta,
                "original_coefficient": float(coeff_whole.real),
                "complement_coefficient": 0.0,
            }
        )
    # Controls effective strictly inside the slot split the rectangular mode.
    seen_partial: set[str] = set()
    due_partial: list[dict[str, Any]] = []
    for c in state.pending_controls:
        if t_start < c["effective_s"] < t_end:
            cid = str(c.get("id"))
            if cid in seen_partial:
                continue
            seen_partial.add(cid)
            due_partial.append(c)
    for ctrl in due_partial:
        theta = float(ctrl["value"])
        coef = slot_control_overlap(t_start, t_end, ctrl["effective_s"])
        before = coef["before_fraction"]
        after = coef["after_fraction"]
        coeff_partial = before + after * complex(math.cos(theta), math.sin(theta))
        mod_sq = min(
            1.0,
            coeff_partial.real * coeff_partial.real + coeff_partial.imag * coeff_partial.imag,
        )
        result = _apply_complex_overlap(result, coeff_partial)
        effects.append(
            {
                "control_id": ctrl["id"],
                "whole_slot": False,
                "effective_s": ctrl["effective_s"],
                "theta": theta,
                "original_coefficient": float(coeff_partial.real),
                "complex_coefficient": [float(coeff_partial.real), float(coeff_partial.imag)],
                "complement_coefficient": math.sqrt(max(0.0, 1.0 - mod_sq)),
                "before_fraction": before,
                "after_fraction": after,
            }
        )
    return result, effects


def _draw_internal_sample(
    plan: EngineeringRunPlan, slot: int, mean: float, variance: float
) -> float:
    from cvsim.tdm.measurement import event_rng
    from cvsim.tdm.network import EventKey

    if variance < 0.0 and variance > -1e-12:
        variance = 0.0
    if variance < 0.0:
        raise CausalityError("negative readout variance")
    rng = event_rng(
        plan.seed, plan.repeat, plan.device, EventKey(plan.device, "readout", slot, "homodyne")
    )
    return float(mean + math.sqrt(variance) * rng.normal())


def advance_engineering(
    plan: EngineeringRunPlan,
    state: EngineeringRunState,
    *,
    unit: str = "slot",
) -> EngineeringStep:
    """Advance one slot with causal sub-event ordering and atomic commit.

    Order: optical input, moment handover, internal sampling, response/ADC,
    public delivery (only records whose ``available_s`` has been reached),
    visible update, control effect scheduling.  Only public records enter the
    controller; internal samples are never used to drive controls.
    """
    validate_engineering_plan(plan)
    if unit not in {"slot", "event"}:
        raise CausalityError("unit must be 'slot' or 'event'")
    if state.cancelled:
        raise CausalityError("run is cancelled")
    new_state = state.copy()
    slot = new_state.slot
    t_start = slot * plan.slot_period_s
    t_end = t_start + plan.slot_period_s
    step_events: list[dict[str, Any]] = []
    new_public: list[dict[str, Any]] = []
    new_controls: list[dict[str, Any]] = []

    # 0) Deliver public records whose availability time falls within this slot
    # so that controls they produce can act on the later part of this slot.
    due_now = sorted(
        [r for r in new_state.pending_delivery if r["available_s"] <= t_end],
        key=lambda r: (r["available_s"], r["id"]),
    )
    for rec in due_now:
        new_state.pending_delivery = [r for r in new_state.pending_delivery if r["id"] != rec["id"]]
        if rec["id"] in new_state.delivered_ids:
            continue
        avail = rec["available_s"]
        public = dict(rec)
        public["hidden"] = False
        public["delivered_s"] = avail
        new_state.public_records[rec["id"]] = public
        new_state.delivered_ids.add(rec["id"])
        new_state.delivered_order.append(rec["id"])
        new_public.append(public)
        step_events.append(
            {
                "kind": "public_delivery",
                "slot": slot,
                "time_s": avail,
                "record_id": rec["id"],
                "value": rec["value"],
            }
        )
        if new_state.visible is not None:
            from cvsim.tdm.visible import condition_visible

            new_state.visible = condition_visible(
                new_state.visible,
                {
                    "id": rec["id"],
                    "y_index": rec.get("y_index", 0),
                    "value": rec["value"],
                    "available_s": avail,
                    "quantized": rec.get("quantized", False),
                    "saturated": rec.get("saturated", False),
                },
                cutoff_s=avail,
            )
            step_events.append(
                {
                    "kind": "visible_update",
                    "slot": slot,
                    "time_s": avail,
                    "status": new_state.visible.status,
                }
            )
        if plan.control_enabled:
            ctrl_value = plan.control_gain * float(rec["value"]) + plan.control_offset
            effective_s = avail + plan.control_latency_s
            ctrl = {
                "id": f"{plan.device}:ctrl:{rec['id']}",
                "source_record": rec["id"],
                "value": ctrl_value,
                "computed_s": avail,
                "effective_s": effective_s,
                "config_version": "engineering_v1",
            }
            known_control_ids = {
                str(item.get("id")) for item in new_state.pending_controls
            } | {str(item.get("id")) for item in new_state.effective_controls}
            if ctrl["id"] not in known_control_ids:
                new_state.pending_controls.append(ctrl)
                new_controls.append(ctrl)
                step_events.append(
                    {
                        "kind": "control_scheduled",
                        "slot": slot,
                        "time_s": avail,
                        "effective_s": effective_s,
                        "source_record": rec["id"],
                    }
                )

    # 1) Optical input for this slot (cold-start vacuum unless supplied).
    raw_input = plan.initial_inputs.get(slot)
    if raw_input is None:
        raw_input = GaussianState.vacuum(1)
    if not isinstance(raw_input, GaussianState) or raw_input.nmode != 1:
        raise CausalityError("slot input must be a single-mode GaussianState")
    input_state, control_effects = _apply_control_to_slot(plan, new_state, slot, raw_input)
    step_events.append(
        {
            "kind": "optical_input",
            "slot": slot,
            "time_s": t_start,
            "control_effects": control_effects,
        }
    )

    # 2) Handover joint moments (internal, not public).
    if plan.delay_schedule is not None:
        delay_id = plan.delay_id
        if delay_id is None:
            raise CausalityError("delay_schedule configured without delay_id")
        advance_delays(
            new_state.delay_state,
            plan.delay_schedule,
            slot,
            inputs={slot: input_state},
        )
        output_mode = new_state.delay_state.outputs[(delay_id, slot)]
    else:
        output_mode = input_state
    u = _quadrature_vector(plan.quadrature_phi)
    mean_q = float(u @ output_mode.rbar)
    var_q = float(u @ output_mode.V @ u)
    step_events.append(
        {
            "kind": "handover_moments",
            "slot": slot,
            "time_s": t_start,
            "mean": mean_q,
            "variance": var_q,
            "internal_only": True,
        }
    )

    # 3) Internal hidden sample (never directly visible to the controller).
    meta_override: Mapping[str, Any] = {}
    if slot in plan.external_samples:
        sample = float(plan.external_samples[slot])
        if not math.isfinite(sample):
            raise CausalityError("external sample must be finite")
        meta_override = plan.external_meta.get(slot, {})
        if "mean" in meta_override and "variance" in meta_override:
            mean_q = float(meta_override["mean"])
            var_q = float(meta_override["variance"])
        sample_source = "external"
    else:
        sample = _draw_internal_sample(plan, slot, mean_q, var_q)
        new_state.rng_cursor += 1
        sample_source = "internal"
    new_state.last_random_key = f"{plan.device}:{slot}:homodyne"
    record = {
        "id": f"{plan.device}:window:{slot}",
        "slot": slot,
        "device": plan.device,
        "value": sample,
        "sample_source": sample_source,
        "mean_predicted": mean_q,
        "variance_predicted": var_q,
        "window": (t_start, t_end),
        "measured_s": t_end,
        "available_s": t_end + plan.delivery_latency_s,
        "delivered_s": None,
        "quantized": bool(plan.delivery_quantized or meta_override.get("quantized", False)),
        "saturated": bool(meta_override.get("saturated", False)),
        "hidden": True,
        "y_index": 0,
    }
    new_state.internal_samples.append(dict(record))
    new_state.pending_delivery.append(dict(record))
    step_events.append({"kind": "internal_sample", "slot": slot, "time_s": t_end, "hidden": True})

    # 4) Response/ADC step metadata; public record keeps delivery timing.
    step_events.append({"kind": "response_adc", "slot": slot, "time_s": t_end})

    # 5) Public delivery for any pending record whose available_s <= t_end.
    due = sorted(
        [r for r in new_state.pending_delivery if r["available_s"] <= t_end],
        key=lambda r: (r["available_s"], r["id"]),
    )
    for rec in due:
        new_state.pending_delivery = [r for r in new_state.pending_delivery if r["id"] != rec["id"]]
        if rec["id"] in new_state.delivered_ids:
            continue
        avail = rec["available_s"]
        public = dict(rec)
        public["hidden"] = False
        public["delivered_s"] = avail
        new_state.public_records[rec["id"]] = public
        new_state.delivered_ids.add(rec["id"])
        new_state.delivered_order.append(rec["id"])
        new_public.append(public)
        step_events.append(
            {
                "kind": "public_delivery",
                "slot": slot,
                "time_s": avail,
                "record_id": rec["id"],
                "value": rec["value"],
            }
        )
        # 6) Visible posterior update at the delivery cutoff.
        if new_state.visible is not None:
            from cvsim.tdm.errors import TdmError as _Base
            from cvsim.tdm.visible import condition_visible

            try:
                new_state.visible = condition_visible(
                    new_state.visible,
                    {
                        "id": rec["id"],
                        "y_index": rec.get("y_index", 0),
                        "value": rec["value"],
                        "available_s": avail,
                        "quantized": rec.get("quantized", False),
                        "saturated": rec.get("saturated", False),
                    },
                    cutoff_s=avail,
                )
            except _Base:
                raise
            step_events.append(
                {
                    "kind": "visible_update",
                    "slot": slot,
                    "time_s": avail,
                    "status": new_state.visible.status,
                }
            )
        # 7) Control computed only from the delivered public record.
        if plan.control_enabled:
            ctrl_value = plan.control_gain * float(rec["value"]) + plan.control_offset
            effective_s = avail + plan.control_latency_s
            if effective_s <= rec["measured_s"] - plan.slot_period_s:
                raise CausalityError("control effective before its source window completed")
            ctrl = {
                "id": f"{plan.device}:ctrl:{rec['id']}",
                "source_record": rec["id"],
                "value": ctrl_value,
                "computed_s": avail,
                "effective_s": effective_s,
                "config_version": "engineering_v1",
            }
            known_control_ids = {
                str(item.get("id")) for item in new_state.pending_controls
            } | {str(item.get("id")) for item in new_state.effective_controls}
            if ctrl["id"] not in known_control_ids:
                new_state.pending_controls.append(ctrl)
                new_controls.append(ctrl)
                step_events.append(
                    {
                        "kind": "control_scheduled",
                        "slot": slot,
                        "time_s": avail,
                        "effective_s": effective_s,
                        "source_record": rec["id"],
                    }
                )

    # Controls whose effective time falls within this slot are applied to the
    # slot being processed (recorded here); remove them once effective <= t_end.
    newly_effective = [c for c in new_state.pending_controls if c["effective_s"] <= t_end]
    for ctrl in newly_effective:
        if not any(c.get("id") == ctrl["id"] for c in new_state.effective_controls):
            new_state.effective_controls.append(dict(ctrl))
        new_state.pending_controls = [
            c for c in new_state.pending_controls if c["id"] != ctrl["id"]
        ]
        step_events.append(
            {
                "kind": "control_effective",
                "slot": slot,
                "time_s": ctrl["effective_s"],
                "control_id": ctrl["id"],
                "source_record": ctrl["source_record"],
            }
        )

    new_state.slot = slot + 1
    new_state.time_s = t_end
    new_state.events.extend(step_events)
    return EngineeringStep(
        state=new_state,
        committed=True,
        events=tuple(step_events),
        public_records=tuple(new_public),
        control_events=tuple(new_controls),
        visible_status=(
            new_state.visible.status if new_state.visible is not None else "not_configured"
        ),
        internal_summary={
            "slot": slot,
            "internal_samples": len(new_state.internal_samples),
            "public_records": len(new_state.public_records),
            "pending_delivery": len(new_state.pending_delivery),
            "pending_controls": len(new_state.pending_controls),
            "rng_cursor": new_state.rng_cursor,
        },
    )
