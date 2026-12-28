"""P8.8 iter25: 覆盖 fock/circuit.py _apply_merged 与 _apply_merged_density 的分支。"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.fock import FockCircuit, FockDensity, FockState


def test_fock_circuit_apply_merged_and_density_branches() -> None:
    circ = FockCircuit(nmode=2, cutoff=4).compile()
    pure = FockState.vacuum(nmode=2, cutoff=4)
    rho = FockDensity.from_pure(pure)
    U2 = np.eye(4, dtype=complex)
    U1 = np.eye(4, dtype=complex)

    # 缺失参数
    with pytest.raises(ValueError, match="Missing parameter"):
        circ._apply_merged([("phase", (0,), {}, {"phi": "p"}, ())], 2, {}, pure)
    with pytest.raises(ValueError, match="Missing parameter"):
        circ._apply_merged_density([("phase", (0,), {}, {"phi": "p"}, ())], {}, rho)

    # interferometer（纯态 + 密度矩阵）
    U_int = np.eye(2, dtype=complex)
    out_p = circ._apply_merged([("interferometer", (0, 1), {"U": U_int}, {}, ())], 2, {}, pure)
    assert np.allclose(out_p.amps, pure.amps)
    out_d = circ._apply_merged_density([("interferometer", (0, 1), {"U": U_int}, {}, ())], {}, rho)
    assert np.allclose(out_d.rho, rho.rho)

    # apply_unitary 1 模 / 2 模 / 维度不匹配
    out_u1 = circ._apply_merged([("apply_unitary", (0,), {"U": U1}, {}, ())], 2, {}, pure)
    assert np.allclose(out_u1.amps, pure.amps)
    with pytest.raises(ValueError, match="dim"):
        circ._apply_merged([("apply_unitary", (0,), {"U": np.eye(2)}, {}, ())], 2, {}, pure)
    out_u2 = circ._apply_merged(
        [("apply_unitary", (0, 1), {"U": np.eye(16, dtype=complex)}, {}, ())], 2, {}, pure
    )
    assert np.allclose(out_u2.amps, pure.amps)
    with pytest.raises(ValueError, match="dim"):
        circ._apply_merged([("apply_unitary", (0, 1), {"U": U2}, {}, ())], 2, {}, pure)

    # density apply_unitary 1 模与 2 模 NotImplementedError
    out_du1 = circ._apply_merged_density([("apply_unitary", (0,), {"U": U1}, {}, ())], {}, rho)
    assert np.allclose(out_du1.rho, rho.rho)
    with pytest.raises(NotImplementedError):
        circ._apply_merged_density(
            [("apply_unitary", (0, 1), {"U": np.eye(16, dtype=complex)}, {}, ())], {}, rho
        )

    # 单模 phase & 双模 beamsplitter（density + pure）
    out_dm = circ._apply_merged(
        [
            ("phase", (0,), {"phi": 0.3}, {}, ()),
            ("beamsplitter", (0, 1), {"theta": 0.2, "phi": 0.0}, {}, ()),
        ],
        2,
        {},
        rho,
    )
    assert isinstance(out_dm, FockDensity)
    assert abs(np.trace(out_dm.rho) - 1.0) < 1e-12

    # 不同 cutoff 的双模门报错
    circ_asym = FockCircuit(nmode=2, cutoff=(3, 4)).compile()
    amps_asym = np.zeros((3, 4), dtype=complex)
    amps_asym[0, 0] = 1.0
    pure_asym = FockState(amps=amps_asym)
    with pytest.raises(ValueError, match="equal cutoffs"):
        circ_asym._apply_merged(
            [("beamsplitter", (0, 1), {"theta": 0.2, "phi": 0.0}, {}, ())], 2, {}, pure_asym
        )
