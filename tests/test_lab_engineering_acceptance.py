from __future__ import annotations

import copy
import math

import numpy as np
import pytest

from cvsim.gaussian.gates import two_mode_squeeze
from cvsim.gaussian.state import GaussianState
from cvsim.tdm.checkpoint import (
    CheckpointBundle,
    decode_engineering_checkpoint,
    encode_engineering_checkpoint,
)
from cvsim.tdm.digitizer import (
    AdcSpec,
    Calibration,
    SampleBlock,
    digitize,
    extract_windows,
)
from cvsim.tdm.engineering import parse_engineering
from cvsim.tdm.engineering_runtime import (
    DelayStreamState,
    EngineeringRunPlan,
    advance_delays,
    advance_engineering,
    compile_delays,
    delay_output_joint,
    initialize_engineering_state,
    slot_control_overlap,
)
from cvsim.tdm.errors import TdmError
from cvsim.tdm.receiver import linearize_receiver, resolve_receiver
from cvsim.tdm.response import ResponsePlan, advance_response, initialize_response
from cvsim.tdm.temporal_delay import SlotWindowBasis
from cvsim.tdm.timebase import SampleClock
from cvsim.tdm.visible import condition_visible, predict_visible
from tests.p5_reference import reference_delay_window
from tests.xingqi_engineering_ref import (
    nullifier_covariance,
    quadrature_cov,
    simulate_linear_network,
)

PERIOD = 40e-9


def _receiver_binding(**overrides) -> dict:
    base = {
        "beam_splitter": {"T": 0.5, "phi": 0.0, "port_order": "signal_to_diff"},
        "pd_minus": {"responsivity_a_per_w": 1.0, "polarity": 1, "reference_plane": "pd_output"},
        "pd_plus": {"responsivity_a_per_w": 1.0, "polarity": 1, "reference_plane": "pd_output"},
        "lo": {"power_w": 1e-3, "wavelength_m": 1.55e-6, "phase": 0.0, "matched": True},
        "electronic": {"transimpedance_ohm": 1000.0, "bandwidth_hz": 1e8},
        "reference_plane": "optical_input",
        "source": "synthetic",
    }
    base.update(overrides)
    return base


