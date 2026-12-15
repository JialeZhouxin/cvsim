"""Regression tests for RunConfig snapshots, validation and memory preflight."""

from __future__ import annotations

from types import MappingProxyType

import pytest
from tdm_helpers import assert_slices_close, two_path_loop

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig, config_fingerprint, input_for, validate_config
from cvsim.tdm.errors import BudgetError, RunError
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.network import EventKey, InputState
from cvsim.tdm.runtime import initialize

ATOL = 1e-12
KEY = EventKey("hd", "out", 0, "homodyne")
NEGATIVE_KEY = EventKey("hd", "out", -1, "homodyne")


def test_run_config_snapshots_external_containers_and_rejects_item_assignment() -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    key = plan.readout_key(0, "hd")
    other_key = plan.readout_key(1, "hd")

    slot_override = {0: InputState.coherent(0.4)}
    inputs = {"src": slot_override}
    readouts = {key: 0.3}
    config = RunConfig(inputs=inputs, readouts=readouts)

    input_sequence = [InputState.coherent(0.1), None]
    sequence_config = RunConfig(inputs={"src": input_sequence})

    slot_override[0] = InputState.squeezed(0.9)
    slot_override[1] = InputState.vacuum()
    inputs["src"] = {0: InputState.vacuum()}
    readouts[key] = -0.7
    readouts[other_key] = 0.5
    input_sequence[0] = InputState.vacuum()
    input_sequence.append(InputState.coherent(-0.2))

    assert config.inputs["src"][0] == InputState.coherent(0.4)
    assert 1 not in config.inputs["src"]
    assert config.readouts == {key: 0.3}
    assert sequence_config.inputs["src"] == (InputState.coherent(0.1), None)

    with pytest.raises(TypeError):
        config.readouts[key] = -0.7  # type: ignore[index]
    with pytest.raises(TypeError):
        config.inputs["src"] = {}  # type: ignore[index]
    with pytest.raises(TypeError):
        config.inputs["src"][0] = InputState.vacuum()  # type: ignore[index]
    with pytest.raises(TypeError):
        sequence_config.inputs["src"][0] = InputState.vacuum()  # type: ignore[index]


def test_config_fingerprint_is_stable_for_snapshots_and_equivalent_frozen_structures() -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    key = plan.readout_key(0, "hd")
    inputs = {"src": {0: InputState.coherent(0.25)}}
    readouts = {key: 0.3}

    config = RunConfig(inputs=inputs, readouts=readouts)
    fingerprint = config_fingerprint(plan, config)
    inputs["src"][0] = InputState.coherent(-0.8)
    readouts[key] = 9.0
    assert config_fingerprint(plan, config) == fingerprint

    frozen = RunConfig(
        inputs=MappingProxyType({"src": MappingProxyType({0: InputState.coherent(0.25)})}),
        readouts=MappingProxyType({key: 0.3}),
    )
    assert config_fingerprint(plan, frozen) == fingerprint

    sequence_from_list = RunConfig(
        measurement_mode="mean",
        inputs={"src": [InputState.coherent(0.25), InputState.vacuum()]},
    )
    sequence_from_tuple = RunConfig(
        measurement_mode="mean",
        inputs={"src": (InputState.coherent(0.25), InputState.vacuum())},
    )
    assert config_fingerprint(plan, sequence_from_list) == config_fingerprint(
        plan, sequence_from_tuple
    )


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(RunConfig(inputs={"src": 3}), id="override-int"),
        pytest.param(RunConfig(inputs={"src": "bad"}), id="override-str"),
        pytest.param(RunConfig(inputs={"src": b"bad"}), id="override-bytes"),
        pytest.param(RunConfig(inputs={"src": None}), id="override-none"),
        pytest.param(RunConfig(inputs=None), id="inputs-none"),  # type: ignore[arg-type]
        pytest.param(RunConfig(readouts="bad"), id="readouts-str"),  # type: ignore[arg-type]
        pytest.param(
            RunConfig(inputs={"src": {-1: InputState.vacuum()}}), id="slot-negative"
        ),
        pytest.param(
            RunConfig(inputs={"src": {True: InputState.vacuum()}}), id="slot-bool"
        ),
        pytest.param(RunConfig(inputs={"src": [3]}), id="element-int"),
        pytest.param(RunConfig(inputs={"src": ["bad"]}), id="element-str"),
        pytest.param(
            RunConfig(inputs={"unknown": {0: InputState.vacuum()}}),
            id="unknown-source",
        ),
        pytest.param(RunConfig(readouts={"bad": 0.3}), id="readout-key"),
        pytest.param(RunConfig(readouts={NEGATIVE_KEY: 0.3}), id="readout-slot"),
        pytest.param(RunConfig(readouts={KEY: object()}), id="readout-object"),
        pytest.param(RunConfig(readouts={KEY: "not-a-number"}), id="readout-str"),
        pytest.param(RunConfig(readouts={KEY: float("nan")}), id="readout-nan"),
    ],
)
def test_validate_config_rejects_invalid_types_with_run_error(config: RunConfig) -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    with pytest.raises(RunError):
        validate_config(plan, config)
    with pytest.raises(RunError):
        initialize(plan, config)


