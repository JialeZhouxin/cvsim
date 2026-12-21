# CVSim P7 验收与性能基线

记录日期：2026-12-19（Asia/Shanghai）；工作区：`E:\02_Projects\turingQ\cv-photonic-notes`。
本文件记录 P7 各批次实现边界、验收证据、性能对比、未验证项和文档与代码的冲突点。
本次工作保留工作树改动，未提交、未推送。

## 1. 环境、分支与计划输入

| 项 | 记录 |
|---|---|
| 平台 / Python | Windows 10（`win32`），Git Bash；Python 3.13.5，numpy 2.5.1，scipy 1.18.0；`.venv` + `uv run --no-sync` |
| 分支 / HEAD | `feat/cvsim-p5-engineering`，`1825d0f`（P6 已提交，工作树保留 P7 改动） |
| 架构依据 | `docs/cvsim-system-architecture.md` 第 7 至 15 章及 §14.2；V07c、V09b、V10b、V11a、V11b、V12、V13a、V14a/b、V15 |
| P7 计划 | `docs/superpowers/plans/2026-12-18-cvsim-p7.md`；按 T0、A1-A3、B1-B4、C1-C3 分批实施 |
| 旧基线 | 保留 `cvsim-p2-benchmark-report.json`、`cvsim-p6-baseline.md`、`cvsim-p6-benchmark.json` 等旧文件，未覆盖 |
| 范围声明 | 所有输入参数均为合成参数，仅用于软件验证；V11b 工程读数闭环未通过，已隔离 |

## 2. T0 与 P7A：冻结输入、ADC 真实配置和只读换窗

- **T0 参照**：复用 P5 的 `receiver.json`、`six_path_v1.json`、`xingqi_v1.json` 与 P4 前馈夹具；
  新增 `tests/fixtures/p7/adc_voltage_project.json`，固定无延迟、3 ns、83 ns、跨槽尾部、
  不同样本、丢样与饱和场景。独立参照分别来自手算加权积分、槽 0 连续执行和逐事件严格记录。
- **A1 ADC 从配置进入测量链**：`cvsim/tdm/engineering.py` 的 `parse_engineering` 与
  `cvsim/tdm/digitizer.py` 衔接 `adc` 配置，`cvsim/lab/engineering_run.py`、
  `engineering_checkpoint.py` 和 `engineering_state.js` 完成往返、预算与恢复。
  8 位、±5 V ADC 经真实项目 JSON 预览、创建实验、采样、检查点恢复、查波形和导出；
  码字、量程、时间戳、饱和窗口与量化值均由实际码字及标定复算。布尔位数、非法量程和缺标定拒绝；
  无 ADC 时旧夹具行为不变。
- **A2 只读换窗**：新增 `cvsim/lab/experiment_analysis.py`，`resolve_analysis_source` 锁定 HEAD
  与实际提交、设置、轮次、通道、槽范围、时钟和标定版本；按范围分批读取并报告 `truncated`。
  `analyze_windows` 调用 `reextract_window_rows`，不推进游标、不采样、不滤波、不量化、不消耗随机数；
  缺失块和未交付槽保留空值并给出原因，不补零、不反推波形。控制型窗口请求转入 B1 预览。
- **A3 离线对比界面**：新增 `analysis_state.js`、`analysis_panel.js` 并接入工程面板与 `network.css`。
  界面覆盖选区槽号、物理时间、探测器、覆盖率、原值/新值/差值并排表、独立报告 JSON/CSV；
  无波形时可查看已有结果。

## 3. P7B：预览、局部精算、前馈分支、执行与对比

- **B1 预览**：新增 `cvsim/lab/experiment_recompute.py` 的纯只读 `plan_recompute` 与
  `plan_digest`。预览返回变更摘要、最早受影响槽/事件、检查点与重放前缀、重算/输出区间、
  受影响通道与控制、配对范围、分项预算、执行方式与回退原因；不创建分支、不推进模型、
  不构造 `IncrementalRunner`、不分配完整重算结果。检查点按身份、依赖与完整性筛选，
  槽内待交付样本、损坏快照、同槽事件与已结束分支都有拒绝或回退用例。
