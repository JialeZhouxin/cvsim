# -*- coding: utf-8 -*-
"""Build tutorial 09 (MBQC: cluster states + measurement patterns). Run from repo root.

    uv run python tutorials/_build_09.py

Generates tutorials/09_mbqc_beginner.ipynb (UTF-8, stdlib only).
Mirrors tutorials/_build_08.py (md/code/notebook helpers + write path).

Order follows the project's teaching preference: 直觉 -> 数学 -> 代码.
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parent


def md(src: str) -> dict:
    text = src.strip("\n")
    lines = text.splitlines(keepends=True) or [text]
    return {"cell_type": "markdown", "metadata": {}, "source": lines}


def code(src: str) -> dict:
    text = src.strip("\n")
    lines = text.splitlines(keepends=True) or [text]
    return {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": lines,
    }


def notebook(cells: list[dict]) -> dict:
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3",
                "language": "python",
                "name": "python3",
            },
            "language_info": {"name": "python", "pygments_lexer": "ipython3"},
        },
        "cells": cells,
    }


CELLS = [
    md(
        r"""
# 09 MBQC 入门：把「计算」变成「测量」

**直觉先说清楚。** 门模型（gate model）像做菜：一步步加门，状态一直在手里。
MBQC（measurement-based quantum computation，也叫 one-way quantum computer）像
**一次性相机**：先把一大团纠缠制备好（**簇态** cluster state），然后一枪一枪地
**测量**它——每测掉一个模式，就消耗掉一份资源；测量结果再通过**前馈**（feedforward）
决定后面测哪个基。测完，计算也就结束了。

本仓库因此有两层，**并列、不互相替换**：

| 层 | 角色 | 入口 |
|----|------|------|
| 门模型 | 电路范式（既有） | `cvsim.gaussian` / `cvsim.fock` / `cvsim.bosonic` |
| 测量驱动 | 新范式（本教程） | `cvsim.mbqc` |

关键实现选择：`cvsim.mbqc` **不是新的执行引擎**，它是个**编译器**——把「图 + 测量模式」
编译成一条普通的 `GaussianCircuit`，执行完全复用现有 `run()`。

> 一句警告先放这儿：本层目前只有**高斯资源 + 高斯测量**，因此只覆盖
> CV Clifford（高斯）类运算。真正通用要等非高斯资源（GKP），见最后一节。
"""
    ),
    md(
        r"""
## 直觉 → 数学（1）：簇态与 nullifier

簇态怎么造？每个模式先做**动量压缩**（`squeeze(phi=π/2)`），然后按图的边施加 `CZ`。

为什么这样做？看 CZ 对算符做了什么：

$$CZ = e^{i w\, \hat{x}_a \hat{x}_b} \;\Longrightarrow\; p_a \to p_a + w\,x_b,\qquad x_a \to x_a$$

`x` **完全不动**，`p` 被推了一个「邻居的 x」。所以如果定义

$$N_a \;=\; p_a - \sum_b A_{ab}\, x_b$$

那它在 CZ 前后**是同一个算符**——就是压缩之前的那个 $p_a$：

$$\mathrm{Var}(N_a) \;=\; \frac{e^{-2 r_a}}{2}$$

这条式子对**任意图、任意权重、逐点不同压缩**都成立，所以它就是一个客观的
**验收标准**：不管用户造什么图，只要 `Var(N_a)` 对得上，簇态就制备对了。
"""
    ),
    code(
        r"""
import numpy as np

from cvsim.mbqc import ClusterGraph, nullifier_variances, prepare

# 用户自定义图：不是链、也不是方格——5 个节点、逐点不同的压缩、边权 0.8
g = ClusterGraph(
    nmode=5,
    edges=[(0, 2), (2, 4), (1, 2), (3, 4)],
    squeezing=(0.5, 1.0, 1.5, 2.0, 2.5),
    weight=0.8,
)
print("nmode =", g.nmode, "| edges =", g.edges)
print("squeezing =", g.squeezing_vector())
"""
    ),
    code(
        r"""
state = prepare(g)
got = nullifier_variances(state, g)
want = np.exp(-2 * g.squeezing_vector()) / 2

print(f"{'node':>4} {'Var(N_a)':>18} {'e^-2r_a/2':>18}")
for i, (a, b) in enumerate(zip(got, want, strict=True)):
    print(f"{i:>4} {a:>18.12f} {b:>18.12f}")

assert np.allclose(got, want, rtol=1e-9), "簇态制备与图不一致"
print("\nOK：任意自定义图的 nullifier 自检通过")
"""
    ),
    md(
        r"""
