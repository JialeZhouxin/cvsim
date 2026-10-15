# cvsim API stability policy

**Status:** Phase 2 exit item (vision §5 Phase 2 criterion 3)  
**Applies to:** public surface of `cvsim.gaussian`, `cvsim.symplectic`, `cvsim.conventions`, `cvsim.bridge`  
**Date:** 2026-07-30

---

## 1. Hard conventions (never silent)

These are **frozen**. Changing any of them is a **major** version bump **and** requires amending `docs/vision-gaussian-simulator.md` §2 in the same change set.

| Item | Value |
|------|--------|
| $\hbar$ | `1` (`cvsim.conventions.HBAR`) |
| Quadrature order | **xxpp**: $(x_1,\ldots,x_m,p_1,\ldots,p_m)$ |
| Vacuum covariance | $V_{\mathrm{vac}} = I/2$ |
| Displacement | $d_x=\sqrt{2}\Re\alpha$, $d_p=\sqrt{2}\Im\alpha$ |
| Float dtype (core paths) | `float64` |
| Homodyne quadrature | $x_\phi = x\cos\phi + p\sin\phi$ |

Adapters for other lab conventions live only under future `cvsim.interop.*` (Phase 3+). Core must not switch ordering to match external libraries.

---

## 2. What is public

### 2.1 Guaranteed public (semver-covered)

Import from package roots, not private modules with leading underscore:

```python
from cvsim.gaussian import GaussianState, squeeze, loss, purity, log_negativity, ...
from cvsim.symplectic import omega  # if re-exported; else cvsim.conventions
from cvsim.conventions import HBAR, QUAD_ORDER, omega, vacuum_cov
```

**Canonical Gaussian export list:** `cvsim.gaussian.__all__`.

A regression test (`tests/test_public_api.py`) freezes that set. **Removing or renaming** an entry is a **major** bump. **Adding** an entry is a **minor** bump.

### 2.2 Public but “thin / may grow”