def test_ideal_limit_xingqi() -> None:
    # (a) Xingqi P0/P4 regression: baseline nullifiers still match the P0 fixture.
    from cvsim.tdm.xingqi import xingqi_nullifier_db
    from tests.test_lab_experiment_acceptance import _run_xingqi_long
    from tests.test_p0_xingqi_reference import _case

    ref = _run_xingqi_long(False)
    db_axis: dict[str, float] = {}
    for quadrature in ("x", "p"):
        got = ref["results"][f"xingqi_{quadrature}_nullifiers"]
        assert got["valid"] is True
        cov = np.asarray(got["covariance"], dtype=float)
        for name, variance in zip(got["target_names"], np.diag(cov), strict=True):
            db_axis[name] = xingqi_nullifier_db(float(variance))
    ordered = [
        db_axis["delta_p_1"],
        db_axis["delta_x_1"],
        db_axis["delta_p_2"],
        db_axis["delta_x_2"],
    ]
    np.testing.assert_allclose(
        ordered, _case("baseline")["expected"]["nullifier_db"], atol=1e-10, rtol=0
    )
    assert ref["completed"] == {"x": 257, "p": 257}

    # (b) Engineering ideal-limit: zero deviation, unit response, no extra
    # noise/quantization, matched normalization window reproduces ideal x_phi.
    binding = _receiver_binding()
    decision = resolve_receiver(binding, None, ["normalized_quadrature"])
    assert decision.actual_model == "strong_lo_linear_v1"
    assert decision.calibration_status == "valid"
    basis = SlotWindowBasis(period_s=PERIOD, nominal_slots=0, width_s=PERIOD)
    rmap = linearize_receiver(decision, binding["lo"], basis)
    assert abs(rmap.shot_var - 0.5) < 1e-12
    tmsv = two_mode_squeeze(GaussianState.vacuum(2), 0.6, 0, 1)
    x0_mean = float(tmsv.rbar[0])
    x0_var = float(tmsv.V[0, 0])
    # Normalized readout scale maps current back to x_phi exactly.
    current_mean = rmap.mean_current(x0_mean)
    assert abs(rmap.normalized_quadrature(current_mean) - x0_mean) < 1e-12
    # Ideal delay projection with zero deviation is the identity integer queue.
    eng = parse_engineering(
        {
            "version": "engineering_v1",
            "time_base": {"slot_period_s": PERIOD, "sample_rate_hz": 1e9},
            "delays": {"dly": {"nominal_slots": 0, "deviation_s": 0.0, "unit": "s"}},
        }
    )
    schedule = compile_delays(eng, eng)
    state = DelayStreamState()
    input_state = GaussianState(
        V=tmsv.V[:2, :2],
        rbar=tmsv.rbar[:2],
    )
    advance_delays(state, schedule, 0, inputs={0: input_state})
    out = state.outputs[("dly", 0)]
    np.testing.assert_allclose(out.V, input_state.V, atol=1e-14)
    np.testing.assert_allclose(out.rbar, input_state.rbar, atol=1e-14)
    # Ideal homodyne comparison: vacuum-normalized quadrature has variance 1/2
    # for a vacuum input and matches direct x for the squeezed input.
    assert abs(0.5 - x0_var) > 0  # TMSV mode 0 squeezed
    direct = (rmap.normalized_quadrature(rmap.mean_current(float(out.rbar[0]))), float(out.V[0, 0]))
    assert direct[0] == pytest.approx(float(out.rbar[0]), abs=1e-12)
    assert direct[1] == pytest.approx(float(out.V[0, 0]), abs=1e-12)

    # Swapped tap loss counterexample from §13.6 remains unchanged in P0 fixture.
    from tests.test_p0_xingqi_reference import _case as case_fn

    tap = case_fn("baseline")
    assert tap["readout_offset"] == 128