## 直觉 → 数学（2）：传态 = 把状态「搬」过去

最小的一次 MBQC 计算就是**量子传态**：

1. 资源：一对 TMSV（双模压缩真空，压缩度 $r$）；
2. 把待传的输入态与 TMSV 的一半做 50:50 干涉；
3. 测两个正交分量（一路测 $x$、一路测 $p$），把结果**乘以增益**位移到另一半。

有限压缩的代价很有意思：它**不会**把输出协方差弄脏（相干输入进去，协方差还是
$I/2$），而是给输出加了一个**随机位移** $\delta\alpha$：

$$\mathbb{E}\,|\delta\alpha|^2 = e^{-2r}, \qquad \langle F\rangle = \frac{1}{1+e^{-2r}}$$

（Braunstein & Kimble, PRL 80, 869 (1998)）——这就是我们下面要对照的独立锚点。
"""
    ),
    code(
        r"""
from cvsim.mbqc import teleportation

alpha = 0.7 + 0.4j
for r in (1.0, 2.0, 3.0):
    pattern = teleportation(alpha, r=r)
    rng = np.random.default_rng(0)
    errors = []
    for _ in range(400):
        out, results = pattern.run(rng=rng)
        beta = complex(out.rbar[0], out.rbar[1]) / np.sqrt(2)
        errors.append(abs(beta - alpha) ** 2)
    errors = np.array(errors)
    print(
        f"r={r}: E|da|^2={errors.mean():.5f} (e^-2r={np.exp(-2 * r):.5f})  "
        f"<F>={np.exp(-errors).mean():.4f} (1/(1+e^-2r)={1 / (1 + np.exp(-2 * r)):.4f})"
    )
"""
    ),
    md(
        r"""
## 直觉 → 数学（3）：门传态 = 把测量基「转一转」

传态只是搬运。要做计算，就把**两个测量基都旋转 $\phi$**，前馈增益相应变成
$-\cos\phi + i\sin\phi$ 与 $\sin\phi + i\cos\phi$。结果是输出均值被转了 $-2\phi$：

$$x' = \cos(2\phi)\,x + \sin(2\phi)\,p,\qquad p' = -\sin(2\phi)\,x + \cos(2\phi)\,p$$

也就是说，这个 gadget 在 $r\to\infty$ 时**精确等于门模型的 `phase(-2φ)`**。
有限 $r$ 时的偏差按 $e^{-2r}$ 缩小——下面直接和门模型对拍。
"""
    ),
    code(
        r"""
from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.mbqc import gate_teleportation

phi = 0.35
ideal = GaussianCircuit(1)
ideal.displace(0, alpha=alpha)
ideal.phase(0, theta=-2 * phi)          # 门模型里的等价操作
ideal_rbar = ideal.run().rbar

for r in (2.0, 6.0):
    pattern = gate_teleportation(alpha, phi=phi, r=r)
    rng = np.random.default_rng(1)
    mean = np.mean([pattern.run(rng=rng)[0].rbar for _ in range(300)], axis=0)
    print(f"r={r}: gadget={mean}  gate_model={ideal_rbar}  |diff|={np.abs(mean - ideal_rbar).max():.2e}")
"""
    ),
    md(
        r"""
## 代码：自适应基 + 复数增益前馈

MBQC 的「自适应」来自这里：**测量基可以写成前序测量结果的 `ParamRef`**，
而前馈位移的 `gain` 允许是复数（`1j` 表示把结果搬到 $p$ 分量）。

为了让解析角度确定，这里用一个必然发生的事件做先验：亮相干态过阈值探测器必然
click（$P(\text{miss}) = e^{-25}$），于是 `click = 1`，解析角度恰好等于 `gain`。
"""
    ),
    code(
        r"""
from cvsim.circuit_common import ParamRef

c = GaussianCircuit(2)
c.displace(0, alpha=5.0)                          # 亮场
c.measure_threshold(0, name="click")              # 必然 click = 1
c.displace(1, alpha=ParamRef("click", gain=1j))   # 复数增益 -> 纯 p 位移
state, results = c.run(rng=np.random.default_rng(0))

print("outcomes:", results)
print("rbar    :", state.rbar, "  # [x0, x1, p0, p1] -> mode1 只有 p 被推了 sqrt(2)")
assert abs(state.rbar[1]) < 1e-12 and abs(state.rbar[3] - np.sqrt(2)) < 1e-12
"""
    ),
    code(
        r"""
