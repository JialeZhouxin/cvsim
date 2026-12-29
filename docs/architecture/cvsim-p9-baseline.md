# CVSim P9 实施与验收记录

> 2026-12-29，分支 `fix/cvsim-p8-review`。P9 从 `7128f16` 开始实施，仍为本地未提交改动。复核时分支另有独立的夜间基准提交 `5d7c452`，不属于 P9。
>
> 第 11 节记录 W1、W2 修复后的最新 Windows 全量结果（2,922 通过、12 跳过、0 失败，90.4586%）。第 1 至 10 节保留各轮历史证据（第 7 节为 U1–U2 版本 90.4470%，第 9 节为 V1–V2 版本 90.4245%）。Linux Python 3.12 分批全量因 WSL 启动超时仍未完成。

所有数值均为合成软件验证夹具（`xxpp`、真空方差 1/2、内部单位为秒和弧度）。

## 1. 第三轮复核（T1–T5）修复与当前代码树验收总览

| 项目 | 状态 | 关键修复与当前代码树实测证据 | 剩余限制 / 未完成项 |
|---|---|---|---|
| **T1** 跨槽指令只计算和生效一次 | **通过** | [engineering_subslot.py](../../cvsim/lab/engineering_subslot.py)：`subslot_control_deferred` 在 `t_next < computed_s` 时脱敏 `value/gain/offset` 为 `None`、`status="pending_compute"`（`10 ns` 不再泄漏 `0.6997788718395499`）；`drive` 生效严格按半开区间 `[t0, t1)`（`driver_delay_s=27 ns` 的 `40 ns` 留待槽 1 开始生效）；`computed_control_ids` 与 `applied_control_ids` 提升至跨槽 `sub` 并永久保留待生效指令 ID（`driver_delay_s=32 ns` 的 `13 ns` compute 仅在槽 0 出现 1 次，槽 1 仅在 `45 ns` drive 1 次）；`driver_delay_s=72 ns` 跨两槽每槽关库重开仅计算 1 次、槽 2 生效 1 次 | 无 |
| **T2** 执行已声明的预算 | **部分通过，见 U1** | 新增 `_subslot_config(run)` 与 `_check_dense_alloc_budget(run, n, label)`：严格校验 `max_segments`、`max_events`、`retain_segments`、`visible_posterior` 类型（拒 `bool` 当 `int`）与范围；每次切段前检查 `max_segments`（同刻多目标只计 1 切点，`max_segments=1` 在整槽与事件路径均在提交前抛 `subslot_budget_exceeded`）；`max_events` 拦截超限事件；`retain_segments` 实际裁剪 `slot_phase_segments`；`visible_posterior=False` 显式返回 `status="disabled"`；稠密协方差分配前按 `budget_bytes` 校验 | 无 |
| **T3** 完成 S1–S3 未验证行为 | **核心已通过（1 项单列用例待补）** | `resolve_lo_phases` 不再吞掉 `TdmError` 回退空参考场/相位 0（抛 `reference_propagation_failed`）；`_check_zero_delay_cycles` 升级为所有同刻交付窗口合并后的 DFS 有向图环检测（捕获自环与多跳零时延环）；**槽中交付实现真实精确线性高斯条件化**（`_build_and_update_visible_stream_exact` 支持 `cutoff_s` 与 `override_counts`，只读前缀 `[0, sample_cursor)` 且不污染 `sub["visible_stream_state"]`）；`reference_field.drift_sources` 非空时返回 `posterior_unavailable`（`hidden random LO phase drift`）；覆盖槽 0 全部事件切面逐一 SQLite 关库重开后再切 `unit="slot"` | 同槽多级链与跨槽正延时环的组合端到端用例尚未单列 |
| **T4** 修正工作台可见偏差 | **通过** | [experiment_api.py](../../cvsim/lab/experiment_api.py) 透传 `last_visible_snapshot` 与 `delivered_windows`；[engineering_waveform.js](../../cvsim/lab/static/engineering_waveform.js) 与 [engineering_panel.js](../../cvsim/lab/static/engineering_panel.js) 按 `source_event_id`（回退通道+窗名+槽号）精准匹配驱动窗口回填 `measured_s`。[lab_p9_probe.mjs](../../tests/lab_p9_probe.mjs) 严格 DOM 断言无 sleep 掩盖：**`采样 8ns · 交付 10ns · 计算 13ns · 生效 18ns · 后验 available（截止 40ns）`**、**`已完成槽 3 · 最后完成槽 2 · 记录 6`**、导出 `bound_commit_id` 与界面一致且 `rowsMatch=true, wfMatch=true`、**12/12 PASS、0 页面异常** | 无 |
| **T5** 低内存验收 | **Windows 定向完成；Linux 全量受阻** | 严格按单线程 BLAS、逐文件独立进程在**当前最终代码树**完成：9 个 P9 文件 **64/64 PASS**、6 个 P8 关联回归（含 `test_lab_p83_four_way_feedback.py`）**75/75 PASS**、Node **330/330 PASS**、`ruff`/`mypy`/`git diff --check` 全 0 错、三套隔离浏览器探针 **12/12 + 43/43 + 51/51**、257 槽基准已刷新 | 宿主机可用内存 **`1.35–2.82 GB / 15.91 GB`** 且原 WSL 只读查询曾挂起；未启动 WSL2，**Linux Python 3.12 全量分批覆盖率仍未完成** |

