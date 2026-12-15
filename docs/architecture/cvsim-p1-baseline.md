# CVSim P1 开发记录：最小时间复用内核

对应计划 [`docs/superpowers/plans/2026-12-15-cvsim-p1.md`](../superpowers/plans/2026-12-15-cvsim-p1.md)。
本文只记录可复现的命令、环境、数值参照、实测结果与放行结论。

**验收项**　V02a（网络）、V04a（短延时）、V05a（双路径）、V07a（生命周期）、V10a（续接）。

---

## 0. 开工现场（T0）

| 项 | 值 |
|---|---|
| 开工时间 | 2026-12-15 12:01 CST |
| 当前提交 | `d9bff34`（`docs(p0): 固定 P0 基准并校准三表示文档`） |
| 分支 | `master`（相对 `origin/master` 领先 19 个未推送提交） |
| Python | 3.13.5（`.venv`，`uv run --no-sync`） |
| NumPy | 2.5.1 |
| Node | v24.11.0 |
| 平台 | Windows（MSC v.1943 64 bit） |

### 0.1 工作区已有改动（开工即存在，全程保留）

```
M AGENTS.md
M README.md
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
?? docs/superpowers/plans/2026-12-15-cvsim-p1-prompt.md
?? docs/superpowers/plans/2026-12-15-cvsim-p1.md
```

P0 的三项验收记录与固定夹具（`tests/fixtures/p0/xingqi_reference.json`、
`tests/test_p0_xingqi_reference.py` 等）在当前提交可见。

### 0.2 远端 CI 基线

`gh run list --repo JialeZhouxin/cvsim --limit 3` 最新三次均为 `failure`，
最新一次 `37767054887`（2026-10-08，head `40ef0f8`）。远端的红属于未推送的旧提交，
不能代表当前工作区；本轮不提交、不推送，放行依据一律使用本地复跑结果。

### 0.3 开工基线命令与结果（全部通过）

```powershell
git status --short --branch
git rev-parse HEAD
gh run list --repo JialeZhouxin/cvsim --limit 3
uv run --no-sync python -m pytest tests/test_p0_xingqi_reference.py tests/test_g1_homodyne_condition.py tests/test_gaussian_channels.py tests/test_lab_golden.py tests/test_lab_l3.py tests/test_lab_l4.py tests/test_lab_api.py tests/test_ir.py tests/test_architecture.py tests/test_compile.py tests/test_lab_backend_symmetry.py tests/test_doc_references.py -q
uv run --no-sync python -m pytest tests/ -q
uv run --no-sync mypy cvsim/
uv run --no-sync ruff check cvsim/ tests/ examples/ scripts/
node --test <12 个 tests/*.test.mjs>
```

| 命令 | 结果 |
|---|---|
| T0 定向 pytest（12 文件） | `294 passed, 1 warning`（15.44 s；StarletteDeprecationWarning） |
| 全量 pytest | `1829 passed, 12 skipped, 7 warnings`（424.22 s） |
| mypy | `Success: no issues found in 69 source files` |
| ruff | `All checks passed!` |
| Node 全量（12 文件） | `216 passed / 0 failed`（1.53 s） |

12 个 skip 与 P0 记录一致：`thewalrus` 缺失、`jax` 环境分支与 Fock `gkp0` 条件跳过。

**开工结论**：当前工作区本地基线为绿，无既有失败；后续新增红项由本轮负责。

---

## 1. 验收表（T7 回填）

