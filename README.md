# cvsim · 连续变量光量子模拟器

> Gaussian / Fock / Bosonic 三表示最小模拟器，理论先行，仅依赖 `numpy` + `scipy`。
> 约定：`\hbar = 1`，正交序 **xxpp**，真空 `V = I/2`。

三表示同物理、异结构、异代价——同一套电路可跨表示对账验证：

| 表示 | 存什么 | 何时用 | 代价 |
|------|--------|--------|------|
| **Gaussian** | 协方差 `V` + 位移 `r̄` | 大规模高斯演化、GBS | `O(m²)` |
| **Fock** | 截断光子数振幅 / 密度 | 小系统、非高斯门、精确 Fock 概率 | `N^m` |
| **Bosonic** | `{(V_k, r̄_k, w_k)}` | Cat / GKP、高斯叠加非高斯态 | `O(K·m²)` |

## 安装

```bash
uv venv && .venv\Scripts\activate   # Windows；Linux/macOS 用 source .venv/bin/activate
uv pip install -e ".[dev]"
```

或纯依赖：

```bash
uv pip install numpy scipy
```

## 快速开始

```python
import cvsim
from cvsim.gaussian import GaussianCircuit, GaussianState, purity

cir = GaussianCircuit(nmode=2)
cir.squeeze(mode=0, r=0.5)
cir.beamsplitter(0, 1, theta=0.4)
state = cir.run()

print(purity(state))   # pure TMSV-like → 1.0
```

Fock：

```python
from cvsim.fock import FockCircuit

fc = FockCircuit(nmode=2, cutoff=8)   # default initial = vacuum
fc.squeeze(mode=0, r=0.5)
state = fc.run()
```

Bosonic → Fock 态桥（PNR 条件化后验等，ADR-0012）：

```python
from cvsim.bridge import pnr_condition_bosonic

rho = pnr_condition_bosonic(bosonic_state, mode=0, n=1, cutoff=30)  # FockDensity
```

## 能力矩阵

| 表示 | 初态 | 门 | 通道 | 测量 / 分析 |
|------|------|----|------|-------------|
| **Gaussian** | vacuum / coherent / thermal / squeezed / displaced_squeezed / tmsv / product | D/R/S/BS/S₂/Fourier/MZ/CZ/CX/interferometer | loss / amplifier / phase_noise / general `(X,Y)` | Homodyne + Heterodyne；purity / ν / entropy_vn / ptrace / log_neg / fidelity |
| **Fock** | `fock`/`fock2`/`FockDensity`/`FockSparse` | D/R/S/Kerr/BS/S₂/CZ/CX/MZ/interferometer + `FockCircuit` | loss / amplifier / phase_noise / apply_kraus | norm / ⟨n⟩ / `pnrd_probs` / PNR·Homodyne·Heterodyne / Wigner / IR roundtrip |
| **Bosonic** | 真空 / coherent / even_cat/odd_cat / `gkp0`/`gkp1` | D/R/S/BS/S₂/Fourier/MZ/CZ/CX/interferometer/Kerr + `BosonicCircuit` | loss `(T, nbar=0)` / amplifier / phase_noise（兼容模型，Gaussian/Bosonic 语义） | ∑w / 加权 ⟨n⟩ / Homodyne / Heterodyne / PNR（`pnr_probs`/`pnr_sample`）/ sample / condition / purity / pure_fidelity |

辛矩阵只在 `cvsim/symplectic.py`（G/B 共享地基）。Gaussian 有 `GaussianCircuit`（含 feedforward）。Bosonic 不 import Gaussian 包——三表示边界由 `tests/test_architecture.py`（AST 检查）+ ADR 守护。

## 本地图形化实验室（Lab UI）

```bash
uv run --frozen --extra lab python -m cvsim.lab   # 启动 http://127.0.0.1:8000
```

浏览器内可视化光路编辑、Wigner 函数、扫描、Gaussian/Fock/Bosonic 三后端（`cvsim/lab/schema.py` 的 `BACKENDS`）。愿景见 [`docs/vision-gaussian-lab-ui.md`](./docs/vision-gaussian-lab-ui.md)。

自由光路工作台入口：`http://127.0.0.1:8000/static/network.html`（旧五线谱仍在 `/static/index.html`）。新工作台使用 `optical_network_v1` 文件与 `/network/*` 接口，复用 TDM 内核，支持两路循环、四源星启版与六路网络的自由搭建、保存重开和理论/单轮采样运行；验收与限制见 [`docs/architecture/cvsim-p3-baseline.md`](./docs/architecture/cvsim-p3-baseline.md)。

P4 在同一工作台下方新增持久实验面板：支持 `optical_network_v2` 组合器件（封装、展开、逐件与严格等效 MZI 两种模型）、虚拟机器参数偏差与标定、重复实验批次、逐事件/逐槽推进、暂停恢复、检查点、SQLite 实验库、未来控制分支与只读导出，路由位于 `/network/machines` 与 `/network/experiments` 下。旧 `circuit_v1`、`optical_network_v1`、五线谱和 P3 临时运行保持可用；验收证据与限制见 [`docs/architecture/cvsim-p4-baseline.md`](./docs/architecture/cvsim-p4-baseline.md)。P5 进一步加入有限带宽、本振功率、光电流、ADC 与分数延时工程面板，入口与证据见下文“P5 工程联合仿真入口”。