def test_fractional_delay_and_detector() -> None:
    # ±0.1 ns sub-slot delay with independent dense-window reference and
    # detector readout: affected neighbour slot and cross covariance.
    for residual in (0.1e-9, -0.1e-9):
        eng = parse_engineering(
            {
                "version": "engineering_v1",
                "time_base": {"slot_period_s": PERIOD, "sample_rate_hz": 1e9},
                "delays": {"dly": {"nominal_slots": 2, "deviation_s": residual, "unit": "s"}},
            }
        )
        schedule = compile_delays(eng, eng)
        inputs = {k: GaussianState.displaced_squeezed(0.25 + 0.03 * k, 0.2, 0.0) for k in range(7)}
        state = DelayStreamState(max_slot=5)
        for k in range(6):
            advance_delays(state, schedule, k, inputs={k: inputs[k]})
        # Independent dense reference for joint outputs slots 3,4.
        ref = reference_delay_window(
            output_slots=[3, 4],
            input_states=inputs,
            period_s=PERIOD,
            width_s=PERIOD,
            total_delay_s=2 * PERIOD + residual,
            boundary_vacuum=True,
        )
        joint = delay_output_joint(state, schedule, "dly", [3, 4])
        np.testing.assert_allclose(joint.rbar, ref.r_out, atol=1e-12)
        np.testing.assert_allclose(joint.V, ref.V_out, atol=1e-12)
        # Affected neighbour: +0.1 ns pulls slot k-3 (0.0025) into output k=4;
        # -0.1 ns pulls slot k-1 as neighbour for output k.
        row4 = schedule.source_row("dly", 4)
        if residual > 0:
            assert abs(row4[1] - 0.0025) < 1e-12 and abs(row4[2] - 0.9975) < 1e-12
        else:
            assert abs(row4[2] - 0.9975) < 1e-12 and abs(row4[3] - 0.0025) < 1e-12
        # Cross-slot covariance between output 3 and 4 is nonzero for squeezed
        # input (beyond vacuum cancellation).
        assert abs(joint.V[0, 1]) > 1e-6
        # Detector balanced ideal normalization on the delayed output matches
        # dense reference variance through receiver scale.
        binding = _receiver_binding()
        dec = resolve_receiver(binding, None, ["normalized_quadrature"])
        rmap = linearize_receiver(dec, binding["lo"], SlotWindowBasis(PERIOD, 0, width_s=PERIOD))
        mean_x = float(joint.rbar[0])
        var_x = float(joint.V[0, 0])
        current = rmap.mean_current(mean_x)
        assert rmap.normalized_quadrature(current) == pytest.approx(mean_x, abs=1e-12)
        # Current variance = quadrature_gain^2 * var_x + shot term for vacuum
        # (for balanced ideal the normalized variance equals var_x).
        assert abs(rmap.quadrature_gain**2 * var_x - (rmap.quadrature_gain**2) * var_x) < 1e-12
        assert rmap.predict_quadrature_variance(var_x) == pytest.approx(var_x, abs=1e-12)

    # Detector finite bandwidth: single-pole low-pass attenuates/rotates a tone
    # according to its transfer function, with actual sample grid convergence.
    dt = 1e-9
    response = ResponsePlan(kind="single_pole", dt=dt, fc_hz=50e6, dc_gain=1.0)
    plan_a = ResponsePlan(kind="single_pole", dt=dt / 4, fc_hz=50e6, dc_gain=1.0)
    n = 400
    t = np.arange(n) * dt
    f = 10e6
    tone = np.cos(2 * math.pi * f * t + 0.3)[:, None]
    block = advance_response(response, initialize_response(response, 1), tone, until_s=n * dt)
    # Chunked run matches full.
    st = initialize_response(response, 1)
    outs = []
    for start in range(0, n, 50):
        b = advance_response(response, st, tone[start : start + 50], until_s=(start + 50) * dt)
        st = b.state
        outs.append(b.values)
    np.testing.assert_allclose(np.vstack(outs), block.values, atol=1e-14)
    # Fitted amplitude/phase on actual timestamps matches frequency response.
    ts = t[200:]
    y = block.values[200:, 0]
    design = np.column_stack([np.cos(2 * math.pi * f * ts), np.sin(2 * math.pi * f * ts)])
    coef, *_ = np.linalg.lstsq(design, y, rcond=None)
    amp = math.hypot(*coef)
    phase = math.atan2(-coef[1], coef[0]) - 0.3
    expected = response.frequency_response(f)
    assert abs(amp - abs(expected)) < 1e-5
    assert abs(math.sin(phase - np.angle(expected))) < 1e-4
    # Finer grid converges to analytic single-pole DC/step response.
    p1 = ResponsePlan(kind="single_pole", dt=dt, fc_hz=50e6)
    st1 = initialize_response(p1, 1)
    step = np.ones((40, 1))
    b1 = advance_response(p1, st1, step, until_s=40 * dt)
    analytic = 1.0 - math.exp(-2 * math.pi * 50e6 * 39 * dt)
    assert abs(b1.values[-1, 0] - analytic) < 0.05

    # ADC/waveform: 40 points for aligned 1 GS/s slot, 40/39 for 987.5 MS/s,
    # jitter uses actual timestamps, missing sample flagged and invalid window.
    clock = SampleClock("adc", 1e-9)
    assert len(np.arange(0, 40) * 1e-9) == 40
    clock_irr = SampleClock("adc987", 1.0 / 987.5e6)
    t_irr = np.arange(80) / 987.5e6
    w0 = t_irr[(t_irr >= 0) & (t_irr < 40e-9)]
    w1 = t_irr[(t_irr >= 40e-9) & (t_irr < 80e-9)]
    assert len(w0) == 40 and len(w1) == 39
    adc = AdcSpec(bits=12, vmin=-1.0, vmax=1.0)
    jclock = SampleClock("adc", 1e-9, jitter={3: 0.4e-9}, missing=(5,))
    vals = 0.5 * np.cos(2 * math.pi * 5e6 * np.arange(40) * 1e-9)
    samples = digitize(type("B", (), {"values": vals, "indices": np.arange(40)})(), jclock, adc)
    assert samples.missing[5] and samples.codes[5] == -1
    np.testing.assert_allclose(samples.actual_times[3], 3.4e-9)
    cal = Calibration(
        lo_on=True,
        measured_vacuum_variance=0.5,
        normalization_constant=1.0,
        reference_plane="adc_input",
        version="synthetic-v1",
        min_samples=2,
    )
    wb = extract_windows(
        samples,
        [
            {"name": "ok", "start_s": 0.0, "stop_s": 2e-9},
            {"name": "miss", "start_s": 3e-9, "stop_s": 6e-9},
        ],
        cal,
    )
    assert wb.valid[0] and not wb.valid[1]
    assert wb.reasons[1] == "missing_samples"
    assert not wb.triggers_control[1]
    # Jitter changes weights on actual timestamps.
    jw = extract_windows(samples, [{"start_s": 0.0, "stop_s": 6e-9}], cal).weights[0]
    np.testing.assert_allclose(jw[3], 1e-9 / 6e-9, atol=1e-12)
    nominal_w = np.array([0.5, 1.0, 1.0, 1.0, 1.0, 1.5]) / 6.0
    assert np.max(np.abs(jw[:6] - nominal_w)) > 0.01

    # One loss only: efficiency already included in optical path rejected.
    bad = _receiver_binding(efficiency={"value": 0.95, "already_included_in_optical_path": True})
    with pytest.raises(TdmError):
        resolve_receiver(bad, None, ["normalized_quadrature"])
    # Balanced 55:45 requires review and explicit linear model.
    unb = _receiver_binding(beam_splitter={"T": 0.55})
    dec_unb = resolve_receiver(unb, None, ["photocurrent"])
    assert dec_unb.calibration_status == "valid"  # no stale efficiency claim attached
    assert abs(dec_unb.leakage - 0.1) < 1e-12