| 验收项 | 对应任务 | 状态 | 放行证据 |
|---|---|---|---|
| V02a 网络 | T1、T4 | 通过 | `tests/test_tdm_network.py` 25 项；六路网络 `tests/test_tdm_runtime.py::test_six_path_runtime_matches_expanded_and_checks_port_order_and_cross_blocks`、`tests/test_tdm_equivalence.py::test_six_path_replay_equivalence_preserves_full_cross_covariance`；端口顺序、实/虚位移与完整交叉块见 §3.2；手工端口乱序与六路声明顺序回归见 `tests/test_tdm_compiler_fixes.py::test_beamsplitter_port_order_does_not_change_routing`、`tests/test_tdm_coverage_gaps.py::test_six_path_declaration_order_does_not_change_physics`（§5.2） |
| V04a 短延时 | T3、T4 | 通过 | 延时 1 不返回同槽、d=1/3 多次返回、预热/排空同钟与尾态保留；见 T3/T4 记录与 §3.1；`tests/test_tdm_coverage_gaps.py::test_drain_cutoff_at_or_before_current_slot_never_moves_backwards` 锁定 cutoff 不倒退边界 |
| V05a 双路径 | T3、T4、T5 | 通过 | 展开与运行时逐槽联合矩最大绝对差 0；前馈角度/位移数值命中；未来读数不可见；实际后验核对；见 §3.1–§3.2；零延时前馈到门与 `pre_measure`/`post_measure` 位置切面见 `tests/test_tdm_compiler_fixes.py::test_zero_delay_feedforward_to_gate_keeps_positional_cut_semantics` 与 §5.2 |
| V07a 生命周期 | T2、T4、T5 | 通过 | 删模索引、零差/外差各删一次、条件态物理性/对称性、保留输出增长报告；见 T2、T4、T5 记录 |
| V10a 续接 | T5、T6 | 通过 | 四类暂停点各续接两次与不中断轨迹一致；事件 RNG 稳定摘要；跨进程复跑一致；缺失记录失败后原状态不变、新配置重新 `initialize` 可完成；见 T6 记录与 §3.3 |

**放行结论：本地 P1 五项验收全部通过，可进入 P2。** 本轮审查指出的问题已修复并复验（§3.4、§5.2）；未实现任何 P2 功能，未提交、未推送 Git。

---

## 2. T1–T7 实施与验证记录

### T1 网络、因果与编译

- 新增 `cvsim/tdm/__init__.py`、`errors.py`、`network.py`、`compiler.py` 与 `tests/test_tdm_network.py`。
- 端口/设备模型、网络校验、严格正延时断路、稳定拓扑顺序、计划事件与来源映射、稳定网络指纹均已实现。
- 验证：`uv run --no-sync python -m pytest tests/test_tdm_network.py -q` → **25 passed**。
- 交换分束器两个输入改变带符号相干响应的检查落在 T3：`tests/test_tdm_expanded.py::test_swapped_beamsplitter_inputs_flip_signed_coherent_response`。
- 手工 `Instance` 端口乱序修复：`compiler._event_port_names` 将分束器运行时绑定按端口名规范化为 `in0/in1`、`out0/out1`，不再按声明位置错路；`tests/test_tdm_compiler_fixes.py::test_beamsplitter_port_order_does_not_change_routing` 覆盖输入交换、输出交换、两者交换三种参数化，路由、`Plan` 顺序/指纹与两条执行路径的物理结果均与标准声明一致。
- 六路网络按反序、奇偶序重排声明后 `plan.version`、`plan.order` 与两路径全切面/读数不变（`tests/test_tdm_coverage_gaps.py::test_six_path_declaration_order_does_not_change_physics`）；时钟周期与基周期校验由同一文件覆盖。

### T2 模式化状态与删模索引

- 新增 `cvsim/tdm/state.py` 与 `tests/test_tdm_state.py`。
- 活跃模、在途队列、保留/消费/丢弃生命周期、零差/外差条件化、删模后物理索引重排与独立复制均已实现。
- 验证：`uv run --no-sync python -m pytest tests/test_tdm_state.py tests/test_g1_homodyne_condition.py tests/test_lab_ir.py -q` → **38 passed, 3.74 s**。

### T3 有限展开与绝对槽寻址

- 新增 `cvsim/tdm/config.py`、`measurement.py`、`expanded.py` 与 `tests/test_tdm_expanded.py`。
- 展开路径预分配 `[0, H)` 全部独立输入和 `d` 个初始在途真空模；按绝对槽寻址，不依赖运行时环形队列。
- 验证：`uv run --no-sync python -m pytest tests/test_tdm_expanded.py tests/test_compile.py -q` → **29 passed, 1.00 s**。
- 已覆盖：脉冲回波、静态手写高斯线路、未来输入排除、在途引用、预算拒绝、回放后验、输入交换符号、输入覆盖与排空。
- 新增 `tests/test_tdm_config_fixes.py`：非法配置类型统一抛 `RunError`；`run_expanded` 对超大 `slots`（如 `10**400`、`2*10**153`）的估算溢出在分配前抛 `BudgetError`，小预算拒绝路径保持。

### T4 逐事件/逐槽运行时