## 2. 第三轮（T1–T3）红灯复现与当前代码树逐文件实测

回归测试文件：[tests/test_lab_p9_t_regressions.py](../../tests/test_lab_p9_t_regressions.py)（12 条用例）。

### 红灯阶段（修复前实测复现）
- `test_t1_10ns_delivery_does_not_leak_future_computed_value`：FAIL（`t=1e-08` 公开了 `0.6997788718395499`）。
- `test_t1_driver_delay_27ns_boundary_40ns_applies_in_slot1`：FAIL（`40 ns` 指令错归槽 0 已生效）。
- `test_t1_driver_delay_32ns_compute_13ns_runs_exactly_once_across_slots`：FAIL（`13 ns` compute 在槽 1 重复出现）。
- `test_t2_max_segments_enforced_before_commit`：FAIL（`max_segments=1` 未抛 `SubslotLabError`，仍执行两段）。
- `test_t2_invalid_subslot_options_rejected_and_visible_disabled`：FAIL（非法类型未拒绝）。
- `test_t3_mid_slot_delivery_updates_real_posterior_not_placeholder`：FAIL（返回 `pending_slot_close` 而非 `available`）。
- 多跳零时延环首次实现中因 `zero_edges` 放在单窗口循环内漏检两支路环，提到循环外后通过。

### 修复后当前代码树实测（全部单线程 BLAS、逐文件独立进程）

**P9 全部 9 个测试文件（64 passed / 0 failed）：**

| 测试文件 | 耗时 (s) | 结果 |
|---|---|---|
| `tests/test_tdm_subslot.py` | 1.49 | 7 passed |
| `tests/test_tdm_field_projection.py` | 2.07 | 4 passed |
| `tests/test_tdm_joint_noise.py` | 1.92 | 3 passed |
| `tests/test_tdm_stream_visible.py` | 0.55 | 4 passed |
| `tests/test_lab_p9_subslot.py` | 2.23 | 6 passed |
| `tests/test_lab_p9_resume.py` | 17.04 | 7 passed |
| `tests/test_lab_p9_review_regressions.py` | 13.99 | 9 passed |
| `tests/test_lab_p9_s_regressions.py` | 1.83 | 12 passed |
| `tests/test_lab_p9_t_regressions.py` | 4.45 | 12 passed |

**P8 关联回归 6 个文件（75 passed / 0 failed，含 P8 四路短例 `test_lab_p83_four_way_feedback.py`）：**

| 测试文件 | 耗时 (s) | 结果 |
|---|---|---|
| `tests/test_lab_signal_chain.py` | 1.60 | 3 passed |
| `tests/test_lab_engineering_delivery.py` | 1.98 | 17 passed |
| `tests/test_lab_engineering_acceptance.py` | 23.90 | 6 passed |
| `tests/test_lab_signal_checkpoint.py` | 6.20 | 6 passed |
| `tests/test_lab_feedback_recompute.py` | 121.51 | 40 passed, 1 warning |
| `tests/test_lab_p83_four_way_feedback.py` | 165.21 | 3 passed, 1 warning |

> 四路 pytest 覆盖短例。四路 257 槽长程基准另行执行，见第 6 节。

**静态检查与 Node 测试：**
- `uv run --no-sync ruff check .` → **`All checks passed! (exit 0)`**
- `uv run --no-sync mypy cvsim/` → **`Success: no issues found in 134 source files (exit 0)`**
- `git diff --check` → **`exit 0`**
- `node --test (Get-ChildItem tests/*.test.mjs)` → **`330 pass / 0 fail / 0 skipped`**（1.69s）

**三套隔离浏览器探针（全部在当前最终代码树单独串行执行；后两者使用 `.probe-p9-reports/` 并在汇报前清理，未覆盖旧报告）：**
- `tests/lab_p9_probe.mjs` → **`12/12 PASS`**（0 页面异常；报告已更新至 [cvsim-p9-probe.json](cvsim-p9-probe.json)）。
- `tests/lab_signal_probe.mjs` → **`43/43 PASS`**（含 `fault/repair`、0 脚本异常、0 控制台错误、0 外部请求；耗时 7m47s）。
- `tests/lab_recompute_probe.mjs` → **`51/51 PASS`**（0 脚本异常、0 控制台错误、0 外部请求；耗时 6m32s）。

