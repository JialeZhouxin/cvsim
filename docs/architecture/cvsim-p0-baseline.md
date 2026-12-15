# CVSim P0 开发记录：固定物理参照与隔离已知差异

对应计划 [`docs/superpowers/plans/2026-12-14-cvsim-p0.md`](../superpowers/plans/2026-12-14-cvsim-p0.md)。
本文只收录可复现的合成输入、命令、版本、结论与相对路径；不复制外部工程资料、绝对路径或无关日志。

**验收项**　V01a（旧入口）、V08a（理想测量）、V06a（星启版局部参照）。

---

## 0. 开工现场（T0）

| 项 | 值 |
|---|---|
| 开工时间 | 2026-12-14 20:08 CST |
| 当前提交 | `8822ed6`（`feat(nightly): 夜间失败推送到 ntfy…`，2026-10-23） |
| 分支 | `master` |
| Python | 3.13.5（`.venv`，`uv run --no-sync`） |
| NumPy | 2.5.1 |
| Node | v24.11.0 |
| 平台 | Windows（MSC v.1943 64 bit） |

### 0.1 工作区已有改动（开工即存在，非本轮引入，全程未动）

```
 M AGENTS.md
 M benchmarks/latest.json
 M cvsim/mbqc/graph.py
 M cvsim/mbqc/pattern.py
 M examples/mbqc_demo.py
 M tests/test_adaptive_basis.py
 M tests/test_mbqc_gadgets.py
 M tests/test_mbqc_graph.py
 M tests/test_mbqc_pattern.py
 M tests/test_mbqc_synthesis.py
 M tutorials/09_mbqc_beginner.ipynb
 M tutorials/README.md
 M tutorials/_build_09.py
?? docs/cvsim-system-architecture.md
?? docs/superpowers/
```

计划明确要求保留 `tests/test_adaptive_basis.py` 的既有改动：本轮只读引用该文件，把新增 Lab
用例放进专属测试（`tests/test_lab_l3.py` / `tests/test_lab_api.py`），不修改它。

### 0.2 远端 CI 基线

`gh run list --repo JialeZhouxin/cvsim --limit 3` 最新三次均为 `failure`，最新一次
`37767054887`（2026-10-08，head `40ef0f8`）。`origin/master` 就停在 `40ef0f8`，本地
`master`(`8822ed6`) 领先 16 个未推送提交，所以远端 CI 从未跑过当前提交。

`gh run view 37767054887 --log-failed` 的失败项：

| 位置 | 失败 | 与本轮的关系 |
|---|---|---|
| Test × 4 个 Python 版本 | `tests/test_lab_golden.py` 6 个基准数值漂移 | 远端旧提交的问题；本地 `8822ed6` 全部通过 |
| Test (gbs extra) | `tests/test_wigner_plane.py::test_plane_matches_legacy_scalar_loop_bitwise`（n=9） | 同上 |
| Type Check | `cvsim/lab/gaussian_backend.py:167: list[int] \| None is not indexable` | 已在后续提交修复；本地 mypy 干净 |

结论：**远端 CI 为红是"本来就红"，且已在本地 16 个未推送提交中修好**。本轮不推送、不提交，
所有放行依据一律以本地在 `8822ed6` 工作区上的复跑为准；不能把远端旧提交的红说成"全量通过"，
也不能把本地绿说成"远端 CI 已绿"。

### 0.3 开工基线命令与结果（全部通过）

```powershell
git status --short
git rev-parse HEAD
gh run list --repo JialeZhouxin/cvsim --limit 3
uv run --no-sync python -m pytest tests/test_lab_golden.py tests/test_lab_schema.py tests/test_lab_backend_symmetry.py tests/test_architecture.py -q
node --test tests/editor.test.mjs tests/schema_merge.test.mjs
```

| 命令 | 结果 |
|---|---|
| 短回归 pytest（4 文件） | `87 passed, 1 warning`（StarletteDeprecationWarning） |
| 短回归 node（2 文件） | `tests 89 / pass 89 / fail 0` |
| `uv run --no-sync python -m pytest tests/ -q` | `1758 passed, 12 skipped`（454.94 s） |
| `uv run --no-sync mypy cvsim/` | `Success: no issues found in 69 source files` |
| `uv run --no-sync ruff check cvsim/ tests/ examples/ scripts/` | `All checks passed!` |
| `node --test tests/*.test.mjs`（PowerShell 展开 12 文件） | 全通过，见 §9.1 |

12 个 skip 均为既有条件跳过：`test_b3_bosonic_homodyne_exact.py`（FockState.gkp0 不可用）、
`test_backend.py` ×3（jax 已安装 / numpy 专有语义）、`test_walrus.py` ×8（未安装 thewalrus）。

**开工结论**：基线是绿的（本地）。因此本轮任何新红都是本轮引入的，必须查清。

### 0.4 开工时的复现结果（架构 §2.4 故障样例）

用一次性脚本 `.scratch-p0-repro.py`（会话内删除）在开工现场复现，逐条与架构文档一致：

| # | 路径 | 输入 | 开工时实际结果 | 架构 2.4 记载 | 一致 |
|---|---|---|---|---|---|
| R1 | Lab `mz → measure_homodyne` | `nmode=2, mz(θ=0.4, φ=0.3) → measure_homodyne(0)` | `/run` 与 `/sample` 均 `IndexError: tuple index out of range` | `IndexError` | ✅ |
| R2 | 自适应零差：核心 | 计划 T3 的完整请求，seed 0 | 首读数 `0.0889046919352223`，次读数 `0.15672525427103945` | 同左 | ✅ |
| R3 | 自适应零差：Lab | 同一请求 | 首读数同上；**第二次角度 φ=0.0**；次读数 `−0.09341224466100138` | 同左 | ✅ |
| R4 | Lab `$ref` 指向未定义来源 | `phi={"$ref":"nope","gain":2}` | **HTTP 200**，角度静默用 0 | 未定义引用错误返回 200 | ✅ |
| R5 | Lab 未绑定 `$param` | `phi={"$param":"x"}` | **HTTP 200**，角度静默用 0 | 不能按默认 0 执行 | ✅ |
| R6 | Gaussian `phase_noise` 热态 | `V=1.5I`，`sigma=0.5` | 对角 `1.278800783071405` | `0.5+e^{−0.25}=1.27880078` | ✅ |
| R7 | 压缩方向 | `squeeze(r=+0.5, phi=0)`，真空 | `V_xx=0.18394`，`V_pp=1.35914` | 正 r 压缩 x | ✅（代码对、提示反） |
| R8 | 两种 MZI | IR `mz` vs 符号 `mach_zehnder` | `GaussianCircuit` 无 `.mz` builder；只能经 IR 构造，见 §3.1 | 两者末级角度不同 | ✅（见 T2） |

R7 的含义：**物理实现是对的**（`S_squeeze` 中 `x→e^{-r}x`），错的是 `ops.js` 的中文提示
（写着 "r<0 压缩 x，r>0 压缩 p"，把方向说反了）。这是文档/提示与代码的冲突，按仓库规则以代码为准。

### 0.5 开工时未复现/无法复现的项

| 项 | 状态 | 原因 |
|---|---|---|
| 浏览器内负角手输被裁成 0 | 复现于 Node 单测层（`clampParam("beamsplitter","theta",-π/4)=0`），未做真实浏览器截图 | T4 用真实隔离页面复核，见 §5 |
| 复位移 `[0,1]` 读回保存为 0 | 复现于 Node 单测层（现有 `tests/editor.test.mjs:798` 正**锁定**了错误行为） | 同上 |
| 分束输入端口交换改变物理相位 | 未单独复现 | 属 P1 端口模型范围，P0 只登记 |

