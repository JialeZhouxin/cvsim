# CVSim P6 验收与性能基线

记录日期：2026-12-18（Asia/Shanghai）；工作区：`E:\02_Projects\turingQ\cv-photonic-notes`。
本文件记录 P6 六项工作的实现边界、审查修复结果、测试证据、性能对比、失败与未覆盖范围，
以及文档与代码的冲突点。工作树保留本次改动，未提交、未推送。

## 1. 环境、分支与计划缺口

| 项 | 记录 |
|---|---|
| 平台 / Python | Windows 10（`win32`），Git Bash；Python 3.13.5，numpy 2.5.1；`.venv` + `uv run --no-sync` |
| 分支 / HEAD | `feat/cvsim-p5-engineering`，`efc40a5`（工作树保留 P6 改动） |
| 架构依据 | `docs/cvsim-system-architecture.md` 第 14/15 章验收编号 V07c、V11a、V11b、V12、V15 |
| P6 详细开发计划 | **未找到**：已在仓库、当前分支、stash、父目录与历史会话中检索，无独立的 P6 详细计划文件；本次按总体架构第 14/15 章与 P5 基线、现有 TDM/Lab 代码约定拆解批次。若后续补入正式 P6 计划，需要对照本记录复核接口命名与范围 |
| 旧基线 | 保留 `docs/architecture/cvsim-p5-baseline.md` 与旧测试/实验 schema 兼容，不覆盖旧文档 |
| 范围声明 | 所有输入参数均为合成参数，仅用于软件验证 |

## 2. 批次 0：多通道延迟交付串槽修复

**根因**：`cvsim/lab/engineering_run.py` 的 `advance_lab_engineering` 对非主通道或延迟交付，
此前在后续槽交付时用当前循环槽的 `x_sample`、`measured_s`、`window` 构造公开记录，
导致延迟到槽 `t+1` 交付的槽 `t` 记录串用了当前槽的值。

**修复与加固**：

- 生产每个槽的通道记录时，把 `record_id/slot/device/value/measured_s/available_s/window/quantized/saturated/block`
  一次性写入 `pending_entry`；主通道沿用 `advance_engineering` 的交付顺序，次通道按
  `(available_s, slot, record_id)` 排序交付，不再读取当前循环变量。
- 旧 P5 检查点的次通道 `pending` 缺少新字段时，支持从旧波形块按响应模型反推理想样本
  （非量化的 `identity` / `single_pole` 含递推一致性校验）；量化、FIR、样本不一致或无法可靠恢复时
  显式抛出 `legacy_pending_unrecoverable`，不再静默默认 `value=0.0`。`measured_s/window` 等字段
  可从旧块或槽周期恢复，类型非法时抛结构化 `EngineeringLabError`。
- 波形列新增 `sample_indices`（量化和模拟两条路径），供固定记录窗口重提取使用。
- 新增统一响应模型构造函数 `build_response_model`，避免通道构造与局部覆盖时遗留旧字段。
- 新增 `reextract_window_rows(run, block, *, windows=None, channel_id=None)`：
  从已存波形块重建 `SampleBlock` 并调用 `extract_windows`，不重做光学、滤波、ADC 或随机抽样；
  数组长度、类型非法抛 `EngineeringLabError`；窗口统一按槽内相对语义处理，越界或非法窗口返回
  `valid=False` 行，校准元数据使用块内 `block["calibration"]`；旧块缺少 `sample_indices` 时按
  `origin_s/drift/jitter` 反推索引，无法唯一匹配时抛 `sample_index_unresolved`。
- `advance_lab_engineering` 入口校验传入 `slot` 与状态游标一致、`slot_end_s` 与槽周期一致、
  理想样本为有限实数；清理只写不读的 `pending_blocks` 死代码并修正函数签名格式。

**证据**：`tests/test_lab_engineering_delivery.py`（11 项）覆盖 3 ns 短延迟、83 ns 跨槽队列、
检查点往返、旧格式 pending 恢复、量化旧块显式拒绝、量化且保留波形次通道延迟、数组截短/非法输入、
窗口边界与坐标语义、块校准元数据、旧块索引反推、入口游标与 `slot_end_s` 校验。

## 3. 各批次实现、审查修复与边界

### 3.1 V11a 增量重算

- **文件**：`cvsim/tdm/incremental.py`；测试 `tests/test_tdm_incremental.py`（14 项）。
- **接口**：`INCREMENTAL_VERSION`、`Change`、`Invalidation`、`IncrementalCache`、
  `IncrementalResult`、`IncrementalRunner`、`compare_runs`、`compute_invalidation`、
  `dependency_key`、`replace_parameter`。