## 3. 当前最终代码树 P9 双路 257 槽基准

来源：[benchmarks/benchmark_tdm_p9.py](../../benchmarks/benchmark_tdm_p9.py) → [cvsim-p9-benchmark.json](cvsim-p9-benchmark.json)（**非** P8 原四路 257 槽）。

| 模式 | 槽数 | 总耗时 (s) | 每槽耗时 (ms) | `tracemalloc` 峰值 (B) | 63/128/256 槽 `resident_bytes` | `outer_control_log` | `retained_segs` | `visible_active_ids` | `pending_windows` / `pending_controls` |
|---|---|---|---|---|---|---|---|---|---|
| P9 双路 `event_hold`（含真实槽中可见后验 + 跨槽去重 + AR(1) 噪声 + 单极点滤波） | 257 | 196.38 | 764.14 | 3,264,440 | 86,670 / 86,340 / 85,232 | 64 / 64 / 64 | 16 / 16 / 16 | 5 / 5 / 5 | 0 / 0 |
| P8 双路 `slot_hold` 对照 | 257 | 57.71 | 224.55 | 6,202,136 | 24,139 / 32,804 / 50,151 | 124 / 254 / 510 | 0 | 0 | 0 / 0 |

- 每槽开销比值：`3.40x`（来自真实因果前缀步进 + 实时槽中线性高斯条件化更新）。
- P9 完整驻留态、`outer_control_log`、`retained_segment_slots`、`pending_controls`、`visible_active_ids` 全部严格有界，且 `tracemalloc` 峰值低于 P8 双路默认路径。

## 4. 覆盖率说明（严格区分当前与旧版本）

- **当前最终代码树全量覆盖率**：**未重跑**（宿主机可用内存仅 `1.35–2.82 GB / 15.91 GB`）。
- **Linux Python 3.12 全量分批覆盖率**：**独立阻断，未完成**（原 WSL 只读查询曾挂起；按 T5 规则未修改 `~/.wslconfig`、未重启服务、未重复启动挂起进程）。
- **历史参考（仅代表 S1–S3 重构前的旧代码树，不可代替当前最终版本或 Linux 验收）**：Windows Python 3.13.5 干净 21 批 `<=150 tests/批` 曾得 2,872 passed / 12 skipped / 0 failed、`47,276 / 52,311 = 90.3749%`；WSL Python 3.12.3 仅跑通 `batch 1/7`（354 passed, 51 skipped）。

## 5. 兼容性、回滚与保留说明

- **兼容性**：未修改数据库表结构；未引入新依赖；未启用 `event_hold`、`engineering.subslot` 或 `joint_noise` 的项目 100% 走原 P8 整槽路径。旧检查点不含跨槽 `computed_control_ids` / `applied_control_ids` / `last_visible_snapshot` 时安全回退空默认值。
- **回滚**：移除新配置字段即可回退 P8 默认路径，已有实验原件保留。
- **待后续补齐**：
  1. 宿主机恢复充足内存且 WSL 可用后，在**当前最终代码树**执行 Linux Python 3.12 干净全量分批覆盖率（`>= 90%`、零失败）。
  2. 单列补测同槽多级链与跨槽正延时环的组合端到端用例。
  3. 保护项确认：`docs/architecture/cvsim-p8-closeout-probes.json`、`docs/superpowers/plans/2026-12-29-cvsim-p9-prompt.md` 与旧目录 `.probe-p8-linux-compare` 均未触碰。

## 6. 第四轮独立复核，U1 修复前

- 在 Windows 以单线程 BLAS、仓库根目录加入 `PYTHONPATH` 运行 `python -B benchmarks/benchmark_tdm_p8.py --p83-four-way-closed-loop --out docs/architecture/cvsim-p9-p83-long-closed-loop.json`。[四路原始报告](cvsim-p9-p83-long-closed-loop.json) 显示 x、p 各 257 槽，槽 129 重开，内容、记录、控制、窗口及尾部控制五项比对均通过。合计调度 510 次、生效 508 次，用时 128.8 秒，峰值工作集 193,273,856 字节。
- 27、32、72 ns 驱动延时分别在 40、45、85 ns 生效。首槽早窗交付时未暴露计算值。分段上限为 1 时正确拒绝切段。相干态的滤波矩阵在预算检查前分配，独立哨兵已拦截两种超限申请，见计划 U1。
- U2 两个双向反馈算例各检查三槽。用相同种子的零增益波形作对照，按两路复振幅和公开窗值计算每个样本的期望差，最大绝对误差 7.47e-14 以内。HD1 分别配置 5 GHz 和 20 MHz，以实际窗口权重、单极响应和每样本方差 20 构造联合条件化，10、50 ns 两次交付的模式与尾态均值和协方差最大绝对误差不超过 5.56e-16。
- WSL 列表查询已恢复，Ubuntu 启动探测在 25 秒内未返回。未重启服务或调整全局配置。当前版本的 Linux 全量及 Windows 全量仍待验证。