---

## 1. 差异清单（架构 §2.3 / §2.4）

列含义：**现状** = 开工现场可复现的行为；**可信入口** = 当前可安全使用的入口；
**对照** = 本轮建立的回归或负例；**处理选择** = 修复 / 隔离 / 登记；
**解除条件** = 谁在什么证据下可以放开。

### 1.1 §2.3 现状校准（历史文字差异已按代码处理；不改写历史 ADR）

| # | 位置 | 现状（按当前源码校准） | 可信入口 | 对照 | 处理选择 | 解除条件 |
|---|---|---|---|---|---|---|
| D1 | `README.md` 第 65 行、第 67 行、第 75 行 | **复核确认架构 §2.3 判定成立**：README 自己前后不一致——第 3 行（架构层）写"三表示"，第 75 行（Lab 段）写"Fock/Bosonic **双后端**"，而 `cvsim/lab/schema.py` 的 `BACKENDS = ["gaussian", "fock", "bosonic"]` 是三后端；第 67 行又把边界守卫写成 `tests/test_ast_boundaries.py`，该文件在 560 个提交里**从未存在**（真实是 `tests/test_architecture.py`）。两处**已按代码更新 README**；第 65 行 Bosonic 能力表原只列部分能力，**已按 `cvsim/bosonic/__init__.py` 补齐** amplifier / phase_noise（兼容模型）/ heterodyne / pnr 及已导出的门与态 | 三表示均可用（`tests/test_lab_golden.py` 9 份基准） | `test_lab_golden.py`（9 份）+ `tests/test_architecture.py` + 新增 `tests/test_doc_references.py` | 已更新（见 §10.2、§11） | — |
| D2 | `CONTEXT.md` 术语表 | **复核确认**：`circuit_v0` 词条仍写 Lab `load` 经翻译函数兼容旧文件（旧现状；ADR-0011 已退役 v0，`load_circuit` 只接受 `circuit_v1`）；第 80 行仍写"`edges` 字段后端忽略"；第 92 行"homodyne（零差测量）…v0 不删模"与现状相反。现状：v1 拒绝未知顶层字段（含 `edges`），且零差**也**删模 | `circuit_v1` only；删模语义以代码为准 | 新增 `test_p0_rejects_retired_or_unknown_fields`（T1）；删模已有 `tests/test_lab_api.py::test_sample_endpoint_homodyne_removes_mode_wigner_ok`、`tests/test_gaussian_circuit.py::test_measurement_removes_mode` | 已更新（见 §10.2、§11） | — |
| D3 | `cvsim/lab/gaussian_backend.py` 测量注释 | 旧注释称外差不删模；`heterodyne_condition` 自身已移除被测模 | 以函数实现为准 | T3 同步更正注释 | 修复（注释） | — |
| D4 | `docs/adr/0001-cvsim-module-boundaries.md` | **复核确认架构 §2.3 判定成立**：ADR-0001 只列 `cvsim.conventions`、`cvsim.symplectic` 两个可依赖根模块；`tests/test_architecture.py:20` 的 `ALLOWED_ROOT_IMPORTS` 是三个，第三项 `cvsim.circuit_common` 注明"ADR-0004: 共享 DSL 核"。属 ADR 正常演进（后一份 ADR 扩展前一份），不是错误 | `tests/test_architecture.py` 为准 | 该测试本身 + ADR-0004 | **不改 ADR**（ADR 是不可变历史记录） | — |
| D5 | `cvsim/gaussian/channels.py::phase_noise` | 注释与实现不符：实现是 `X=e^{−σ²/2}I, Y=(1−e^{−σ²})I/2`，即给定透射率的**真空损耗**，不是随机相位旋转平均（Bosonic 同名通道同义；Fock 的 `phase_noise` 是独立真实相位扩散，不在此列） | 只当"兼容用的损耗型压噪" | T5 反例测试 | 已隔离 + 改注释 + 按后端区分提示（见 §10.2） | P4：以"旋转对称热态方差 1.5 保持不变"等证据另立工程相位扩散模型 |

### 1.2 §2.4 复用前必须排除的差异（P0 故障样例）

| # | 路径 | 现状（复现见 §0.4） | 可信入口 | 对照 | 处理选择 | 解除条件 |
|---|---|---|---|---|---|---|
| P1 | 自适应零差（V08a） | Lab 的 `on_break` 只取固定参数，`$ref` 角度缺失时用 0，导致次读数与核心不同 | **Gaussian 核心 `GaussianCircuit.from_ir(...).run()/compile()`** 与 Lab `/sample` 在 T3 修复后一致 | `test_adaptive_phi_sample_matches_core`、`test_adaptive_phi_run_uses_nonzero_mean` | 修复（T3） | 已解除（T3） |
| P2 | MZI 模型 | IR `mz` 两级角度均为 θ；`S_mach_zehnder` 末级固定 π/4 | 各自按自身定义使用，**不互相替代** | `test_mzi_definitions_match_their_own_expansions` | 保留两种定义（T2） | 永久保留；仅 `theta=π/4` 时二者等价 |
| P3 | MZI 后测量（V01a） | Lab 以"展开后操作计数"索引原 IR 节点 → `mz` 后接测量抛 `IndexError`（500） | 修复后 `/run`、`/sample` 均 200 | `test_mz_then_break_keeps_source_node`、`test_expanded_source_indices` | 修复（T2） | 已解除（T2） |
| P4 | 分束角与复位移（V01b 前置） | `ops.js` 把 `beamsplitter.theta` 夹到 `[0, 2π]`，`−π/4` → 0；`editor.js` 把 `alpha=[0,1]` 读成 0 并保存为标量 | 导入 `circuit_v1` JSON 直接 `/run`（不经编辑器）可保留原值 | T4 的 4 组往返用例 | 无损保护（T4）；完整复数编辑器留给 P3A | P3A 交付参数往返（V01b） |
| P5 | 压缩方向提示 | 实现 `x→e^{−r}x`（正 r 压 x）；`ops.js` 提示写反 | Gaussian 物理以 `S_squeeze` 为准 | T5 方差验收 + 前端提示断言 | 改提示（T5） | 已解除（T5） |
| P6 | Lab 非法测量引用 | 未定义 `$ref`、未绑定 `$param`、复数角度全部静默按 0 执行，返回 200 | 修复后三个端点均 422 | `test_invalid_homodyne_reference_returns_422` | 修复（T3） | 已解除（T3） |

---

## 2. T1　三表示接口与非法输入（V01a）

**目标**　先确认三表示（Gaussian/Fock/Bosonic）的公开入口与 9 份接口响应基准不变，
再用真实端点补上"退役/未知字段"和"测量次序"的契约测试。

### 2.1 基线

```powershell
uv run --no-sync python -m pytest tests/test_lab_golden.py tests/test_lab_ir.py `
  tests/test_lab_api.py tests/test_lab_schema.py tests/test_ir.py tests/test_ir_schema.py `
  tests/test_ir_parity.py tests/test_lab_l4.py tests/test_b6_bosonic_gui.py -q
```

开工 `242 passed`；补测试后 **`272 passed, 1 warning`（22.91 s）**。
9 份接口响应基准（`tests/golden/responses/*.json`）逐项通过，未重录、未放宽容差。

### 2.2 新增契约测试（`tests/test_lab_api.py`）