- 新增 `cvsim/tdm/runtime.py` 与 `tests/test_tdm_runtime.py`。
- 实现 `initialize`、`step_event`、`step_slot`、`snapshot`、`warmup`、`drain`、`resume`；事件游标、延时队列、到达/产生/消费日志、预热与排空、六路网络、端口顺序与交叉块均已验证。
- 验证：`uv run --no-sync python -m pytest tests/test_tdm_runtime.py tests/test_tdm_expanded.py -q` → **23 passed, 1.37 s**。
- 运行时只保留在途尾态和调用者要求保留的输出；保留未测输出时模式数按槽增长，并在 `StepResult.metrics["growth_reason"]` 报告 `kept_outputs`。
- `step_event`/`step_slot`/`warmup`/`drain` 均先校验计划与配置版本及游标；输入状态不被修改，失败时原状态保持不变（详见 §5.2）。

### T5 测量、可见性与前馈

- 新增 `tests/test_tdm_measurement.py`、`tests/test_tdm_equivalence.py`，扩展 `measurement.py` 的显式可见时间读取。
- 验证：`uv run --no-sync python -m pytest tests/test_tdm_measurement.py tests/test_tdm_equivalence.py tests/test_lab_l3.py tests/test_adaptive_basis.py -q` → **37 passed, 15.57 s**。
- 覆盖：三种测量路径、缺失/重复消费/重名错误、同槽前馈、跨槽可见性（`visible_after=1, control_delay=1` 时槽 2 才生效）、未来回放值不可见、正负记录条件均值翻转且协方差不变、复角与非有限值拒绝、零差/外差各删模一次、给定读数后的实际后验核对。
- 计划文档数值样本复核：d=3、10 槽、偶数槽 `r=0.4`/奇数槽 `r=-0.25`、回放 `y_k=(-1)^k 0.4` 时，槽 3 测量前 x 预测均值为 **0.107465795086**（计划约 `0.1074658`，差约 `4.9e-9`）。
- 切面位置语义与零延时前馈回归：`pre_measure`/`post_measure` 按拓扑事件位置定义（见 §5.2），零延时读出驱动同槽位移、驱动后续同槽零差、自读成环、缺 `initial`、`AmbiguousReadoutError` 由 `tests/test_tdm_compiler_fixes.py` 与 `tests/test_tdm_coverage_gaps.py` 覆盖；六路反序/奇偶序声明结果一致。
- 清理 `tests/test_tdm_measurement.py` 中名不副实的重名用例与重复断言；文件仍为 7 项测试并通过。

### T6 可重复随机与内存续接

- 新增 `tests/test_tdm_resume.py`；随机输入由 `SHA256(主种子, 重复编号, 物理随机源, 稳定事件键)` 派生，不依赖 `hash()`、容器遍历序号或全局随机流。
- 验证：`uv run --no-sync python -m pytest tests/test_tdm_resume.py tests/test_tdm_equivalence.py -q` → **9 passed, 1.95 s**。
- 覆盖：延时写入后、测量已提交但读数未可见、控制已排队但未生效、槽末四类快照；同一快照两次独立续接与不中断轨迹逐槽一致；快照数组/队列不被任一续接修改；重复编号改变随机输入；独立实例声明顺序、只读观察和额外独立支路不改变原有事件随机输入；新 Python 进程复跑一致；错误计划/配置版本/非法游标（含闭合槽游标停在事件列表中间）拒绝恢复。
- 不可变配置语义：`RunConfig` 构造时冻结；缺失记录失败后原状态的数组、游标、日志、读数、已消费集合与切面完全不变。旧“往 `config.readouts` 补记录再重算版本重试”的路径已删除，现改为新建包含该记录的 `RunConfig` 并重新 `initialize` 后完成（`tests/test_tdm_resume.py::test_missing_record_failure_leaves_state_unchanged_and_fresh_run_succeeds`）；配置或计划版本不匹配时 `resume`/`step_*` 仍以 `ConfigMismatchError` 拒绝。

### T7 示例与总验证