## 7. 第四轮收尾（U1–U3 修复与当前最终版本 Windows 分批全量覆盖率）

> 注：本节数字代表**当前最终代码树（U1–U2 修复后）**在 Windows Python 3.13.5 + Coverage.py 7.15.2 的实测结果，与第 4 节旧版覆盖率及第 6 节修复前复核严格区分。未修改 P8 默认路径，复用第 6 节 P8 四路长程报告 [cvsim-p9-p83-long-closed-loop.json](cvsim-p9-p83-long-closed-loop.json)。未重启或拉起已超时的 WSL，**Linux Python 3.12 全量分批覆盖率仍列为独立未完成阻断。**

### U1–U2 修复与红灯转绿证据
- **U1 分配前稠密矩阵预算守卫**：
  - 修复前哨兵复现（[tests/test_lab_p9_u_regressions.py](../../tests/test_lab_p9_u_regressions.py)）：4 条用例全部在 `engineering_subslot.py:1188` → `484` 分配 `400²`（1,280,000 B > 1,000,000 B）与 `3000²`（72,000,000 B > 67,108,864 B）之前被 `np.zeros` 哨兵拦截。
  - 修复：[engineering_subslot.py](../../cvsim/lab/engineering_subslot.py) 新增轻量 `_response_filter_pole`（消除初始化仅取极点时的无谓 `n²` 分配）；`_response_filter_matrices` 支持 `budget_bytes` 并在一切分配前校验 `n²×8 <= budget_bytes`；`_build_and_update_visible_stream_exact` 将 `_check_dense_alloc_budget` 移到相干/压缩分支之前并覆盖 `n_full`、`R_joint`、`K_innov`、`C_full`；`_advance_channel_samples_before` 与 [joint_noise.py](../../cvsim/tdm/joint_noise.py) `advance_joint_noise` 亦在协方差分配前检查预算。
  - 复测：`test_lab_p9_u_regressions.py`（**9/9 PASS**）、`test_lab_p9_t_regressions.py`（**12/12 PASS**，移除 `_ = dense_gaussian_condition` 占位并补充真实 `< 1e-12` 断言）、`test_tdm_joint_noise.py`（**3/3 PASS**）。
- **U2 永久回归**：
  - 零时延双向环改为正延时（HD1 `[0,8)→PM1`、HD2 `[20,28)→PM2`，`chain_delivery=2 ns`、`compute=3 ns`、`drv1=5 ns`、`drv2∈{5,12} ns`），三槽驱动时刻精确为 `18/38 ns` 与 `18/45 ns`，同种子关控制相减完整波形与 SQLite 关库重开恢复均通过。
  - HD1 直接在两只光电二极管 `pd1_m`/`pd1_p` 上配置 `5 GHz` 与 `20 MHz`，10 ns 与 50 ns 两次槽中交付均与独立稠密联合高斯参照（实际采样权重、单极响应、每样本方差 20）误差 `< 1e-12`。
  - 漂移测试诚实说明：`engineering.lo` 架构当前尚未开放 JSON `phase_drift` 字段，`test_t3_phase_drift_marks_posterior_unavailable` 为针对内部 `reference_field.drift_sources` 的运行时守卫单元测试（非工程文档端到端测试）。
- **静态检查与 Node 测试（当前最终代码树）**：
  - `uv run --no-sync ruff check .` → **All checks passed! (exit 0)**
  - `uv run --no-sync mypy cvsim/` → **Success: no issues found in 134 source files (exit 0)**
  - `git diff --check` → **exit 0**
  - `node --test (Get-ChildItem tests/*.test.mjs)` → **330 pass / 0 fail / 0 skipped**（1.58s）

### 当前最终代码树 Windows 单线程分批全量覆盖率（27/27 批，rc=0）

隔离目录 `.probe-p9-u3-cov/`（`<= 120 tests/批`、单线程 BLAS、每批独立子进程退出回收内存；未修改根目录 `.coverage`，汇报前已清理临时目录）。

- **总计**：**27/27 批全部 `rc=0`**，收集 **2,917** 条 / **291** 文件 → **`2,905 passed, 12 skipped, 0 failed`**（12 条跳过全为既有：`b04`: 1、`b05`: 3、`b27`: 8，无新增跳过）。
- **综合覆盖率（语句 + 分支）**：**`47,633 / 52,664 = 90.4470%`**（`>= 90%` 门禁通过）
  - 语句：`34,179 / 36,828 = 92.8071%`
  - 分支：`13,454 / 15,836 = 84.9583%`