| 用例 | 断言 | 原有覆盖 |
|---|---|---|
| `test_p0_rejects_retired_or_unknown_fields[4 情形 × /run,/sample]` | `circuit_v0`、顶层 `edges`、`modes` 越界、引用已移除模式 → 422，detail 必须点出原因，且响应里不得同时带 `V/nmode/meters` | 只有 `tests/test_ir.py::test_unknown_top_level_field_rejected`（核心层）与 `test_rejects_v0_schema`，端点层缺 |
| `test_p0_legal_ui_extension_still_accepted_unchanged` | 合法 `ui.staff/position` → 200 且响应与基线逐键相同 | 无 |
| `test_p0_measurement_order_and_original_logical_modes` | 3 模测 2 号再测 0 号：`measured[].mode == [2, 0]`、`nmode == 1`、剩余协方差 2×2 且等于 `½e^{−0.6}` | 只测过单次测量 |
| `test_p0_repeated_seed_reproduces_every_measured_field` | 同种子 `/sample` 逐字节一致，换种子必须变化 | 只比 `measured`，未比 `V`/`seed` |

### 2.3 反向检查（先证明断言会红，再还原）

临时把 `edges` 的期望 token 改成 `edgesX`、把测量次序期望改成 `[0, 2]`，
运行后得到：

```
FAILED ... [top_level_edges-/run]   detail "unknown top-level field 'edges'" does not name 'edgesX'
FAILED ... [top_level_edges-/sample]
FAILED ... test_p0_measurement_order_and_original_logical_modes
       assert [2, 0] == [0, 2]   (At index 0 diff: 2 != 0)
3 failed, 22 deselected
```

还原后 `272 passed`。

**结论**　V01a 的"旧入口"部分通过：三表示入口、9 份基准、非法输入、测量次序与
种子可复现均有端点级契约测试。**没有发现被静默接受的退役字段** —— 四类非法输入
在开工时就已经 422（说明 `validate_ir` 的字段关是有效的），本任务是补契约而不是
改行为。

## 3. T2　两种 MZI 与展开后索引（V01a）

### 3.1 复现（开工即存在）

| 输入 | 开工结果 |
|---|---|
| `mz → measure_homodyne`（`/run` 与 `/sample`） | `IndexError: tuple index out of range`（HTTP 500 级） |
| `mz → mz → loss → measure_heterodyne` | 同上 |
| 先测 0 号模，再在逻辑 1、2 上 `mz` 后测量 | 同上 |
| 源节点不带 `id` | 同上 |
| `mz` 后接缺 `T` 的 `loss` | 同上（本该 422 指向该 `loss`） |

根因：`_expand_mz` 把一个 `circuit_v1` 节点展开成 3 个 builder op，而
`run_breaks` 回传的 `ir_idx` 数的是**展开后**的操作数；Lab 却用它直接索引
`core.ops`（源节点），于是越过表尾。

### 3.2 修复

* `cvsim/gaussian/ir.py` 新增 `from_ir_with_sources(data) -> (circuit, sources)`，
  用 `len(circuit)` 的差值记录"每个 builder op 来自第几个源节点"，不写死任何
  每-op 偏移；`from_ir` 改为它的第一个返回值（单一构建路径）。
* `cvsim/lab/gaussian_backend.py` 的 `on_break` 改为
  `node = ir_nodes[source_indices[ir_idx]]`，不再捕获 `IndexError` 冒充用户错误。

### 3.3 两种 MZI 定义保持独立

`mz`（IR 展开）＝ BS(θ) → phase(φ) → BS(θ)；`mach_zehnder`（`S_mach_zehnder`）
＝ BS(θ) → phase(φ) → **BS(π/4)**。用两个非零相干输入逐件手写对照（`test_ir.py`）：

| θ | `max|V_mz − V_mach| + max|r_mz − r_mach|` | 说明 |
|---|---|---|
| π/4 | `5.551e-17` | 平衡时两种定义必须重合（等价性自检） |
| 0.6 | `1.738e-01` | 不平衡时必须可区分（防止有人把两者"统一"掉） |

再加 TMSV 交叉块参数化用例（θ=π/4 一致、θ=0.3 有差异），确认相关输入下同样成立。

### 3.4 证据

开工：5 个新 Lab 用例全部 `IndexError` 失败 → 修复后 **`92 passed`**
（`tests/test_ir.py tests/test_lab_l4.py`）；T2 命令集 **`162 passed, 1 warning`**。
`tests/test_ir.py` 新增 `test_expanded_source_indices`（`[mz, loss, mz, measure]`
→ `(0,0,0,1,2,2,2,3)`）与 `test_expanded_source_indices_track_every_node`。

**结论**　V01a 的"MZI 后测量 / 原节点映射"通过；两种 MZI 按架构 §2.4 保留各自定义。

## 4. T3　Lab 自适应测量角（V01a / V08a）

### 4.1 复现（开工即存在，seed=0）

| 入口 | 首读数 | 第二次角度 | 次读数 |
|---|---|---|---|
| Gaussian 核心 `from_ir(...).run()` | `0.0889046919352223` | `0.1778093838704446` | `0.15672525427103945` |
| Lab `/sample`（同种子） | `0.0889046919352223` | **`0.0`** | `−0.09341224466100138` |

非法引用的三态同样被静默吞掉：未定义 `$ref`、未绑定 `$param`、复数角度都返回
**HTTP 200** 并静默按 0 执行。

### 4.2 修复设计

`cvsim/lab/gaussian_backend.py` 新增 `_effective_measure_params(op, run_results, where)`：

1. 复制本次调用的固定参数（**不原地污染**已编译参数）；
2. `$param` 符号参数在 Lab 无法绑定 → 直接拒绝（不再按默认 0 执行）；
3. 复用核心的 `resolve_refs` 解析 `$ref`（来源未测量/来自未来 → 拒绝）；
4. 零差角度用核心的 `real_phi` 转实数并检查有限性；
5. 同一个解析后的角度用于抽样、条件化和 `measured` 回传，三者不可能不一致。

`run_circuit` / `sample_circuit` / `_apply_measure` 的调用约定未变；`run_results`
仍存原生 `float`/`complex`，JSON 侧仍输出 `[re, im]`。

### 4.3 证据

开工 4 个新用例失败（角度变成 0）→ 修复后 `tests/test_lab_l3.py` **`18 passed`**；
T3 命令集 **`133 passed, 1 warning`**。覆盖：

| 用例 | 断言 |
|---|---|
| `test_adaptive_phi_sample_matches_core` | 首读数、`phi=2×首读数`、次读数与核心**逐位相同**，并锁定计划给出的三个参考值 |
| `test_adaptive_phi_run_uses_nonzero_mean` | `/run`：首读数恰为 1.0、角度 2.0、次读数 `√2·sin 2`；换种子结果不变 |
| `test_adaptive_phi_zero_first_readout_is_legal` | 首读数恰为 0 是合法值（角度 0），不是错误 —— 防"角度为 0 就报错"的过度修复 |
| `test_adaptive_phi_conditions_the_remaining_mode` | 3 模、1/2 号 TMSV 关联：剩余模的**均值与协方差**与核心一致（不只是改显示角度） |
| `test_adaptive_phi_after_mz_matches_core` | `mz` + 两次自适应测量，与 T2 的节点映射联调 |
| `test_invalid_homodyne_reference_returns_422[4 情形 /run,/sample]` | 未定义/未来引用、复数角度、未绑定 `$param` → 422 且点出原因；响应里没有 `measured`/`V` |

