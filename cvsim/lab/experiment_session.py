"""Single-step experiment sessions on top of the P3 prepared run and TDM kernel."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from cvsim.lab.network_run import (
    PreparedRun,
    SettingRun,
    _retained_summary,
    _serialize_record,
    _synthetic_not_started,
    prepare_run,
    serialize_moment_result,
)
from cvsim.tdm.checkpoint import register_session_class as _register_session_class
from cvsim.tdm.errors import TdmError
from cvsim.tdm.machine import MachineSnapshot, resolve_parameters
from cvsim.tdm.moments import finalize_moments, initialize_moments
from cvsim.tdm.network_io import dump_design, parse_design
from cvsim.tdm.runtime import (
    RunState,
    drain,
    initialize,
    step_event,
    step_slot,
)

__all__ = [
    "SessionError",
    "Session",
    "Transition",
    "open_session",
    "advance",
    "finish_session",
    "pause_session",
    "resume_session",
    "bind_machine_to_prepared",
]


class SessionError(TdmError):
    """Structured session lifecycle error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


@dataclass(frozen=True)
class Session:
    """Immutable session snapshot at one committed transition boundary."""

    prepared_effective: PreparedRun
    machine: MachineSnapshot | None
    machine_identity: str | None
    setting_index: int
    setting_name: str
    run_state: RunState
    phase: str
    paused_phase: str | None
    completed_slots: int
    acquired_slots: int
    finalized: bool
    settled: bool
    cancel_reason: str | None
    drain_cutoff: int | None
    retain_final_state: bool
    record_indices: tuple[dict[str, Any], ...]
    moment_indices: tuple[dict[str, Any], ...]
    last_retained: dict[str, Any] | None
    start: Mapping[str, Any]
    identity: str
    engineering_run: Any = None
    engineering_state: Any = None

    @property
    def prepared(self) -> PreparedRun:
        return self.prepared_effective

    @property
    def setting(self) -> SettingRun:
        return self.prepared_effective.setting_runs[self.setting_index]

    @property
    def total_slots(self) -> int:
        return self.setting.total_slots

    @property
    def warmup_slots(self) -> int:
        return self.setting.warmup_slots

    @property
    def acquisition_slots(self) -> int:
        return self.setting.acquisition_slots

    @property
    def done(self) -> bool:
        return self.phase in ("settled", "completed", "cancelled")

    @property
    def cursor(self) -> dict[str, Any]:
        st = self.run_state
        return {
            "setting": self.setting_name,
            "setting_index": self.setting_index,
            "phase": self.phase,
            "slot": st.slot,
            "event_index": st.event_index,
            "slot_open": st.slot_open,
            "completed_slots": self.completed_slots,
        }

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "identity": self.identity,
            "machine_id": self.machine.machine_id if self.machine else None,
            "machine_version": self.machine.version if self.machine else None,
            "machine_identity": self.machine_identity,
            "setting": self.setting_name,
            "setting_index": self.setting_index,
            "phase": self.phase,
            "completed_slots": self.completed_slots,
            "acquired_slots": self.acquired_slots,
            "total_slots": self.total_slots,
            "warmup_slots": self.warmup_slots,
            "acquisition_slots": self.acquisition_slots,
            "slot": self.run_state.slot,
            "event_index": self.run_state.event_index,
            "slot_open": self.run_state.slot_open,
            "finalized": self.finalized,
            "settled": self.settled,
            "cancel_reason": self.cancel_reason,
            "drain_cutoff": self.drain_cutoff,
            "record_count": len(self.record_indices),
            "moment_count": len(self.moment_indices),
        }
        if self.engineering_run is not None:
            summary: dict[str, Any] = {
                "identity": self.engineering_run.identity,
                "plan_fingerprint": self.engineering_run.engineering_fingerprint,
                "primary": self.engineering_run.primary,
                "channels": sorted(self.engineering_run.channels),
                "chunk_slots": self.engineering_run.chunk_slots,
            }
            if self.engineering_state is not None:
                summary["engineering_slot"] = int(self.engineering_state.state.slot)
                if self.engineering_state.state.visible is not None:
                    summary["visible_status"] = self.engineering_state.state.visible.status
                elif isinstance(
                    getattr(self.engineering_state, "subslot_state", None), Mapping
                ) and isinstance(
                    self.engineering_state.subslot_state.get("visible_stream_state"), Mapping
                ):
                    summary["visible_status"] = str(
                        self.engineering_state.subslot_state["visible_stream_state"].get(
                            "status", "not_configured"
                        )
                    )
                else:
                    summary["visible_status"] = "not_configured"
            payload["engineering"] = summary
        return payload