- **B2 局部精算**：`recompute_readout` 从持久实验和冻结通道恢复，服务端从经校验的同源记录或
  严格重放提供理想样本，不接收客户端内部轨迹。默认新模型生效包含所需历史尾部，
  无法证明有限历史足够时从槽 0 开始，显式复位才清空尾部。交付范围按最后一次交付延长，
  测量槽裁切输出，未交付、无后续输入和超截止时间记录标记待交付或无效。
  网格改变且无法证明共享随机过程时只做独立结果对比；零变更复现原记录，
  无检查点明确全量回退，报告区分复用前缀、重放前缀和新模型重算槽数。
- **B3 未来策略分支与工程前馈**：
  - 原生 P4 前馈分支通过 `fork_branch(..., policy_patch=..., random_policy="same")` 实现。
    已验证生效前前缀一致、已排队旧控制不被改写、首条新指令数值正确、后续读数改变，
    并与槽 0 分段策略的逐事件严格参照一致；显式 `effective_from_slot` 支持非零生效槽及过去槽拒绝。
  - 工程读数闭环前馈需要由积分窗实际值经 `available_s` 交付并进入后续光学事件；
    现有 `parse_engineering` 对 `slot_controls` 中 `gain/offset/linear_control` 明确抛出
    `engineering_feedback_unavailable`，`plan_recompute` 标记 `requires_feedback_recompute=True`
    且 `recompute_readout` 拒绝。旧 `flip_phase` 仍解析但 `control_gain==0`，不宣称闭环。
    **V11b 带反馈项状态：能力已隔离，未通过。**
- **B4 执行、持久化、对比和导出**：
  - `POST .../recompute/execute` 经 `CommandService` 提交 `op="recompute"`，先持久 running 意图，
    执行后写 completed receipt；校验 `preview_digest`、父提交、版本与游标。旧版本报 `head_conflict`，
    同命令同内容幂等、同标识异参 `command_conflict`，预览过期 `stale_preview`（409）。
    策略写子分支；原生 P4 冻结设计参数变更新建带父来源的派生实验，工程配置冻结后的参数变更
    仅保留预览并以 `derived_experiment_unsupported` 拒绝执行；报告存 SQLite `reports` 表
    （存储 schema 版本升到 v2，v1 旧库打开时幂等迁移建表）；报告 ID 由报告内容与
    `command_id`/`request_digest` 绑定，`put_report` 对同 ID 不同内容/类型返回 `report_conflict`，
    序列化失败返回 `invalid_report_payload`，SQL 写入失败回滚且重试可成功；
    分支创建后的首提交失败会清理未提交分支行，保留崩溃窗口下同参数重试恢复；
    创建后响应丢失、写入失败 503 和并发重试只生成一份结果。
  - `GET .../recompute/reports`、`.../reports/{id}` 与 `/export?format=json|csv` 返回持久报告；
    导出包含来源、配置差异、配对依据、回退位置、checksum，且不包含内部理想轨迹字段。
  - `GET .../branches/{branch}/compare` 与前端对比视图并排显示两侧配置、测量值、差值、单位、
    有效窗口、首次分歧、配对依据和真实回退位置。对齐键含设置、轮次、通道、槽和窗口身份；
    参考面/标定缺失或不一致不算差值；独立轨迹只列各自统计并明确不作逐样本差值。
  - 浏览器探针覆盖离线换窗四行、预览、过期预览、执行报告、暂停/重启恢复、导出、刷新重开、
    策略子分支、迟到旧响应忽略、父子运行与对比、窄屏布局。

## 4. P7C：资源、支持范围与整体验收

### 4.1 C1 V13a 资源与基准