**结论**　V01a 与 V08a 的"自适应角度"部分通过：Lab 与核心同参数语义，非法引用被拒。

## 5. T4　旧编辑器物理参数保护（V01a）

### 5.1 复现

| 项 | 开工行为 |
|---|---|
| 分束角 | `beamsplitter.theta` 区间是 `[0, 2π]`，手输 `−π/4` 被夹成 **0**（分束器变恒等、端口静默互换） |
| 复位移 | `stateFromV1` 把 `alpha=[0.3,−0.4]` 读成 `0.3`，保存时写回标量（虚部丢失）；旧用例"UI takes real part"（原 `tests/editor.test.mjs` 第 798 行）**正锁定**这个错误，本轮已删除 |
| 自适应角 | `phi` 是 optional 参数，`{$ref,gain}` 不是数字 → 回落默认 0 |
| 卡片显示 | 数组也是对象 → 显示成 `$ref → ?` |
| 压缩提示 | 提示写"r<0 压缩 x，r>0 压缩 p"，与 `S_squeeze`（`x→e^{−r}x`，正 r 压 x）相反 |

### 5.2 修复（最小无损保护，不做完整复数编辑器）

* `ops.js`：`beamsplitter.theta` 区间改 `[−2π, 2π]`（`def`/`sweep` 不变）；
  新增 `isRefObject` / `isComplexArray` / `isReadOnlyParamValue`；`updateParam`
  拒绝把只读值（复数对/引用对象）改写成标量；改写压缩、相位噪声提示。
* `editor.js`：`alpha` 数组原样保留（长度/分量不合法时冻结图形并报错）；`phi`
  的 `$ref` **先于**默认值识别并逐项保留 `$ref`/`gain`；非法引用对象报错。
* `staff.js`：数组判断放在对象判断之前，显示 `0.3 + -0.4i（JSON 编辑）`。
* 未改 `toV1Json` 的序列化形状，也未新增字段 —— 复杂位移仍按 `[re, im]` 原样进出。

### 5.3 证据（编程接口）

开工 7 个新用例全红 → 修复后 `node --test tests/editor.test.mjs tests/schema_merge.test.mjs`
**`95 passed / 0 failed`**；12 个叶子测试文件 **`213 passed`**（T4 阶段记录；最终见 §9.1：子集 98、12 文件 216）。
`pytest tests/test_lab_ui.py tests/test_lab_ir.py tests/test_lab_schema.py
tests/test_frontend_leaf_suite.py` **`77 passed`**。

**唯一需要改的既有断言**（`tests/test_lab_ui.py::test_default_scene_to_v1_byte_frozen`）：

| | 值 |
|---|---|
| 旧断言 | `"alpha":1`（导入时把 `[1,0]` 归一化成实部标量） |
| 新断言 | `"alpha":[1,0]`（形状原样保留） |
| 物理依据 | `1` 与 `[1,0]` 是同一个相干位移（Im α = 0），`/run` 的 `V`、`rbar` 逐位相同；新增 `test_default_scene_complex_alpha_encodings_agree` 把这条钉死 |

### 5.4 证据（真实浏览器，隔离页面 + headless Edge/CDP）

一次性探针（跑完即删）10 项全过：

```
PASS  browser: theta input accepts −π/4 verbatim — -0.7853981633974483
PASS  browser: saved circuit keeps negative theta — -0.7853981633974483
PASS  browser: circuit with negative theta still runs — 200:ok
PASS  browser: complex alpha shows both components — 0.3 + -0.4i（JSON 编辑）
PASS  browser: complex alpha survives the round trip — [0.3,-0.4]
PASS  browser: adaptive scene renders three gates — 3
PASS  browser: adaptive phi shows $ref → first · gain 2 — $ref → first · gain 2（JSON 编辑）
PASS  browser: adaptive phi survives save/reload — {"$ref":"first","gain":2}|second|[0,1]
PASS  browser: re-sampled adaptive angle is 2 × first readout — first=0.0889046919352223 phi2=0.1778093838704446
PASS  browser: re-sampled readouts match the P0 reference — 0.0889046919352223 / 0.15672525427103945

10/10 checks passed
```

### 5.5 仍不可用的编辑能力（明确列入未覆盖项）

* 无法在 UI 里**创建**复数位移（只能原样保留既有 JSON 值）；
* 无法在 UI 里编辑 `$ref` 的 `gain`，也无法把普通角度改成引用（只能保留/删除）；
* 非测量类数值参数上的 `$ref`（如 `squeeze.r`）会被显式拒绝，不落默认值。

这些都属于 P3A/V01b 的完整参数往返范围，P0 只承诺"不损坏"。

**结论**　V01a 的"编辑器参数保护"通过；物理参数不再被静默改写。

## 6. T5　旧相位通道隔离（V01a）

本节隔离的是 **Gaussian/Bosonic 的旧同名 `phase_noise` 通道**；Fock 的
`phase_noise` 是独立的真实随机相位扩散，P0 未改其行为，也不在此隔离范围内。

### 6.1 反例（`test_legacy_phase_noise_thermal_counterexample`）

取热态 `V = 1.5·I`、`σ = 0.5`：

| 模型 | 结果 |
|---|---|
| 理想随机相位旋转平均 `E_φ[R_φ V R_φᵀ]` | `1.5`（旋转对称态不变；用例里用 `S_phase` 转一次再比） |
| Gaussian/Bosonic 现有 `phase_noise` | `0.5 + e^{−0.25} = 1.278800783071405` |
| 判别 | 两者相差 `> 0.2`，且这两个表示的实现与 `loss(T = e^{−σ²})` **逐位相同** |

结论：Gaussian/Bosonic 现有 `phase_noise` 是“给定透过率的真空损耗”，不是相位扩散。
Fock 的 `phase_noise` 则是真实随机相位扩散：`ρ′ₙₘ = ρₙₘ·e^{−σ²(n−m)²/2}`，
对角不变（`cvsim/fock/channels.py:84-88`），P0 未改变其行为；不得再把 Fock 与
Gaussian/Bosonic 的同名通道说成同源同义。

### 6.2 隔离方式（不是修复数值）

* 保留函数名、IR op、参数与**全部旧数值**：旧电路复现不变（`sigma=0` 恒等、
  大 σ 趋真空等既有断言继续成立）。
* `cvsim/gaussian/channels.py`、`cvsim/gaussian/circuit.py`、
  `cvsim/bosonic/channels.py` 的文档字符串改为明确写出 `X`/`Y` 与
  `T = e^{−σ²}` 的等价关系，并声明"不是旋转平均、Gaussian/Bosonic 工程相位扩散未放行"。
* `ops.js` 的 `phase_noise` 提示按后端区分（`tipFor(op, backend)`）：Gaussian/Bosonic
  提示兼容损耗，Fock 提示真实随机相位扩散，避免用户把两者混用。
* T7 参照输入侧加负例：向合法基线场景注入 `phase_noise` 字段 → 明确拒绝
  （`tests/test_p0_xingqi_reference.py::test_reference_rejects_unknown_scenario_and_extra_channel`），
  防止把未建模通道悄悄塞进验收参照。

### 6.3 解除条件（Gaussian/Bosonic 工程相位扩散）

以"旋转对称热态方差保持不变"为一组必要证据（外加相位扫描下的反压缩/压缩行为），
另立工程相位扩散模型（P4），并单独验收；在此之前不得把它当作相位噪声参考。

### 6.4 证据

