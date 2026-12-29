# CVSim P8.9 负极性混光与多模平均光子数修复验收记录

> 生成日期：2026-12-28｜起点提交：`fix/cvsim-p8-review` @ `f5c4b3e`｜起点 CI：[`52307530594`](https://github.com/JialeZhouxin/cvsim/actions/runs/52307530594)（`completed / success`）

## 1. 结论

按 [P8.9 计划](../superpowers/plans/2026-12-28-cvsim-p8-9.md) 完成任务 0、A、B、C，修改 3 个生产文件与 3 个测试文件，未改动 CI、依赖、锁文件、覆盖门槛、历史基准或用户数据。

- **修复 A（`cvsim/tdm/reference_field.py`）**：`mix_reference_with_signal(..., polarity=-1)` 改用 `mixed.nmode`（即 `m + 1`）作为 `xxpp` 布局 `p` 块偏移，仅反转参与混光的 `i, m, mixed.nmode+i, mixed.nmode+m` 四个输出坐标，未参与模式与全部协方差保持不变。
- **修复 B（`cvsim/fock/observables.py`、`cvsim/lab/fock_backend.py`）**：移除失去唯一调用者的 `_dens_joint_pn`，让 `mean_photon` 直接复用 `pnrd_probs` 按目标轴长度计算 1–4 模纯态与密度矩阵的逐模/总平均光子数；Lab 的 `_fock_mean_photon` 移除 `except IndexError` 回退直接调用内核；Lab 的 `_fock_wigner` 仅在 `fock_partial_trace` 抛 `NotImplementedError`（`m > 2`）时按既有可空约定返回 `None`，保留模式越界校验（HTTP 422）且不吞掉其他异常。
- **Windows 定向复测与静态检查**：A 组 `31 passed, 1 warning in 169.35s`；B 组 `143 passed, 1 warning in 43.21s`（格式化 `tests/test_p88_iter48_gold_gaps.py` 后复测 `6 passed in 1.12s`）；`ruff check .` 0 错、`mypy cvsim/`（129 源文件）0 错、`git diff --check` 0 错。
- **WSL Linux Python 3.12 隔离全量**共 7 批，2743 项通过，87 项跳过，0 项失败。综合覆盖率为 **90.20%**（44381 / 49202）。达到 90% 至少需要覆盖 44282 项，实际多覆盖 99 项。合并与报告命令均成功。

## 2. 实际改动范围

| 类型 | 文件 | 改动摘要 |
| --- | --- | --- |
| 生产 | `cvsim/tdm/reference_field.py` | L2358、L2360 将 `m + ix`、`m + ilo` 改为 `mixed.nmode + ix`、`mixed.nmode + ilo`（+2/-2） |
| 生产 | `cvsim/fock/observables.py` | 删除 `_dens_joint_pn`，重写 `mean_photon` 复用 `pnrd_probs` 支持 `nmode ≤ 4` 纯态与密度矩阵（+10/-44） |
| 生产 | `cvsim/lab/fock_backend.py` | `_fock_mean_photon` 直接调用 `fock_mean_photon`；`_fock_wigner` 单独捕获 `fock_partial_trace` 的 `NotImplementedError` 返回 `None`（+6/-5） |
| 测试 | `tests/test_tdm_p88_ref_gaps.py` | 移除过时缺陷注释；新增 `test_mix_reference_negative_polarity_xxpp_and_uninvolved_modes`（1 模独立公式、2 模非真空协方差/非首模式/未参与模式/`meta`/`request_reference_use`） |
| 测试 | `tests/test_p88_iter48_gold_gaps.py` | 移除过时缺陷注释；覆盖 3/4 模 `FockState` 与 `FockDensity.from_pure`、真实混态、相干叠加态、截断亏损态、负索引与越界 `IndexError` |
| 测试 | `tests/test_lab_fock.py` | 新增 `test_fock_run_three_and_four_mode_meters_and_null_wigner`（3/4 模 `/run` HTTP 200、正确仪表与空图，越界模式仍 422） |

## 3. 修复前后实测数值对照

### A. 负极性混光（`_known_field(power_w=1e-15, phase=0.25)`，1 ns 窗，`T=0.5`，信号 `0.2+0.1j`）

| 情形 | `rbar` 实测值（`xxpp`） |
| --- | --- |
| 正极性（基准，独立公式核对一致） | `[0.19729347522672533, 0.20270652477327475, 0.09930891076455972, 0.10069108923544032]` |
| 负极性修复前（漏翻索引 1、3） | `[-0.19729347522672533, 0.20270652477327475, -0.09930891076455972, 0.10069108923544032]` |
| 负极性修复后（与 `-plus` 逐位一致） | `[-0.19729347522672533, -0.20270652477327475, -0.09930891076455972, -0.10069108923544032]` |

2 模信号（`0.2+0.1j`、`0.4+0.5j`，非真空协方差含交叉项）：`signal_mode_index=0` 符号为 `[-, +, -, -, +, -]`，`signal_mode_index=1` 符号为 `[+, -, -, +, -, -]`，未参与信号模式、全部协方差与输入态均保持不变，`meta["polarity"] == -1` 且 `meta["mean"]` 与输出一致。

### B. Fock 三、四模平均光子数与 Lab `/run`（cutoff=3）

| 输入 | 路径 | 修复前实测 | 修复后实测 |
| --- | --- | --- | --- |
| `[1, 0, 2]` 纯态 | 内核 `mean_photon(st, 2)` | `IndexError: mode 2 out of range for nmode=2` | `2.0`，另调用 `mean_photon(st)` 得总值 `3.0` |
| `[1, 0, 2]` 纯态 | Lab `_fock_mean_photon` | `[0.0, 2.0, 2.0]`（静默错算） | `[1.0, 0.0, 2.0]` |
| `[1, 0, 2]` 密度矩阵 | 内核 / Lab | `ValueError: cannot reshape array of size 27 into shape (3,3)` | `[1.0, 0.0, 2.0]`，总值 `3.0` |
| `[1, 0, 2, 1]` 纯态 | Lab `_fock_mean_photon` | `[2.0, 1.0, 2.0, 1.0]`（静默错算） | `[1.0, 0.0, 2.0, 1.0]`，总值 `4.0` |
| `[1, 0, 2, 1]` 密度矩阵 | 内核 / Lab | `ValueError: cannot reshape array of size 81 into shape (3,3)` | `[1.0, 0.0, 2.0, 1.0]`，总值 `4.0` |
| 混态，数态 `[1,0,2]` 和 `[0,2,0]` 的概率分别为 1/4、3/4 | 内核 / Lab | 抛 `ValueError` | `[0.25, 1.5, 0.5]`，总值 `2.25` |
| 相干叠加 `(\|1,0,2⟩+i\|0,2,1⟩)/√2` | 纯态 / 密度矩阵 | 抛错或错算 | `[0.5, 1.0, 1.5]`，总值 `3.0` |
| 截断亏损 `0.6\|1,0,2⟩` | 纯态 / 密度矩阵 | 抛错或错算 | `[0.36, 0.0, 0.72]`，总值 `1.08`（未归一化） |
| `/run` 3 模 `[1,0,2]` / 4 模 `[1,0,2,1]` | FastAPI `POST /run` | `NotImplementedError: partial_trace: nmode=3 not supported` | HTTP 200，仪表正确、`dist.probs` 正确、`wigner=None`、`joint=None`；越界 `wigner_mode=3` 仍返回 422 |

## 4. WSL Linux Python 3.12 隔离全量验收（7 批，全部 `rc=0`）

- **环境**：WSL Ubuntu `~/cvsim-p89/src`（`git archive HEAD` + 6 个修改文件），`uv sync --frozen --python 3.12 --extra dev`（CPython 3.12.3，44 个锁定包，无 JAX / GBS，`PATH` 前置 `~/.local/bin` 含 `node`、`uv`，单线程 BLAS）。
- 依据[分批说明](../agents/batched-pytest.md)运行 `pytest tests/ --collect-only -q` 统计用例数，按 `tests/test_*.py` 字典序切分（每批上限 420 条），串行运行 `coverage run --branch --source=cvsim -p -m pytest -q --tb=short <本批文件>`，最后合并并生成 JSON 与报表。

| 批次 | 文件数 | 收集 | 结果 | 耗时 | 退出码 |
| --- | ---: | ---: | --- | ---: | ---: |
| batch 1/7 | 24 | 405 | `354 passed, 51 skipped, 5 warnings` | 97.07s | 0 |
| batch 2/7 | 32 | 419 | `392 passed, 27 skipped, 1 warning` | 97.24s | 0 |
| batch 3/7 | 32 | 413 | `413 passed` | 68.93s | 0 |
| batch 4/7 | 25 | 399 | `399 passed, 1 warning` | 504.86s | 0 |
| batch 5/7 | 62 | 415 | `415 passed, 1 skipped, 1 warning` | 669.56s | 0 |
| batch 6/7 | 42 | 413 | `413 passed, 1 warning` | 109.77s | 0 |
| batch 7/7 | 64 | 365 | `357 passed, 8 skipped, 1 warning` | 277.31s | 0 |
| **合计** | **281** | **2829** | **`2743 passed, 87 skipped, 0 failed, 0 errors`** | **1824.74s** | **0** |

> 注：batch 5 中 `tests/test_optim.py` 因缺少可选 `jax` 触发模块级 `importorskip`，计为 `1 skipped`（`--collect-only` 不计该条），因此合计 `2743 + 87 = 2830`。跳过数与 P8.8 基线 `87` 完全一致，零新增跳过。

### 覆盖率汇总

| 指标 | P8.8 基线 (`f5c4b3e`) | P8.9 (`~/cvsim-p89/runs/final`) | 变化 |
| --- | ---: | ---: | ---: |
| 语句已覆盖 / 总数 | 31837 / 34424 (`92.48%`) | **31815 / 34396** (`92.50%`) | 分母 -28（删 `_dens_joint_pn` 与重复分支） |
| 分支已覆盖 / 总数 | 12581 / 14822 (`84.88%`) | **12566 / 14806** (`84.87%`) | 分母 -16 |
| 部分覆盖分支 (`BrPart`) | 2011 | **2010** | -1 |
| 排除行 (`excluded_lines`) | 39 | **39** | 0 |
| 综合分子 / 分母 | 44418 / 49246 | **44381 / 49202** | 分母 -44 |
| **综合覆盖率（精确）** | `90.196158%` (`90.20%`) | **`90.201618%` (`90.20%`)** | **增加 0.0055 个百分点** |
| 相对 90.00% 门槛余量 | +96 | **+99** | +3 |

受改动模块覆盖率：`cvsim/tdm/reference_field.py` `1522 / 1681`（`90.54%`）、`cvsim/fock/observables.py` `393 / 399`（`98.50%`）、`cvsim/lab/fock_backend.py` `129 / 145`（`88.97%`）。

## 5. 执行命令清单

```text
uv run --no-sync python -m pytest -q --tb=short tests/test_tdm_p88_ref_gaps.py tests/test_lab_reference_interference.py tests/test_tdm_reference_field.py tests/test_tdm_receiver.py tests/test_lab_p83_four_way_feedback.py
uv run --no-sync python -m pytest -q --tb=short tests/test_fock_full.py tests/test_fock_measure_f2.py tests/test_fock_bridge_f5.py tests/test_p88_iter48_gold_gaps.py tests/test_lab_fock.py tests/test_lab_golden.py
uv run --no-sync ruff check .
uv run --no-sync mypy cvsim/
git diff --check
git status --short --branch
gh run list --limit 3
```

## 6. 兼容边界、未验证项与遗留问题

1. **未扩展能力边界**：按计划保持 `partial_trace`、`loss` 通道、`log_negativity` 稠密 `m ≤ 2` 限制，未扩展稀疏态能力；3/4 模 `/run` 中 `wigner` 与 `joint` 按可空约定返回 `None`。未改动 `completed` 取消语义或其他极性解析器（如 `reference_field.py` 中 `polarity=0` 的 `or 1` 问题仍按 P8.8 记录留待后续评估）。
2. **远程 CI 未复核**：本次仅做本地工作，未提交、未推送、未触发远程 GitHub Actions；远程起点 `52307530594` 对应 `f5c4b3e`，包含 P8.9 修复的新提交需在推送后由远程 CI 矩阵（含单进程覆盖率）复核。
3. **可选依赖与平台说明**：`cvsim/optim.py`（113 项，0%）依赖可选 `jax`，隔离环境中未安装 `jax` / `gbs`；Windows 本机执行了定向相邻测试与全仓静态检查，全量 7 批回归在 WSL Linux Python 3.12 隔离环境中完成。

## 7. 独立复核

Windows 复跑本次修改的三个测试文件，36 项全部通过。唯一警告是 Starlette 测试客户端对 `httpx` 的弃用提示。Ruff、mypy 和 `git diff --check` 均通过。

单模纯态的 `mean_photon` 现在沿用 `pnrd_probs` 的模式检查。旧实现会忽略越界模式索引，现与密度矩阵一致，抛出 `IndexError`。合法输入不受影响。

在 Windows 上另取 1 至 4 路相干信号，逐一选择混光模式，组合两种极性和 0、0.17、0.68、1 四个透射率。80 组均值与独立复振幅公式的最大绝对误差为 `4.44e-16`。

固定随机种子 89，测试 1 至 4 模、截断 2 或 3、总概率 1 或 0.73 的 32 个纯态及混态。按数态占据数枚举加权，与内核总值、内核和 Lab 的逐模值对照，最大绝对误差为 `8.88e-16`。另用 `[2,0,1]` 和 `[2,1,0,2]` 请求 `/run`，均返回 HTTP 200，逐模结果与输入一致，总值为 3 和 5。

独立运行混光、平均光子数、多模接口及双模 HOM 四项回归，全部通过。该次定向采集仅用于核对统计范围，确认 34396 条语句和 14806 个分支出口，综合覆盖率取第 4 节的 Linux 全量结果。

旧模块说明存在差异。`state.py` 和 `density.py` 的文件头只描述一、二模，实际构造器接受一至四模。`observables.py` 文件头仍写单模密度矩阵，当前光子数统计支持一至四模。`analyse.py` 文件头写部分迹支持任意模数，实际 `partial_trace` 仅支持一、二模。这里按函数实现记录能力范围。