- `cvsim/tdm/budget.py` 新增 `plan_snapshot_retention`、`estimate_grouping_memory`、
  `enforce_grouping_budget`、`estimate_incremental_memory`、`enforce_incremental_budget`；
  预算覆盖工作状态、严格检查副本、分组事件、测量记录、合并/拆分复制、时间线记录/事件/矩结果、
  历史归档和按预算留存快照。小预算在 `GroupedState.with_initial_vacuum` 或
  `runtime.initialize` 前拒绝，测试用 monkeypatch 断言未发生分配。
- `cvsim/tdm/grouping.py` 保留旧完整返回模式，新增 `record_consumer`/`event_consumer` 分批消费、
  `snapshot_slots` 与 `snapshot_budget_bytes`（`latest`/`earliest` 策略、显式淘汰计数），
  每条请求记录只交付一次并计数；新增 `GroupedState.footprint_bytes`。1e-300 非零交叉块仍不拆分。
- `cvsim/tdm/incremental.py` 新增 `IncrementalRunner(snapshot_budget_bytes=...)` 与
  `run_incremental_stream` 分批时间线；快照留存受预算限制并同步清理缓存，
  时间线/结果归档与快照计入估算。旧 `IncrementalRunner` 完整返回与 `compare_runs` 行为保留。
- `cvsim/lab/engineering_local.py` 新增 `estimate_lab_state_bytes` 与
  `retain_lab_checkpoints`，按预算留存或淘汰局部精算检查点并报告，小预算先拒绝。
- 修复 `cvsim/tdm/timebase.py` 的半开网格边界浮点舍入：`12*40ns` 等槽边界不再多计一个端点样本，
  1 GS/s 与 40 ns 在 0 至 39 槽每槽稳定 40 点；新增长程网格回归。
- 基准脚本：`benchmarks/benchmark_tdm_p7.py`（schema `cvsim_p7_benchmark_v1`），接受
  `--slots`、`--out`、`--repeats`、`--warmup`，拒绝覆盖 P2/P6 旧基线。
  归档：`docs/architecture/cvsim-p7-benchmark.json`。运行命令：

```powershell
uv run --no-sync python -m benchmarks.benchmark_tdm_p7 --slots 257 514 1028 --out docs/architecture/cvsim-p7-benchmark.json
```

> **审查修复后状态（2026-12-19 复核）**：下表为审查修复前的完整基线记录，已不能直接与当前脚本逐项对比。审查后脚本在导入 numpy 前固定线程环境变量（`OMP/OPENBLAS/MKL/NUMEXPR/VECLIB` 默认 1，已有值保留），局部精算改为真实 `ExperimentStore + plan_recompute + recompute_readout` 路径，P5 四接收链恢复改为真实 SQLite 持久化、关闭重开与 `load_committed` 解码恢复并分列耗时，快照预算改用预检上界，增量基准新增真实 `bounded_apply` 复用场景；非 Windows 平台的隔离进程峰值返回带原因的 `skipped`，不伪报。完整 `--slots 257 514 1028 --repeats 3 --warmup 1` **本次未重跑**；仅完成小规模冒烟：真实持久局部精算 `_bench_local(repeats=1)` 得到 `optical_replay_slots=7`、`new_model_slots=6`、`cached_hit_slots=0`，与同模型同网格全量对照一致；四接收链 4 槽、槽 2 恢复冒烟中，中断恢复与不中断内容 SHA-256 前 12 位均为 `886870e15753`，记录与窗口一致，恢复墙钟 65.2 ms、编码 4.5 ms、解码 39.4 ms、提交 15.8 ms、继续运行 73.5 ms。下表历史完整运行记录保留作过程证据，不冒充审查后实测。

原完整运行命令为 `--slots 257 514 1028 --repeats 3 --warmup 1`，墙钟 511.59 s，归档 JSON 62,016 字节。
计时统计全部排除预热样本；最终基准与全量回归批次并行执行，以下绝对时间受主机并发负载影响，只用于同批次内对比。

