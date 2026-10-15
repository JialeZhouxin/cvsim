# Vision: Measurement-Based CV Simulator (MBQC layer)

> **Audience:** AI coding agents and human maintainers.
> **Role:** Single source of truth for *what to build* and *what must not drift* in the
> measurement-based paradigm layer.
> **Not:** An implementation changelog. Current code may lag this doc; when they disagree,
> **this doc wins for greenfield work**, and tasks must either implement the spec or
> explicitly amend this doc first.

**Last updated:** 2026-10-15
**Status:** v1 landed — **Gaussian-only (CV Clifford) scope**, see §1.3 and the honest boundaries in §6
**Companion docs:** [`vision-gaussian-simulator.md`](./vision-gaussian-simulator.md) (gate model, frozen conventions),
[`adr/0001-cvsim-module-boundaries.md`](./adr/0001-cvsim-module-boundaries.md) (import contract),
[`adr/0002-f-compile-compiler-architecture.md`](./adr/0002-f-compile-compiler-architecture.md) (single execution path)

---

## 1. Purpose & non-goals

### 1.1 Purpose

Add a **second, parallel paradigm layer** on top of the existing gate-model simulator:
the user declares a **cluster state** (a graph, not a hard-coded lattice), the library
prepares it, and a **measurement pattern** (ordered measurements, possibly with
adaptive bases, plus feedforward) is executed on it. 门模型**不被替换**，两层并列：
gate model = 电路范式（既有），MBQC layer = 测量驱动范式（本层）。

The layer is a **compiler, not an engine**: 「图 + 测量模式」编译成一条现有
`GaussianCircuit`，执行完全复用 `GaussianCircuit.run()`。No second executor exists
(ADR-0002 decision 1).

### 1.2 Scope of v1

| In scope | Meaning |
|---|---|
| CV cluster states | momentum-squeezed vacua (`squeeze(phi=π/2)`) + `cz` edges |
| User-defined graphs | edges / adjacency matrix / preset lattice generators |
| Nullifier self-check | objective acceptance test for *any* user graph |
| Adaptive measurement bases | homodyne phase `φ` driven by a prior outcome |
| Quadrature feedforward | x **and** p corrections (complex gain) |
| Teleportation + gate teleportation | verified gadgets on a finite-squeezed resource |
| **Gate synthesis (v1.5, 2026-10-15)** | `synthesize_gate`: KAK/Cartan decomposition of **any single-mode Gaussian unitary** into three cluster cells (§4.4) |

### 1.3 Non-goals (until a phase unlocks them)

| Item | Why out | Unlock condition |
|---|---|---|
| GKP / logical qubits / stabilizer decoding / thresholds | non-Gaussian resource | Phase 2 task; **the pattern layer does not change** — only the resource state does |
| Universality (non-Clifford algorithms) | Gaussian resources + Gaussian measurements ⇒ CV Clifford only | GKP phase |
| `circuit_v1` IR / Lab GUI exposure | avoids touching the frozen 422 contract; complex `gain` is not IR-representable | dedicated IR task |
| Fock / Bosonic MBQC backends | v1 is Gaussian-only; `cvsim.mbqc` imports `cvsim.gaussian` only | if a non-Gaussian backend is needed |
| Multi-source feedforward (`a·m1 + b·m2`) | a 50:50 BS folds "sum/difference" into one number (teleportation uses exactly this) | dedicated core task |
| Multi-mode (2+) gate synthesis | needs the full macronode construction across a shared chain | separate task |
| A **single pre-prepared** 1D chain with cross-cell CZ edges | v1.5 synthesizes with a *cell sequence*: each cell is its own 2-node cluster and the beam splitter of the next cell's Bell measurement is the coupling. Deriving the macronode version (inter-cell edges shift each macronode's nullifiers) is not done | v2 candidate |

### 1.4 How agents must use this document

1. Implement features **only** as specified (math + invariants + anchors in §5).
2. If the spec is ambiguous → **stop and amend this doc**; do not invent a third convention.
3. Each task maps to a **Feature ID** (`F-MBQC-*`).
4. Do not restate or "simplify" the frozen conventions of `vision-gaussian-simulator.md` §2.
5. Assertions must compare **`r̄` and centered `V`** — never scalars like `⟨n⟩` that are blind
   to sign/phase (`.trellis/spec/cvsim/index.md` hard constraint).

---

## 2. Hard conventions (inherited, immutable)