**关键模块当前覆盖率：**

| 文件 | 综合覆盖率 | 语句 | 分支 |
|---|---|---|---|
| `cvsim/tdm/subslot.py` | 97.31% (253/260) | 180/182 | 73/78 |
| `cvsim/tdm/field_projection.py` | 95.29% (344/361) | 256/263 | 88/98 |
| `cvsim/tdm/joint_noise.py` | 94.97% (378/398) | 266/274 | 112/124 |
| `cvsim/tdm/stream_visible.py` | 74.30% (318/428) | 244/312 | 74/116 |
| `cvsim/lab/engineering_subslot.py` | 89.78% (1598/1780) | 1168/1248 | 430/532 |
| `cvsim/lab/engineering_run.py` | 89.20% (1874/2101) | 1355/1467 | 519/634 |
| `cvsim/lab/experiment_session.py` | 92.46% (711/769) | 504/533 | 207/236 |
| `cvsim/lab/experiment_api.py` | 85.73% (787/918) | 604/686 | 183/232 |

**27 批明细（全部 `rc=0`）：**

| 批次 | 可用内存 | 耗时 (s) | 用例/文件 | 结果 |
|---|---|---|---|---|
| b01 | 2.47 GB | 139.0 | 104 / 7 | 104 passed |
| b02 | 2.33 GB | 7.6 | 104 / 2 | 104 passed |
| b03 | 2.41 GB | 63.9 | 114 / 9 | 114 passed |
| b04 | 2.38 GB | 122.9 | 116 / 8 | 115 passed, 1 skipped |
| b05 | 2.07 GB | 21.8 | 117 / 15 | 114 passed, 3 skipped |
| b06 | 2.01 GB | 64.7 | 116 / 4 | 116 passed |
| b07 | 2.13 GB | 29.6 | 117 / 10 | 117 passed |
| b08 | 1.98 GB | 9.9 | 97 / 7 | 97 passed |
| b09 | 2.05 GB | 34.6 | 79 / 6 | 79 passed |
| b10 | 1.96 GB | 56.1 | 120 / 8 | 120 passed |
| b11 | 2.12 GB | 13.5 | 109 / 8 | 109 passed |
| b12 | 2.09 GB | 9.6 | 92 / 5 | 92 passed |
| b13 | 2.02 GB | 9.8 | 108 / 3 | 108 passed |
| b14 | 1.97 GB | 120.8 | 118 / 13 | 118 passed |
| b15 | 2.75 GB | 236.0 | 107 / 7 | 107 passed |
| b16 | 2.88 GB | 322.8 | 119 / 14 | 119 passed |
| b17 | 3.50 GB | 129.2 | 119 / 31 | 119 passed |
| b18 | 3.16 GB | 133.6 | 118 / 10 | 118 passed |
| b19 | 3.45 GB | 53.1 | 112 / 11 | 112 passed |
| b20 | 3.26 GB | 214.2 | 113 / 16 | 113 passed |
| b21 | 3.20 GB | 41.0 | 117 / 10 | 117 passed |
| b22 | 3.27 GB | 33.1 | 118 / 12 | 118 passed |
| b23 | 3.32 GB | 17.5 | 107 / 9 | 107 passed |
| b24 | 3.34 GB | 25.5 | 118 / 30 | 118 passed |
| b25 | 3.17 GB | 46.9 | 112 / 18 | 112 passed |
| b26 | 3.30 GB | 318.8 | 110 / 14 | 110 passed |
| b27 | 2.64 GB | 23.6 | 36 / 4 | 28 passed, 8 skipped |

### 剩余未完成阻断
- **Linux Python 3.12 全量分批覆盖率**：WSL Ubuntu 启动探测已超时（未重复拉起或重启，未改 `~/.wslconfig`），独立列为未完成项，待环境恢复后在最终代码树按需复跑。
- **`engineering.lo` 工程文档级随机相位漂移字段**：当前 schema 尚不支持从 JSON 直接配置 `phase_drift`，运行时 `reference_field.drift_sources` 守卫已测。
- **保护项确认**：未提交、未推送、未触发远程 CI、未启动 P10；`cvsim-p8-closeout-probes.json`、`cvsim-p9-p83-long-closed-loop.json`、既有探针与 `.probe-p8-linux-compare` 均完整保留。

## 8. U1 至 U3 交付后的独立复核

重新运行 U、T 和联合噪声测试，24 项通过。第 7 节 27 批汇总为 291 个文件、2,917 条测试、2,905 通过、12 跳过，覆盖率按 47,633 / 52,664 复算为 90.4470%。