| 用例 | 配置 | 实测（中位数，括号为 p95） | 结果与边界 |
|---|---|---|---|
| 增量修改 | 48 槽，槽 24 改参数，`incremental` | 冷启动 apply 43.6 ms（70.6 ms），严格全量 83.0 ms（117.3 ms），计划缓存命中 45.3 ms（53.7 ms），关闭优化回退 102.8 ms（106.5 ms），首次端到端 156.3 ms（161.6 ms） | 冷启动相对全量 1.90 倍；关闭优化相对全量 0.81 倍，回退原因 `incremental_disabled`；复用前缀 24 槽，新模型重算 24 槽，与全量最大绝对差 0；估算峰值 620,056 B；快照预算 81,448 B 下 `latest` 保留槽 24，淘汰 0、12；小预算在分配前拒绝 |
| 增量流式 | 64 槽，批长 8，按预算留存快照 | 89.1 ms（102.4 ms） | 8 批交付 64 条记录、512 个事件，归档留存 0；无预算快照为 0、16、32、48、64，预算 904 B 时只保留槽 64；估算完整返回 434,772 B，流式 5,316 B；小预算拒绝为真 |
| 分组独立四路 | 6 槽，24 个组 | 分组 23.5 ms（26.3 ms），稠密 16.7 ms（19.4 ms），分组相对稠密 0.71 倍 | 末模式数 24 一致，末态协方差与均值最大差 0；单组协方差峰值 768 B 对单路 18,432 B，降低 24 倍；小规模下分组计时没有收益，保留显式开关，不宣称稳定加速 |
| 分组先合并再拆分 | 3 槽 | 分组 9.14 ms，稠密 11.66 ms | 合并 6 次，拆分 6 次，同组合并 0 次；合并复制 1,152 B，拆分复制 768 B；末态最大差 0；`1e-300` 非零交叉块保持不拆分 |
| 分组流式两路 | 64 槽 | 67.5 ms（69.3 ms） | 10 个记录批、16 个事件批，交付 64 条记录、320 个事件，留存 0；快照 0、32、64 留存 31,296 B；预算估算 366,552 B |
| 局部精算 | 6 槽，从槽 2 起 | 局部 6.02 ms，全量 8.26 ms，相对 1.37 倍 | 复用前缀 2 槽，使用槽 2 检查点；记录、波形、窗口与同模型同网格全量一致；检查点预算 4,143 B 下 `latest` 只保留槽 4，淘汰 0、2，有界路径因缺少槽 2 检查点回退全量且结果一致；预算 1 B 在留存前拒绝 |
| 星启版严格矩 | 257 / 514 / 1028 槽，无事件观测，`mean` 下按真实矩传播查询 `xingqi_x_nullifiers` | 9.22 s / 17.44 s / 35.19 s（p95 9.23 / 18.14 / 36.34 s） | 三档活跃模式峰值均 133，末态 129，末态队列 129；交付事件 17,476 / 34,952 / 69,904，记录 0，矩结果各 1 条，均值 `[0,0]`，方差 `[0.6517, 0.6517]`；容器峰值记录 161、命名输出 34、日志 68、矩窗口 1；运行时数组 534,576 B；流式估算 1,226,756 B |
| 星启版端口故障 | 257 槽，`tap_a_to_b` 交换 A/B 段损耗 | 10.64 s，单次运行 | 有限完成，峰值 133、末态 129，交付 17,476 个事件与 1 条矩结果，与基线拓扑结构一致 |
| 优化开关矩阵 | 4 槽，星启版 | 稠密严格全 3.25 s，本地严格全 2.55 s，本地逐槽全量 0.144 s，本地逐槽有界 0.153 s | 四档活跃峰值均 133；严格全档交付 16 条记录、272 个事件、272 条日志；有界档末态只保留在途 129 条记录、0 条日志；逐槽检查较严格检查明显缩短时间，有界留存缩短常驻记录 |
| 同规模条件采样对照 | 257 / 514 / 1028 槽 | 单槽中位约 34 至 37 ms | 活跃峰值 133、末态 129；交付记录 1,028 / 2,056 / 4,112，矩结果 0；仅作同规模条件采样能力对照，不当作理论矩优化 |
| P5 四接收链恢复 | HD_A 至 HD_D，257 槽，槽 129 编码检查点恢复 | 中断后恢复墙钟 1.31 s（p95 1.49 s）；槽步长中位 4.84 ms 对恢复后 4.35 ms | 不中断与恢复内容 SHA-256 相同（`b5bf0566...72986bb`），记录 1,024 条、窗口 1,028 条、波形 1,024 条、事件 1,284 条、控制 0；检查点包 178,760 B，编码 6.55 ms，解码 12.94 ms；最后在途主通道 `HD_A:window:256`，四路各 1 条待交付；实验状态估算 31,448 B |
| 隔离进程峰值 | 星启版与采样各三档，加 P5 四链 | 工作集峰值 64.5 至 69.2 MB（基线 60.4 至 60.8 MB），提交峰值 251 至 288 MB | 槽数从 257 增至 1028，星启版与采样的工作集峰值保持在约 68 至 69 MB，常驻状态不随总槽数增长；测量工具为 `ctypes` `psapi.GetProcessMemoryInfo` |