@pytest.mark.parametrize(
    "bad_state",
    [
        pytest.param(
            InputState(kind="coherent", alpha="bad"),  # type: ignore[arg-type]
            id="alpha-str",
        ),
        pytest.param(
            InputState(kind="coherent", alpha="0.4"),  # type: ignore[arg-type]
            id="alpha-numeric-str",
        ),
        pytest.param(
            InputState(kind="coherent", alpha=None),  # type: ignore[arg-type]
            id="alpha-none",
        ),
        pytest.param(InputState(kind="coherent", alpha=float("inf")), id="alpha-inf"),
        pytest.param(
            InputState(kind="squeezed", r="bad"),  # type: ignore[arg-type]
            id="r-str",
        ),
        pytest.param(
            InputState(kind="squeezed", r="0.4"),  # type: ignore[arg-type]
            id="r-numeric-str",
        ),
        pytest.param(
            InputState(kind="squeezed", r=0.2, phi=None),  # type: ignore[arg-type]
            id="phi-none",
        ),
        pytest.param(InputState(kind="unknown"), id="unknown-kind"),
    ],
)
def test_validate_config_rejects_malformed_input_state_with_run_error(
    bad_state: InputState,
) -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    config = RunConfig(inputs={"src": {0: bad_state}})
    with pytest.raises(RunError):
        validate_config(plan, config)


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(
            RunConfig(measurement_mode="bogus"),  # type: ignore[arg-type]
            id="mode",
        ),
        pytest.param(RunConfig(seed=True), id="seed-bool"),
        pytest.param(RunConfig(repeat=-1), id="repeat-negative"),
        pytest.param(RunConfig(budget_bytes=-1), id="budget-negative"),
        pytest.param(RunConfig(observe=("pre_measure", "bogus")), id="observe"),
    ],
)
def test_validate_config_keeps_existing_scalar_checks(config: RunConfig) -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    with pytest.raises(RunError):
        validate_config(plan, config)


def test_normal_mapping_and_sequence_input_overrides_and_replay_still_work() -> None:
    plan = compile_network(two_path_loop(2, source_kind="vacuum"))
    key0 = plan.readout_key(0, "hd")
    key1 = plan.readout_key(1, "hd")
    readouts = {key0: 0.25, key1: -0.15}
    mapping_config = RunConfig(
        measurement_mode="replay",
        inputs={"src": {0: InputState.coherent(0.5)}},
        readouts=dict(readouts),
    )
    sequence_config = RunConfig(
        measurement_mode="replay",
        inputs={"src": [InputState.coherent(0.5), InputState.vacuum()]},
        readouts=dict(readouts),
    )
    expected_inputs = (InputState.coherent(0.5), InputState.vacuum(), InputState.vacuum())

    results = []
    for config in (mapping_config, sequence_config):
        for slot, expected in enumerate(expected_inputs):
            assert input_for(plan, config, "src", slot) == expected
        assert initialize(plan, config).config_version == config_fingerprint(plan, config)
        result = run_expanded(plan, 2, config)
        assert set(result.readouts) == {key0, key1}
        assert result.readouts[key0] == pytest.approx(0.25, abs=ATOL)
        assert result.readouts[key1] == pytest.approx(-0.15, abs=ATOL)
        results.append(result)

    for slot in range(2):
        for stage in ("pre_measure", "post_measure", "slot_end"):
            assert_slices_close(
                results[0].slice(slot, stage), results[1].slice(slot, stage)
            )

    assert config_fingerprint(plan, sequence_config) == config_fingerprint(
        plan,
        RunConfig(
            measurement_mode="replay",
            inputs={"src": (InputState.coherent(0.5), InputState.vacuum())},
            readouts=dict(readouts),
        ),
    )


@pytest.mark.parametrize(
    "slots",
    [
        pytest.param(10**400, id="huge"),
        pytest.param(2 * 10**153, id="peak-huge"),
    ],
)
def test_expanded_unrepresentable_memory_estimate_raises_budget_error(slots: int) -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    with pytest.raises(BudgetError) as exc:
        run_expanded(plan, slots, RunConfig(measurement_mode="mean"))
    message = str(exc.value)
    assert "memory estimate" in message
    assert "too large" in message


def test_expanded_small_budget_still_refuses_before_allocation() -> None:
    plan = compile_network(two_path_loop(3, source_kind="vacuum"))
    config = RunConfig(measurement_mode="mean", budget_bytes=0)
    with pytest.raises(BudgetError) as exc:
        run_expanded(plan, 10, config)
    assert "> budget 0 bytes" in str(exc.value)