- 新增 `examples/tdm_loop.py`，无 GUI 依赖，按 d=1、d=3 运行两路循环、展开/运行时对照、槽内暂停与双分支恢复。
- 验证：`uv run --no-sync python examples/tdm_loop.py` 输出见 §3.1。
- TDM 定向总回归（当前 `tests/test_tdm_*.py` 共 10 个文件：`test_tdm_compiler_fixes.py`、`test_tdm_config_fixes.py`、`test_tdm_coverage_gaps.py`、`test_tdm_equivalence.py`、`test_tdm_expanded.py`、`test_tdm_measurement.py`、`test_tdm_network.py`、`test_tdm_resume.py`、`test_tdm_runtime.py`、`test_tdm_state.py`；完整命令见 §4）：**129 passed, 4.05 s**（本轮修复后的一次本机测量；另一次与全量 pytest 并行的复跑为 7.33 s，耗时仅作参考）。
- `uv run --no-sync mypy cvsim/` → **Success: no issues found in 80 source files**。
- `uv run --no-sync ruff check cvsim/ tests/ examples/ scripts/` → **All checks passed!**。
- `node --test tests/*.test.mjs` → **216 passed, 0 failed**（本次复跑 2.28 s）。
- 全量 pytest（T0 1829 项 + 本轮 TDM 129 项 = **1958 passed**）结果见 §3.4。

---

## 3. 实测误差、资源与复跑

### 3.1 两路循环 d=1、d=3（`examples/tdm_loop.py`，H=10，mean 路径）

| d | 展开预分配模数 | 单矩阵字节 | 预分配峰值字节 | 运行时模式峰值 | 终态模式 | 槽末模式数（每槽） | 首返回槽 | 槽 0 读出 | 首返回读出 | 展开/运行时最大绝对差 | 恢复最大绝对差 | 暂停游标 | 一次运行耗时 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 11 | 3872 | 15488 | 2 | 1 | 全为 1 | 1 | 0.707106781187 | -0.5 | 0 | 0 | (slot=2, event_index=1, open=True) | 约 36–41 ms |
| 3 | 13 | 5408 | 21632 | 4 | 3 | 全为 3 | 3 | 0.707106781187 | -0.5 | 0 | 0 | (slot=2, event_index=1, open=True) | 约 36–41 ms |

说明：

- 单矩阵字节按 `32 * total_modes^2` 估算；预分配峰值按单矩阵的 4 份（当前态 + 3 份临时副本）估算，是**分配前的保守上限**，不是运行时实际峰值。
- 运行时在途尾态为 d 个模，槽内加入当前输入后峰值为 `d+1`；测量后丢弃的循环不累积模式，符合 V04a/V05a 的短延时资源要求。
- 暂停点在槽 2 第 1 个事件后（槽内暂停），两个独立恢复分支均与不中断轨迹一致；d=1、3 的展开/运行时联合矩与读出最大绝对差均为 **0**（确定性双精度对照，测试容差 1e-12）。
- 耗时为仅本机测量的量级参考：本轮两次复测分别约 36/39 ms 与 37.3/41.4 ms（后者当时与全量 pytest 并行），不构成性能指标。
- 统计归档（日志/切面/读数）与活跃量子态数组的分开计量见 §3.5。

### 3.2 前馈、条件态与六路网络实测

| 检查 | 结果 |
|---|---|
| 前馈独立分支（H=4，mean，`visible_after=1, control_delay=1`；展开/运行时全切面对照） | 最大绝对差 **0**；运行时模式峰值 3，终态 0；展开预分配 12 模、单矩阵 4608 字节、峰值估算 18432 字节 |
| 六路网络回放（H=3，压缩/相干混合输入；展开/运行时全切面对照） | 最大绝对差 **0**；运行时模式峰值 12，终态 8；展开预分配 20 模、单矩阵 12800 字节、峰值估算 51200 字节 |
| 前馈数值 | y=0.4 时下一槽角度 0.8：纯虚分支零差预测均值 `sqrt(2)*sin(0.8)`；真空支路 x 均值增加 `sqrt(2)*0.2`；负读数翻转符号；y=0 回到 0 |
| 未来读数 | `visible_after=1, control_delay=1`：槽 0、1 使用显式初值，槽 2 才使用槽 0 记录；回放文件预载全部值也不提前驱动 |
| 给定读数后的实际后验 | 槽 0 后验态与对测前态直接 `homodyne_condition` 后删模逐元素一致；翻转记录仅翻转条件均值，协方差不变 |
| 生命周期 | 同槽零差/外差各只删模一次；条件化后 V 对称且物理；外差读数保留复数；复角/非有限值拒绝 |
| 保留输出增长 | d=3、5 槽保留输出：终态 8 模、`kept_modes=5`、`growth_reason="kept_outputs"`，未静默丢弃 |
| 零延时前馈到门（同槽） | 零延时读出可驱动同槽位移或后续同槽零差；两条路径切面/读数一致；`pre_measure` 早于被控门，`post_measure`/`slot_end` 包含其输出（切面位置定义见 §5.2） |