### 4.2 C2 V12 受控近似

支持组合与边界：

| 组合 | 证据等级 | 行为与处置 |
|---|---|---|
| 高斯协方差组间块全零 | `mathematical_equivalence` | 严格等价，原状态副本返回；`tolerance=0` 可接受 |
| 非零组间块，声明域内且 `bound <= tolerance` | `bounded_approximation` | 丢弃组间交叉协方差块，报告 `proven_bound`、`actual_error`、`within_bound` |
| 超容差、域违例或证据不足 | 严格回退 / 收紧 / 拒绝 | `fallback_strict`、`tighten` 或 `refuse`；不提升数值吻合为证明上界 |
| 条件更新或反馈传播请求 | 能力隔离 | 抛 `ApproximationRefused(code="conditional_feedback_unsupported")`；权重扫描不推导整机保证 |

新增测试 `test_v12_scan_records_bounds_evidence_and_direct_strict_reference` 以完整矩阵传播后直接
投影为独立严格参照，扫描关联强度、压缩度、门深度与增益，记录实际误差、证明上界、证据等级和处置。
审查后新增 `test_v12_real_feedforward_network_approximation_actual_error_and_bound`，在真实前馈相关
网络上实际执行 `decouple_state` / `decouple_with_gates` 并核对 `actual_error` 与 `proven_bound`；
该数值对照仍不覆盖条件更新和反馈传播，不推导整机保证。

**下一阶段准入条件**：接入网络调度前必须有指定目标、明确适用域、独立严格参照与覆盖条件更新/反馈传播的
证明或误差预算；未满足时维持严格路径和当前隔离，无全局近似开关。

### 4.3 C2 V15 跨表示扩展

支持组合与负例：

| 方向或能力 | 状态 | 边界 |
|---|---|---|
| Gaussian 与单分量 Bosonic 互转 | 通过，`exact` | 保留完整协方差、均值与模式顺序 |
| Gaussian / Bosonic 到 Fock | 通过，`truncated` | 1 至 2 模，报告 `truncation_tail` 与 `warn_tail/fail_tail`，不重归一化 |
| Fock 到 Gaussian | 通过，`moment_projection` | 必须 `allow_lossy=True`，报告信息损失与截断尾部 |
| 多分量 Bosonic 到 Gaussian | 需显式投影 | 默认拒绝 `multi_component_not_gaussian`；投影需 `allow_moment_projection=True` |
| 单模相干/压缩输入、双模交换与门链 | 通过 | 表示、模式顺序、截断收敛、矩与测量分布逐项对照；Fock 压缩门 `phi` 按高斯协方差角约定，内部转为 Fock 幅度相位 `2*phi` |
| Fock 到 Bosonic | 拒绝 | `unsupported_conversion` |
| 多模 Fock 零差与 `run_mode="measure"` | 拒绝 | `unsupported_measurement`，不省略零差后静默返回 |
| 网络混合子网分发 | 未实现，能力隔离 | `cvsim.cross_rep` 只执行单表示门链；非本表示门/混合子网请求由 `unsupported_gate`、`unsupported_mode_count` 等拒绝 |