`tests/test_gaussian_channels.py tests/test_adversarial_channel.py
tests/test_b1_bosonic_channels.py tests/test_b5_bosonic_circuit.py` → **`126 passed`**。

**结论**　V01a 的"相位通道边界"= **诚实隔离**：Gaussian/Bosonic 旧同名通道的数值
兼容保留、工程用途明确未放行；Fock 的 `phase_noise` 保持真实随机相位扩散，P0 未改。
按计划口径，这是"隔离"而不是"通过"。

## 7. T6　理想/含噪/无条件方差解析对照（V08a）

### 7.1 独立公式

对 r = 0.6 双模压缩真空（约定：`x→e^{−r}x`，ħ=1，xxpp），真空输入给出

* `v = Var(x_A) = Var(x_B) = cosh(1.2)/2 = 0.9053277836621874`
* `c = Cov(x_A, x_B) = +sinh(1.2)/2 = 0.7547306777…`（**符号为正**，用例断言 `> 0`）

在**被探测模**上加真空损耗（功率透过率 η）：`s = ηv + (1−η)/2`、`d = √η·c`；
对读数 y 条件化：`x̄_{B|y} = d·y/s`、`V_{B|y} = v − d²/s`，
因此 `V_{B|y} + d²/s = v`（全方差关系）。

### 7.2 数值（与用例逐位一致）

| η | `V_{B|y}` | 与计划参考值 |
|---|---|---|
| 1.0 | `0.2761430771391024` | 一致 |
| 0.5 | `0.5000000000000000` | 一致 |
| 1e−9 | `0.9053277825229504` | 一致 |
| 0 | `0.9053277836621874`（= v） | 一致（低效率极限回到边缘方差，不是"理想条件方差"） |

### 7.3 用例

| 用例 | 内容 |
|---|---|
| `test_tmsv_independent_moments_matches_state` | 先证明推导出来的 `v`/`c` 就是状态实际矩，并核对损耗后的 `s`/`d` |
| `test_tmsv_conditional_moments_by_efficiency` | η ∈ {1, 0.5, 1e−9, 0} × y ∈ {0, ±0.4}：均值方向、方差与 y 无关、参考值 |
| `test_tmsv_law_of_total_variance` | 用 y = ±√s 半权两点**确定性积分**，不靠采样：`V_{B|y} + Var(E[B|y]) = v` |
| `test_tmsv_input_reference_plane_agrees_with_loss_model` | 用输入参考面 `R = (1−η)/(2η)`（读数除以 √η）再算一遍，与损耗模型逐位一致 —— 两种实现只能取一种，避免重复计噪声 |

### 7.4 容差与证据

容差 `abs=1e-14, rtol=0`（矩阵元素直接来自解析式，没有求和规模问题）；
参考值另用 `abs=1e-12` 兜一次舍入。
`tests/test_g1_homodyne_condition.py tests/test_homodyne_sample.py tests/test_lab_l3.py`
→ **`39 passed`**。

**结论**　V08a 的解析对照通过：条件均值、条件方差与全方差关系均可独立复算。

## 8. T7　星启版 20 模局部参照（V06a）

### 8.1 算例（测试侧，不依赖外部目录）

参照数据：`tests/fixtures/p0/xingqi_reference.json`（`format =
cvsim_p0_xingqi_reference_v1`）。含推导来源、ħ=1/xxpp/真空 0.5、"上出取差、下出
取和"（θ=−π/4、φ=0）、压缩轴（正 r 压 x，源 1、3 用 −r₀）、14 段损耗表、五处取光、
0.95 效率、读出次序、权重项表与五个场景期望值。

局部窗口：`k = 0` 为预热后的原点，长臂用实际 `d` 槽，读出固定 `128`；
源槽 = {−d, −1, 0, 1, 128} × 4 路 = 20 模。每槽做源、BS1–BS3 与对应段损耗，
再只接出所需的两个 BS4 与两个 BS5 事件。

读出次序固定为 `A_0, B_0, C_0, D_0, A_1, B_1, C_128, D_128`；零化子按
`δ(p,1) = R_p+S_p+L_p`、`δ(x,1) = R_x−S_x−L_x`、`δ(p,2) = Z_p+S_p−L_p`、
`δ(x,2) = Z_x−S_x+L_x`，每条六个非零系数，真空基准 `wᵀ(½I)w = 2`。

### 8.2 两条独立路线

* `_independent_covariance(case_id)`：纯 NumPy 系数传播（分束器重组 + 每段损耗
  `√T` 缩放并新开一个独立真空坐标 → `L diag(v) Lᵀ`）。**不调用** cvsim 的
  线路构造函数；`test_independent_model_uses_no_cvsim_physics` 用 AST 守住这一点。
* `_circuit_covariance(case_id)`：用 `GaussianCircuit.squeeze/loss/beamsplitter`
  真正搭出 20 模线路。

权重也做两套：夹具里的显式项表 vs `R/Z/S/L` 直接构成（`test_nullifier_weights_two_constructions_agree`），
逐位一致且每条恰 6 个非零系数。

### 8.3 五个场景（dB，顺序固定）

| 场景 | δ(p,1) | δ(x,1) | δ(p,2) | δ(x,2) | A 端 x 方差 | B 端 x 方差 |
|---|---|---|---|---|---|---|
| `vacuum` | 0.0 | 0.0 | 0.0 | 0.0 | 0.5 | 0.5 |
| `lossless` | 10.0 | 10.0 | 10.0 | 10.0 | 2.525 | 2.525 |
| `baseline` | 4.869825496966714 | 4.869825496966715 | 4.869838577078534 | 4.869838577078539 | 2.078923249158376 | 2.094872683473118 |
| `delay_127` | −3.336836617282945 | −3.349940484704073 | −3.349938513941513 | −3.336834640565066 | 2.078923249158376 | 2.094872683473118 |
| `tap_a_to_b` | 4.869825496966713 | 4.869825496966715 | 4.869838577078534 | 4.869838577078538 | 2.094872683473118 | 2.078923249158376 |

与计划表逐条比较：`vacuum` 与 `lossless` 是解析端点；`baseline`、`delay_127`
的偏差 ≤ `1.5e-14 dB`；端口方差偏差 ≤ `2e-15`（均为求和顺序差异，远小于
`1e-10` 的验收容差）。

### 8.4 关键判别

* **延时**：`delay_127` 的四条值与基线相差 > 1 dB，而 A、B 端口方差与基线**逐位相同**
  （读出槽没被挪动）。`test_wrong_delay_keeps_readout_fixed` 同时钉住这两点。
* **取光错接**：把末级 A 端额外的 `a = 0.04365 dB` 移给 B 后，四条零化子与基线
  最大差约 `1.8e-15 dB`（`<2e-15 dB`，与夹具 note 及测试一致），但 A、B 端口方差
  **精确互换**（`2.094872683473118 / 2.078923249158376`），各自与原端相差 > 0.01。
  C、D 不受影响 —— 只有逐端口检查能查出这次接线错误。验收只按"只移动 A"这一
  口径；若同时移动 D 会破坏对称性并漂移 `1.6e-2 / 3.1e-2 dB`，那是误读，不是本场景的验收值。

### 8.5 反向检查

把被测线路的分束角从 −π/4 改成 +π/4（端口接反）后，四条读数为
`−6.205311, −6.205311, −6.040483, −6.040483` dB，与正确值最大差 `11.075` dB，
协方差最大差 `1.376`；即断言在口径接反时必然变红。

### 8.6 证据