| Surface | Notes |
|---------|--------|
| `GaussianCircuit` / `ParamRef` | L2–L4 DSL; op names in the IR are semi-stable; new measure ops may appear |
| `circuit_v1` IR (ADR-0003) | **Stable core schema** (`cvsim.gaussian.ir`): top-level `schema/nmode/ops`, extension fields `view/seed/ui` ignored; ops 1:1 with `GaussianCircuit` builders; `id` optional; array order = execution order; measurement ops remove their mode |
| Batch samplers | Gaussian: `homodyne_sample_batch`, `heterodyne_sample_batch`, `GaussianState.sample_quadratures`; Bosonic: `heterodyne_sample_batch` (ADR-0007 appendix, one grid build amortised over N iid shots) — vectorized, `size=10³` standard; outcome-only, iid, no per-shot conditioning |
| `circuit_v0` IR (lab) | **Removed** (ADR-0011; previously retired-from-write in ADR-0003). Old v0 files no longer load — server rejects with `unsupported schema 'circuit_v0'; expected 'circuit_v1'`. Recovery path = `git revert` of the ADR-0011 commit. |
| `cvsim.wigner` | Teaching grids; signature may gain kwargs |
| `cvsim.fock` | Sibling rep; not the Phase 2 freeze focus (F2 exit freezes `__all__` in `test_public_api.py`) |
| `cvsim.bosonic` | **B1 frozen surface** (A11, B1 exit): `__all__` = `BOSONIC_PUBLIC` freeze in `test_public_api.py`; `gkp_logical_overlap` deprecated (teaching, diagonal-peak); B2+ additions go through this table. **B3+ addition (ADR-0007)**: `heterodyne_pdf` (exact 2D Husimi Q surface) added to `__all__`; `heterodyne_sample` output distribution now exact — same-seed stream vs Gaussian package retired (statistical equivalence guaranteed instead); `imag_tol` parameter removed from heterodyne entries (teaching-cut pool deleted). **B9 addition**: `pnr_probs` and `pnr_sample` are public single-mode Bosonic APIs; `cutoff` truncates returned probabilities without renormalization, while sampling renormalizes within cutoff. **B10 addition (joint PNR)**: `pnr_probs`/`pnr_sample` accept a `modes` parameter — `modes=None` gives the joint distribution over all modes, `modes=(j,…)` over a subset (returns a tensor of shape `(cutoff,)*k` / `tuple[int,…]`), mutually exclusive with `mode=`; joint path is the vectorized complex-centre Cauchy kernel (branch-anchored). `pnr_condition` landed via the root state bridge — see the `cvsim.bridge` row. |
| `cvsim.bridge` | Root-level bridge (ADR-0001/ADR-0012; rep packages cannot import it). **Element golds**: `coherent_element` / `squeezed_element` / `thermal_diag` / `vacuum_probability` / `fock_state_amplitude`. **State bridge (ADR-0012)**: `bosonic_to_fock(state, *, cutoff) -> FockDensity`, `pnr_condition_bosonic(state, mode, n, *, cutoff) -> FockDensity`, `pnr_sample_and_condition_bosonic(state, mode, *, cutoff, rng=None) -> (n, FockDensity)` — one-way bosonic→fock, **no renormalization** (trace = 1 − tail); honest `ValueError` boundaries: nmode ≤ 2, no 2-mode mixed components, no complex-r̄×mixed.
| `cvsim.mbqc` | **New paradigm layer (v1, 2026-10-15)**: measurement-based CV computation on cluster states. `ClusterGraph` / `chain` / `square`; `prepare` / `nullifiers` / `nullifier_variances` / `append_prep`; `MeasurementPattern` / `Measure` / `Feedforward`; `teleportation` / `gate_teleportation`. **v1.5 addition (2026-10-15)**: `kak_decompose` / `synthesize_gate` / `SynthesisPlan` / `Cell` — Cartan decomposition of any 2×2 symplectic into three cluster cells (`docs/vision-mbqc-simulator.md` §4.4). It is a **compiler, not an engine** — every pattern lowers to a `GaussianCircuit` (ADR-0002 §1), so execution semantics are the ones below. **Gaussian (CV Clifford) only**: no non-Gaussian resource, hence no universality yet (`docs/vision-mbqc-simulator.md` §1.3). Not exposed in the Lab / `circuit_v1` IR (a complex feedforward gain is written by `to_ir` but rejected by `from_ir`). `__all__` = `MBQC_PUBLIC` freeze in `test_public_api.py`. |
| Demo scripts under `cvsim.demos` / `examples/` | May move or rename without major bump |

### 2.3 Private (no stability promise)

- Any name starting with `_` (e.g. `_bosonic_g`, `_as_cov`, `_symplectic_eigenvalues_raw`)
- Modules not listed in a package `__all__`
- Files under `.trellis/`, `docs/review-*.md`, adversarial scratch scripts

---

## 3. Version policy (semver)

Until a tagged release exists, treat the repo `master` tip as **0.x** pre-release. When tagging:

| Bump | Trigger |
|------|---------|
| **MAJOR** | Break hard conventions (§1); remove/rename public export; change default physics of a public function (e.g. entropy nats→bits); change return type of a public API in a breaking way |
| **MINOR** | New public export; new optional kw-only arg with default preserving old behaviour; new tutorial |
| **PATCH** | Bugfix, docstring, tests, performance with identical numerics on freezes |

**Rules for agents**

1. If a task needs a convention change → **stop**, amend vision §2 + this file, mark major, get explicit approval.
2. Prefer **kw-only** optional args over positional signature churn.
3. Docstring math must match vision; if they disagree, **amend vision first** in the same PR (agent checklist §12).
4. Tutorials and `examples/` must import **public** API only (vision §9).

---

## 4. Phase 2 Gaussian public surface (freeze snapshot)

Frozen by `tests/test_public_api.py` at the Phase 2 API-stability commit. Categories:

| Category | Symbols |
|----------|---------|
| State | `GaussianState` |
| Gates | `apply_symplectic`, `squeeze`, `displace`, `phase`, `fourier`, `beamsplitter`, `mach_zehnder`, `two_mode_squeeze`, `cz`, `cx`, `interferometer`, `apply_interferometer`, `apply_mesh` |
| Channels | `loss`, `amplifier`, `phase_noise`, `apply_gaussian_channel`, `is_cp_channel`, `validate_channel` |
| Observables | `det_cov`, `mean_photon`, `homodyne_*`, `heterodyne_*` |
| Analyse | `is_physical`, `validate_state`, `symplectic_eigenvalues`, `purity`, `entropy_vn`, `partial_trace`, `log_negativity`, `fidelity` |
| Circuit | `GaussianCircuit`, `ParamRef`, `GaussianCircuit.to_ir` / `from_ir`, `cvsim.gaussian.ir` (`validate_ir`, `SCHEMA`) |

**Units (document in call sites, do not silently switch)**

| API | Unit / range |
|-----|----------------|
| `entropy_vn` | **nats** (ln) |
| `log_negativity` | **bits** (log₂) |
| `purity` | $\mu\in(0,1]$ physical |
| `fidelity` | $F\in[0,1]$ Uhlmann |
| Heterodyne outcome | complex $\beta$, $\beta=(x+ip)/\sqrt{2}$ |

---

## 5. Measurement semantics (do not conflate)

| API | Keeps measured mode? |
|-----|----------------------|
| `homodyne_condition` | **Yes** (singular $V$ along $u$); circuit then `remove_mode` |
| `heterodyne_condition` | **No** — mode removed inside the call |
| `partial_trace` | Drops modes **without** measurement conditioning |
| `circuit_v1` `measure_*` ops (ADR-0003) | **No** — both measure ops remove their mode; later ops address modes by logical index, remapped at run time (compile.py semantics) |

**Adaptive measurement bases (2026-10-15, ADR-0002 §2 made concrete).** Any op
carrying a `ParamRef` is a *dynamic* op, and that includes measurements: a
homodyne basis angle may be written as `measure_homodyne(m, phi=ParamRef("earlier"))`.
The reference is resolved from prior outcomes **before** the per-op dispatch in
all three executors (`cvsim.gaussian`, `cvsim.fock`, `cvsim.bosonic`; shared
helper `cvsim.circuit_common.resolve_refs`). Two rules follow:

- a basis angle must resolve to a **real** number — a complex gain raises
  `ValueError` instead of being truncated (`circuit_common.real_phi`);
- `ParamRef.gain` is typed `float | complex` so a **p**-quadrature feedforward
  (`gain=1j`) is expressible. Only the *circuit* API carries that: `circuit_v1`
  IR serialization still requires a real gain, so IR/Lab round-trips of a
  complex feedforward are unsupported (see the `cvsim.mbqc` row in §2.2).

---

## 6. Related docs

| Doc | Role |
|-----|------|
| `docs/vision-gaussian-simulator.md` | Source of truth for physics + roadmap |
| `docs/vision-mbqc-simulator.md` | Second paradigm layer: cluster states + measurement patterns (physics, anchors, boundaries) |
| `cvsim/README.md` | Capability matrix (engineering) |
| `cvsim/USER_ACCEPTANCE.md` | User-facing acceptance scenarios |
| `docs/phase1-exit-demo.md` / `examples/phase1_exit_demo.py` | Phase 1 exit |
| `docs/gbs-walrus.md` | GBS adapter (The Walrus) usage + conventions |
| `docs/sf-roundtrip-fock.md` | Strawberry Fields golden round-trip conventions |
| `docs/piquasso-golden-roundtrip.md` | Piquasso golden round-trip conventions (3+ modes / conditioning) |
| `docs/piquasso-oracle-qualification.md` | Piquasso as external oracle: qualification result + convention map (spike) |
| This file | Semver + public surface policy |

---

## 7. Checklist for API-touching PRs

```text
[ ] Public symbol added → update cvsim.gaussian.__all__ + test_public_api
[ ] Public symbol removed/renamed → MAJOR + vision note
[ ] Convention touch → vision §2 amend + MAJOR
[ ] New physics default → docstring + tests freeze + minor/major as above
[ ] Demo/tutorial uses only public imports
```