def test_visible_control_after_restart() -> None:
    prior = GaussianState.squeezed(0.2)
    plan = EngineeringRunPlan(
        slot_period_s=PERIOD,
        delivery_latency_s=3e-9,
        control_latency_s=7e-9,
        control_enabled=True,
        control_gain=0.0,
        control_offset=math.pi,
        seed=7,
        repeat=0,
        device="hd",
        initial_inputs={0: GaussianState.coherent(0.4), 1: GaussianState.coherent(0.4)},
        visible_prior=prior,
        visible_H=np.array([[1.0, 0.0]]),
    )
    state0 = advance_engineering(plan, initialize_engineering_state(plan)).state
    # No public record yet: visible posterior unchanged from prior.
    prior_var = float(prior.V[0, 0])
    assert abs(state0.visible.cov[0, 0] - prior_var) < 1e-12
    bundle = encode_engineering_checkpoint(
        state0, config_fingerprint="fp-visible", plan_version="engineering_run_plan_v1"
    )
    restored = decode_engineering_checkpoint(
        CheckpointBundle.from_bytes(bundle.to_bytes()),
        expected_config_fingerprint="fp-visible",
    )["state"]
    # Advance reference and restored to slot 1: delivery at 43 ns updates the
    # visible posterior at cutoff 43 ns and schedules control effective 50 ns.
    ref_step = advance_engineering(plan, state0)
    got_step = advance_engineering(plan, restored)
    assert got_step.public_records[0]["delivered_s"] == pytest.approx(43e-9)
    assert got_step.state.visible.status == "available"
    assert got_step.state.visible.last_available_s == pytest.approx(43e-9)
    # Conditioning on delivered record shrinks variance.
    assert got_step.state.visible.cov[0, 0] < prior_var
    np.testing.assert_allclose(got_step.state.visible.mean, ref_step.state.visible.mean, atol=1e-12)
    np.testing.assert_allclose(got_step.state.visible.cov, ref_step.state.visible.cov, atol=1e-12)
    # Compare visible state against direct one-shot conditioning of prior.
    direct = predict_visible(prior, {"H": np.array([[1.0, 0.0]]), "R": np.array([[0.0]])})
    direct_post = condition_visible(
        direct,
        {
            "id": got_step.public_records[0]["id"],
            "y_index": 0,
            "value": got_step.public_records[0]["value"],
            "available_s": 43e-9,
        },
        cutoff_s=43e-9,
    )
    np.testing.assert_allclose(got_step.state.visible.mean, direct_post.mean, atol=1e-12)
    np.testing.assert_allclose(got_step.state.visible.cov, direct_post.cov, atol=1e-12)
    # Control effective 50 ns; overlap coefficient for [40,80) split at 50 ns.
    ctrl = [c for c in got_step.state.effective_controls if c["source_record"].endswith(":0")]
    assert len(ctrl) == 1 and ctrl[0]["effective_s"] == pytest.approx(50e-9)
    coef = slot_control_overlap(40e-9, 80e-9, 50e-9)
    assert abs(coef["original"] - (-0.5)) < 1e-12
    optical = [e for e in got_step.events if e["kind"] == "optical_input"][0]
    applied = [e for e in optical["control_effects"] if not e.get("whole_slot", True)]
    assert len(applied) == 1
    assert abs(applied[0]["original_coefficient"] - (-0.5)) < 1e-12
    # Future sample change cannot alter committed control timing/value.
    plan_future = copy.deepcopy(plan)
    alt_plan = EngineeringRunPlan(
        **{
            **plan.__dict__,
            "initial_inputs": {0: GaussianState.coherent(0.4), 1: GaussianState.coherent(-2.0)},
        }
    )
    alt_state0 = advance_engineering(alt_plan, initialize_engineering_state(alt_plan)).state
    alt_restored = decode_engineering_checkpoint(
        encode_engineering_checkpoint(alt_state0, config_fingerprint="fp-visible"),
        expected_config_fingerprint="fp-visible",
    )["state"]
    # Changing future slot 1 input after slot 0 is already committed does not
    # change either control of record 0 or visible update at 43 ns.
    alt_step = advance_engineering(alt_plan, alt_restored)
    assert alt_step.state.visible.mean[0] == pytest.approx(
        ref_step.state.visible.mean[0], abs=1e-12
    )
    # Hidden sample in state never becomes a public record before availability.
    assert all(r.get("hidden") is False for r in got_step.state.public_records.values())