`engineering.lo` 没有 `phase_drift` 字段，但工程实验已有 `start.processes` 入口。以 AR(1) 绑定 `lo1.phase` 后，运行时参考场携带漂移，静态通道的参考场没有漂移记录。槽 0 的 HD1 记录从 1.7561604025373196 变为 1.7436605610919294，10 ns 和 40 ns 的后验仍为 `available`。随后三槽仍有同样误报。固定 0.5 rad 过程也携带来源信息，应区分已知固定相位和隐藏随机相位。详见计划 V1、V2。该缺陷待修，Linux 全量仍待验证。

## 9. 第五轮收尾（V1–V2 运行时本振漂移修复与当前最终版本 Windows 分批全量覆盖率）

> 本节数字代表 **V1–V2 修复后的当前最终代码树**（Windows Python 3.13.5 + Coverage.py 7.15.2），与第 7 节（U1–U2 版本：2,917 条 / 90.4470%）及更早版本严格区分。未新增 `engineering.lo` 字段，未修改 WSL、系统设置或既有探针，未提交/推送/触发远程 CI/启动 P10。

### V1–V2 修复与红灯转绿
- **根因**：此前仅检查静态 `ch.reference_field.drift_sources`，未检查运行时 `propagate_reference` 返回的 `refs[cid].drift_sources`；且 `use_subslot` 分支未将 `advance_processes` 推进后的 `ProcessState` 写回 `run_state.process_state`，导致 `cached_slot` 始终为 `None`。
- **修复**：
  - [engineering_subslot.py](../../cvsim/lab/engineering_subslot.py)：新增 `_is_hidden_random_lo_drift(drift_sources, process_state)` 与 `_resolve_lo_refs(...)`（保留 `resolve_lo_phases` 原签名兼容）。仅当绑定到该通道参考场的 `drift_sources` 含非零权重随机源（`ar1` 且 `sigma > 0 or initial_std > 0`、`independent` 且 `sigma > 0`、或无定义来源）时返回 `True`；`fixed`、`trajectory`、零噪声 `ar1`、无关过程与无过程均保持 `False`（不误禁）。在 `_prepare_slot_context` 中按槽增量调用 `advance_processes` 并通过 `SubslotStepOutput.process_state` 带回。
  - [experiment_session.py](../../cvsim/lab/experiment_session.py)：在 `use_subslot` 分支将 `sub_out.process_state` 写回 `RunState.process_state`，使 `cached_slot` 正确递增（`0 → 1 → 2`）并在 SQLite 恢复后保留，不再每步重放全历史。
- **红灯复现（[tests/test_lab_p9_v_regressions.py](../../tests/test_lab_p9_v_regressions.py)）**：
  - `test_v1_ar1_lo_drift_marks_posterior_unavailable_not_available`：`AssertionError: t=10ns wrongly available`。
  - `test_v2_hidden_drift_sqlite_resume_and_cached_slot[slot/mid_slot_deliver]`：`AssertionError: assert None == 2`（`cached_slot` 为 `None`）。
- **修复后定向验证（逐文件独立进程、单线程 BLAS，9 文件 74/74 PASS）**：
  - `tests/test_lab_p9_v_regressions.py`: **5 passed** (4.36s) — 覆盖 `10/40/50 ns` 与全部 4 槽 `posterior_unavailable` 且无相位数值泄漏、固定 `0.5 rad` / 无关过程 / 零噪声 AR(1) 均保持 `available`、整槽与槽中 `10 ns` SQLite 重开波形一致且 `cached_slot` 递增保留、真实 FastAPI `step_slot` / 详情 API / 导出 JSON 一致（`last_available_s=0.0`、`cutoff_s=40e-9`、导出不含随机相位）。
  - `tests/test_lab_p9_u_regressions.py`: **9 passed** (3.79s)
  - `tests/test_lab_p9_t_regressions.py`: **12 passed** (4.62s)
  - `tests/test_lab_p9_s_regressions.py`: **12 passed** (2.39s)
  - `tests/test_lab_p9_review_regressions.py`: **9 passed** (12.55s)
  - `tests/test_lab_p9_subslot.py`: **6 passed** (1.90s)
  - `tests/test_lab_p9_resume.py`: **7 passed** (15.53s)
  - `tests/test_lab_reference_interference.py`: **8 passed** (7.61s)
  - `tests/test_lab_signal_checkpoint.py`: **6 passed** (7.20s)
- **静态检查**：`ruff check .` → **All checks passed!**；`mypy cvsim/`（134 文件）→ **0 errors**；`git diff --check` → **exit 0**。

### 当前最终代码树 Windows 单线程分批全量覆盖率（27/27 批，rc=0）

隔离目录 `.probe-p9-v2-cov/`（`<= 120 tests/批`、单线程 BLAS、每批独立子进程退出回收内存；未触碰根目录 `.coverage`，汇报前已清理）。