- **行为与审查修复**：
  - 依赖键分层：`design/model/precision/clock/inputs/random/observation/history/budget_bytes/time_range`。
  - `enabled=False` 对所有类别优先走严格全量回退，返回 `mode="full"`、
    `fallback_reason="incremental_disabled"`，`layout/window` 不再绕过开关返回缓存成功。
  - 启用状态下 `Change(category="window")` 在 TDM 层显式抛
    `IncrementalError(code="window_change_unsupported")`，不伪装成成功缓存；窗口重提取由 Lab 层
    `reextract_window_rows` 负责，避免 `cvsim.tdm` 反向依赖 `cvsim.lab`。
  - 布局变化直接复用全部物理与检查点，返回 `mode="cached"` 与命中列表。
  - 参数变化与未来增益策略从有效检查点恢复，只重算实际受影响的槽；`effective_slot=0` 也走同语义并与全量一致。
  - 延时路由、共享噪声过程串行历史、拓扑变化回退严格全量并记录对应原因；真实拓扑变化测试
    严格断言 `mode="full_fallback"`、`fallback_reason="topology_changed"`。
  - `compare_runs` 新增事件序列与矩窗口结果比较（`events_equal`、`event_count_equal`、
    `events_max_diff`、`moment_keys_equal`、`moment_windows_equal`、`moment_results_equal`、
    `moment_max_diff`），并纳入 `matches` 与 `verify=True`。
  - 输入校验：延时值严格整数校验（拒绝 `1.9`、`True`），未知实例/参数返回结构化错误码，
    编译错误统一包装为 `IncrementalError`。
  - 检查点与缓存：快照键使用完整依赖指纹加槽号；运行器实际通过缓存读取快照，不再双重保存；
    默认 `checkpoint_slots=None` 只保存槽 0，显式传入检查点按需保存；重放统计如实报告
    `recomputed_from_slot`、`reused_slots`，并新增 `replayed_slots`、`recomputed_slots`。
- **未覆盖**：TDM 运行器不支持直接修改窗口，需要 Lab 层固定波形记录；未专门复跑 V13a 资源对照；
  共享过程与延时路由保持全量回退；未改变 `cvsim.tdm.runtime` 默认执行路径。

### 3.2 V07c 严格分组

- **文件**：`cvsim/tdm/grouping.py`；测试 `tests/test_tdm_grouping.py`（18 项）。
- **接口**：`GroupingError`（新增结构化 `code`）、`MergeRecord`、`SplitResult`、
  `GroupedState`、`GroupedRunResult`、`run_grouped`。
- **行为与审查修复**：
  - 独立源与初始延时真空各自成组；单输入门保留组；多输入门先合并全部输入组完整协方差，
    再做局部高斯门更新；同一组二输入门计 `same_group_merge_count`。
  - 仅当组间**完整交叉协方差块逐元素精确为 0** 时才允许拆分；不做容差判断、不自动清零弱关联；
    `1e-300` 弱关联反例、单零条目、TMSV 纠缠均拒绝拆分或保持合并。
  - `gate_impl` 支持 `local`/`dense` 对应门实现；`check_policy` 支持 `strict`/`slot`
    对应状态校验；非法值以及 `config.processes`、前馈计划显式抛结构化 `GroupingError`。
  - 新增 `GroupedState.validate_group`/`validate` 不确定度校验。
  - `merge_events`/`split_attempts` 明细上限各 256 条，保留精确总计数和截断标记，避免长运行无限增长。
  - 测试改为严格逐键逐值读数比较，sample 测试使用真正 `mode="sample"`；补充配置拒绝、
    有界历史、拆分后再合并、长运行诊断上限与稠密等价测试。
- **未覆盖**：不支持前馈计划和 `config.processes`（显式拒绝）；组状态容器是独立可选路径，不替换默认稠密运行时。

### 3.3 V11b 局部精算

- **文件**：`cvsim/lab/engineering_local.py`；测试 `tests/test_lab_engineering_local.py`（12 项），
  旧检查点兼容与窗口重提取另见 `tests/test_lab_engineering_delivery.py`。
- **接口**：`LocalRefinementError`（带 `code/message/details`）、`LocalRefinementResult`、
  `FeedbackRefinementResult`、`recompute_lab_engineering_range`、`recompute_lab_engineering_full`、
  `recompute_engineering_feedback`、`full_engineering_feedback`。