`uv run --no-sync python -m pytest tests/test_p0_xingqi_reference.py -q` → **`17 passed`**。

**结论**　V06a 通过：五种配置、独立公式、四条有序读数、A/B 端口方差齐备，
且能发现"接错取光端"与"为迁就错误延时挪动读出槽"两类错误。

## 9. T8　全量复核与放行结论

### 9.1 全量命令与结果（最后一次性运行）

| 命令 | 开工基线 | 收尾结果 |
|---|---|---|
| `uv run --no-sync python -m pytest tests/ -q` | `1758 passed, 12 skipped` | **`1829 passed, 12 skipped, 7 warnings`（472.36 s，7 分 52 秒）** |
| `uv run --no-sync mypy cvsim/` | `Success: 69 source files` | **`Success: no issues found in 69 source files`** |
| `uv run --no-sync ruff check cvsim/ tests/ examples/ scripts/` | `All checks passed!` | **`All checks passed!`** |
| `node --test <12 个 tests/*.test.mjs>` | 编辑器子集 `89 passed`（T0 只跑 2 个文件） | **12 个文件 `216 passed / 0 failed`**；其中 `editor.test.mjs` 90 个、`schema_merge.test.mjs` 8 个 |
| `git diff --check` | 开工未单独记录 | **exit 0（无空白错误）** |
| `gh run list --repo JialeZhouxin/cvsim --limit 3` | 远端 3 条全红（2026-10-08，均已被本地 16 个未推送提交修好） | 未提交、未推送，远端状态不变（与开工一致，不是本轮引入） |

增量：Python `+71` 个用例（1758 → 1829，含新增 `tests/test_doc_references.py` 4 个）；Node 相对 T0 编辑器子集 89 增加 `+9`（原 P0 新增 7 个 editor 用例、删除 1 个锁定错误行为的旧断言，本轮修复再新增 3 个 editor 用例；最终 editor 90 + schema 8 = 98，全量 12 文件 216，较上一版 P0 的 213 增加 3）；
12 个跳过项与开工完全相同（全是 `thewalrus` 缺失与既有的环境分支守卫）。

### 9.2 验收状态

| 验收项 | 状态 | 依据 |
|---|---|---|
| **V01a**（旧入口 + 编辑器参数保护 + 相位通道隔离） | **通过**（Gaussian/Bosonic 相位通道按"隔离"口径通过；Fock 真实相位扩散未改） | §2、§3、§4、§5、§6 |
| **V08a**（理想/含噪/无条件方差） | **通过** | §4（自适应角度与核心逐位一致）、§7（解析对照） |
| **V06a**（星启版局部参照） | **通过** | §8（五场景、独立公式、4 条有序读数、A/B 端口方差） |
| V01b / V06b / 其余 V0x | **未做**（不在 P0 范围，见 §9.4） | — |

### 9.3 未解决问题 / 明确未覆盖的范围

1. **UI 里不能创建复数位移、不能编辑 `$ref` 的 `gain`、不能把普通角度改成引用**
   —— P0 只承诺"不损坏"（§5.5）。完整参数往返是 V01b/P3A。
2. **Gaussian/Bosonic 的工程相位扩散没有模型**：`phase_noise` 在这两个表示中保留旧数值
   但语义是真空损耗（§6）。Fock 的 `phase_noise` 是独立的真实随机相位扩散，P0 未改其
   行为。要用高斯相位噪声做论证之前必须先解除 Gaussian/Bosonic 的隔离。
3. **`CONTEXT.md`、`README.md` 的历史文字与现状不符**（§1.1 D1/D2）：
   **已更新**（README 能力表与路径、CONTEXT `circuit_v0`/`edges`/测量描述，见 §10.2、§11）。
4. **Lab 白名单不接受 `mach_zehnder`**：`LAB_WHITELIST` 只放行 `mz`，两种 MZI
   定义只能在核心层比较（§3.3）。这是既有限制，P0 未改。
5. **V06a 只覆盖第 0 槽局部窗口**（20 模 / 5 源槽 / 8 读出），不是 129 槽全链路；
   全链路（含多槽串联、边界槽）属于 V06b/V06c。
6. **除 `phase_noise` 外的旧通道未逐一复核语义**（`amplifier`、`loss(nbar)` 等）：
   它们不在 P0 验收范围，本轮没有建立反例。

### 9.4 隔离范围（不许当成能力用）

| 项 | 隔离方式 | 解除条件 |
|---|---|---|
| `phase_noise` 作为"工程相位扩散"（仅 Gaussian/Bosonic 旧同名通道） | 保留旧数值 + 改口径 + 按后端区分前端提示 + T7 输入侧拒绝注入 | 以"旋转对称热态方差不变"等证据另立模型（P4） |
| 非测量类参数上的 `$ref` | 编辑器显式报错，不落默认值 | P3A 参数往返 |
| 编辑器里的复数位移创建/编辑 | 只保留既有值 | P3A |
| `mach_zehnder` 在 Lab 端点 | 白名单拒绝 | 需单独 ADR（两种 MZI 定义必须能区分） |

Fock 的 `phase_noise` 是独立的真实随机相位扩散（P0 未改其行为），不在本隔离表内。

### 9.5 P1 可直接复用的能力（只列已测试过的入口）

| 能力 | 入口 | 谁在用 |
|---|---|---|
| IR 展开 → 源节点映射 | `cvsim.gaussian.ir.from_ir_with_sources(data) -> (circuit, sources)` | Lab `on_break`；`from_ir` 委托它 |
| 测量参数解析（`$ref`/`$param`/实数化） | 核心 `real_phi` / `resolve_refs`；Lab 的 `_effective_measure_params` 是私有实现 | Lab 自适应测量；P1 扩到 Fock/Bosonic 时复用核心 `real_phi`/`resolve_refs` 的语义，不要把 Lab 私有实现照抄过去 |
| 展开后操作的"原节点"回传 | `run_breaks` / `run_op` 的 `ir_idx` + `sources` | 任何需要在断点处回到 IR 节点的调用方 |
| 零差/外差的删模规则 | 零差：调用方 `remove_mode`；外差：`heterodyne_condition` 内部已删 | Lab 后端、`measured[].mode` 报告 |
| TMSV 条件化的解析参照 | `tests/test_g1_homodyne_condition.py` 的 `V_REF`/`C_REF`/`_sd()` | 后续含噪零差验收 |
| 20 模星启参照与独立模型 | `tests/test_p0_xingqi_reference.py`、`tests/fixtures/p0/xingqi_reference.json` | V06b/V06c 扩槽数时直接加场景，不改代码 |
| 前端只读值保护 | `ops.js` 的 `isRefObject`/`isComplexArray`/`isReadOnlyParamValue` | 后续编辑器改造 |
| 浏览器验收脚本骨架 | 见 §5.4（headless Edge + CDP，隔离端口 8871/9231） | 后续 UI 验收（脚本按约定用完即删，需重建） |

### 9.6 能否进入 P1

**可以进入 P1。** 依据：

* 三项验收（V01a/V08a/V06a）都有可复跑的测试与数值参照，且都做过反向检查
  （改坏口径 → 断言变红 → 还原）；
* 全量 `1829 passed / 12 skipped`、mypy/ruff/node 全绿，无新增 skip、无重录基准、
  无放宽容差；唯一改动的既有断言（默认场景 `alpha` 形状）已写明旧断言/新断言/物理依据；
* 开工即存在的 16 个未提交改动全程未被触碰（`git status` 与开工一致，只多了本轮
  的 P0 文件）；