### 3.3 续接、随机与生命周期复核

- 四类快照（延时写入后、测量已提交但读数未可见、控制已排队但未生效、槽末）各自从同一快照恢复两次，均与不中断轨迹的读数和完整状态一致；示例中 d=1、3 的暂停/恢复最大绝对差均为 **0**。
- 续接检查确认已提交位置单调不倒退、无重复测量记录、无丢失控制指令；原快照的数组、延时队列、待生效控制和切面均不随任一续接变化。
- 事件随机输入由稳定 SHA256 摘要派生：改变 seed、repeat、物理随机源或稳定事件键都会改变输入；改变无关实例声明顺序、只读观察设置或加入独立支路时，原有事件随机输入与结果不变。
- 在新 Python 进程中按同一配置重跑，同名事件的基础随机种子与物理读出一致（`tests/test_tdm_resume.py::test_sampling_reproduces_in_a_fresh_python_process`）。
- 缺失回放记录时错误发生在任何提交前，原状态的数组、游标、日志、读数和记录均保持不变；`RunConfig.readouts` 是只读快照，不能补写。新建包含该记录的 `RunConfig` 并重新 `initialize` 后可正常完成（`test_missing_record_failure_leaves_state_unchanged_and_fresh_run_succeeds`），新运行不泄漏旧记录；配置冲突仍以 `ConfigMismatchError` 拒绝。
- 生命周期复核同时覆盖 T2 的删模索引、T4 的保留输出增长和 T5 的同槽/条件化测试；`tests/test_tdm_state.py` 7 项、`tests/test_tdm_measurement.py` 7 项均通过。
- 本轮新增 3 个测试文件共 24 个测试函数，参数化展开后为 58 个用例（`test_tdm_compiler_fixes.py` 7 个、`test_tdm_config_fixes.py` 35 个、`test_tdm_coverage_gaps.py` 16 个）；其余为原有 TDM 测试，TDM 定向总数为 129 项。

### 3.4 全量验证

全量 pytest 命令与结果（本轮审查修复后，在 T7 收尾时复跑）：

```powershell
uv run --no-sync python -m pytest tests/ -q
```

结果：**1958 passed, 12 skipped, 7 warnings in 406.27 s (0:06:46)**。

相比 T0 基线（`1829 passed, 12 skipped, 7 warnings`）新增的 129 项就是当前 TDM 定向集的 129 项（其中本轮新增 3 个文件参数化后 58 项，其余为此前 TDM 文件），全部通过，即 `1958 = 1829 + 129`；既有测试无增删。skip 与 warning 数量不变（12 个 skip 仍为 `thewalrus` 缺失、`jax` 环境分支与 Fock `gkp0` 条件跳过；警告为 Starlette 弃用提示和 6 条既有 Fock 数值裁剪提示）。

其他全量命令结果：

| 命令 | 结果 |
|---|---|
| TDM 定向（10 个 `tests/test_tdm_*.py`，完整列表见 §4） | 129 passed, 4.05 s（另一次并行复跑 7.33 s） |
| `uv run --no-sync mypy cvsim/` | Success: no issues found in 80 source files |
| `uv run --no-sync ruff check cvsim/ tests/ examples/ scripts/` | All checks passed! |
| `node --test tests/*.test.mjs` | 216 passed, 0 failed（2.28 s） |
| `git diff --check` | 无输出（通过） |
| `gh run list --repo JialeZhouxin/cvsim --limit 3` | 仍为 2026-10-08 三个旧提交 failure（最新 `37767054887`），与当前未提交工作区无关 |

### 3.5 统计归档与活跃量子态分账

按计划 T7 的要求，将“统计归档”（日志、切面、读数）与“活跃量子态”（当前 `tdm.state`）分开计量。测量对象为 `examples/tdm_loop.py` 的同一配置：H=10、mean 模式、单一真空源在槽 0 注入相干振幅 `1/√2`，分别取 d=1 与 d=3。用一次性脚本（运行后已删除）读取 runtime 走满 10 槽后的 `RunState`，以及同配置 `run_expanded` 的 `RunResult.metrics`；脚本只对 ndarrays 求 `.nbytes`，未用 RSS 或 tracemalloc。