独立转换函数与 `run_cross_representation_program` 分发分别测试并核对结果一致。

**下一阶段准入条件**：接入 TDM/Lab 子网前需要可分离子网边界、保留外部关联的证据、误差预算与
明确回接语义；未满足时维持隔离，不提供自动或全局转换。

### 4.4 C3 验证命令与结果

全部命令在 Windows 10 仓库根目录执行，Python 统一经 `.venv` 的 `uv run --no-sync`，中文输出加 `PYTHONUTF8=1`。

**定向 pytest（先写测试再实现，逐批运行）**

| 范围 | 结果 |
|---|---|
| A1/A2 `tests/test_lab_experiment_analysis.py`、`tests/test_lab_engineering_api.py`、`tests/test_lab_engineering_delivery.py`、`tests/test_tdm_engineering.py` | 通过 |
| B1/B2 `tests/test_lab_recompute_plan.py`、`tests/test_lab_recompute_local.py` | 通过 |
| B3 `tests/test_lab_recompute_feedback.py` | 通过；原生分支持久前馈通过，工程读数闭环断言拒绝并隔离 |
| B4 `tests/test_lab_recompute_api.py` | 通过；覆盖幂等、冲突、过期预览、503 写入失败、并发重试、报告导出、对比、回退 |
| C1 `tests/test_tdm_p7_resources.py` | 审查后 11 项通过；覆盖小预算分配前拒绝、预检上界不低于运行时 footprint、快照策略、事件批处理必须带消费者、合并拆分复制、`1e-300` 反例、局部检查点预算和 1 GS/s 40 ns 半开网格 |
| C2 `tests/test_tdm_approximation.py`、`tests/test_tdm_cross_representation.py` | 通过；新增受控近似扫描、严格参照、条件反馈拒绝和跨表示负例 |
| 前端叶测试 `tests/test_frontend_leaf_suite.py`、`tests/test_lab_ui.py` | 41 项通过 |
| P7 审查后定向回归（2026-12-19） | 分析 7 + 计划 19 + API 6 = 32 项；局部 9 + 前馈 7 + 交付 16 = 32 项；实验 API 14 + 分支 12 + 资源 11 + 近似 10 = 47 项；另跨表示 22 + 工程 API 5 = 27 项；共 138 项通过，仅有既有 Starlette 弃用告警。全量回归未在审查后重跑，下面全量记录属于审查前证据 |

**静态与前端检查**

审查后复核（2026-12-19）：

```text
uv run --no-sync ruff check .              -> All checks passed!
uv run --no-sync mypy cvsim/               -> Success: no issues found in 124 source files
node --test tests/*.test.mjs               -> 275 passed, 0 failed（20 个文件）
git diff --check                           -> 通过（仅有工作树 LF 到 CRLF 提示，无空白错误）
```

历史记录（审查前）：`node --test tests/*.test.mjs` 为 272 passed、0 failed，20 个文件；`ruff` 与 `mypy 124 source files` 同样通过。

**全量 pytest 分批回归（审查前历史记录，审查后未重跑全量）**

按 `docs/agents/batched-pytest.md` 先收集再按文件均衡拆为 6 批，串行独立进程执行，共收集 2,448 项、188 个文件。

| 批次 | 项数 | 结果 | 耗时 |
|---|---|---|---|
| 1/6 | 405 | 404 passed，1 skipped | 198.57 s |
| 2/6 | 412 | 409 passed，3 skipped | 79.27 s |
| 3/6 | 411 | 411 passed | 69.97 s |
| 4/6 | 414 | 414 passed | 148.62 s |
| 5/6 | 414 | 414 passed | 133.17 s |
| 6/6 | 392 | 384 passed，8 skipped | 217.00 s |
| 合计 | 2,448 | 2,436 passed，12 skipped，0 failed | 约 846.6 s |