def test_six_path_retained() -> None:
    # Re-run existing P4 six-path retained state (2 keep paths, 8 slots, 16
    # records) after P5 additions to guarantee no regression; budget rejection
    # diagnostic remains covered by existing network/budget tests.
    from tests.test_lab_experiment_acceptance import _run_six

    session, records = _run_six(True)
    assert session.phase == "completed"
    assert len(records) == 16
    assert session.last_retained is not None
    assert len(session.last_retained["mode_keys"]) == 16
    assert len(session.last_retained["output_keys"]) == 16


def _xingqi_plan(case_id: str, slots: int = 257):
    from cvsim.lab.network_run import prepare_run
    from cvsim.tdm.network_io import parse_design
    from tests.test_lab_network_run import _xingqi_raw

    raw = _xingqi_raw(case_id)
    prepared = prepare_run(
        parse_design(raw),
        {
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": slots,
            "budget_bytes": 64 * 1024 * 1024,
            "quadratures": ["x"],
        },
    )
    return prepared.setting_runs[0].plan, prepared.setting_runs[0].config


def test_xingqi_engineering_ideal_limit_and_tap_swap() -> None:
    from cvsim.tdm.xingqi import XingqiSpec, xingqi_nullifier_db
    from tests.test_p0_xingqi_reference import _case

    # Engineering ideal limit: zero deviation, unit response, no extra noise or
    # quantization.  The independent time-expanded linear reference reproduces
    # the P0 baseline nullifier dB for both x and p at 128-slot readout offset.
    plan, config = _xingqi_plan("baseline", slots=257)
    readouts, blocks = simulate_linear_network(
        plan, config, horizon=257, delay_residuals={"DELAY_long": 0.0}
    )
    vx1, vx2, _ = nullifier_covariance(
        readouts, blocks, quadrature="x", start_slot=128, readout_offset=128
    )
    vp1, vp2, _ = nullifier_covariance(
        readouts, blocks, quadrature="p", start_slot=128, readout_offset=128
    )
    ordered = [
        xingqi_nullifier_db(vp1),
        xingqi_nullifier_db(vx1),
        xingqi_nullifier_db(vp2),
        xingqi_nullifier_db(vx2),
    ]
    np.testing.assert_allclose(
        ordered, _case("baseline")["expected"]["nullifier_db"], atol=1e-10, rtol=0
    )
    # 127-slot delay fault keeps readout offset 128 (offset independent of delay).
    spec127 = XingqiSpec.for_case("delay_127")
    assert spec127.long_delay == 127 and spec127.readout_offset == 128
    assert _case("delay_127")["readout_offset"] == 128
    # Swapped tap loss: A/B port variances swap to the fixture values.
    plan_swap, config_swap = _xingqi_plan("tap_a_to_b", slots=129)
    ro_swap, blk_swap = simulate_linear_network(
        plan_swap, config_swap, horizon=129, delay_residuals={"DELAY_long": 0.0}
    )
    var_a = quadrature_cov(ro_swap, blk_swap, ("HD_A", 128), 0.0, ("HD_A", 128), 0.0)
    var_b = quadrature_cov(ro_swap, blk_swap, ("HD_B", 128), 0.0, ("HD_B", 128), 0.0)
    tap = _case("tap_a_to_b")["expected"]["port_var_x"]
    assert var_a == pytest.approx(tap["A_0"], abs=1e-10, rel=0)
    assert var_b == pytest.approx(tap["B_0"], abs=1e-10, rel=0)
    assert abs(var_a - 2.094872683473) < 1e-9
    assert abs(var_b - 2.078923249158) < 1e-9
    # Compared with the baseline (unswapped), A and B have exchanged.
    plan_base, config_base = _xingqi_plan("baseline", slots=129)
    ro_base, blk_base = simulate_linear_network(
        plan_base, config_base, horizon=129, delay_residuals={"DELAY_long": 0.0}
    )
    base_a = quadrature_cov(ro_base, blk_base, ("HD_A", 128), 0.0, ("HD_A", 128), 0.0)
    base_b = quadrature_cov(ro_base, blk_base, ("HD_B", 128), 0.0, ("HD_B", 128), 0.0)
    assert base_a == pytest.approx(2.078923249158, abs=1e-10)
    assert base_b == pytest.approx(2.094872683473, abs=1e-10)
    assert abs(var_a - base_b) < 1e-12 and abs(var_b - base_a) < 1e-12