**统计归档与当前量子态（runtime，默认观测三个切面）**

| d | logs 条数 | slices 个数 | readouts 条数 | 所有 `Slice.state` 的 `V.nbytes+rbar.nbytes` 合计（字节） | 最终 `tdm.state` 的 `V.nbytes+rbar.nbytes`（字节） |
|---|---|---|---|---|---|
| 1 | 80 | 30 | 10 | 2560 | 48 |
| 3 | 80 | 30 | 10 | 12480 | 336 |

**已有的模式/内存指标**

| d | runtime `active_mode_peak` | expanded `total_modes` | expanded `single_matrix_bytes` | expanded `estimated_peak_bytes` |
|---|---|---|---|---|
| 1 | 2 | 11 | 3872 | 15488 |
| 3 | 4 | 13 | 5408 | 21632 |

说明：

- logs 80 条的构成两档相同：`produce` 30 + `consume` 20 + `arrive` 10 + `delay_write` 10 + `measure` 10；slices 30 = 10 槽 × 3 个切面（`pre_measure`、`post_measure`、`slot_end` 各 10）；readouts 10 = 每槽 1 条零差读数。这些只按条数报告，未折算成字节。
- `V.nbytes + rbar.nbytes` 只计 NumPy 数组本身（float64；`V` 为 `(2m)^2`，`rbar` 为 `2m`），不含 Python 对象、字典/元组/列表容器、`EventLog`/`Slice`/`RunConfig`/`Plan` 等开销，也不是进程 RSS。最终 `tdm.state` 含在途尾态（槽末 d=1 时 1 模、d=3 时 3 模），不是只算 active 模式。
- “所有 `Slice.state` 合计”是整个 run 保留的全部观察切面数组之和；默认每槽留下 3 份切片，因此该值随窗口 H 线性增长（d=1 每槽 256 字节，d=3 每槽 1248 字节），不是同一时刻的峰值。切片态已按切面当时的模式数约化（d=1：pre 2 模、post/slot_end 1 模；d=3：pre 4 模、post/slot_end 3 模）。
- 同配置 expanded 的 logs/slices/readouts 计数（80/30/10）、所有切片数组合计与最终态字节数与上表相同（2560/48、12480/336）；它另有自己的完整窗口预分配数组，不属于“最终态”列。
- 与旧指标区分：`single_matrix_bytes = 32 * total_modes^2` 是 expanded 整个窗口一份联合协方差矩阵的字节数（11/13 模 → 3872/5408）；`estimated_peak_bytes = 4 * single_matrix_bytes` 是加上 3 份临时副本的分配前保守上限（15488/21632），不是实测峰值；`active_mode_peak` 是同时存在的量子模式数峰值（2/4），是计数不是字节。这些都不等同于本次“实际保留数组的 nbytes”分账。

---

## 4. 环境与复跑顺序

与 §0 相同：Windows、Python 3.13.5（`.venv`，`uv run --no-sync`）、NumPy 2.5.1、Node v24.11.0。所有命令从仓库根目录执行：

```powershell
uv run --no-sync python examples/tdm_loop.py
uv run --no-sync python -m examples.tdm_loop
uv run --no-sync python -m pytest tests/test_tdm_compiler_fixes.py tests/test_tdm_config_fixes.py tests/test_tdm_coverage_gaps.py tests/test_tdm_equivalence.py tests/test_tdm_expanded.py tests/test_tdm_measurement.py tests/test_tdm_network.py tests/test_tdm_resume.py tests/test_tdm_runtime.py tests/test_tdm_state.py -q
uv run --no-sync mypy cvsim/
uv run --no-sync ruff check cvsim/ tests/ examples/ scripts/
uv run --no-sync python -m pytest tests/ -q
node --test tests/*.test.mjs
git diff --check
git status --short
gh run list --repo JialeZhouxin/cvsim --limit 3
```

---

## 5. 冲突点、遗留问题与 P2 结论

### 5.1 与计划/历史文档的冲突点