- **总计**：**27/27 批全部 `rc=0`**，收集 **2,922** 条 / **292** 文件 → **`2,910 passed, 12 skipped, 0 failed`**（12 条均为既有跳过：`b04`: 1、`b05`: 3、`b27`: 8）。
- **综合覆盖率（语句 + 分支）**：**`47,698 / 52,749 = 90.4245%`**（`>= 90%` 门禁通过）
  - 语句：`34,219 / 36,877 = 92.7923%`
  - 分支：`13,479 / 15,872 = 84.9231%`
- **关键文件**：
  - `cvsim/tdm/subslot.py`: **97.31%** (253/260) | stmts 180/182 | br 73/78
  - `cvsim/tdm/field_projection.py`: **95.29%** (344/361) | stmts 256/263 | br 88/98
  - `cvsim/tdm/joint_noise.py`: **94.97%** (378/398) | stmts 266/274 | br 112/124
  - `cvsim/tdm/stream_visible.py`: **74.30%** (318/428) | stmts 244/312 | br 74/116
  - `cvsim/lab/engineering_subslot.py`: **89.11%** (1661/1864) | stmts 1207/1296 | br 454/568
  - `cvsim/lab/engineering_run.py`: **89.20%** (1874/2101) | stmts 1355/1467 | br 519/634
  - `cvsim/lab/experiment_session.py`: **92.47%** (712/770) | stmts 505/534 | br 207/236
  - `cvsim/lab/experiment_api.py`: **85.73%** (787/918) | stmts 604/686 | br 183/232
- **剩余未验证项**：**Linux Python 3.12 全量分批覆盖率**仍因 WSL 启动探测超时而未完成（未重复拉起或修改全局配置）。

## 10. V1、V2 交付后的独立复核

S、T、U、V 四组 38 项回归全部通过。Ruff、mypy（134 文件）和 `git diff --check` 通过。按第 9 节语句和分支数据复算为 47,698 / 52,749，即 90.4245%。实测 AR(1) 隐藏本振漂移和固定 0.5 rad 的 10、40、50、80 ns 后验状态均符合预期。前两槽测量值保持不变，过程缓存槽号依次为 0 和 1。

额外逐一检查过程类型时，独立随机源、给定轨迹和固定值的判定正确。`none` 和 `zero` 在过程模块按固定常量采样，在槽内路径却被当作隐藏随机相位。两种配置会误报后验不可用，待 W1 修复。

## 11. 第六轮收尾（W1–W2 固定值过程别名修复与当前最终版本 Windows 分批全量覆盖率）

> 本节数字代表 **W1–W2 修复后的当前最终代码树**（Windows Python 3.13.5 + Coverage.py 7.15.2），与第 7 节（U1–U2：2,917 条 / 90.4470%）和第 9 节（V1–V2：2,922 条 / 90.4245%）严格区分。未修改 WSL、服务、既有探针或无关提交 `5d7c452`，未提交、推送、触发远程 CI 或启动 P10。

### W1–W2 修复与红灯转绿
- **根因**：`cvsim/tdm/processes.py` 的 `_KINDS` 中 `fixed`、`none`、`zero` 同为已知确定性常量，`cvsim/lab/engineering_subslot.py:_is_hidden_random_lo_drift` 漏列 `"none"` 与 `"zero"`，将其误判为未知来源并报 `posterior_unavailable`。
- **最小修复**：[engineering_subslot.py](../../cvsim/lab/engineering_subslot.py) 中仅将 `elif kind in ("fixed", "trajectory"):` 扩展为 `elif kind in ("fixed", "none", "zero", "trajectory"):` 并同步更新 docstring；保留未知 `kind`、未知 `id`、无定义来源和实际随机源（非零噪声 `ar1`/`independent`）的保守判定；原接口与默认路径不变。
- **红灯复现（[tests/test_lab_p9_v_regressions.py](../../tests/test_lab_p9_v_regressions.py)）**：新增参数化回归覆盖全部 6 种合法 `kind` 与未知来源，修复前精准复现 4 条失败（`none`/`zero` 均误报 `posterior_unavailable`）。
- **修复后定向验证（逐文件独立进程、单线程 BLAS）**：
  - `tests/test_lab_p9_v_regressions.py`: **17 passed** (10.73s) — 含 `fixed`/`none`/`zero` 两槽测量值、可见均值与协方差等价、`trajectory`、零/非零噪声 `independent` 与 `ar1`、未知来源保守处理。
  - `tests/test_lab_reference_interference.py`: **8 passed** (7.58s)
  - `tests/test_lab_signal_checkpoint.py`: **6 passed** (6.68s)
  - `tests/test_tdm_processes.py`: **9 passed** (3.08s)