| Convention | Value | Source |
|---|---|---|
| Quadrature ordering | xxpp: `(x_0..x_{m-1}, p_0..p_{m-1})`, ħ = 1 | vision-gaussian-simulator §2 |
| Displacement scaling | `d = (√2 Re α, √2 Im α)` | vision-gaussian-simulator §2 |
| Homodyne observable | `x_φ = x cos φ + p sin φ` | `cvsim/gaussian/observables.py` |
| Cluster resource | per-node momentum squeezing `squeeze(phi=π/2)` + `cz(weight)` edges | this doc §4.1 |
| CZ action | `p_i += w·x_j` (symmetric in i,j) | `cvsim/symplectic.py::S_CZ` |
| Conditional state | exact Schur complement given the sampled outcome (no added noise) | `observables.py::homodyne_sample_and_condition` |

**New conventions introduced here** (frozen once v1 lands):

1. **Nullifier** of a cluster graph with adjacency `A` and weights folded into `A`:
   $$N_a = p_a - \sum_b A_{ab}\, x_b$$
   Its variance is the objective self-check of a prepared cluster: `Var(N_a) = e^{-2r_a}/2`.
2. **Measurement-pattern order is program order**: measurements and feedforward ops execute
   in the order the user declared them; a mode that has been measured cannot be referenced again.
3. **Adaptive basis angle must be real**: `phi=ParamRef(...)` requires a real-valued gain;
   a complex gain is a user error (`ValueError`), not a silently truncated angle.

---

## 3. Feature IDs

| ID | Feature | Acceptance |
|---|---|---|
| `F-MBQC-1` | Graph as data: `ClusterGraph` + `chain`/`square` generators + `from_adjacency` | AC1 |
| `F-MBQC-2` | Cluster preparation + nullifier self-check | AC2 |
| `F-MBQC-3` | Adaptive measurement basis (core fix; 3 copies) | AC3 |
| `F-MBQC-4` | Quadrature feedforward via complex `ParamRef.gain` (core fix) | AC4 |
| `F-MBQC-5` | Measurement pattern compiles to `GaussianCircuit` | AC5 |
| `F-MBQC-6` | Teleportation gadget | AC6 |
| `F-MBQC-7` | Gate teleportation (rotation family) | AC7 |
| `F-MBQC-8` | Public surface + docs + honest boundaries | AC8 |
| `F-MBQC-9` | KAK/Cartan decomposition `kak_decompose` of a 2×2 symplectic | AC9 |
| `F-MBQC-10` | `synthesize_gate`: three-cell cluster synthesis, cross-paradigm gate check | AC10 |
| `F-MBQC-11` | Finite-squeezing covariance of the synthesized gate (`e^{-2r}`) | AC11 |
| `F-MBQC-12` | Plan structure + honest boundaries of the synthesis | AC12 |

---

## 4. Physics (with verified numbers)

### 4.1 Cluster state and nullifiers

Resource = vacuum → per-node momentum squeezing `r_a` → `cz` on each edge.
Because CZ shifts `p_a` by a function of the **neighbours' x** (which CZ leaves untouched),
the pre-CZ momentum survives exactly:

$$N_a = p_a - \sum_b A_{ab} x_b = p_a^{\text{pre-CZ}}, \qquad \mathrm{Var}(N_a) = \frac{e^{-2r_a}}{2}$$

This holds for **any** graph, any weights, and non-uniform squeezing — which is what makes it
a usable acceptance test for arbitrary user graphs.

*Verified:* 3-mode chain, r = 2 → `9.157819e-03` vs `e^{-4}/2 = 0.0091578194` (7 digits).

### 4.2 Teleportation

Resource: TMSV on modes (1,2) with `Var(x1−x2) = Var(p1+p2) = e^{-2r}` (*verified*: r=3 → `2.478752e-03`).
Protocol (all steps are existing ops):

```
displace(0, α)                      # input
two_mode_squeeze(1, 2, r)
beamsplitter(0, 1, θ=π/4)           # sum port 0', difference port 1'
measure_homodyne(1, φ=0)            # x of the difference port  -> m1
measure_homodyne(0, φ=π/2)          # p of the sum port        -> m2
displace(2, ParamRef('m1', gain=-1.0))
displace(2, ParamRef('m2', gain=+1j))
```

The BS convention `x_{0'} = (x0+x1)/√2`, `x_{1'} = (x1−x0)/√2` (*verified*) fixes the sign of the
x-gain to **−1**; a gain of +1 leaves a residual mean error of exactly `2√2·m1` (*observed* `0.545`).

*Verified anchors (300 shots each):*

| r | output conditional `V` | `E\|δα\|²` | `e^{-2r}` | `⟨F⟩` | `1/(1+e^{-2r})` |
|---|---|---|---|---|---|
| 1 | `0.5·I` | 0.1377 | 0.1353 | 0.8796 | 0.8808 |
| 2 | `0.5·I` | 0.01863 | 0.01832 | 0.9817 | 0.9820 |
| 3 | `0.5·I` | 0.002522 | 0.002479 | 0.9975 | 0.9975 |