* 剩余问题都是**已明确划界**的（§9.3/§9.4），不阻塞 P1；但 **Gaussian/Bosonic 的
  `phase_noise` 语义问题必须在任何"相位噪声"相关结论前先解除隔离**（Fock 的同名
  函数是独立的真实随机相位扩散，不受此隔离）。

进入 P1 时建议先做的一件小事（不属 P0，未做）：给 `LAB_WHITELIST` 是否放行
`mach_zehnder` 补一条 ADR（两种 MZI 定义必须能区分）。文档侧的错已在收尾时改完，
见 §10.2、§11。

---

## 10. 文档 ↔ 源码冲突点（汇总，按 AGENTS.md"以代码为准"）

| # | 文档说法 | 代码实际 | 处理 |
|---|---|---|---|
| 1 | README 第 75 行（Lab 段）写"Fock/Bosonic **双后端**" | `cvsim/lab/schema.py` 的 `BACKENDS` 是三后端 | README **已更新**为三后端；架构 §2.3 的判定原本就成立 |
| 2 | README 第 67 行说边界由 `tests/test_ast_boundaries.py` 守护 | 该文件不存在；实际是 `tests/test_architecture.py` | 文档错误，**已改**（见 §10.2） |
| 3 | `CONTEXT.md` 第 80 行"`edges` 字段后端忽略" | v1 拒绝未知顶层字段（含 `edges`） | 文档滞后，**已改**（见 §10.2） |
| 4 | `CONTEXT.md` 第 92 行"homodyne v0 不删模，与 `homodyne_condition` 语义对齐；测后态不变" | 分两层：`homodyne_condition` **确实**保留一个奇异模（这半句仍对）；但 IR/电路/Lab 层**删模**（`GaussianCircuit.measure_homodyne` 文档串写"remove mode"，ADR-0003 #5 也是"测量删模后逻辑索引重映射"，T1 测得测量后 `nmode` 从 3 减到 1） | 词条只写了函数层且声称"对齐"，v1 电路层早已相反；**已改**（见 §10.2） |
| 5 | `phase_noise` 的注释/前端提示写"随机相位旋转平均（textbook）"（Gaussian/Bosonic 旧同名通道） | Gaussian/Bosonic 实现是 `T=e^{−σ²}` 的真空损耗，热态 1.5 → 1.2788；Fock 的 `phase_noise` 是独立的真实相位扩散 `ρ′ₙₘ = ρₙₘ·e^{−σ²(n−m)²/2}` | 注释按后端更正；前端经 `tipFor(op, backend)` 区分（Gaussian/Bosonic 兼容损耗；Fock 真实相位扩散）；行为均未变（T5） |
| 6 | `ops.js` 压缩提示写"r<0 压 x" | `S_squeeze`：正 r 压 x（`V_xx=½e^{−2r}`） | 提示**已更正**（T4） |
| 7 | ADR-0001 只列 2 个可依赖根模块（`conventions`、`symplectic`） | `tests/test_architecture.py` 允许 3 个，第三项 `circuit_common` 由 ADR-0004 扩展 | ADR 属不可变历史，**不改**；架构 §2.3 的判定原本就成立，处置（"结合 ADR-0004 与当前允许列表"）即结论 |
| 8 | 计划 T7 表 `tap_a_to_b` 的"与基线逐条一致" | 只移动 A 端取光：四条零化子与基线最大差约 `1.8e-15 dB`（`<2e-15 dB`，与夹具 note 一致），A/B 端口方差互换；`1.6e-2 / 3.1e-2 dB` 是“同时移动 D”的误读，未作为验收口径 | 已按只移动 A 的唯一口径记录（与架构 §13.6 一致）；§8.4 数值改为约 `1.8e-15 dB`，不再保留“两种验收口径” |
| 9 | `README.md` 表里 `phase_noise` 列为 Fock 的通道能力，Bosonic 行此前未列该能力 | Fock 的 `phase_noise` 是真实随机相位扩散（`cvsim/fock/channels.py:84-88`）；Gaussian/Bosonic 同名通道是 `T=e^{−σ²}` 兼容损耗，**不是同一模型**；README 的 Bosonic 能力表此前不完整 | 已校准：Fock 语义正确；Bosonic 行补 `phase_noise`（兼容模型）等已导出能力；前端提示按后端区分（见 §10.2、§11） |
| 10 | `CONTEXT.md` `circuit_v0` 词条写"Lab `load` 经翻译函数兼容旧文件" | v0 已退役（ADR-0011），`load_circuit` 只接受 `circuit_v1`，v0 测试向量仅作历史对照 | **已改**（见 §11） |

### 10.1 为什么会漂移（用提交历史定位，不猜）

| 冲突 | 成因 | 历史证据 |
|---|---|---|
| 1、7（README 与 ADR 的自我描述） | **整体重写时"顺手改了说法"**：README 在准备公开仓库时被重写，第 3 行升格为"三表示"，但第 75 行的 Lab 段仍留"双后端"，同时在讲边界时把测试文件名换成一个"更合理"的名字。ADR-0001 那条属 ADR 正常演进（ADR-0004 扩展 allowlist），不是错误 | `c2fe8ca`（2026-08-25）同时改写了 README 第 3 行与第 75 行、并引入 `test_ast_boundaries.py` 这个从未存在的路径；`ALLOWED_ROOT_IMPORTS` 第三个元素带注释"ADR-0004"，可定位到演进来源 |
| 2（引用了不存在的测试文件） | **整体重写时凭印象换了个"更合理"的名字**：`test_ast_boundaries.py` 比 `test_architecture.py` 更像"AST 边界测试"，但真实文件三周前就存在了 | `git log --all -- tests/test_ast_boundaries.py` 为空（560 个提交里**从未存在**）；该字符串在 `c2fe8ca` 进入 README，而 `tests/test_architecture.py` 由 `464a0dc`（2026-08-06）创建 |
| 3、4（`CONTEXT.md` 停在 v0） | **词条写在 v0 时代，v1 改了行为但没回改词条**；且零差"删不删模"在不同层有两个答案（函数层不删、IR 层删），词条没点名层级 | 两句均由 `355bf0f`（2026-08-04，Phase 1.1 domain-modeling）写入；而电路层删模在 `c49c4da`（2026-07-28）就已实现——即第 4 条**出生即过期** |
| 5、6（注释与实现相反） | **注释按"意图"写，测试按"数值"锁**：Gaussian/Bosonic 的 `phase_noise` docstring 写的是想要的"教科书相位扩散"，代码落的是更简单的损耗型；两者在真空/相干态附近数值接近，又缺一个能区分两种模型的判据，于是长期无人发现。压缩提示同理（提示文字不受任何数值检查约束；Fock 的 `phase_noise` 一直是真实相位扩散，不受此条影响） | `phase_noise` 注释原文自称"matches Strawberry Fields / MrMustard form"；直到 T5 补了热态反例（1.5 → 1.2788，真旋转平均应保持 1.5）才有判别力 |
| 8（计划表述与实现口径） | **验收口径只有“只移动末级 A 的取光”这一种**：四条零化子与基线最大差约 `1.8e-15 dB`（`<2e-15 dB`），与夹具 note 一致；若同时移动 D 会破坏对称性并漂移 `1.6e-2 / 3.1e-2 dB`，那是误读，未作为验收口径 | 本轮按唯一口径复测，见 §8.4；不再记录“两种口径” |