1. 计划依据是 `8822ed6` 加未提交工作区（计划 §依据）；实际 T0 开工 HEAD 为 `d9bff34`，分支 `master`，相对 `origin/master` 领先 19 个未推送提交。未重置或清理工作区，开工已有改动全部保留。
2. 计划引用 P0 记录的全量 `1825 passed / 12 skipped`；本轮 T0 在当前工作区实测为 `1829 passed / 12 skipped`（见 §0.3）。计划本身已注明那是上次执行，本次以重新基线为准。本轮修复后全量为 `1958 passed, 12 skipped, 7 warnings`，即 T0 的 1829 项加 TDM 10 文件的 129 项（§3.4）。
3. 计划 §1 已指出 `lab/schema.py` 对两种 MZI 的说明与实现不一致（非平衡时不可互换）；本阶段未修改 Lab，冲突仍存在于文档说明中。
4. 计划文件清单未单列 `cvsim/tdm/config.py`；为承载 `RunConfig`、切面与指纹独立新增，属于按职责细化，不与计划接口冲突。另新增 `resume()` 作为显式续接校验入口（计划要求配置冲突/非法游标拒绝恢复，但未规定函数名）。
5. 实现约定：`drain()` 的截止槽是排他上界，并从下一槽起将源输入强制为真空；cutoff 位于当前位置或之前时不回退，只推进 drain 标记（`test_drain_cutoff_at_or_before_current_slot_never_moves_backwards`）；`warmup()` 与采集共用同一时钟，不重置槽号/队列/随机编号。这些是计划文字的落地约定，未发现代码与已写设计冲突。
6. 分束器端口约定与计划 §4 一致（已核对 `cvsim.symplectic.S_beamsplitter`）：θ=-π/4、φ=0 时 c=√2/2、s=-√2/2，U=[[c,s],[-s,c]]，即 `out0=(in0-in1)/√2`、`out1=(in0+in1)/√2`，与计划 §4 的回波符号一致；实现 docstring 已按此写明。

### 5.2 本轮审查修复、实现约定与已关闭缺口