For a **coherent input** the conditional output covariance is exactly the input's (`0.5·I`):
finite squeezing puts the error into the **random displacement**, not into the covariance.
That is why the fidelity is `1/(1+e^{-2r})` (Braunstein–Kimble 1998) and not degraded further.

### 4.3 Gate teleportation (rotation family)

Rotate **both** measurement bases by the same angle `φ`:
`measure_homodyne(1, φ)`, `measure_homodyne(0, φ+π/2)`, with feedforward gains

$$g_1 = -\cos\varphi + i\sin\varphi, \qquad g_2 = \sin\varphi + i\cos\varphi$$

Using the exact operator identities (mode 2 = output, `n_x = x1−x2`, `n_p = p1+p2`):

$$x_2' = \cos(2\varphi)\,x_0 + \sin(2\varphi)\,p_0 - n_x, \qquad
  p_2' = -\sin(2\varphi)\,x_0 + \cos(2\varphi)\,p_0 + n_p$$

so the gadget implements **phase rotation by `2φ`**, i.e. the symplectic matrix
`[[cos 2φ, sin 2φ], [−sin 2φ, cos 2φ]]`, in the `r → ∞` limit. At `φ = 0` the gains reduce to
`(−1, +i)`, the verified teleportation of §4.2.

*Verified:* coherent input at `α = 0.7+0.4i`, φ = 0.35, r = 3 → output mean angle `−0.1818 rad`,
input angle `0.5187 rad`; difference `−0.7005` vs `−2φ = −0.7`.

**Finite-squeezing behaviour (must be stated honestly):** the conditional output covariance is the
**Schur complement** of the joint state — a *state-dependent* (non-affine) function of the input
covariance, not a fixed channel. Consequences:

- a pure input gives a pure output (`det V = 1/4`); a coherent input keeps `V = 0.5·I`;
- a squeezed input comes out **less squeezed** and rotated (e.g. `V_in = diag(0.1009, 2.4757)`,
  φ = 0.35, r = 3 → `[[1.065, 1.141], [1.141, 1.458]]`, vs the ideal `R V_in Rᵀ` = `[[1.086, 1.170], [1.170, 1.490]]`);
- the ideal map is recovered as `r → ∞`; the residual shrinks monotonically with `r` (measured
  mean error 0.0114 / 0.0042 / 0.0015 at r = 1 / 2 / 3).

Do **not** document the gadget as "input + `e^{-2r}·I` noise" — that is the *unconditional channel*
picture and it is not what the simulator returns.

### 4.4 Single-mode gate synthesis from cluster cells (v1.5)

A **cell** (macronode) is a two-node cluster state — two momentum-squeezed nodes joined by a CZ
edge of weight `w` — measured with a Bell-type homodyne, outcomes fed forward:

```
resource: squeeze(a, r, π/2), squeeze(b, r, π/2), cz(a, b, weight=w)
input   : beamsplitter(input, a, π/4)
measure : homodyne(a, φ) -> m_a      homodyne(input, φ + π/2) -> m_b
feedfwd : displace(b, ParamRef(m_a, gain=g_a)) ; displace(b, ParamRef(m_b, gain=g_b))
```

with the gains derived from the cell's exact linear response (`A = (I − V U Σ⁻¹ Uᵀ) D`):

$$g_a = -\frac{\sin\varphi}{w} - i\,w\cos\varphi, \qquad g_b = -\frac{\cos\varphi}{w} + i\,w\sin\varphi$$

In the `r → ∞` limit the cell realizes `M(w, φ) = R(π/2)·S(−ln w)·R(−2φ)` — the **edge weight is the
squeezing knob**, the **measurement angle is the rotation knob**. Any single-mode Gaussian unitary
has a Cartan (KAK) decomposition `R(φ₁)S(λ)R(φ₂)` (`kak_decompose`, polar decomposition ⇒
`λ = ¼ln(σ₂²/σ₁²) ≥ 0`), and three cells realize it:

| cell | weight | `φ` | cell symplectic |
|---|---|---|---|
| 0 | 1 | `(π/2 − φ₂)/2` | `R(φ₂)` |
| 1 | `e^{−λ}` | 0 | `R(π/2)·S(λ)` |
| 2 | 1 | `(π − φ₁)/2` | `R(φ₁ − π/2)` |

*Verified (product code, `tests/test_mbqc_synthesis.py`):*