> **一处自我更正**：本表初版把上面 1、7 两条判成"架构文档滞后"，是**错的**——当时的 grep 被 `Select-Object -First 8` 截断，
> 漏掉了 `README.md:75` 的"双后端"和 `tests/test_architecture.py:20` 的 `circuit_common`。按原文逐行核对后，
> 架构 §2.3 的判定**全部成立**，问题在 README 自身与 ADR 演进。上表与 §1.1 已按原文更正。

**结构性原因（为什么这类漂移会反复出现）**：仓库对代码侧有强守卫——`tests/test_architecture.py`（AST 边界）、
`tests/test_decouple.py`（B ↛ G）、9 份 golden 响应——但**没有任何守卫检查文档**：
既不检查"文档里提到的文件是否存在"，也不检查"文档里写的语义是否与代码一致"。
文档不参与 CI，就必然滞后于代码；`CONTEXT.md` 是唯一被当作"领域权威"的文档，却恰好是最旧的一份。

**低成本补法（收尾时已实施）**：`tests/test_doc_references.py` 把 `README.md` / `CONTEXT.md`
里出现的 `tests/xxx.py`、`cvsim/xxx.py` 路径逐个 `Path.exists()`，并带一个"守卫非空转"的
反向检查；ADR 与计划**故意不纳入**（ADR 是不可变历史，里面写"删除了某文件"是正确的）。
分层的语义则直接写进 `CONTEXT.md` 词条正文（零差两层并列）。

### 10.2 收尾时实际改掉的文档（2026-12-14）

用户要求"更新文档"后按代码逐条落笔。**只改"说错了"的描述，不改任何设计意图，也不碰 ADR。**

| 文件 | 改动 | 依据 |
|---|---|---|
| `README.md:67` | `tests/test_ast_boundaries.py` → `tests/test_architecture.py`（并注明"AST 检查"） | 该文件从未存在；`tests/test_architecture.py` 是真实守卫（`git log --all -- tests/test_ast_boundaries.py` 为空） |
| `README.md:75` | "Fock/Bosonic 双后端" → "Gaussian/Fock/Bosonic 三后端（`cvsim/lab/schema.py` 的 `BACKENDS`）" | `cvsim/lab/schema.py:41`：`BACKENDS = ["gaussian", "fock", "bosonic"]` |
| `CONTEXT.md`（nodes 顺序语义） | 明写"v0 的 `edges` 后端忽略；v1 没有 `edges`，出现即拒绝" | `validate_ir` 拒绝未知顶层字段（T1 的 `test_p0_rejects_retired_or_unknown_fields`） |
| `CONTEXT.md`（mode / modes） | "heterodyne 删模后重映射" → "测量（零差或外差）删模后重映射" | 零差也删模（`measure_homodyne`、ADR-0003 #5） |
| `CONTEXT.md`（heterodyne） | 补一句"函数层 `heterodyne_condition` 自身即删模" | `cvsim/gaussian/observables.py` 实现；T3 更正的注释 |
| `CONTEXT.md`（homodyne） | 改成两层并列：函数层不删（保留奇异模）、IR/电路/Lab 层删 | `homodyne_condition` 保留奇异模（T6 用例依赖此点）；`measure_homodyne` 删模、`nmode` 减 1 |
| `docs/cvsim-system-architecture.md` §2.3 | 表后加一段 **2026-12-14 复核注**：五条判定全部成立，并逐条写现状（哪几条已在 P0 修、哪几条属文档滞后已更新、ADR 为何不改） | 本文件 §1.1、§10 |
| `tests/test_doc_references.py`（新增） | 守卫：`README.md` / `CONTEXT.md` 里出现的仓库路径必须 `exists()`；另加"守卫非空转"的反向检查 | 防止 `test_ast_boundaries.py` 这类引用再躺着 |

**刻意没改的**：`docs/adr/*.md`（不可变历史）、`docs/superpowers/plans/*`（任务书，其"只移动 A 端取光"的口径已在 §8.4 澄清）、
`docs/vision-gaussian-lab-ui.md`（愿景文档，双后端在愿景语境下未必是错）。

**两条需要注意的仓库事实**（本轮发现，未处理）：

1. `CONTEXT.md` 被 `.gitignore:45` 忽略（归类为"本地个人文档"）。所以本节对它的修改**不会进版本库**，
   换台机器或 `git clean` 后这些修正就没了 —— 这是仓库既有策略，不是本轮引入。
2. 但 `AGENTS.md`、`docs/adr/0003`、`docs/adr/0009`、`docs/adr/0010`、`docs/agents/domain.md`、
   `docs/review-09-18-module-boundaries.md` 等**已入库**文档都在引用 `CONTEXT.md`，公开克隆里这个链接是空的。
   要么把 `CONTEXT.md` 移入库内（如 `docs/glossary.md`），要么把这些引用改成"本地术语表"的措辞 —— 留给 P1 决策。
   也正因如此，`tests/test_doc_references.py` 对缺席的 `CONTEXT.md` 用 `pytest.skip` 而不是失败，
   避免在 CI（干净克隆）上误报。

---

## 11. 2026-12-15 复核修正

本轮按当前源码复核并修复 P0 审查发现的文档/开发记录问题，未改计划与 ADR；代码与测试的对应修复已完成。

| 项 | 修正 | 依据 / 文件 |
|---|---|---|
| Fock `phase_noise` 语义 | 前端提示按后端区分：Gaussian/Bosonic 为 `T=e^{−σ²}` 兼容真空损耗，Fock 为真实随机相位扩散；Gaussian/Bosonic 的工程相位扩散仍未放行 | `cvsim/lab/static/ops.js` 的 `tipFor(op, backend)`；`cvsim/fock/channels.py:84-88`（`ρ′ₙₘ = ρₙₘ·e^{−σ²(n−m)²/2}`）；`cvsim/gaussian/channels.py`、`cvsim/bosonic/channels.py` |
| 可选数值参数拒绝 | `editor.js` 对可选数值参数（如 `phi`）拒绝数组、字符串、布尔和非法对象，只接受缺省/null、有限数值或合法 `{$ref, gain}`；合法 `$ref` 保留 | `cvsim/lab/static/editor.js` |
| T7 夹具与守卫 | `tap_a_to_b` 的 note 改为“只移动 A：端口方差互换，四条零化子相对基线最大差约 `1.8e-15 dB`（`<2e-15 dB`）”；守卫加强（`expected` 未知字段拒绝、完整性检查、AST 守卫扩展） | `tests/fixtures/p0/xingqi_reference.json`、`tests/test_p0_xingqi_reference.py` |
| README / CONTEXT 校准 | README Bosonic 能力表按 `cvsim/bosonic/__init__.py` 补齐（amplifier、phase_noise（兼容模型）、heterodyne、`pnr_probs`/`pnr_sample` 及已导出门/态）；CONTEXT 的 `circuit_v0` 词条改为“v0 已退役（ADR-0011）、`load_circuit` 只接受 `circuit_v1`”；`edges`/测量条目已按 v1 校准 | `README.md`、`CONTEXT.md` |
| 文档矛盾修正 | 本文 §1.1、§6、§8.4、§9.3–§9.6、§10 与 `docs/cvsim-system-architecture.md` §2.3 复核注统一了 `phase_noise` 按后端语义、T7 唯一验收口径及文档处理状态 | 本文件、`docs/cvsim-system-architecture.md` |
| 文档路径守卫 | 验证命令：`uv run --no-sync python -m pytest tests/test_doc_references.py -q`（README/CONTEXT 引用的仓库路径必须存在） | `tests/test_doc_references.py` |