# 自适应测量基：第二个模式的测量角度由第一个模式的结果决定
from cvsim.mbqc import MeasurementPattern, chain

pattern = MeasurementPattern(chain(3, squeezing=2.0))
pattern.measure(0, phi=0.0, name="m0")
pattern.measure(1, phi=ParamRef("m0", gain=0.5), name="m1")   # 自适应基
pattern.feedforward(2, source="m1", gain=-1.0)                # x 前馈
out, results = pattern.run(rng=np.random.default_rng(0))
print("outcomes:", {k: round(v, 4) for k, v in results.items()}, "| 剩余模式数 =", out.nmode)
"""
    ),
    md(
        r"""
## v1.5：从簇态单元序列综合任意单模高斯酉

任意单模高斯酉都能写成 Cartan/KAK 形式 $R(\phi_1)\,S(\lambda)\,R(\phi_2)$。
`cvsim.mbqc.synthesize_gate` 用**三个簇态单元**把它实现成一条普通的 `GaussianCircuit`：

- 单元 = 两个动量压缩节点 + 一条 CZ 边（权重 $w$）+ 一个 50:50 BS + 两个零差 + 前馈；
- 边权 $w$ 是压缩旋钮（$w=e^{-\lambda}$ 给出 $S(\lambda)$），测量角是旋转旋钮；
- $r$ 是资源压缩度：均值映射与门模型**精确**一致，协方差偏差随 $r$ 按 $e^{-2r}$ 收敛。

下面直接和门模型对拍（同一目标酉、同一输入）。
"""
    ),
    code(
        r"""
from cvsim.mbqc import synthesize_gate

phi1, lam, phi2 = 0.4, 0.7, -1.1
alpha = 0.7 + 0.4j
rot = lambda t: np.array([[np.cos(t), -np.sin(t)], [np.sin(t), np.cos(t)]])  # noqa: E731
target = rot(phi1) @ np.diag([np.exp(-lam), np.exp(lam)]) @ rot(phi2)

plan = synthesize_gate(target, alpha=alpha, r=6.0)
print(f"cells = {len(plan.cells)} | modes = {plan.nmode} | KAK lam = {plan.lam:.6f}")

gate = GaussianCircuit(1)
gate.displace(0, alpha=alpha)
gate.phase(0, theta=phi2)
gate.squeeze(0, r=lam, phi=0.0)
gate.phase(0, theta=phi1)
want = gate.run().rbar

rng = np.random.default_rng(0)
mean = np.mean([plan.run(rng=rng)[0].rbar for _ in range(600)], axis=0)
print(f"gadget mean = {mean}")
print(f"gate   mean = {want}")
assert np.abs(mean - want).max() < 0.05
"""
    ),
    md(
        r"""
## 边界（诚实版，别当 bug）

- **只有高斯资源 + 高斯测量 ⇒ 只能到 CV Clifford。** 想跑通用算法（非高斯门）必须换
  非高斯资源（GKP / 立方相位），那是二阶段的事。好消息：换资源**不需要改测量模式层**。
- **v1 交付的是「门传态」（旋转族）；v1.5 已用「簇态单元序列」补齐任意单模高斯酉。**
  `synthesize_gate` 把任意目标酉拆成 `R(φ₁)S(λ)R(φ₂)`，用三个 2 节点簇态单元
  （每单元 = 2 节点簇态 + BS + 两零差 + 前馈）串起来；均值映射与门模型精确对拍，
  协方差偏差按 $e^{-2r}$ 收敛。**单条预制备长链 + 跨单元 CZ 的 macronode 方案没做**
  （见 vision §6.2，v2 候选）。
- **IR / Lab 不支持复数 gain**：`circuit_v1` 的 `$ref` gain 仍是实数，所以 MBQC 模式
  暂时只在 Python 电路 API 里用（Lab 的测量走自己的路径，也不解析自适应基）。
- **多源线性前馈缺失**：`a·m1 + b·m2` 需要先用 50:50 BS 把「和/差」折成一个数
  （传态配方正是这么做的）。

更完整的可跑示例（含 nullifier 表 + 三档传态保真度）：`examples/mbqc_demo.py`。
物理与锚点全文：`docs/vision-mbqc-simulator.md`。
"""
    ),
]


if __name__ == "__main__":
    OUT.joinpath("09_mbqc_beginner.ipynb").write_text(
        json.dumps(notebook(CELLS), ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print("wrote tutorials/09_mbqc_beginner.ipynb")