跳过原因：12 项均为可选依赖 `thewalrus` 未安装（`tests/test_walrus.py` 导入跳过），不属于 P7 能力缺失。

**浏览器探针（串行、独立空闲端口、临时数据库、仓库根临时目录，结束后已清理）**

| 探针 | 报告 | 结果 |
|---|---|---|
| `node tests/lab_recompute_probe.mjs` | `docs/architecture/cvsim-p7-recompute-probe.json`，另存截图 `cvsim-p7-recompute-panel.png` | 审查后复核 27/27 通过，`status` 为 passed；新增“重新仿真”按钮可用/触发预览/聚焦检查；临时数据库与下载目录运行在仓库根 `.probe-p7-<唯一值>/` 并在结束时清理（浏览器 profile 在系统 TEMP 下清理），失败状态如实写为 failed |
| `node tests/lab_engineering_probe.mjs` | `docs/architecture/cvsim-p5-engineering-probe.json` | 24/24 通过 |
| `node tests/lab_experiment_probe.mjs` | `docs/architecture/cvsim-p4-experiment-probe.json` | 20/20 通过 |
| `node tests/lab_network_probe.mjs` | `docs/architecture/cvsim-p3-network-probe.json` | 124/124 通过（前两次在主机高负载并行下超时或滞后，清空环境后独立运行通过） |
| `node tests/lab_interaction_probe.mjs` | 临时报告 | 全部检查通过 |
| `node tests/lab_undo_probe.mjs` | 临时报告 | 11/11 通过 |

**P7 基准与故障演练**

- 基准命令见 §4.1，退出码 0，结果见 `docs/architecture/cvsim-p7-benchmark.json`，拒绝覆盖旧 P2/P6 基线。
- 故障演练通过真实 API 或测试注入覆盖：缺块截断返回 `truncated` 与原因、不补零；损坏检查点触发回退拒绝；报告写入失败返回 503 且不留孤立重复项；同命令并发重试只产生一份结果；关闭增量优化回退严格全量并报告 `incremental_disabled`；小预算在分配前抛出 `BudgetError`。
- 保留性核对：旧 P3/P4/P5 探针与 P0 至 P6 pytest 在包含新面板的同一工作树上全部通过，旧实验、报告与原始结果未被改写；未新增独立的功能开关。
- `gh run list --limit 3` 最近三次运行均为 2026-10-08 的 `master` 失败记录，与当前分支和未提交工作树无关。

## 5. 文档与代码冲突点

1. `docs/architecture/cvsim-p6-baseline.md` 记录 P6 为“未提交、HEAD `efc40a5`”，实际开工时
   P6 已提交为 `1825d0f`；P7 计划 §2 已修正该历史现场，本基线以代码与实际 `git log` 为准。
2. P7 计划 §2 将交接时 `resolve_receiver` 拒绝 `adc` 记为旧状态；A1 完成后真实项目 JSON 已接受
   `adc` 并完成往返，旧拒绝行为只保留给非法/未知字段，属于本批修复而非当前冲突。
3. `tests/README.md` 中“163 个 pytest 文件”“17 个 leaf 测试”等数字是历史审计记录；
   当前磁盘上叶测试文件数以 `tests/test_frontend_leaf_suite.py` 的文件集合守卫为准，审查后新增
   Node 状态测试，最终计数见第 7 节复核运行。
4. P6 基线把 V12 前馈增益扫描描述为只构造权重向量、未接真实前馈；P7 C2 已补 P4 真实前馈网络的
   严格数值对照与条件更新拒绝，审查后补真实前馈网络 `decouple_state`/`decouple_with_gates`
   `actual_error`/`proven_bound` 测试，但该模块仍未接入通用网络调度，文档边界与代码一致。