- **行为与审查修复**：
  - 从 `<= start_slot` 的最大检查点恢复响应滤波状态、交付队列等；样本由调用方传入
    `ideal_samples_by_slot`；无检查点时显式回退全量并标记原因。
  - `_grid_changed` 比较时钟采样参数及 `start_slot..stop_slot` 全部槽的网格，修复仅检查
    `start_slot` 导致的漏判；`40ns -> 60ns` 在槽 0 起始也能正确标记 `grid_changed=True`。
  - 覆盖 `response_plan` 时通过 `build_response_model` 完整重建响应模型（含 `pole/tail_samples/
    delay_samples/version/content_hash`）；非法类型或 `response_plan=None` 返回稳定 `LocalRefinementError`。
  - 支持非零 `origin_s` 与 `drift` 的时钟对齐；响应模型无法离散化或与时钟周期不兼容时显式返回
    `response_clock_incompatible`，不泄漏底层裸错误。
  - 检查点校验 `LabEngineeringState.state.slot == key` 与 `EngineeringRunState.slot == key`；
    feedback 每步推进校验状态槽与目标槽一致；错位检查点抛结构化错误。
  - Lab 测试覆盖网格变化、响应模型完整重建、非零 origin/drift、错位检查点，并通过运行时注入
    ADC、控制调度和可见后验构造非空局部/全量对照；默认工程配置 visible 为 `None` 已明确断言原因。
- **未覆盖**：工程 JSON 接收链直接声明 `adc` 仍会被 `bind_engineering`/接收链拒绝，
  ADC 路径测试通过向已准备通道注入 `AdcSpec` 验证；工程 JSON 没有 visible prior 配置字段，
  可见后验通过注入 `visible_prior/visible_H` 验证；控制路径通过 `engineering.slot_controls` 验证；
  结果中的 `original_unchanged` 字段为路径约定返回值，输入未变由测试独立校验；未专门复跑 V13a 资源对照。

### 3.4 V12 受控近似

- **文件**：`cvsim/tdm/approximation.py`；测试 `tests/test_tdm_approximation.py`（8 项）。
- **接口**：证据等级常量、`ApproximationPolicy`、`ApproximationReport`、`ApproximationOutcome`、
  `NumericalEvidence`、`evidence_sufficient`、`assert_evidence`、`db_tolerance_to_variance_ratio`、
  `evaluate_numerical`、`cross_block_bound`、`decouple_state`、`decouple_with_gates`。
- **行为与审查修复**：
  - 严格全量路径仍是默认；近似只按声明组丢弃组间交叉协方差块，不改输入状态。
  - 入口统一校验协方差有限、对称并满足物理性（`V + iΩ/2` 半正定），拒绝非对称、非有限、
    非物理输入；`cross_block_bound`/`decouple_state`/`decouple_with_gates` 使用同一份已验证对称化矩阵；
    SVD 失败或非有限奇异值包装为 `ApproximationError`。
  - 误差界按 `|Δ(wᵀVw)| ≤ Σ_{i<j} 2‖C_ij‖₂‖w_i‖‖w_j‖` 计算；`decouple_with_gates`
    先校验辛门并累计 `S_total`，把最终目标权重拉回近似切面后评估。
  - 证据等级顺序为 `mathematical_equivalence > bounded_approximation > numerical_comparison >
    empirical > unverified`；未验证证据不能满足经验证据门槛，数值/抽样吻合不会被提升为上界证明。
  - 容差、证据要求、声明域违例按策略 `fallback_strict`、`tighten` 或 `refuse`；严格回退返回原状态副本。
- **未覆盖**：只针对高斯协方差组间块切面，不处理非高斯态或一般通道近似；前馈增益测试只构造随增益变化的
  权重向量，未接入真实前馈仿真或工程模型；未做目标模型的独立严格全量对照。

### 3.5 V15 跨表示扩展

- **文件**：`cvsim/cross_rep.py`（根级模块，不进入任一表示包，不改各表示 `__all__`）；
  测试 `tests/test_tdm_cross_representation.py`（21 项）。
- **接口**：`TruncationPolicy`、`ConversionReport`、`ConversionResult`、`ComparableMoments`、
  `MeasurementDistribution`（新增 `warnings`）、`CrossRepResult`、`CrossRepresentationError`、
  `GateOp`、`permute_modes`、`gaussian_to_bosonic`、`bosonic_to_gaussian`、`gaussian_to_fock`、
  `bosonic_to_fock`、`fock_to_gaussian`、`convert_state`、`comparable_moments`、
  `measurement_distribution`、`apply_cross_rep_gate`、`run_cross_representation_program`。