- **分束器手工端口乱序（已修复）**：`compiler._event_port_names` 将分束器的输入/输出绑定名规范化为 `in0/in1`、`out0/out1`，`_build_events` 按端口名而不是声明顺序解析连接。输入交换、输出交换、两者交换三种情况由 `tests/test_tdm_compiler_fixes.py::test_beamsplitter_port_order_does_not_change_routing` 覆盖：路由、`Plan` 顺序/指纹、两条路径的物理结果均与标准声明一致。
- **不可变快照与版本绑定（已修复）**：`Instance.params`、`PlannedEvent.params`、`Plan.delays`、`Plan.source_defaults` 为 `MappingProxyType` 只读快照；`Instance.direct_dependencies` 与 `Network` 的容器转 tuple；`RunConfig` 为 `frozen=True`，`inputs`/`readouts`/`observe` 在构造时冻结（只读映射、内部映射只读、tuple）。外部随后修改原字典/列表不会影响已创建的配置，写入冻结容器会抛 `TypeError`。`initialize` 把 `plan.version` 与 `config_fingerprint(plan, config)` 写入 `RunState`；`resume`、`step_event`、`step_slot`、`warmup`、`drain` 都校验版本与游标，不匹配抛 `ConfigMismatchError`（游标不合法抛 `StateError`）。`resume(plan, state, config=...)` 显式传入不同配置会被拒绝（`test_resume_rejects_wrong_plan_config_and_cursor`），各推进入口的 `_validate_state` 也会重新核对 `state.config_version` 与 `state.config` 指纹。**配置变更必须新建 `RunConfig` 并新建 `RunState`（重新 `initialize`）**，不能沿用旧状态，也不能改已绑定状态或旧配置。
- **“缺失回放记录可重试”改为新不可变语义**：旧测试中“失败后往 `config.readouts` 补记录、重算版本再试”的做法已废止（`RunConfig` 不可变，补写会抛 `TypeError`）。`tests/test_tdm_resume.py::test_missing_record_failure_leaves_state_unchanged_and_fresh_run_succeeds` 锁定：`MissingReadoutError` 后原状态的数组、游标、日志、读数、已消费集合、切面完全不变；用包含该记录的新 `RunConfig` 重新 `initialize` 后可正常完成且不泄漏旧记录。计划版本/配置版本冲突仍然拒绝恢复。
- **配置校验与内存预算（已修复）**：`validate_config` 对非法配置类型（mode/seed/repeat/budget/observe、inputs/readouts 容器、`InputState`、`EventKey`、槽号、非有限值等）统一抛 `RunError`，不再泄漏 `TypeError`/`AttributeError` 等非约定异常，`initialize` 同样走该入口；`run_expanded` 对估算溢出的超大 `slots` 在分配前抛 `BudgetError`（`tests/test_tdm_config_fixes.py`）。
- **观测切面位置语义（已明确并锁定）**：`Plan.pre_measure_pos` 是槽内拓扑事件顺序中第一个 measurement/terminal 事件的下标（无此类事件则为 `len(events)`）；`post_measure_pos` 是最后一个 measurement/terminal 事件下标 + 1。`pre_measure` 在位置 `pre_measure_pos` 的事件执行前抓取，`post_measure` 在执行完 `post_measure_pos - 1` 事件后抓取，`slot_end` 在槽末抓取。若零总延时前馈（`visible_after=0` 且 `control_delay=0`）把测量排在某个光学门之前，则 `pre_measure` 早于该门、不含该门输出；该门由 `post_measure`/`slot_end` 覆盖。**这是拓扑位置切面，不等于“所有分束器之后”**；两条执行路径共用同一位置定义，`tests/test_tdm_compiler_fixes.py::test_zero_delay_feedforward_to_gate_keeps_positional_cut_semantics` 已锁定。
- **质量清理（已完成）**：新增 `cvsim/tdm/_validation.py`（`is_int`/`is_finite_real`/`is_finite_complex` 共用校验 helper）；新增 `cvsim/tdm/_gates.py`（两条路径共用 `apply_optical_gate`，统一门分派与参数/符号约定）；删除 `due_by_delay` 等死代码；补齐公共 API docstring；`Plan` 在构造时预建 `_events_by_instance` 与 `_feedforward_by_target` 两个只读索引，`Plan.event()` 与前馈查找为 O(1)（此前为线性扫描）。
- **测试补齐与清理（已完成）**：新增 `tests/test_tdm_compiler_fixes.py`、`tests/test_tdm_config_fixes.py`、`tests/test_tdm_coverage_gaps.py`，覆盖缺 `initial`（`missing_readout_initial`）、`AmbiguousReadoutError`、零延时成功前馈（同槽位移与后续同槽零差）、零延时自读成环、六路声明顺序重排（反序/奇偶序）物理一致、时钟周期/基周期校验、非法中间游标（`resume`/`step_slot` 拒绝）、drain cutoff 边界（不倒退）等；清理 `tests/test_tdm_measurement.py` 中名不副实的重名用例与重复断言。此前审查记录的覆盖缺口均已补测或已有测试覆盖，无遗留“无测试覆盖”项。
- **验证状态**：以上修复后 TDM 定向 129 passed、全量 1958 passed、mypy 80 个源文件通过、ruff 通过、Node 216 passed（§3.4）。

### 5.3 遗留问题与 P1 边界

- P1 只完成 TDM 内核、测试、示例与交接记录；**未**实现新画布、GUI 集成或任何 P2 功能。
- `filter` 仍是声明设备，`compile_network` 按计划拒绝执行；P1 无滤波器数值执行。
- 未做 `RunState` 跨进程序列化或二进制快照；计划明确 P1 只要求内存续接，跨进程测试采用相同配置重跑。
- 内存数字有三种口径，不能混用：`single_matrix_bytes`/`estimated_peak_bytes` 是 expanded 稠密预分配的估算，不是系统实际占用；`active_mode_peak` 是运行时同时存在的模式数（不是字节）；§3.5 的 `V.nbytes+rbar.nbytes` 是单次 run 实际保留 ndarray 的粗测（不含 Python 对象/容器开销，也不是 RSS）。本阶段未测进程 RSS 或内存分配峰值。
- 误差结论来自固定算例和对照测试的最大绝对差（本次为 0 或计划样本舍入差 `4.9e-9`），不构成对任意网络数值稳定性的证明。
- 远端 CI 最新三次仍为 2026-10-08 的旧提交 failure（最新 `37767054887` 等）；本轮按要求未提交、未推送，因此远端不会出现本轮结果，不能据此判断当前工作区。

### 5.4 放行结论

**可以进入 P2。** 本轮审查指出的问题已修复并复验（§3.4、§5.2）；前提是先由你决定提交/评审当前工作区。本轮严格停在 P1 验收与文档回填，没有触碰 P2 或提交历史。