| Check | Result |
|---|---|
| KAK round trip, 300 random symplectics (two generators) | max error `2.96e-12` |
| mean map vs the **gate-model** circuit, 1200 shots, r = 5, α = 0.7+0.4i | `\|dev\| = 0.0010 … 0.0036` (tolerance 0.05) |
| same, with a wrong rotation angle (`φ₂+1`) | `0.77 … 2.7` ⇒ the check is not vacuous |
| mean map at r = 1 / 2 / 4 (target `0.9, 0.8, −0.4`) | `0.0286 / 0.0159 / 0.0024` — the mean map does not need `r → ∞` |
| conditional `V` vs `0.5·M Mᵀ`, coherent input, r = 2 → 6 | `5.62e-1 → 2.37e-4`, ratios `6.08 / 7.17 / 7.36 / 7.39` vs `e² = 7.389` |
| pure squeezer `S(1)` at r = 6 | `V = diag(6.7673e-2, 3.69422)` vs `diag(e^{−2}, e^{2})/2 = diag(6.76766e-2, 3.694528)` |

**Honest reading of the two maps.** The *mean* map of a cell is exactly its ideal symplectic for any
`r > 0` (the gains carry no `r`); the *conditional covariance* is the Schur complement and converges
to `M V Mᵀ` as `e^{−2r}`. Because the output mode is never measured, `run()` returns the
**conditional** state: each shot's `r̄` is a conditional mean, and the residual shot-to-shot scatter
comes from the feedforward term that finite squeezing leaves uncancelled.

**Structure.** The three cells never share a mode; the output of a cell is coupled into the next
cell by the beam splitter of *its* Bell measurement, so the plan is a `GaussianCircuit` (a
`MeasurementPattern` prepares all resource ops first and therefore cannot express the interleaved
coupling — see §6.2).

---

## 5. Verification anchors (independent truth, not self-referential)

| Anchor | Independent source | Where |
|---|---|---|
| `Var(N_a) = e^{-2r}/2` | closed form from the CZ action | AC2 |
| `⟨F⟩ = 1/(1+e^{-2r})` | Braunstein & Kimble, *Teleportation of continuous quantum variables*, PRL 80, 869 (1998) | AC6 |
| `E\|δα\|² = e^{-2r}` | same paper (displacement-noise picture) | AC6 |
| rotation angle `= 2φ` | operator algebra of §4.3 | AC7 |
| gate-model cross-check | the **existing** simulator run on the same target | AC5, AC7, AC10 |
| `R(φ₁)S(λ)R(φ₂)` reconstruction | closed-form matrix product of the KAK factors | AC9 |
| `V = diag(e^{−2λ}, e^{2λ})/2` for `S(λ)` | closed form of a squeezer's covariance | AC11 |
| TMSV specialization of the cell gains | v1's verified `gate_teleportation` gains (§4.2/§4.3), derivation only | §4.4 |

Rules: compare `r̄` **and centered `V`**; never re-derive the implementation's own formula inside the
test; make every parameter observably matter (change `r` ⇒ `⟨F⟩` must move; change `gain` ⇒ result
must move).

---

## 6. Honest boundaries

1. **Gaussian ceiling.** With Gaussian resources and Gaussian measurements only CV Clifford
   operations are reachable. Anything advertised as "universal MBQC" in this layer is wrong until a
   GKP (or other non-Gaussian) resource lands.
2. **Single-mode synthesis is a cell sequence, not one pre-prepared chain.** v1.5 (§4.4) synthesizes
   **any single-mode Gaussian unitary**, but each cell is its own two-node cluster and the cells are
   coupled by the beam splitter of the next cell's Bell measurement. A *single* `chain(2n)` with
   cross-cell CZ edges (the macronode scheme) is **not** built: an inter-cell edge shifts each
   macronode's nullifiers, so that construction needs its own derivation and anchors. v1 delivered
   only the rotation family (§4.3); v1.5 adds the whole single-mode Gaussian group. Multi-mode
   targets are out (§1.3).
3. **Pattern layer is not in the Lab.** No IR round-trip for complex feedforward gains; the pattern
   API is Python-only in v1. A synthesized plan's `to_ir()` writes the complex gain but `from_ir()`
   rejects it (`$ref gain must be a number`) — asserted by a test, not left implicit. Note also that
   the Lab executes measurement ops through its **own**
   path (`cvsim/lab/gaussian_backend.py::_apply_measure`), which resolves no `ParamRef` — so an
   adaptive basis is a circuit-API feature, not a Lab feature. Wiring the Lab is a separate task
   because it touches the frozen `circuit_v0`-era response contract.
4. **Feedforward is single-source.** `a·m1 + b·m2` must be folded into one outcome first (BS trick).