## 教程

三表示各一本新手 Jupyter：[`tutorials/README.md`](./tutorials/README.md)

## 项目结构

```
cvsim/
├── cvsim/
│   ├── gaussian/        # Gaussian：V/r̄，m→100，GBS adapter
│   ├── fock/           # Fock：截断光子数；state/density/sparse/circuit/ir
│   ├── bosonic/        # Bosonic：{(V_k, r̄_k, w_k)}；cat/GKP
│   ├── interop/        # 跨表示桥（xxpp↔xpxp 等）
│   ├── lab/            # 本地图形化实验室 UI（前端 + server）
│   ├── symplectic.py   # 辛矩阵地基（G/B 共享）
│   ├── wigner.py       # Wigner 函数
│   ├── backend.py      # 统一后端接口
│   ├── bridge.py       # 表示间观测桥 + bosonic→fock 态桥（ADR-0012）
│   └── ...
├── tests/              # pytest 套件（1000+ 测试）
├── benchmarks/         # m=100 基准
├── tutorials/          # 新手 Jupyter
├── docs/               # vision / API 稳定性 / ADR
└── pyproject.toml
```

## 开发

```bash
uv sync --frozen --extra dev         # 首次配置开发环境或锁文件更新后执行
uv run --no-sync python -m pytest tests/ -q --tb=short
uv run --no-sync ruff check
uv run --no-sync mypy cvsim/
node --test tests/*.test.mjs
```

**提交前自动跑 ruff + mypy**（与 CI 同款命令，约 5 秒）：

```bash
uv run pre-commit install            # 一次性，之后每次 git commit 自动触发
```

这不是装饰：2026-09 / 10 期间 CI 连续 15 次 push 全红，其中一条 mypy 错本机 3 秒
就能复现，只是没人强制它跑。跳过用 `git commit --no-verify`（CI 仍会拦）。

- **API 稳定性政策**：[`docs/api-stability.md`](./docs/api-stability.md)——公开面以 `__all__` 为准，由 `tests/test_public_api.py` 冻结
- **架构决策记录**：[`docs/adr/`](./docs/adr/)——模块边界、Bosonic 架构、IR schema 等
- **代码审查标准**：[`CODE_REVIEW_GUIDE.md`](./CODE_REVIEW_GUIDE.md)
- **同类软件对照**：[`docs/cv-simulator-comparison.md`](./docs/cv-simulator-comparison.md)——cvsim vs Strawberry Fields / Piquasso / MrMustard 的功能实测对照与差距定级

## 许可证

MIT

## P5 工程联合仿真入口

P5 新增的时间模、亚槽延时、强本振接收链、模拟响应、ADC、可见后验与因果前馈模块位于
`cvsim/tdm/`（`timebase.py`、`temporal_modes.py`、`temporal_delay.py`、`receiver.py`、
`response.py`、`digitizer.py`、`visible.py`、`engineering.py`、`engineering_runtime.py`）；
Lab 持久工程运行位于 `cvsim/lab/engineering_run.py`，通过 `experiment_session.py`、
`experiment_store.py`、`experiment_commands.py`、`experiment_api.py`、`project_api.py`、
`experiment_export.py` 和 `budget.py` 接入验证、创建、槽级推进、暂停恢复、波形归档、
过滤查询与固定提交上界导出。工作台下方新增工程面板（`engineering_panel.js`、
`engineering_state.js`、`engineering_waveform.js`），支持延时线与接收链配置、共享本振、
后端校验、55:45 标定待复核门控、单槽/运行/暂停/恢复、分支对比、共享时间轴波形、
显式保留波形和 JSON/CSV 导出；导入星启版或六路网络时按实际探测器与延时线动态绑定。
示例与验收证据见 `examples/tdm_temporal_delay.py`、`examples/tdm_engineering.py`、
`docs/architecture/cvsim-p5-baseline.md` 和 `docs/architecture/cvsim-p5-engineering-probe.json`。

```bash
uv run --no-sync python -m examples.tdm_temporal_delay
uv run --no-sync python -m examples.tdm_engineering
uv run --no-sync python -m benchmarks.benchmark_tdm_p5 --baseline
uv run --no-sync python -m pytest tests/test_tdm_engineering.py tests/test_tdm_visible.py tests/test_tdm_engineering_runtime.py tests/test_tdm_engineering_checkpoint.py tests/test_lab_engineering_acceptance.py tests/test_lab_engineering_api.py tests/test_lab_engineering_store.py -q
node --test tests/engineering_state.test.mjs tests/engineering_waveform.test.mjs
node tests/lab_engineering_probe.mjs
```

P5 仅覆盖 Gaussian 内核、合成参数软件验证和合成参数下的浏览器工程面板；所有无实测数据的功率、响应度、噪声、带宽、ADC 位数与抖动参数均为合成参数，不能据此得出真机达标结论。详见基线文档第 5 节。