5. P7 计划要求工程读数闭环前馈作为第二条正例；现有解析与调度在 `slot_controls` 的线性控制增益/偏置
   上明确拒绝并隔离，故按计划降级为“能力已隔离、未通过”，不把 `flip_phase` 或 `control_events`
   当作闭环证据。
6. 原 P7 计划勾选“变更冻结机器或工程配置新建带父来源实验”，但工程配置冻结后的参数变更与冻结机器
   派生执行在 P7 未实现，已在计划中改回未勾选并注明仅原生 P4 参数派生可用。
7. 原计划写“不改数据库结构”，实际 B4 为持久报告新增 `reports` 表并要求 schema v2；基线以实际
   `STORE_SCHEMA_VERSION = 2` 与兼容旧 v1 库迁移为准。

## 6. 未验证项与限制

- **V11b 工程读数驱动后续光学事件**：能力已隔离，未通过；次通道控制、非线性后验和任意槽内反馈不开放。
- **V12/V15 网络接入**：只验证独立能力与拒绝边界，未接入 TDM/Lab 混合子网调度；未做 3 模以上稠密
  Fock 跨表示矩。
- **故障演练**：缺块/截断、损坏检查点、分支/报告写入失败和并发重试通过真实 API 或故障注入覆盖；
  磁盘真正耗尽（操作系统 ENOSPC）未在本机实际演练，采用存储层写入失败注入 503 与原子回滚验证。
- **浏览器探针**：P7 探针 `tests/lab_recompute_probe.mjs` 与旧工程、持久实验、网络、交互、撤销探针
  均在隔离临时目录和独立端口运行；旧网络探针耗时较长，详细计数见验证记录。
- **CI**：`gh run list --limit 3` 显示的最近三次 `master` 运行均为 2026-10-08 的失败记录，
  对应旧提交与本次工作树无关；本次未提交、未推送，未触发远端 CI。
- **性能数据**：时间为同机同线程单次现场记录，受主机负载影响，不作为硬性门槛；关闭优化和预算拒绝路径
  已测试，但不宣称所有网络规模都有稳定加速。审查修复后未重跑完整基准，仅完成第 4.1 节列出的真实持久路径
  冒烟；非 Windows 平台的隔离进程峰值未实测，脚本返回 `skipped` 说明。
- **并发锁边界**：`CommandService._branch_lock` 是进程内 `RLock`，跨进程互斥依赖 SQLite
  `BEGIN IMMEDIATE` 与 `busy_timeout`；文档不宣称跨主机分布式锁。

## 7. 审查修复后复核（2026-12-19）

本轮仅修复审查发现的 P7 问题，不实现 P8 功能，不提交、不推送。相对上一版基线的主要变化：
局部精算按新模型尾部长度回退历史或显式 `reset_history`；快照预检计入完整簿记/诊断上界；
冻结输入按分支身份分段重放并支持多设置/轮次过滤；参数派生预览与实际执行一致并校验槽范围；
窗口单位贯穿 ADC/电压/光电流/归一化积分与导出；A3 重新仿真按钮接通预览并聚焦；
基准脚本改用真实持久路径与固定线程环境；V12 补真实前馈网络近似执行测试；
报告表 schema v2 与旧库迁移、报告 ID 绑定命令、`put_report` 冲突/回滚、分支首提交失败清理与重试；
分析查询槽范围 SQL 下推、原始窗口查询截断/失败警告与请求资源上限；分组事件批处理必须带消费者；
量化/ADC 覆写语义前后端一致；前端迟到响应不清理新请求待处理状态、输入变化递增序列号、
面板报告/对比请求校验上下文令牌、实验面板重取详情与轮询防乱序并容忍瞬时失败；
导出支持复数/端口对齐键、三处分析 CSV 表头与秒字段统一、下载文件名安全化；
修复 `resolve_lineage` 无 HEAD 分支拒绝显式提交、原始 payload 非数值时间/窗口过滤不泄露 `ValueError`。
夹具 `tests/fixtures/p7/README.md` 的响应度与初态参数已按 JSON 对齐。详细逐项验证结果以最终交卷记录为准。