- **行为与审查修复**：
  - 转换方向：Gaussian↔单分量 Bosonic 精确；多分量 Bosonic→Gaussian 默认拒绝，
    `allow_moment_projection=True` 才做显式矩投影并报告信息损失；Gaussian/Bosonic→Fock
    走截断核并报告 `truncation_tail`、按 `warn_tail/fail_tail` 警告、拒绝或接受；
    Fock→Gaussian 默认要求 `allow_lossy=True`，否则拒绝并返回稳定错误码。
  - Fock trace 统一校验：非有限、负数或显著大于 1 返回 `nonphysical_moments`，零 trace 返回
    `zero_trace`，不再绕过 `fail_tail` 或误分类为截断超限。
  - Bosonic/Gaussian 权重与矩先做有限性校验，非有限权重返回 `nonphysical_weights`，
    避免 NaN 比较失效或除零警告。
  - `normalize=False` 的 Fock 非归一化矩请求显式拒绝（`unnormalized_fock_moments`），
    默认 `normalize=True` 行为保持一致。
  - `TruncationPolicy` 统一作用于 Gaussian/Bosonic/Fock PNR 与 Fock 零差：超 `fail_tail`
    抛 `truncation_budget_exceeded`，超 `warn_tail` 写入 `MeasurementDistribution.warnings`。
  - 模式排序统一按 `mode_order[j] == 放到新位置 j 的旧模式`；`run_mode="state"` 目标与来源相同时
    也执行 `mode_order` 重排并返回完整转换报告；`moments/measure` 统一校验非法 `target_rep`；
    多模 Fock 在 `measure` 模式显式返回 `unsupported_measurement`。
  - Fock 门的参数解析与底层异常包装为 `CrossRepresentationError`，`FockDensity` 两模执行
    `phase/displace/squeeze` 返回 `unsupported_gate`；Fock 零差基于 trace 归一化矩计算，
    与 `comparable_moments` 一致。
  - 补测试覆盖 Bosonic 到 Fock 模式排序、Bosonic 置换、多分量矩、FockDensity 分束器拒绝、
    多模零差拒绝、非法 `target_rep`、NaN 权重、trace 异常、policy 超限、同表示重排与门异常包装。
- **未覆盖**：Fock 转换核只支持 1..2 模；Fock→Bosonic 显式拒绝；Bosonic 单一复中心分量不能直接转实高斯均值；
  Fock 零差仅 1 模，Fock 分束器仅纯态 2 模；未实现 TDM/Lab 子网中按器件/表示分发 Fock/Bosonic 子网；
  未实现 3 模以上稠密 Fock 跨表示矩。

## 4. 性能对比

基准脚本：`benchmarks/benchmark_tdm_p6.py`（schema `cvsim_p6_benchmark_v2`）；
归档：`docs/architecture/cvsim-p6-benchmark.json`。运行命令：

```bash
uv run --no-sync python -m benchmarks.benchmark_tdm_p6 \
  --out docs/architecture/cvsim-p6-benchmark.json
```

本机实测（2026-12-18，5 次重复，中位数；未额外预热；时间依赖主机负载，仅作记录不设硬门槛；
5 次样本下 p95 接近最大值）：

| 对比项 | 配置 | 严格/基线路径 | 新路径 | 结果与说明 |
|---|---|---|---|---|
| 增量重算 vs 全量 | 两路径环，48 槽，参数变化从槽 24 生效 | 全量参考 94.39 ms | runner 构建 80.67 ms；冷 apply 41.89 ms；计划缓存命中 apply 46.95 ms | 单次 apply 冷/缓存命中加速 2.25x / 2.01x；但首次端到端 `runner_setup + apply` 为 124.17 ms，约 0.76x 全量，两次变更累计 171.12 ms；`recomputed_from_slot=24`、`reused_slots=24`，`verified_matches_full=true`；计划缓存命中并非结果缓存 |
| 严格分组 vs 稠密（独立通道） | 4 路独立通道 × 6 槽，最终 24 模 | 稠密 20.77 ms；单矩阵协方差 18432 B | 分组 34.59 ms；分组协方差 768 B | 时间约 0.60x（严格配置校验等开销使小规模分组更慢），V 最大绝对差 0.0；峰值协方差字节降低 24 倍（24 组、0 合并、0 拆分） |
| 严格分组 vs 稠密（合并与拆分） | 4 路 × 3 槽，theta=0 分束器合并后自动零块拆分 | 稠密 14.80 ms；单矩阵协方差 4608 B | 分组 10.33 ms；峰值分组协方差 512 B | 时间 1.43x；峰值协方差字节降低 9 倍；`merge_count=6`、`split_count=6`，V 最大绝对差 0.0 |
| 局部精算 vs 全量 | P5 夹具，6 槽，从槽 2 精算到 6 | 同模型全量 10.43 ms | 局部 6.78 ms | 1.54x；`reused_prefix_slots=2`；记录/窗口/波形与全量一致 |
| 受控近似诊断 | 12 模 6 组，5 次重复 | 不适用耗时对比 | `decouple_state` 单次 1.54 ms；证明上界 6.33e-5，实际误差 2.54e-6 | 该调用是切面构造与误差诊断，不代表端到端加速；实际误差 ≤ 证明上界 |