- **静态检查**：`ruff check .` → **All checks passed! (exit 0)**；`mypy cvsim/`（134 源文件）→ **0 errors**；`git diff --check` → **exit 0**。

### 当前最终代码树 Windows 单线程分批全量覆盖率（27/27 批，rc=0）

隔离目录 `.probe-p9-w2-cov/`（`<= 120 tests/批`、单线程 BLAS、每批独立子进程退出回收内存；未修改根目录 `.coverage`，汇报前已清理）。

- **总计**：**27/27 批全部 `rc=0`**，收集 **2,934** 条 / **292** 文件 → **`2,922 passed, 12 skipped, 0 failed`**（12 条均为既有跳过：`b04`: 1、`b05`: 3、`b27`: 8，无新增跳过）。
- **综合覆盖率（语句 + 分支）**：**`47,716 / 52,749 = 90.4586%`**（`>= 90%` 门禁通过）
  - 语句：`34,227 / 36,877 = 92.8139%`
  - 分支：`13,489 / 15,872 = 84.9861%`

**关键模块当前覆盖率：**

| 文件 | 综合覆盖率 | 语句 | 分支 |
|---|---|---|---|
| `cvsim/tdm/subslot.py` | 97.31% (253/260) | 180/182 | 73/78 |
| `cvsim/tdm/field_projection.py` | 95.29% (344/361) | 256/263 | 88/98 |
| `cvsim/tdm/joint_noise.py` | 94.97% (378/398) | 266/274 | 112/124 |
| `cvsim/tdm/stream_visible.py` | 74.30% (318/428) | 244/312 | 74/116 |
| `cvsim/lab/engineering_subslot.py` | 89.97% (1677/1864) | 1214/1296 | 463/568 |
| `cvsim/lab/engineering_run.py` | 89.20% (1874/2101) | 1355/1467 | 519/634 |
| `cvsim/lab/experiment_session.py` | 92.47% (712/770) | 505/534 | 207/236 |
| `cvsim/lab/experiment_api.py` | 85.73% (787/918) | 604/686 | 183/232 |

**27 批明细（全部 `rc=0`）：**

| 批次 | 可用内存 | 耗时 (s) | 用例/文件 | 结果 |
|---|---|---|---|---|
| b01 | 2.17 GB | 152.9 | 104 / 7 | 104 passed |
| b02 | 2.34 GB | 7.8 | 104 / 2 | 104 passed |
| b03 | 2.35 GB | 66.8 | 114 / 9 | 114 passed |
| b04 | 2.38 GB | 116.4 | 116 / 8 | 115 passed, 1 skipped |
| b05 | 2.47 GB | 18.3 | 117 / 15 | 114 passed, 3 skipped |
| b06 | 2.51 GB | 70.0 | 116 / 4 | 116 passed |
| b07 | 2.50 GB | 31.7 | 117 / 10 | 117 passed |
| b08 | 2.63 GB | 10.6 | 97 / 7 | 97 passed |
| b09 | 2.61 GB | 34.0 | 79 / 6 | 79 passed |
| b10 | 2.73 GB | 58.3 | 120 / 8 | 120 passed |
| b11 | 2.73 GB | 11.8 | 109 / 8 | 109 passed |
| b12 | 2.68 GB | 10.1 | 92 / 5 | 92 passed |
| b13 | 2.65 GB | 10.8 | 108 / 3 | 108 passed |
| b14 | 2.63 GB | 138.5 | 118 / 13 | 118 passed |
| b15 | 2.69 GB | 300.9 | 107 / 7 | 107 passed |
| b16 | 2.71 GB | 383.9 | 119 / 14 | 119 passed |
| b17 | 2.69 GB | 133.7 | 119 / 31 | 119 passed |
| b18 | 2.81 GB | 146.1 | 111 / 9 | 111 passed |
| b19 | 2.77 GB | 30.6 | 112 / 11 | 112 passed |
| b20 | 2.79 GB | 157.5 | 114 / 16 | 114 passed |
| b21 | 3.37 GB | 107.9 | 105 / 11 | 105 passed |
| b22 | 3.07 GB | 22.2 | 118 / 7 | 118 passed |
| b23 | 2.97 GB | 35.8 | 117 / 14 | 117 passed |
| b24 | 2.90 GB | 28.5 | 120 / 22 | 120 passed |
| b25 | 3.08 GB | 82.5 | 116 / 25 | 116 passed |
| b26 | 2.30 GB | 356.6 | 103 / 14 | 103 passed |
| b27 | 2.29 GB | 14.3 | 62 / 6 | 54 passed, 8 skipped |

- **剩余未验证项**：**Linux Python 3.12 全量分批覆盖率**仍因 WSL 启动探测超时而未完成。