@dataclass(frozen=True)
class Transition:
    """One committed session step plus newly produced records."""

    session: Session
    kind: str
    setting: str
    slot: int | None
    event_index: int | None
    slot_open: bool
    completed_slots: int
    phase: str
    records: tuple[dict[str, Any], ...]
    moment_results: tuple[dict[str, Any], ...]
    retained: dict[str, Any] | None
    finalized: bool
    engineering: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out = {
            "kind": self.kind,
            "setting": self.setting,
            "slot": self.slot,
            "event_index": self.event_index,
            "slot_open": self.slot_open,
            "completed_slots": self.completed_slots,
            "phase": self.phase,
            "records": [dict(item) for item in self.records],
            "moment_results": [dict(item) for item in self.moment_results],
            "retained": self.retained,
            "finalized": self.finalized,
            "session": self.session.to_dict(),
        }
        if self.engineering is not None:
            out["engineering"] = self.engineering
        return out


def _hash_payload(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _design_hash(design: Any) -> str:
    dump = dump_design(design)
    blob = json.dumps(dump, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _values_close(a: Any, b: Any) -> bool:
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(
            abs(float(x) - float(y)) <= 1e-15 * max(1.0, abs(float(x)), abs(float(y)))
            for x, y in zip(a, b, strict=True)
        )
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= 1e-15 * max(1.0, abs(float(a)), abs(float(b)))
    return bool(a == b)


def bind_machine_to_prepared(
    prepared: PreparedRun | Any,
    machine: MachineSnapshot | None,
    *,
    processes: Mapping[str, Any] | None = None,
    parameter_overrides: Mapping[str, Any] | None = None,
) -> PreparedRun:
    """Return a prepared run with machine static values (and processes) bound.

    When the machine is absent or its effective values equal the design
    nominals and no process override is supplied, the original frozen
    :class:`PreparedRun` is returned unchanged so zero-bias behavior matches
    P3 exactly.
    """

    if hasattr(prepared, "prepared") and isinstance(prepared.prepared, PreparedRun):
        prepared = prepared.prepared
    if not isinstance(prepared, PreparedRun):
        raise SessionError("invalid_prepared", "需要 PreparedRun 或 PreparedProject")
    if parameter_overrides is not None and not isinstance(parameter_overrides, Mapping):
        raise SessionError("invalid_parameter_overrides", "parameter_overrides 必须是对象")
    overrides = dict(parameter_overrides or {})
    if overrides and machine is None:
        raise SessionError(
            "parameter_overrides_require_machine",
            "parameter_overrides 需要绑定机器后才能生效",
        )
    settings = dict(prepared.settings)
    changed_processes = False
    if processes is not None:
        settings["processes"] = processes
        changed_processes = True
    changed_design = False
    design = prepared.design
    if machine is not None:
        if not isinstance(machine, MachineSnapshot):
            raise SessionError("invalid_machine", "machine 必须是 MachineSnapshot")
        if _design_hash(design) != machine.design_hash:
            raise SessionError(
                "machine_design_mismatch",
                "机器引用的设计快照与当前准备运行的网络不一致",
            )
        effective = resolve_parameters(machine, {"overrides": overrides})
        dump = dump_design(design)
        for inst in dump["network"]["instances"]:
            ident = str(inst["id"])
            params = inst.setdefault("params", {})
            for _key, record in effective.records.items():
                if record["instance"] != ident:
                    continue
                final = record["final"]
                if not _values_close(params.get(record["param"]), final):
                    params[record["param"]] = final
                    changed_design = True
        if changed_design:
            design = parse_design(dump)
    if not changed_design and not changed_processes:
        return prepared
    return prepare_run(design, settings)


def _setting_index(prepared: PreparedRun, start: Mapping[str, Any]) -> int:
    if "setting" in start and start.get("setting") is not None:
        value = start["setting"]
        if isinstance(value, int) and not isinstance(value, bool):
            if not 0 <= value < len(prepared.setting_runs):
                raise SessionError("unknown_setting", f"设置索引 {value} 超出范围")
            return value
        if isinstance(value, str):
            for index, run in enumerate(prepared.setting_runs):
                if run.name == value:
                    return index
            raise SessionError("unknown_setting", f"未知设置 {value!r}")
        raise SessionError("invalid_start", "start.setting 必须是名称或索引")
    if "setting_index" in start and start["setting_index"] is not None:
        value = start["setting_index"]
        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or not 0 <= value < len(prepared.setting_runs)
        ):
            raise SessionError("unknown_setting", f"设置索引 {value!r} 超出范围")
        return value
    return 0


def _initial_state(setting: SettingRun) -> RunState:
    if setting.mode == "theory":
        return initialize_moments(setting.plan, setting.config, setting.queries)
    return initialize(setting.plan, setting.config)


def _session_identity(
    prepared: PreparedRun,
    machine: MachineSnapshot | None,
    setting_index: int,
    start: Mapping[str, Any],
) -> str:
    setting = prepared.setting_runs[setting_index]
    return _hash_payload(
        {
            "prepared_fingerprint": prepared.fingerprint,
            "machine_identity": machine.identity if machine else None,
            "setting": setting.name,
            "setting_index": setting_index,
            "plan_version": setting.plan_version,
            "config_version": setting.config_version,
            "query_version": setting.query_version,
            "start": {
                key: value
                for key, value in start.items()
                if key in {"setting", "setting_index", "processes"}
            },
        }
    )


def open_session(
    prepared: PreparedRun | Any,
    machine: MachineSnapshot | None = None,
    start: Mapping[str, Any] | None = None,
) -> Session:
    """Open a cold session at setting 0 (or the requested setting)."""

    engineering_run: Any | None = None
    if (
        hasattr(prepared, "engineering_plan")
        and hasattr(prepared, "channels")
        and hasattr(prepared, "prepared")
    ):
        engineering_run = prepared
        prepared = prepared.prepared
    if hasattr(prepared, "prepared") and isinstance(prepared.prepared, PreparedRun):
        if machine is None and hasattr(prepared, "machine"):
            machine = prepared.machine
        prepared = prepared.prepared
    if not isinstance(prepared, PreparedRun):
        raise SessionError("invalid_prepared", "需要 PreparedRun 或 PreparedProject")
    raw_start = dict(start or {})
    allowed_start = {
        "setting",
        "setting_index",
        "processes",
        "parameter_overrides",
        "retain_final_state",
    }
    unknown = sorted(set(raw_start) - allowed_start)
    if unknown:
        raise SessionError(
            "invalid_start",
            f"start 包含未知字段 {unknown[0]!r}",
            details={"fields": unknown},
        )
    index = _setting_index(prepared, raw_start)
    effective_prepared = bind_machine_to_prepared(
        prepared,
        machine,
        processes=raw_start.get("processes"),
        parameter_overrides=raw_start.get("parameter_overrides"),
    )
    setting = effective_prepared.setting_runs[index]
    run_state = _initial_state(setting)
    identity = _session_identity(effective_prepared, machine, index, raw_start)
    engineering_state: Any | None = None
    if engineering_run is not None:
        if effective_prepared.fingerprint != engineering_run.prepared.fingerprint:
            raise SessionError(
                "engineering_prepared_mismatch",
                "工程准备数据与光学准备运行指纹不一致",
            )
        from cvsim.lab.engineering_run import initialize_lab_engineering_state

        engineering_state = initialize_lab_engineering_state(engineering_run)
    return Session(
        prepared_effective=effective_prepared,
        machine=machine,
        machine_identity=machine.identity if machine else None,
        setting_index=index,
        setting_name=setting.name,
        run_state=run_state,
        phase="not_started",
        paused_phase=None,
        completed_slots=0,
        acquired_slots=0,
        finalized=False,
        settled=False,
        cancel_reason=None,
        drain_cutoff=None,
        retain_final_state=bool(raw_start.get("retain_final_state", True)),
        record_indices=(),
        moment_indices=(),
        last_retained=None,
        start=dict(raw_start),
        identity=identity,
        engineering_run=engineering_run,
        engineering_state=engineering_state,
    )


def _new_session(session: Session, **changes: Any) -> Session:
    return replace(session, **changes)


def _record_index(session: Session, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "setting": session.setting_name,
        "index": len(session.record_indices),
        "slot": int(payload["slot"]),
        "instance": payload["instance"],
        "port": payload["port"],
        "op": payload["op"],
    }


def _moment_index(session: Session, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "setting": session.setting_name,
        "index": len(session.moment_indices),
        "query": payload["query"],
        "start_slot": int(payload["start_slot"]),
        "end_slot": int(payload["end_slot"]),
        "valid": bool(payload["valid"]),
        "reason": payload["reason"],
    }


def _transition(
    session: Session,
    *,
    kind: str,
    records: tuple[dict[str, Any], ...] = (),
    moment_results: tuple[dict[str, Any], ...] = (),
    retained: dict[str, Any] | None = None,
    engineering: dict[str, Any] | None = None,
) -> Transition:
    st = session.run_state
    return Transition(
        session=session,
        kind=kind,
        setting=session.setting_name,
        slot=st.slot,
        event_index=st.event_index,
        slot_open=st.slot_open,
        completed_slots=session.completed_slots,
        phase=session.phase,
        records=records,
        moment_results=moment_results,
        retained=retained,
        finalized=session.finalized,
        engineering=engineering,
    )


def _settle(
    session: Session,
    state: RunState,
    step_results: list[dict[str, Any]],
    step_records: list[dict[str, Any]],
) -> tuple[Session, tuple[dict[str, Any], ...]]:
    setting = session.setting
    total = setting.total_slots
    remaining: list[dict[str, Any]] = []
    finalized = session.finalized
    if setting.mode == "theory":
        finalized_step = finalize_moments(setting.plan, state)
        state = finalized_step.state
        finalized = True
        for moment_result in finalized_step.moment_results:
            remaining.append(serialize_moment_result(moment_result))
        for query in setting.queries:
            if query.starts:
                for start_slot in query.starts:
                    if int(start_slot) >= total:
                        remaining.append(_synthetic_not_started(query, int(start_slot)))
        remaining.sort(key=lambda item: (int(item["start_slot"]), str(item["query"])))
    else:
        finalized = True if setting.mode == "sample" else finalized
    produced = list(step_results) + remaining
    new_records_indices = list(session.record_indices)
    for record in step_records:
        new_records_indices.append(_record_index(session, record))
    new_moment_indices = list(session.moment_indices)
    for produced_item in produced:
        new_moment_indices.append(_moment_index(session, produced_item))
    new_session = _new_session(
        session,
        run_state=state,
        phase="settled",
        finalized=finalized,
        settled=True,
        completed_slots=session.completed_slots,
        acquired_slots=session.acquired_slots,
        record_indices=tuple(new_records_indices),
        moment_indices=tuple(new_moment_indices),
    )
    return new_session, tuple(produced)


def advance(session: Session, *, unit: str | int = "slot") -> Transition:
    """Advance one event, one slot or an integer number of slots."""

    if not isinstance(session, Session):
        raise TypeError("advance expects a Session")
    if session.phase in ("completed", "cancelled"):
        raise SessionError("session_finished", f"会话已结束（{session.phase}）")
    if session.phase == "paused":
        raise SessionError("session_paused", "会话已暂停，请先恢复")
    if session.settled or session.phase == "settled":
        if session.setting_index + 1 >= len(session.prepared_effective.setting_runs):
            raise SessionError(
                "session_settled",
                "当前设置已结算；最后一个设置请调用 finish_session(completed)",
            )
        # Start the next setting cold on a fresh state and execute one unit.
        next_index = session.setting_index + 1
        setting = session.prepared_effective.setting_runs[next_index]
        state = _initial_state(setting)
        next_eng_state = session.engineering_state
        if session.engineering_run is not None:
            from cvsim.lab.engineering_run import initialize_lab_engineering_state

            next_eng_state = initialize_lab_engineering_state(session.engineering_run)
        session = _new_session(
            session,
            setting_index=next_index,
            setting_name=setting.name,
            run_state=state,
            phase="not_started",
            paused_phase=None,
            completed_slots=0,
            acquired_slots=0,
            finalized=False,
            settled=False,
            cancel_reason=None,
            drain_cutoff=None,
            last_retained=None,
            engineering_state=next_eng_state,
        )
    if session.phase == "not_started":
        phase = "warmup" if session.warmup_slots > 0 else "acquisition"
    else:
        phase = session.phase
    if unit == "event":
        units: tuple[str, ...] = ("event",)
    elif unit == "slot":
        units = ("slot",)
    elif isinstance(unit, int) and not isinstance(unit, bool) and unit >= 1:
        units = tuple("slot" for _ in range(unit))
    else:
        raise SessionError("invalid_unit", "unit 必须是 'event'、'slot' 或正整数")
    setting = session.setting
    plan = setting.plan
    state = session.run_state
    session = _new_session(session, phase=phase)
    engine_run = session.engineering_run
    engine_state = session.engineering_state
    # Event-by-event advances span multiple calls; keep partial slot samples in
    # the checkpointed engineering state instead of a per-call local dict.
    slot_ideal: dict[tuple[int, str], float] = {}
    if engine_state is not None:
        engine_state = engine_state.copy()
        slot_ideal = dict(engine_state.pending_ideal)
    total_records: list[dict[str, Any]] = []
    total_moments: list[dict[str, Any]] = []
    total_retained: dict[str, Any] | None = None
    completed = session.completed_slots
    finalized = session.finalized
    settled = session.settled
    records_indices = list(session.record_indices)
    moment_indices = list(session.moment_indices)
    last_kind = "event" if unit == "event" else "slot"
    last_slot: int | None = None
    just_closed = False
    eng_records_all: list[dict[str, Any]] = []
    eng_windows_all: list[dict[str, Any]] = []
    eng_waveforms_all: list[dict[str, Any]] = []
    eng_controls_all: list[dict[str, Any]] = []
    eng_events_all: list[dict[str, Any]] = []
    eng_windows_delivered_all: list[dict[str, Any]] = []
    eng_window_controls_all: list[dict[str, Any]] = []
    eng_visible: dict[str, Any] | None = None
    eng_subslot_schedule: dict[str, Any] | None = None
    eng_subslot_summary: dict[str, Any] | None = None
    eng_subslot_active = False
    eng_seen = False
    from cvsim.lab.engineering_subslot import (
        advance_subslot_event,
        advance_subslot_slot,
        has_subslot_config,
    )

    use_subslot = (
        engine_run is not None and setting.mode == "sample" and has_subslot_config(engine_run)
    )
    period_s = (
        engine_run.channels[engine_run.primary].run_plan.slot_period_s
        if engine_run is not None
        else 0.0
    )
    for single in units:
        if settled:
            raise SessionError("session_settled", "当前设置已结算")
        if use_subslot and engine_run is not None and engine_state is not None:
            from dataclasses import replace

            if state.slot_open:
                current_slot = int(state.slot)
            elif int(state.event_index) >= len(plan.events):
                current_slot = int(state.slot) + 1
            else:
                current_slot = int(state.slot)
            if single == "event":
                sub_out = advance_subslot_event(
                    run=engine_run,
                    eng_state=engine_state,
                    slot=current_slot,
                    session_identity=session.identity,
                    setting_name=session.setting_name,
                    control_policy=state.control_policy,
                    process_state=state.process_state,
                )
            else:
                sub_out = advance_subslot_slot(
                    run=engine_run,
                    eng_state=engine_state,
                    slot=current_slot,
                    session_identity=session.identity,
                    setting_name=session.setting_name,
                    control_policy=state.control_policy,
                    process_state=state.process_state,
                )
            engine_state = sub_out.engineering_state
            slot_closed = bool(sub_out.slot_closed)
            next_ps = (
                sub_out.process_state
                if sub_out.process_state is not None
                else state.process_state
            )
            if slot_closed:
                state = replace(
                    state,
                    slot=current_slot,
                    slot_open=False,
                    event_index=len(plan.events),
                    process_state=next_ps,
                )
            else:
                ev_seq = int(sub_out.summary.get("event_seq", int(state.event_index) + 1))
                # Keep kernel RunState.event_index within [0, len(plan.events)-1] while
                # sub-slot's own monotonic event_seq uniquely identifies every committed event.
                state = replace(
                    state,
                    slot=current_slot,
                    slot_open=True,
                    event_index=min(ev_seq, max(0, len(plan.events) - 1)),
                    process_state=next_ps,
                )
            eng_seen = True
            eng_subslot_active = True
            eng_subslot_schedule = sub_out.schedule
            eng_subslot_summary = dict(sub_out.summary)
            sub_records: list[dict[str, Any]] = []
            sub_moments: list[dict[str, Any]] = []
            for rec in sub_out.records:
                sub_records.append(dict(rec))
                eng_records_all.append(dict(rec))
            eng_windows_all.extend(dict(w) for w in sub_out.windows)
            eng_waveforms_all.extend(dict(w) for w in sub_out.waveforms)
            eng_windows_delivered_all.extend(dict(w) for w in sub_out.delivered_windows)
            eng_window_controls_all.extend(dict(c) for c in sub_out.window_controls)
            if sub_out.visible is not None:
                eng_visible = dict(sub_out.visible)
            for payload in sub_records:
                records_indices.append(_record_index(session, payload))
            for payload in sub_moments:
                moment_indices.append(_moment_index(session, payload))
            total_records.extend(sub_records)
            total_moments.extend(sub_moments)
            if slot_closed:
                if completed <= state.slot:
                    completed += 1
                last_slot = state.slot
                just_closed = True
            else:
                just_closed = False
            acquired = max(0, completed - setting.warmup_slots)
            if just_closed and completed >= setting.total_slots:
                base_session = _new_session(
                    session,
                    run_state=state,
                    phase=("warmup" if completed < setting.warmup_slots else "acquisition"),
                    completed_slots=completed,
                    acquired_slots=acquired,
                    last_retained=total_retained,
                    engineering_state=engine_state,
                )
                settled_session, produced = _settle(base_session, state, sub_moments, sub_records)
                total_moments = list(produced)
                session = settled_session
                finalized = session.finalized
                settled = True
                records_indices = list(session.record_indices)
                moment_indices = list(session.moment_indices)
                last_kind = "settled"
                break
            session = _new_session(
                session,
                run_state=state,
                phase=("warmup" if completed < setting.warmup_slots else "acquisition"),
                completed_slots=completed,
                acquired_slots=acquired,
                record_indices=tuple(records_indices),
                moment_indices=tuple(moment_indices),
                last_retained=total_retained,
                engineering_state=engine_state,
            )
            continue
        # Before opening a new slot, deliver old public window events whose
        # available_s has been reached, schedule their whole-slot controls and
        # freeze this slot's inputs.  This boundary runs before the step's
        # optical events so an old window never waits for the target slot end.
        slot_inputs = None
        if engine_run is not None and setting.mode == "sample" and engine_state is not None:
            next_slot_start: float | None = None
            opening_slot: int | None = None
            if not state.slot_open:
                if state.event_index == len(plan.events):
                    opening_slot = int(state.slot) + 1
                    next_slot_start = opening_slot * float(period_s)
                elif int(state.slot) == 0 and int(state.event_index) == 0:
                    opening_slot = 0
                    next_slot_start = 0.0
            if opening_slot is not None and next_slot_start is not None:
                from cvsim.lab.engineering_run import (
                    deliver_due_window_events,
                    freeze_slot_inputs,
                )

                log_cursor = len(engine_state.control_log)
                engine_state, newly_delivered_windows = deliver_due_window_events(
                    engine_state,
                    next_slot_start,
                    run=engine_run,
                    control_policy=state.control_policy,
                    issuance_slot=opening_slot,
                )
                eng_windows_delivered_all.extend(newly_delivered_windows)
                engine_state, slot_inputs = freeze_slot_inputs(
                    engine_run,
                    engine_state,
                    opening_slot,
                    process_state=state.process_state,
                )
                eng_window_controls_all.extend(copy.deepcopy(engine_state.control_log[log_cursor:]))
                if newly_delivered_windows or len(engine_state.control_log) > log_cursor:
                    eng_seen = True
            else:
                from cvsim.lab.engineering_run import slot_inputs_from_state

                slot_inputs = slot_inputs_from_state(engine_state, int(state.slot))
        was_open = state.slot_open
        step = (
            step_event(plan, state, slot_inputs=slot_inputs)
            if single == "event"
            else step_slot(plan, state, slot_inputs=slot_inputs)
        )
        state = step.state
        if engine_run is not None and setting.mode == "sample":
            for record in step.records:
                if record.key.op == "homodyne":
                    value = record.value
                    if not isinstance(value, complex):
                        slot_ideal[(int(record.key.slot), str(record.key.instance))] = float(value)
            if slot_ideal:
                if engine_state is None:
                    from cvsim.lab.engineering_run import initialize_lab_engineering_state

                    engine_state = initialize_lab_engineering_state(engine_run)
                engine_state.pending_ideal = dict(slot_ideal)
        produced_records: list[dict[str, Any]] = []
        if setting.mode == "sample":
            for record in step.records:
                payload = _serialize_record(record)
                produced_records.append(payload)
        produced_moments = [serialize_moment_result(result) for result in step.moment_results]
        # A slot closes when the cursor reaches the end and slot_open is false.
        slot_closed = (not state.slot_open) and state.event_index == len(plan.events)
        if slot_closed and engine_run is not None:
            closed_slot = int(state.slot)
            ideal_samples: dict[str, float] = {}
            for cid in engine_run.channels:
                key = (closed_slot, cid)
                if key not in slot_ideal:
                    raise SessionError(
                        "missing_engineering_sample",
                        f"槽 {closed_slot} 缺少接收链 {cid} 的理想零差读数",
                        details={"slot": closed_slot, "receiver_id": cid},
                    )
                ideal_samples[cid] = float(slot_ideal[key])
            for key in [item for item in slot_ideal if item[0] == closed_slot]:
                slot_ideal.pop(key, None)
            if engine_state is None:
                from cvsim.lab.engineering_run import initialize_lab_engineering_state

                engine_state = initialize_lab_engineering_state(engine_run)
            from cvsim.lab.engineering_run import advance_lab_engineering

            slot_end_s = (closed_slot + 1) * engine_run.channels[
                engine_run.primary
            ].run_plan.slot_period_s
            log_cursor_close = len(engine_state.control_log)
            eng_step = advance_lab_engineering(
                engine_run,
                engine_state,
                closed_slot,
                ideal_samples,
                slot_end_s=slot_end_s,
                experiment_source={
                    "session_identity": session.identity,
                    "setting": session.setting_name,
                },
                control_policy=state.control_policy,
            )
            engine_state = eng_step.state
            engine_state.pending_ideal = dict(slot_ideal)
            eng_window_controls_all.extend(
                copy.deepcopy(engine_state.control_log[log_cursor_close:])
            )
            eng_seen = True
            for eng_record in eng_step.records:
                produced_records.append(eng_record)
                eng_records_all.append(dict(eng_record))
            eng_windows_all.extend(dict(item) for item in eng_step.windows)
            eng_waveforms_all.extend(dict(item) for item in eng_step.waveforms)
            eng_controls_all.extend(dict(item) for item in eng_step.controls)
            eng_events_all.extend(dict(item) for item in eng_step.events)
            eng_windows_delivered_all.extend(dict(item) for item in eng_step.delivered_windows)
            eng_seen = True
            if eng_step.visible is not None:
                eng_visible = dict(eng_step.visible)
        if setting.mode == "sample":
            for payload in produced_records:
                records_indices.append(_record_index(session, payload))
        for payload in produced_moments:
            moment_indices.append(_moment_index(session, payload))
        total_records.extend(produced_records)
        total_moments.extend(produced_moments)
        if slot_closed:
            # The slot that just closed is the current run_state.slot. Guard
            # against counting the same closed cursor twice across units.
            if completed <= state.slot:
                completed += 1
            last_slot = state.slot
            just_closed = True
        else:
            just_closed = False
        acquired = max(0, completed - setting.warmup_slots)
        retained = None
        if setting.history == "full" and setting.has_keep:
            retained = _retained_summary(state)
            if retained is not None:
                total_retained = retained
        if just_closed and completed >= setting.total_slots:
            # Acquisition truly ended: finalize theory moments here. Use the
            # base indices before this step so each result is indexed once.
            base_session = _new_session(
                session,
                run_state=state,
                phase=("warmup" if completed < setting.warmup_slots else "acquisition"),
                completed_slots=completed,
                acquired_slots=acquired,
                last_retained=total_retained,
                engineering_state=engine_state,
            )
            settled_session, produced = _settle(
                base_session, state, produced_moments, produced_records
            )
            total_moments = list(produced)
            session = settled_session
            finalized = session.finalized
            settled = True
            records_indices = list(session.record_indices)
            moment_indices = list(session.moment_indices)
            last_kind = "settled"
            break
        current_session = _new_session(
            session,
            run_state=state,
            phase=("warmup" if completed < setting.warmup_slots else "acquisition"),
            completed_slots=completed,
            acquired_slots=acquired,
            record_indices=tuple(records_indices),
            moment_indices=tuple(moment_indices),
            last_retained=total_retained,
            engineering_state=engine_state,
        )
        session = current_session
        last_kind = "event" if single == "event" else "slot"
    engineering_payload: dict[str, Any] | None = None
    if eng_seen:
        eng_summary: dict[str, Any] = {
            "slot": int(session.run_state.slot),
            "records": len(eng_records_all),
            "windows": len(eng_windows_all),
            "waveforms": len(eng_waveforms_all),
            "controls": len(eng_controls_all),
            "delivered_windows": len(eng_windows_delivered_all),
            "window_controls": len(eng_window_controls_all),
            "visible": eng_visible,
        }
        engineering_payload = {
            "records": eng_records_all,
            "windows": eng_windows_all,
            "waveforms": eng_waveforms_all,
            "controls": eng_controls_all,
            "events": eng_events_all,
            "delivered_windows": eng_windows_delivered_all,
            "window_controls": eng_window_controls_all,
            "visible": eng_visible,
            "summary": eng_summary,
        }
        if eng_subslot_active:
            engineering_payload["subslot"] = True
            engineering_payload["subslot_schedule"] = eng_subslot_schedule
            eng_summary["subslot"] = True
            if eng_subslot_summary:
                for skey in (
                    "event_seq",
                    "event_kind",
                    "event_time_s",
                    "segments",
                    "pending_windows",
                ):
                    if skey in eng_subslot_summary:
                        eng_summary[skey] = eng_subslot_summary[skey]
    return _transition(
        session,
        kind=last_kind,
        records=tuple(total_records),
        moment_results=tuple(total_moments),
        retained=total_retained if setting.history == "full" else None,
        engineering=engineering_payload,
    )


def pause_session(session: Session) -> Transition:
    """Stop at the current committed event boundary without finalizing."""

    if not isinstance(session, Session):
        raise TypeError("pause_session expects a Session")
    if session.phase in ("completed", "cancelled", "settled"):
        raise SessionError("session_finished", f"会话处于 {session.phase}，不能暂停")
    if session.phase == "paused":
        return _transition(session, kind="paused")
    paused = _new_session(
        session,
        phase="paused",
        paused_phase=session.phase,
        run_state=session.run_state.copy(),
    )
    return _transition(paused, kind="paused")


def resume_session(session: Session) -> Transition:
    """Resume a paused session at the same committed boundary."""

    if not isinstance(session, Session):
        raise TypeError("resume_session expects a Session")
    if session.phase != "paused":
        raise SessionError("session_not_paused", f"会话处于 {session.phase}，不是暂停态")
    restored = _new_session(
        session,
        phase=session.paused_phase or "acquisition",
        paused_phase=None,
        run_state=session.run_state.copy(),
    )
    return _transition(restored, kind="resumed")


def finish_session(
    session: Session,
    reason: str,
    *,
    drain_to: int | None = None,
) -> Transition:
    """Mark a session completed, cut off or cancelled.

    ``completed`` requires the current acquisition to have reached its full
    slot budget.  ``cutoff`` and ``cancelled`` keep the last committed state
    and reason, never report unfinished windows as complete, and optionally
    drain future vacuum slots through ``drain_to`` without appending
    acquisition observations.
    """

    if not isinstance(session, Session):
        raise TypeError("finish_session expects a Session")
    if reason not in {"completed", "cutoff", "cancelled"}:
        raise SessionError("invalid_reason", f"未知结束原因 {reason!r}")
    if session.phase in ("completed", "cancelled"):
        raise SessionError("session_finished", f"会话已结束（{session.phase}）")
    if reason == "completed":
        if session.completed_slots < session.total_slots:
            raise SessionError(
                "session_incomplete",
                f"当前设置只完成 {session.completed_slots}/{session.total_slots} 槽",
            )
        if session.setting_index + 1 < len(session.prepared_effective.setting_runs):
            raise SessionError(
                "session_incomplete",
                "还有后续测量设置尚未完成",
            )
        if not session.settled:
            state = session.run_state
            settled, _ = _settle(session, state, [], [])
            session = settled
        done = _new_session(session, phase="completed")
        return _transition(done, kind="completed")
    # cutoff / cancelled: never finalize pending moment windows as complete.
    state = session.run_state
    drain_cutoff = session.drain_cutoff
    if drain_to is not None:
        if not isinstance(drain_to, int) or isinstance(drain_to, bool) or drain_to < 1:
            raise SessionError("invalid_drain", "drain_to 必须是正整数")
        setting = session.setting
        drained = drain(setting.plan, state, drain_to)
        state = drained.state
        drain_cutoff = drain_to
    cancelled = _new_session(
        session,
        run_state=state,
        phase="cancelled",
        paused_phase=None,
        cancel_reason=reason,
        drain_cutoff=drain_cutoff,
    )
    return _transition(cancelled, kind="cutoff" if reason == "cutoff" else "cancelled")


# Checkpoint codec stays free of reverse Lab imports; the Lab registers Session here.
_register_session_class(Session)