基准现在记录重复数、计时时钟、CPU 数、NumPy 版本与线程环境变量，并校验 `--repeats >= 1`。

## 5. 回归与质量门

- **静态检查**：`uv run --no-sync ruff check .` 全部通过；
  `uv run --no-sync mypy cvsim/` 122 个源文件无问题；`git diff --check` 通过。
- **P6 测试文件**：6 个文件共 **84 项**全部通过
  （`test_lab_engineering_delivery.py` 11、`test_lab_engineering_local.py` 12、
  `test_tdm_incremental.py` 14、`test_tdm_grouping.py` 18、
  `test_tdm_approximation.py` 8、`test_tdm_cross_representation.py` 21）。
- **全量 Python 分批回归（修复后）**：按 `docs/agents/batched-pytest.md` 分 6 批串行执行，
  共 **2365 passed, 12 skipped**（收集总数 2377；12 个 skip 为既有环境跳过）：

| 批次 | 用例数 | 结果 | 耗时 |
|---|---|---|---|
| 1 | 405 | 404 passed, 1 skipped | 207.53 s |
| 2 | 412 | 409 passed, 3 skipped | 91.03 s |
| 3 | 411 | 411 passed | 79.29 s |
| 4 | 431 | 431 passed | 163.22 s |
| 5 | 435 | 435 passed | 178.16 s |
| 6 | 283 | 275 passed, 8 skipped | 269.35 s |

- **Node 回归**：`node --test tests/*.test.mjs` 为 **261 passed, 0 failed**。
- **架构与公开 API**：`tests/test_architecture.py`、`tests/test_tdm_network.py`、
  `tests/test_public_api.py` 随全量回归通过；`cvsim.cross_rep` 放在根级，三表示包互不导入，
  各表示包 `__all__` 未改。
- **CI 查询**：开工前与收尾查询 `gh run list --limit 3` 均只见 2026-10-08 的旧 `master`
  失败记录（`37767054887`、`37739747618`、`37736654149`），与本次本地分支改动无关；
  本次未提交、未推送，没有新远端流水线。

## 6. 文档与代码冲突点 / 兼容提醒 / 剩余限制

1. **P6 详细开发计划缺失**：本次接口命名与批次拆分依据总体架构与现有代码约定；
   正式计划若存在，需要单独核对条目覆盖。
2. **Fock 压缩相位约定**：Fock 表示中 `phi` 是振幅相，等于高斯协方差旋转角的 2 倍
   （既有哨兵 `tests/test_fock_squeeze_phi.py` 锁定）。`cvsim.cross_rep` 的统一门参数采用
   高斯约定，在 Fock 门适配处乘 2；`fock_to_gaussian` 与 `comparable_moments` 直接按态的
   实际矩计算，不改变原生约定。
3. **桥接能力边界**：旧桥 `bosonic_to_fock` 只支持 1..2 模、混合 2 模与复中心混合分量为显式报错，
   且不做重归一化；`cross_rep` 包装保留该核并在外层报告 trace 亏空，未伪装成精确归一化。
4. **旧检查点兼容**：旧 P5 次通道 pending 仅对非量化 `identity`/`single_pole` 可可靠反推样本，
   量化、FIR 或不一致情况显式报 `legacy_pending_unrecoverable`；旧实验加载不会被静默改写为 0 值。
   增量检查点默认只保存槽 0，需要更多检查点时应显式传入 `checkpoint_slots`。
5. **范围限制**：TDM 层不支持直接修改积分窗（`window_change_unsupported`），窗口重提取在 Lab 层；
   V12 只覆盖高斯协方差组间块且未接入真实前馈/工程模型；V15 仅独立转换与门分发层，未接入
   TDM/Lab 子网；Lab 工程 JSON 直接声明 ADC 或 visible prior 仍受现有绑定器限制，
   测试通过运行时注入验证；P6A 未单独复跑 V13a 资源对照。这些限制均未改变默认严格全量路径与 P5 既有语义。
6. **工作树与清理**：本次未创建 `.probe-*` 或临时脚本；工作树新增/修改文件均属于 P6 实现、
   测试、基准脚本、验收记录，以及审查后的修复改动，未提交、未推送。
