"""P9 Task B tests: continuous complex field projection and piecewise phase control.

All numbers are synthetic software-verification fixtures (xxpp, hbar=1, s, rad).
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.gaussian.gates import phase as gaussian_phase
from cvsim.gaussian.state import GaussianState
from cvsim.tdm.temporal_modes import TemporalModeError, orthogonalize
from tests.p9_reference import (
    explicit_subsegment_optical_state,
    numeric_overlap_matrix,
    piecewise_phase_overlap,
    quadrature_weights_midpoint,
    rectangular_delay_overlap_matrix,
)

PERIOD = 40e-9


def _tmsv_state(r: float) -> GaussianState:
    ch = math.cosh(2.0 * r)
    sh = math.sinh(2.0 * r)
    V = 0.5 * np.array(
        [
            [ch, sh, 0.0, 0.0],
            [sh, ch, 0.0, 0.0],
            [0.0, 0.0, ch, -sh],
            [0.0, 0.0, -sh, ch],
        ],
        dtype=float,
    )
    return GaussianState(V=V, rbar=np.zeros(4, dtype=float))


def _squeezed_coherent_state(r: float, alpha: complex) -> GaussianState:
    V = 0.5 * np.diag([math.exp(-2.0 * r), math.exp(2.0 * r)])
    rbar = np.array([math.sqrt(2.0) * alpha.real, math.sqrt(2.0) * alpha.imag], dtype=float)
    return GaussianState(V=V, rbar=rbar)


def test_piecewise_phase_projection() -> None:
    """40 ns flat-top mode with pi/pi/2 switch, complex alpha, double switch, squeezed, TMSV."""
    from cvsim.tdm.field_projection import (
        project_piecewise_phase,
        propagate_joint_field,
    )

    # 1) pi flip at 10 ns -> orig coeff = -0.5, complement mag = sqrt(0.75).
    segs_pi = [(0.0, 10e-9, 0.0), (10e-9, 40e-9, math.pi)]
    proj_pi = project_piecewise_phase(0.0, PERIOD, segs_pi, keep_complement=True)
    ref_orig = piecewise_phase_overlap(0.0, PERIOD, segs_pi)
    assert np.isclose(proj_pi.K[0, 0], -0.5, atol=1e-13)
    assert np.isclose(proj_pi.K[0, 0], ref_orig, atol=1e-13)
    comp_mag = float(np.linalg.norm(proj_pi.K[1:, 0]))
    assert np.isclose(comp_mag, math.sqrt(0.75), atol=1e-13)
    diag = proj_pi.diagnostics()
    assert diag["contraction_ok"] is True
    assert diag["cp"] is True
    assert diag["commutator_error"] < 1e-12

    # 2) pi/2 switch with complex coherent squeezed state vs explicit sub-segments.
    st_sq = _squeezed_coherent_state(0.45, 0.6 - 0.35j)
    segs_half = [(0.0, 10e-9, 0.0), (10e-9, 40e-9, math.pi / 2.0)]
    proj_half_full = project_piecewise_phase(0.0, PERIOD, segs_half, keep_complement=True)
    proj_half_reduced = project_piecewise_phase(0.0, PERIOD, segs_half, keep_complement=False)
    V_ref, r_ref, ref_c, ref_comp = explicit_subsegment_optical_state(
        st_sq.V, st_sq.rbar, segs_half
    )
    assert np.isclose(proj_half_full.K[0, 0], ref_c, atol=1e-13)
    assert np.isclose(float(np.linalg.norm(proj_half_full.K[1:, 0])), ref_comp, atol=1e-13)

    # Full propagation keeping complement mode (vacuum initialized for complement).
    n_comp = proj_half_full.K.shape[0] - 1
    V_in_full = 0.5 * np.eye(2 * (1 + n_comp), dtype=float)
    r_in_full = np.zeros(2 * (1 + n_comp), dtype=float)
    V_in_full[np.ix_([0, 1 + n_comp], [0, 1 + n_comp])] = st_sq.V
    r_in_full[[0, 1 + n_comp]] = st_sq.rbar
    out_full = propagate_joint_field(
        GaussianState(V=V_in_full, rbar=r_in_full),
        proj_half_full,
        assume_independent_vacuum=False,
    )
    # Mode 0 marginal matches reduced channel with vacuum completion AND explicit sub-segment ref.
    out_red = propagate_joint_field(st_sq, proj_half_reduced, assume_independent_vacuum=True)
    assert np.allclose(out_red.V, V_ref[np.ix_([0, 2], [0, 2])], atol=1e-12)
    assert np.allclose(out_red.rbar, r_ref[[0, 2]], atol=1e-12)
    m_f = out_full.nmode
    assert np.allclose(out_full.V[np.ix_([0, m_f], [0, m_f])], out_red.V, atol=1e-12)
    assert np.allclose(out_full.rbar[[0, m_f]], out_red.rbar, atol=1e-12)
    # Complement mode is NOT dropped: non-zero cross-correlation with mode 0 when squeezed.
    assert np.max(np.abs(out_full.V[np.ix_([0, m_f], [1, m_f + 1])])) > 1e-3

    # 3) Double switch inside one slot: 0 -> pi/2 at 10 ns -> pi at 25 ns.
    segs_two = [(0.0, 10e-9, 0.0), (10e-9, 25e-9, math.pi / 2.0), (25e-9, 40e-9, math.pi)]
    proj_two = project_piecewise_phase(0.0, PERIOD, segs_two, keep_complement=True)
    V_ref2, r_ref2, orig2, comp2 = explicit_subsegment_optical_state(st_sq.V, st_sq.rbar, segs_two)
    assert np.isclose(proj_two.K[0, 0], orig2, atol=1e-13)
    assert np.isclose(float(np.linalg.norm(proj_two.K[1:, 0])), comp2, atol=1e-13)
    proj_two_red = project_piecewise_phase(0.0, PERIOD, segs_two, keep_complement=False)
    out_two = propagate_joint_field(st_sq, proj_two_red, assume_independent_vacuum=True)
    assert np.allclose(out_two.V, V_ref2[np.ix_([0, 3], [0, 3])], atol=1e-12)
    assert np.allclose(out_two.rbar, r_ref2[[0, 3]], atol=1e-12)

    # 4) Constant phase over whole slot aligns with gaussian.gates.phase.
    theta_const = 0.73
    proj_const = project_piecewise_phase(
        0.0, PERIOD, [(0.0, PERIOD, theta_const)], keep_complement=False
    )
    out_const = propagate_joint_field(st_sq, proj_const, assume_independent_vacuum=True)
    ref_gate = gaussian_phase(st_sq, theta_const, mode=0)
    assert np.allclose(out_const.V, ref_gate.V, atol=1e-12)
    assert np.allclose(out_const.rbar, ref_gate.rbar, atol=1e-12)

    # 5) Entangled TMSV input with spectator mode carried untouched (cross block preserved).
    tmsv = _tmsv_state(0.6)
    out_ent = propagate_joint_field(
        tmsv,
        proj_pi_red := project_piecewise_phase(0.0, PERIOD, segs_pi, keep_complement=False),
        active_modes=(0,),
        assume_independent_vacuum=True,
    )
    V_ent_ref, r_ent_ref, _, _ = explicit_subsegment_optical_state(
        tmsv.V, tmsv.rbar, segs_pi, extra_modes=1
    )
    # In V_ent_ref, mode 0 is flat-top, mode 1 is complement, mode 2 is spectator.
    assert np.allclose(out_ent.V, V_ent_ref[np.ix_([0, 2, 3, 5], [0, 2, 3, 5])], atol=1e-12)
    assert np.allclose(out_ent.rbar, r_ent_ref[[0, 2, 3, 5]], atol=1e-12)
    # Non-zero cross-correlation between projected mode and spectator persists.
    assert abs(out_ent.V[0, 1]) > 0.1
    assert proj_pi_red.K.shape == (1, 1)


def test_project_field_complex_inner_product_rank_and_convergence() -> None:
    """Complex conjugate on output modes, weighted rank collapse, smooth envelope convergence."""
    from cvsim.tdm.field_projection import FieldProjectionError, project_field

    # Complex inner product: <out, in> = sum w conj(out) * transfer * in.
    grid, weights = quadrature_weights_midpoint(0.0, 1.0, 256)

    def in_fn(t: np.ndarray) -> np.ndarray:
        return np.exp(1j * 2.0 * np.pi * t)

    def out_fn(t: np.ndarray) -> np.ndarray:
        return np.exp(1j * 2.0 * np.pi * t)

    def transfer_fn(t: np.ndarray) -> np.ndarray:
        return np.full_like(t, np.exp(1j * 0.4), dtype=np.complex128)

    in_arr = in_fn(grid)[None, :]
    out_arr = out_fn(grid)[None, :]
    proj = project_field(in_arr, out_arr, weights=weights, transfer=transfer_fn(grid))
    ref_K = numeric_overlap_matrix([in_fn], [out_fn], grid, weights, transfer=transfer_fn)
    assert np.allclose(proj.K, ref_K, atol=1e-13)
    assert np.isclose(proj.K[0, 0], np.exp(1j * 0.4), atol=1e-12)

    # Duplicate/overlapping output windows collapse by weighted rank factorization.
    dup_out = np.vstack([out_fn(grid), out_fn(grid), np.exp(-1j * 2.0 * np.pi * grid)])
    proj_dup = project_field(in_arr, dup_out, weights=weights)
    assert proj_dup.output_rank == 2
    assert proj_dup.K.shape == (2, 1)
    assert proj_dup.diagnostics()["contraction_ok"] is True

    # Smooth chirped Gaussian complex envelope convergence across grid refinements.
    errs = []
    for n in (8, 12, 16, 32):
        g, w = quadrature_weights_midpoint(-6.0, 6.0, n)
        f_in = (np.pi**-0.25) * np.exp(-0.5 * g * g + 1j * 0.5 * g * g)
        f_out = (np.pi**-0.25) * np.exp(-0.5 * (g - 0.25) ** 2 + 1j * 0.5 * (g - 0.25) ** 2)
        p = project_field(f_in[None, :], f_out[None, :], weights=w)
        # Analytic overlap for shift d=0.25 and chirp 0.5: exp(-d^2 / 2).
        exact = math.exp(-0.5 * 0.25**2)
        errs.append(float(abs(p.K[0, 0] - exact)))
    assert errs[-1] < 1e-12
    assert errs[-1] < errs[0]

    # Legacy real-only orthogonalize still rejects complex mode functions.
    with pytest.raises(TemporalModeError):
        orthogonalize(in_arr, weights)

    # Non-finite values and budget overflow rejected.
    bad = in_arr.copy()
    bad[0, 0] = np.nan
    with pytest.raises(FieldProjectionError):
        project_field(bad, out_arr, weights=weights)
    with pytest.raises(FieldProjectionError) as exc_bud:
        project_field(in_arr, out_arr, weights=weights, max_modes=0)
    assert exc_bud.value.code == "field_budget_exceeded"


def test_delay_projection_zero_and_subslot_residuals() -> None:
    """0 and +/-0.1 ns residuals match exact rectangular overlap reference and cross-slot cov."""
    from cvsim.tdm.field_projection import (
        FieldProjectionError,
        project_delay_field,
        propagate_joint_field,
    )

    for residual in (0.0, 0.1e-9, -0.1e-9):
        proj = project_delay_field(
            period_s=PERIOD,
            nominal_slots=1,
            residual_s=residual,
            output_slots=(1, 2, 3),
            available_start=0,
            available_stop=4,
            boundary_kind="vacuum",
        )
        ref_K = rectangular_delay_overlap_matrix(
            (1, 2, 3),
            proj.source_slots,
            period_s=PERIOD,
            total_delay_s=PERIOD + residual,
        )
        assert np.allclose(proj.K, ref_K, atol=1e-13)
        diag = proj.diagnostics()
        assert diag["contraction_ok"] is True
        assert diag["cp"] is True
        if residual == 0.0:
            assert np.allclose(proj.K, np.eye(3), atol=1e-13)
        else:
            # Vacuum input stays invariant under correlated Y=(I-XX^T)/2 completion.
            vac_in = GaussianState.vacuum(len(proj.source_slots))
            out_vac = propagate_joint_field(vac_in, proj, assume_independent_vacuum=True)
            assert np.allclose(out_vac.V, 0.5 * np.eye(6), atol=1e-12)
            # Non-zero cross-slot covariance for squeezed inputs across neighbours.
            m_in = len(proj.source_slots)
            sq_diag = np.ones(2 * m_in, dtype=float) * 0.5
            for k in range(m_in):
                sq_diag[k] = 0.5 * math.exp(-1.0)
                sq_diag[m_in + k] = 0.5 * math.exp(1.0)
            out_sq = propagate_joint_field(
                GaussianState(V=np.diag(sq_diag), rbar=np.zeros(2 * m_in)),
                proj,
                assume_independent_vacuum=True,
            )
            # Neighbouring output slots share overlapping source modes -> non-zero cross term.
            if residual > 0.0:
                assert abs(out_sq.V[0, 1]) > 1e-4

    # Missing history under strict provided boundary is rejected.
    with pytest.raises(FieldProjectionError) as exc_hist:
        project_delay_field(
            period_s=PERIOD,
            nominal_slots=1,
            residual_s=0.1e-9,
            output_slots=(1, 2),
            available_start=1,
            available_stop=4,
            boundary_kind="provided",
        )
    assert exc_hist.value.code == "missing_history"

    # Reject dropping non-vacuum correlated complement when caller forbids independent vacuum.
    segs_pi = [(0.0, 10e-9, 0.0), (10e-9, 40e-9, math.pi)]
    from cvsim.tdm.field_projection import project_piecewise_phase

    proj_red = project_piecewise_phase(0.0, PERIOD, segs_pi, keep_complement=False)
    with pytest.raises(FieldProjectionError) as exc_vac:
        propagate_joint_field(
            _squeezed_coherent_state(0.4, 0.0),
            proj_red,
            assume_independent_vacuum=False,
        )
    assert exc_vac.value.code == "complement_mode_required"


def test_field_projection_edge_validation_and_serialization() -> None:
    """Cover FieldProjection.to_dict, zero/empty/invalid inputs and propagation checks."""
    from cvsim.tdm.field_projection import (
        FieldProjection,
        FieldProjectionError,
        project_delay_field,
        project_field,
        project_piecewise_phase,
        propagate_joint_field,
    )

    empty_proj = FieldProjection(
        K=np.zeros((0, 0), dtype=np.complex128), input_rank=0, output_rank=0
    )
    X0, Y0 = empty_proj.xxpp_matrices()
    assert X0.shape == (0, 0) and Y0.shape == (0, 0)
    assert empty_proj.is_unitary_on_outputs() is True
    assert empty_proj.is_strict_isometry() is True
    assert empty_proj.diagnostics()["cp"] is True

    proj = project_piecewise_phase(0.0, PERIOD, [(0.0, 10e-9, 0.0), (10e-9, PERIOD, 0.5)])
    ser = proj.to_dict()
    assert ser["input_rank"] == 2 and ser["output_rank"] == 2

    g, w = quadrature_weights_midpoint(0.0, 1.0, 16)
    one = np.ones((1, 16))
    with pytest.raises(FieldProjectionError):
        project_field(np.ones(16), one, weights=w)
    with pytest.raises(FieldProjectionError):
        project_field(np.zeros((1, 16)), one, weights=w)
    with pytest.raises(FieldProjectionError):
        project_field(np.zeros((0, 16)), one, weights=w)
    with pytest.raises(FieldProjectionError):
        project_field(np.ones((1, 8)), one, weights=w)
    with pytest.raises(FieldProjectionError):
        project_field(one, one, weights=np.zeros(16))
    with pytest.raises(FieldProjectionError):
        project_field(one, one, weights=np.array([np.nan] * 16))
    with pytest.raises(FieldProjectionError):
        project_field(one, one, weights=w, transfer=np.ones(4))
    with pytest.raises(FieldProjectionError):
        project_field(one, one, weights=w, transfer=2.0)
    with pytest.raises(FieldProjectionError):
        project_field(one, one, weights=w, rcond=0.0)
    with pytest.raises(FieldProjectionError):
        project_field(one, one, weights=w, max_condition=0.5)
    with pytest.raises(FieldProjectionError):
        project_field(one, one, weights=w, max_modes=-1)

    with pytest.raises(FieldProjectionError):
        project_piecewise_phase(PERIOD, 0.0, [(0.0, PERIOD, 0.0)])
    with pytest.raises(FieldProjectionError):
        project_piecewise_phase(0.0, PERIOD, [(0.0, 10e-9, 0.0)])  # incomplete
    with pytest.raises(FieldProjectionError):
        project_piecewise_phase(0.0, PERIOD, [(0.0, PERIOD, float("nan"))])
    with pytest.raises(FieldProjectionError):
        project_piecewise_phase(0.0, PERIOD, [(0.0, PERIOD, 0.0)], max_segments=0)
    with pytest.raises(FieldProjectionError):
        project_delay_field(
            period_s=PERIOD,
            nominal_slots=0,
            residual_s=-1.0,
            output_slots=(0,),
        )
    with pytest.raises(FieldProjectionError):
        project_delay_field(
            period_s=PERIOD,
            nominal_slots=1,
            residual_s=0.1e-9,
            output_slots=(1, 2, 3),
            max_modes=1,
        )

    st = GaussianState.vacuum(1)
    with pytest.raises(FieldProjectionError):
        propagate_joint_field("not-a-state", proj)  # type: ignore[arg-type]
    with pytest.raises(FieldProjectionError):
        propagate_joint_field(st, "not-a-proj")  # type: ignore[arg-type]
    with pytest.raises(FieldProjectionError):
        propagate_joint_field(st, proj)
    with pytest.raises(FieldProjectionError):
        propagate_joint_field(st, proj, active_modes=(0,))
    with pytest.raises(FieldProjectionError):
        propagate_joint_field(GaussianState.vacuum(2), proj, active_modes=(0, 0))
    proj1 = project_piecewise_phase(0.0, PERIOD, [(0.0, PERIOD, 0.3)], keep_complement=False)
    with pytest.raises(FieldProjectionError):
        propagate_joint_field(st, proj1, displacement=np.zeros(5))
    disp_out = propagate_joint_field(st, proj1, displacement=np.array([0.2, -0.1]))
    assert np.allclose(disp_out.rbar, [0.2, -0.1], atol=1e-13)