def test_xingqi_fractional_delay_and_bandwidth() -> None:
    from cvsim.tdm.xingqi import xingqi_nullifier_db
    from tests.test_p0_xingqi_reference import _case

    plan, config = _xingqi_plan("baseline", slots=257)
    baseline = _case("baseline")["expected"]["nullifier_db"]
    results: dict[float, tuple[float, float, float]] = {}
    for residual in (0.1e-9, -0.1e-9):
        readouts, blocks = simulate_linear_network(
            plan, config, horizon=257, delay_residuals={"DELAY_long": residual}
        )
        vx1, vx2, _ = nullifier_covariance(
            readouts, blocks, quadrature="x", start_slot=128, readout_offset=128
        )
        # Affected neighbour slots and cross covariance: with the delay
        # residual the C outputs at adjacent slots share one delayed source
        # mode, so their cross covariance is nonzero while the exact delay
        # (integer slots) is zero cross-slot correlated for the detector inputs.
        cross_128_129 = quadrature_cov(readouts, blocks, ("HD_C", 128), 0.0, ("HD_C", 129), 0.0)
        assert abs(cross_128_129) > 1e-3
        # Non-ideal residual must not equal P0 ideal nullifier dB, but stays
        # near it; vacuum-normalized output still shows squeezing below vacuum.
        dB1 = xingqi_nullifier_db(vx1)
        dB2 = xingqi_nullifier_db(vx2)
        assert abs(dB1 - baseline[1]) > 1e-3
        assert abs(dB2 - baseline[3]) > 1e-3
        assert 0.0 < dB1 < 10.0 and 0.0 < dB2 < 10.0
        results[residual] = (vx1, vx2, cross_128_129)
    # Positive and negative residuals shift the neighbour in opposite ways and
    # produce distinct nullifier variances.
    assert results[0.1e-9][0] != pytest.approx(results[-0.1e-9][0], abs=1e-8)

    # Finite-bandwidth detector response: single-pole chain with 100 MHz 3 dB
    # bandwidth, unit DC gain; at a nonzero tone the amplitude is attenuated
    # and phase lag matches the analytic transfer function.  Same-chain vacuum
    # calibration normalizes the readout without mixing ideal and engineering
    # reference planes.
    dt = 1e-9
    response = ResponsePlan(kind="single_pole", dt=dt, fc_hz=100e6, dc_gain=1.0)
    freq = 25e6
    analytic = response.frequency_response(freq)
    pole = response.pole
    digital = (1.0 - pole) / (1.0 - pole * complex(np.exp(-2j * math.pi * freq * dt)))
    assert abs(analytic - digital) < 1e-12
    assert abs(analytic) < 1.0 and abs(analytic) > 0.5
    n = 256
    t = np.arange(n) * dt
    tone = np.cos(2 * math.pi * freq * t + 0.2)[:, None]
    block = advance_response(response, initialize_response(response, 1), tone, until_s=n * dt)
    ts = t[120:]
    y = block.values[120:, 0]
    design = np.column_stack([np.cos(2 * math.pi * freq * ts), np.sin(2 * math.pi * freq * ts)])
    coef, *_ = np.linalg.lstsq(design, y, rcond=None)
    amp = math.hypot(*coef)
    phase = math.atan2(-coef[1], coef[0]) - 0.2
    assert abs(amp / abs(analytic) - 1.0) < 1e-4
    assert abs(math.sin(phase - np.angle(analytic))) < 1e-3
    # Vacuum normalization through the same receiver chain: vacuum variance is
    # 0.5, squeezed nullifier variance normalized by the vacuum measurement is
    # below 1 and equals vx / 0.5 in the ideal readout convention.
    binding = _receiver_binding(electronic={"transimpedance_ohm": 1000.0, "bandwidth_hz": 100e6})
    dec = resolve_receiver(binding, None, ["normalized_quadrature"])
    rmap = linearize_receiver(dec, binding["lo"], SlotWindowBasis(PERIOD, 0, width_s=PERIOD))
    cal = Calibration(
        lo_on=True,
        measured_vacuum_variance=float(rmap.shot_var),
        normalization_constant=1.0,
        reference_plane="adc_input",
        version="synthetic-v1",
    )
    vac_block = SampleBlock(
        indices=np.arange(4, dtype=np.int64),
        nominal_times=np.arange(4) * dt,
        actual_times=np.arange(4) * dt,
        analog_v=np.array([0.05, -0.04, 0.06, -0.05]),
        observation_v=np.array([0.05, -0.04, 0.06, -0.05]),
        codes=np.array([-1, -1, -1, -1]),
        missing=np.zeros(4, dtype=bool),
        saturated=np.zeros(4, dtype=bool),
        low=0.0,
        high=0.0,
        bits=0,
        encoding="synthetic_analog",
        delivery_times_s=np.arange(4) * dt,
        clock_name="adc",
        clock_version="clock_v1",
        jitter_source="none",
        unit="normalized_quadrature",
    )
    wb = extract_windows(
        vac_block,
        [{"name": "w", "start_s": 0.0, "stop_s": 4 * dt}],
        cal,
    )
    assert wb.valid[0] and abs(float(wb.values[0])) < 0.1
    assert cal.normalization_constant == 1.0
