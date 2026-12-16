# P2 TDM 开发基线、六项验收与放行记录

记录日期：2026-12-15（Asia/Shanghai）；工作区：`E:\02_Projects\turingQ\cv-photonic-notes`。
本轮只做计划 `docs/superpowers/plans/2026-12-15-cvsim-p2.md` 的 P2 T0–T7；
未开发画布、动态分组、持久化实验管理或真实设备校准，未提交、未推送 Git。

## 1. 环境与开发基线

| 项 | 记录 |
|---|---|
| 平台 | Windows（`win32`，PowerShell 7），Python 3.13.5 |
| 数值环境 | numpy 2.5.1，scipy 1.18；使用 `uv run --no-sync` |
| Node | v24.11.0（浏览器测试用 `node --test`，本机通配符不展开时使用完整文件路径） |
| Git | 分支 `master`，HEAD `8e4aa3f`，本轮未 commit / push |
| HEAD 状态 | 相对 T0：`cvsim/tdm/{_gates,config,expanded,runtime,state}.py` 修改；新增 `budget.py`、`moments.py`、`sampling.py`、`xingqi.py`、7 个 TDM 测试文件、示例和基准。原未跟踪的 P2 计划文档保留 |
| CI | 仓库规则要求改动前后查 `gh run list --limit 3`；本轮未 push，远程对应旧提交，远程失败不覆盖本地实测；本地基线见下 |
| 默认值 | `RunConfig` 仍默认 `gate_impl="dense"`、`check_policy="strict"`、`history="full"`，新优化可逐项关闭或组合启用 |

### 1.1 T0 起点（优化前，保留记录）

- 定向基线：`199 passed in 9.95s`（T0 临时日志，已按 AGENTS 清理，数值
  保留于此；另一次记录为 `199 passed in 15.25s`，属于同一 T0 基线在不同
  本地运行的墙钟波动）。
- 全量基线：`1958 passed, 12 skipped, 7 warnings in 634.60s (0:10:34)`
  （T0 临时日志，已按 AGENTS 清理，数值保留于此）。
- 默认三阶段基准（星启版 baseline x，dense/strict/full，sample）：
  init **0.57066 s**；4 槽中位 **0.82681 s**；snapshot **0.0016686 s**；
  validate **0.0124748 s**；单次 loss gate **0.0023435 s**；
  `observe=()` 4 槽中位 **0.87731 s**。
- cProfile 主耗时集中在 `_check_gaussian` / `is_physical` / `replace_modes` /
  `validate`（逐事件全矩阵检查）。这些数字是优化前基线，用于对照，不作为
  最终放行性能阈值。

### 1.2 T7 同配置复测 T0 短程基准

命令：`uv run --no-sync python -m benchmarks.benchmark_tdm_p2 --slots 257 514 1028`

- `t0_reference`（同一 P1/T0 配置：sample、seed=0、repeat=0、默认三阶段
  observe、dense、strict、full；星启版 baseline x；4 槽）：
  init **0.01843 s**，槽耗时中位 **0.619184 s**，p95 **0.624042 s**，
  max **0.624720 s**，min **0.610686 s**，总 4 槽 2.473774 s。
- 运行数组末态 7,083,888 字节（其中切片数组 6,549,312、协方差 532,512、
  均值 2,064）；容器峰值 `logs=272`、`slices=12`、`tdm_records=257`、
  `named_outputs=136`、`readouts=16`、`consumed=16`。
- 与历史 T0 相比，init 显著下降（初始真空批量分配与校验路径改进）；原
  dense/strict/full 配置仍走完整矩阵与严格校验。历史 T0 槽耗时与本次复测
  存在运行环境/实现阶段差异，报告保留两组数字，不把差异伪装成同一次测量。
- 完整报告：`docs/architecture/cvsim-p2-benchmark-report.json`（不覆盖
  `benchmarks/latest.json`）。

## 2. 分任务实现摘要（T0–T7）

### T0　基线与计划

- 读取 `CONTEXT.md`、用户模型、P2 计划与相关架构；记录 T0 基线、命令、
  环境、HEAD 及未跟踪计划文档保留情况。未创建正式提交。

### T1　星启版四源拓扑、端口与延时边界（V04b/V06b）

- 新模块 `cvsim/tdm/xingqi.py`：`XingqiSpec`、`for_case`（baseline、
  delay_127、lossless、tap_a_to_b、vacuum）、`build_xingqi_network`；
  四源挤压、五 BS、14 段损耗、效率 0.95、延迟 1/128、四个零差、固定端口；
  `source_displacements` 支持复数位移并校验有限性。
- 固定零化子/输出权重：`xingqi_nullifier_terms`、`xingqi_nullifier_targets`、
  `xingqi_nullifier_query`、`xingqi_nullifier_event_terms`、`xingqi_output_keys`、
  `xingqi_output_query`、`xingqi_nullifier_db`；真空范数 2，dB=−10 log10(Var/2)。
  星启版专用内容只存在于预设/权重/参考，不进入通用内核分支。
- 测试：`tests/test_tdm_xingqi_network.py`（8 passed）；T1 路由、端口、
  效率仅施加一次、读出偏移独立于物理延迟、预热/恢复/排空绝对槽号。
- T3 实际边界补充：`tests/test_tdm_retention.py::test_xingqi_128_and_127_slot_actual_routing_boundaries`
  实际运行 1/127/128/256/257 槽及延时边界；延迟 1/127/128 与 `delay_127`
  场景的路由、预热和续接由 T1/T3/T5 共同覆盖。delay_127 稳态 nmode 为 128
  （`short_delay + long_delay`），不是 baseline 的 129，测试按实际规格断言。

### T2　局部门矩阵块更新（V07b）

- `cvsim/tdm/_gates.py`：保留 `apply_optical_gate` 和 `local_affine`，
  新增独占工作副本快路径 `apply_local_gate_inplace`：只更新 J 块、
  K×K 块精确不变，对称化块、拒绝非物理/非有限更新。
- `cvsim/tdm/state.py`：`replace_modes` 增加受控 `_trusted` 快路径
  （仅 `_verify_uncertainty=False` 时允许）；严格/公开路径仍全量验证；
  `_check_gaussian` 支持严格 `array_equal` 对称性检查和 tolerant allclose。
- 测试：`tests/test_tdm_local_gates.py`（18 passed）：
  - 133 模相关态远端口关联保留，局部 vs 稠密状态 `atol=2e-12`；
  - 随机/多门参数与稠密对照 `atol=1e-12`；运行时 local 与 dense 在六路
    含延时/相位、replay、heterodyne、feed-forward 上 `atol=1e-12`，切片
    `atol=1e-11`；局部门参数形状/符号/位移与纯虚位移混合 xp 单测 `atol=1e-15`。
  - 注入非物理态被拒绝且旧状态不变；`step_event` 公开路径保持严格；
    slot 策略只在槽末做一次完整检查。
- 实测比较（四源 baseline x，4 槽，observe=()，mean）：dense/strict/full
  中位 0.657881 s；local/strict/full 0.618437 s；local/slot/full
  0.030726 s；local/slot/bounded 0.032139 s。两路短循环对应
  0.001700 → 0.001348 → 0.000981 → 0.000918 s；各步只改变一个配置项。

### T3　有界历史与保留策略

- `state.py` 增加延迟队列字典/快照深拷贝防复活、初始真空批量构造
  `with_initial_vacuum`（与逐模顺序构造等价）、bounded 清理与 retired
  防护；`runtime.py` 槽末清理、keep/feed-forward/observe 有界拒绝策略、
  快照/恢复/预热/排空边界。
- 测试：`tests/test_tdm_retention.py`（10 passed）：bounded 释放未引用历史，
  保留 P1 `observe=()` 历史语义；bounded 与 full 末态 `atol=1e-12`；
  bounded 拒绝 observe/keep/feed-forward/expanded；预热/排空增量交付；
  bounded 快照恢复与不中断运行一致；失效 mode 句柄/复活拒绝；初始真空
  批量构造等价；通用乱序延迟队列与漏到达拒绝；128/127 槽星启版实际路由。

### T4　跨槽矩递推（V05b）

- 新模块 `cvsim/tdm/moments.py`：`MomentTerm/MomentTarget/MomentQuery/MomentResult`、
  `MomentState`、`validate_moment_queries`、`moment_fingerprint`、
  `initialize_moments`、`resume_moments`、`moment_results`、`finalize_moments`、
  `invalidate_moments`、`mark_missing_samples`、`validate_moment_state`。
  `runtime.py` 在源/门/丢弃/测量事件更新交叉块 `C[:,J]`、目标均值/协方差，
  按槽启动窗口、跨槽累积、完成交付，bounded 容器不保留已交付结果。
- 测试：`tests/test_tdm_moments.py`（7 passed）：
  - 双模 TMSV+BS+位移+延时解析矩：VAR=0.905328、COV=−0.754726、
    条件方差 0.276143；均值/协方差 `atol=1e-10/1e-12`；
  - 重叠滑动窗口、未完成 finalize、缺样/校准失效不零填充并保留原因；
  - 快照/恢复 query 指纹拒绝、bounded 滑动 pending≤2×查询数；
  - Var(sum/difference) 校验交叉协方差项（漏交叉项会被 4COV 差值检出）；
  - keep 展开计划最终联合协方差与矩投影对账 `atol=1e-9`（均值 1e-10）。
- 说明：P1 `initialize/moment` 的 mean 模式仍保留条件化行为；显式
  `initialize_moments` 才进入无条件矩路径，未改变旧入口。

### T5　四源理论逐条对账（V06b）

- 测试：`tests/test_tdm_xingqi_theory.py`（9 passed）：独立纯 NumPy 仿射
  参考 `_RefNet`，不复用内核。
  - 五个固定场景（baseline、delay_127、lossless、tap_a_to_b、vacuum）
    各 x/p 257 槽：输出 8×8 协方差/均值与 P0 夹具 `atol=1e-10`；
    四条 dB 与夹具 `tol_db=1e-10, rtol=0`；A/B port_var_x 对夹具；
    tap 交换 A/B 方差（与 baseline 差 >1e-3）并报告接线错误；
    lossless A/B≈2.525、vacuum≈0.5；bounded 稳态末态 129 模或 delay_127 128 模。
  - 非对称挤压 `(0.31,-0.22,0.47,-0.15)` + 有符号实/虚位移，x/p 129 槽，
    八字输出、紧凑零化子投影、零位移协方差不变而均值变化 >1e-3；
  - 14 段损耗每段 +1 dB 扰动，逐段与独立系数参考对账，与基线协方差差
    >1e-6；
  - 极性/前馈小网络 replay 正负读数保留输出均值差 >1e-3；
    `initialize_moments` 拒绝 feed-forward；`run_expanded` 可运行。
- 固定夹具理论 dB（baseline）：δp1 4.869825496966695，δx1 同值；
  δp2 4.869838577078525，δx2 同值；理论方差约 0.651699587294 / 0.651697624504。

### T6　独立采样与统计验收（V06c）

- 新模块 `cvsim/tdm/sampling.py`：`sample_batches` 采用
  `batch-shared-covariance` 路径——固定线性无前馈网络的条件协方差跨轮共享，
  每轮独立条件均值，逐事件随机源沿用 P1
  `event_rng(seed, repeat, "homodyne", key)`；可选 `observed_keys` 只实际
  采样窗口事件，其余零差按迹丢弃（线性无反馈下窗口边缘分布不变）。
  统计辅助：`linear_combination_variance`（ddof=1、丢失/非有限/分母非正
  原因、不零填充）、`variance_ratio_interval`（Bonferroni/F 联合区间）。
- 测试：`tests/test_tdm_xingqi_sampling.py`（6 passed）：
  - 小网络 batch 与 P1 单轮同种子同 repeat 的读数、末态均值/协方差
    `atol=1e-12`；改变批大小/重复顺序/observe 设置同轮结果不变；
  - 只采样窗口事件保留相关边缘统计（1000 轮 ddof=1 均值/协方差对解析值
    6σ 宽容差，相关项保留）；
  - ddof=1 手算、丢失计数、非有限/常量/样本不足原因、F 区间端点独立
    scipy 重算；1024 次半宽 ≈0.679 dB、4096 次 ≈0.339 dB；
  - 拒绝 mean/replay、feed-forward、heterodyne、坏 observed_keys、重复
    repeat id、坏 batch/slots；完整 257 槽两轮轨迹与 P1 单轮逐事件
    `atol=1e-11`、末态均值/协方差一致（测试耗时约 31 s）。
- 预声明与正式统计实验：`docs/architecture/cvsim-p2-sampling-predeclaration.md`
  先固定 n=4096、seed=0/1/2/3、α=0.05、m=4、判定规则；正式报告
  `docs/architecture/cvsim-p2-sampling-report.json`。四组（压缩 x/p、真空 x/p）
  每组 4096 独立 repeat，257 槽，只采样八窗口键；真空组使用同链路/同损耗/
  同延时且压缩置零。实际样本方差、区间与理论覆盖如下（报告原值）：

  | 零化子 | s²_signal | s²_vacuum | 采样 dB | 95% Bonferroni–F 区间 (dB) | 理论 dB | 覆盖 |
  |---|---:|---:|---:|---:|---:|---|
  | delta_p_1 | 0.646783 | 2.010848 | 4.9262 | [4.5871, 5.2653] | 4.869825 | 是 |
  | delta_x_1 | 0.655180 | 1.968099 | 4.7769 | [4.4378, 5.1160] | 4.869825 | 是 |
  | delta_p_2 | 0.675368 | 2.019787 | 4.7576 | [4.4186, 5.0967] | 4.869839 | 是 |
  | delta_x_2 | 0.645697 | 2.040950 | 4.9980 | [4.6589, 5.3371] | 4.869839 | 是 |

  - 每组每条 signal/vacuum 的 `valid_count=4096`、`lost_count=0`；自由度
    4095；整体 α=0.05，每尾 α/8=0.00625；n=4096 时比值 1 处联合半宽
    0.339086 dB。
  - 判定：四区间全部有效且四条理论值全部落入，`decision=consistent_with_theory`，
    无超界、无换种子、无重叠窗口当独立样本。实际采样四组耗时
    77.24 s（单组约 19 s；`--batch-size 4096` 单批），整个示例命令墙钟
    约 98 s（含理论参照）；路径为 `batch-shared-covariance`，每轮只采样
    窗口八事件。
  - 理论真空标定来自同链路实际真空样本（方差约 1.97–2.04），不是用理论
    值 2 替换，也不是从预期 dB 反造读数。

### T7　资源预算、基准与整体验收（V13a）

- 新模块 `cvsim/tdm/budget.py`：`estimate_stream_memory`、
  `enforce_stream_budget`、`estimate_state_footprint`、
  `estimate_snapshot_memory`、`enforce_snapshot_budget`。
  静态符号仿真活跃模式/记录数、局部/稠密工作区、状态复制、队列、日志/
  读数/命名输出/切片/记录、配置 inputs/readouts、批量块均值/末态均值/
  输出数组与待完成矩窗口。每窗口 b 目标、m 活跃模式的矩下界为
  `8*(b + b² + 2 m b)` 字节（均值、目标协方差、交叉块）；另计 bookkeeping。
  固定单起点按区间重叠精确计数，滑动查询按 `floor(max_offset/period)+1`
  且受有限起点数截断；多查询分别相加。
- 预算接入：`initialize`、`initialize_moments` 在任何 `with_initial_vacuum`
  分配前预检；`snapshot`/`resume` 检查副本峰值；`sample_batches` 在创建输出
  数组/首个块前按 slots、实际批大小、repeats、采样键数预检。失败抛
  `BudgetError`，原运行状态不被修改，可继续 `step_slot`。原
  `estimate_expanded_memory` 仍只用于全展开路径。
- 测试：`tests/test_tdm_budget.py`（8 passed）：
  - 133 模单份协方差 566,048 B、均值 2,128 B；固定单起点窗口峰值 1、
    滑动 130 槽查询峰值 129（槽末 128）；257/1028 有界预算峰值相同
    1,226,756 B 且 `growth_reason=None`；
  - 预算低于最小需求在 `TdmState.with_initial_vacuum` 前失败（monkeypatch
    计数为 0），之后旧状态还能继续推进；快照副本超预算失败且旧状态不变；
  - 4000 条 inputs、2000 条 replay readouts 计入预算并触发拒绝；
  - 批量尾块 `(2,2,1)`、批大小/重复顺序与尾块结果一致；预热/排空 d=3
    跨 3 个分块与单批结果 `atol=1e-12`；慢消费者保留 29 个结果时运行时
    `moment_state.results=[]`、pending=1、窗口峰值≤2、最终化原结果不变；
  - 刻意保留输出增长例 `growth_reason="kept_or_unconsumed_outputs_grow"`，
    模式峰值随槽数增长并与 5 槽/10 槽预算差异一致。
- 基准脚本：`benchmarks/benchmark_tdm_p2.py`，报告
  `docs/architecture/cvsim-p2-benchmark-report.json`（未改写
  `benchmarks/latest.json`）。完整墙钟约 197.7 s；包含隔离进程测量。
  - **比较矩阵**（每次只改一项）：四源 4 槽中位 dense/strict/full
    0.657881 s → local/strict/full 0.618437 s → local/slot/full
    0.030726 s → local/slot/bounded 0.032139 s；两路 d=3 5 槽对应
    0.001700 → 0.001348 → 0.000981 → 0.000918 s。数组末态均为 534,576 B
    （四源）与 336 B（两路）。
  - **有界长度**（local/slot/bounded，固定单起点零化子查询，mean）：
    | 槽数 | init (s) | 槽中位 (s) | p95 (s) | max (s) | 末态/峰值模式 | 运行数组末态 (B) | 容器峰值 |
    |---:|---:|---:|---:|---:|---|---:|---|
    | 257 | 0.0162 | 0.032764 | 0.037502 | 0.056127 | 129 / 133 | 534,576 | logs 68、records 161、named_outputs 34、moment_windows 1 |
    | 514 | 0.0185 | 0.032140 | 0.036415 | 0.065186 | 129 / 133 | 534,576 | 同上 |
    | 1028 | 0.0179 | 0.031919 | 0.036720 | 0.060092 | 129 / 133 | 534,576 | 同上 |
    - 三档末态容器长度（logs/readouts/consumed/named_outputs/slices/
      moment_pending/moment_results_retained）均为 0；记录状态仅
      `in_flight=129`；队列在途 129；增长例之外无历史增长。
    - 滑动查询（130 槽，b=2 两目标，sliding period=1）：槽末 pending
      **128**、处理峰值 **129**（`container_peaks["moment_windows"]=129`）；
      末态 pending 数组 534,528 B、运行数组合计 1,069,104 B；预算估计
      pending 621,264 B、总峰值 1,843,204 B；槽中位 0.084853 s、
      p95 0.125512 s、max 0.137920 s；只保留 2 个已完成结果，运行时
      retained=0。固定单起点与滑动查询分开测，不用全历史切片佐证有界。
  - **归档、临时、进程分账**：调用方归档运行（257 槽有界，调用方保留每步
    交付的 logs/records/moment_results）得到已交付 logs 17,476 条、
    moment_results 1 个、归档矩数组 48 B，而运行时容器峰值仍是 logs 68、
    records 161、named_outputs 34、moment_windows 1，运行数组 534,576 B；
    调用方归档增长与运行时容器释放分开。tracemalloc 单独一次 257 槽
    bounded：current 638,922 B、peak 5,099,270 B（仅 Python 分配，不含
    ndarray 缓冲）。隔离进程 Windows `ctypes psapi GetProcessMemoryInfo`：
    dense 短程 61,169,664 B、bounded_257 58,130,432 B、
    bounded_514 58,404,864 B、bounded_1028 59,359,232 B、sliding
    60,325,888 B、caller_archive_257 62,496,768 B、T0 参考
    71,806,976 B（子进程启动基线约 50.5 MB，峰值含解释器/分配器缓存，
    不用缓存单独判泄漏）。
  - 预算/分配前拒绝及旧状态继续由 `tests/test_tdm_budget.py` 8 项实测。

## 3. 六项验收逐条放行表

| 验收 | 对应任务 | 必须能复查的结果 | 实测/证据 | 最大差异 | 未覆盖范围/说明 | 结论 |
|---|---|---|---|---|---|---|
| **V04b 长延时** | T1、T3 | 1、127、128 槽实际路由；128、256、257 长度边界与预热续接 | `tests/test_tdm_xingqi_network.py` 8 passed；`tests/test_tdm_retention.py::test_xingqi_128_and_127_slot_actual_routing_boundaries`、`test_warmup_and_drain_deliver_all_increments_before_release`、warmup/snapshot/drain 测试；T5 five fixed cases 257 槽；`delay_127` 稳态 128 模 | 路由/状态对照 `atol=1e-12`；输出协方差夹具 `atol=1e-10`；没有超出断言容差的差异 | 不覆盖分数延时、真实硬件延迟；只验证 1/127/128 整数槽和计划内边界 | **通过** |
| **V05b 跨槽统计** | T4 | 完整联合矩与递推相符，能检出漏交叉项和均值条件化，漏样与续接正确 | `tests/test_tdm_moments.py` 7 passed；解析 TMSV 对账；Var(sum)−Var(diff)=4COV；缺样/失效/续接；keep 全展开投影对账 | 解析矩 `atol=1e-10`（均值 `atol=1e-12`）；keep 展开协方差 `atol=1e-9`、均值 1e-10；快照分支逐项 `atol=0`/状态 `1e-12` | 仅固定线性无前馈、零差、固定角度、有限窗口支持；不支持 heterodyne/前馈自适应矩 | **通过** |
| **V06b 四源理论** | T1、T5 | 五个 257 槽场景逐条对账，端口错接、非对称激励、损耗扰动、极性及前馈验证 | `tests/test_tdm_xingqi_theory.py` 9 passed：5 case x/p 257；tap A/B 交换警告；非对称挤压+有符号位移；14 段每段 +1 dB；极性/前馈拒绝；T1 权重/参数 8 passed | 输出 8×8 均值/协方差 `atol=1e-10`；dB 夹具 `tol_db=1e-10`；位移均值变化 >1e-3、损耗协方差变化 >1e-6（检测门槛断言） | 只验证软件模型与计划五场景/14 段扰动；不据此认定真实设备达标；不做 P3 画布/实验管理 | **通过** |
| **V06c 四源采样** | T6 | 实际独立采样、真空标定、四条联合区间、样本量依据及任何超界的处理 | `tests/test_tdm_xingqi_sampling.py` 6 passed；预声明；`docs/architecture/cvsim-p2-sampling-report.json`；实际四组 4096 轮/组，四理论值全部覆盖，`consistent_with_theory` | 采样 dB 与理论差见上表（约 0.06–0.13 dB，均为点估计；联合区间全部覆盖）；测试 ddof=1、F 端点独立 scipy 重算 | 有限 4096 轮统计抽样，结论是“本次未超出联合区间”，不是对每个参数的概率证明；只做计划 baseline 一次预声明实验，无超界后处理 | **通过** |
| **V07b 局部更新** | T2 | 局部与原稠密全矩阵一致，远端关联、快照和非物理态保护不退化 | `tests/test_tdm_local_gates.py` 18 passed；133 模远关联、六路/延时/相位、replay/heterodyne/前馈 local-vs-dense、非物理注入拒绝、slot/strict policy | 局部 vs 稠密 `atol=1e-12`（远关联 `2e-12`）；切片 `1e-11`；参数单测 `1e-15`；严格默认未改 | 只覆盖计划光学门种类与固定角度；不包含工程 ADC、分数延时 | **通过** |
| **V13a 有界运行** | T0、T3、T7 | 133 模实跑，历史、临时峰值和归档分账，预算不足可控拒绝，前后性能数据可比 | `tests/test_tdm_retention.py` 10 passed、`tests/test_tdm_budget.py` 8 passed；`docs/architecture/cvsim-p2-benchmark-report.json`：133 模/257、514、1028 槽、滑动 130、预算拒绝、隔离进程峰值、归档分账 | 有界三档运行数组和容器峰值相同（534,576 B；日志峰值 68）；133 模数组字节精确 566,048/2,128；预算不足在分配前抛 `BudgetError`；旧状态可继续；优化矩阵逐项关闭 | 过程峰值是估算+隔离 Windows 工具观测，不把分配器缓存当泄漏；不含真实硬件/跨平台 RSS 证明；`keep`/前馈/非空 observe 在 bounded 明确拒绝 | **通过** |

**放行判断**：六项证据完整，T1–T7 测试通过，旧入口/P0/P1 回归在最终全量中核对无未解释退化；建议进入 **P3A 与 P3B**。本结论只代表软件模型验证，不代表真实设备达标。

## 4. 文档与代码冲突/偏差清单（必须保留）

1. **槽游标语义**：P1 实现中完成整槽后 `state.slot == 已执行槽数`，槽已闭合；
   下一次 `step_slot` 才打开新槽。文档若描述为“当前槽编号”需以代码为准。
2. **`pre_measure` 切面定义**：代码在所有光学门之后、第一个零差测量之前
   捕获；不是“所有事件之前”。
3. **有界历史拒绝范围**：`history="bounded"` 明确拒绝 `keep` 终端、
   readout feed-forward 与非空 `observe`（切片会保留增长历史）；不是简单
   仅清理日志而不限输出。
4. **delay_127 稳态模数**：该场景实际 `nmode=128`（short_delay 1 +
   long_delay 127），不是 baseline 的 129；T5 断言以 `spec.short_delay +
   spec.long_delay` 为准，不硬套 129。
5. **采样路径**：`measurement_mode="sample"` 的单轮 P1 路径保留；批量
   `sample_batches` 是新 opt-in 路径，要求固定线性无前馈无 heterodyne；
   仅采样窗口事件时其余零差按迹丢弃，依赖线性无反馈边缘保持，不是从理论
   方差采样。
6. **`budget_bytes` 范围**：原 `RunConfig` 说明写“expanded-path”预算；T7
   把同一 `budget_bytes` 也接入流式 `initialize`/`initialize_moments`/
   `snapshot`/`resume`/`sample_batches`，并已更新 `config.py` 说明；原
   `estimate_expanded_memory` 仍只服务全展开路径，未混用。
7. **统计区间的“半宽”**：报告按 F 比值区间换算 dB，比值 1 时 n=4096 半宽
   0.339 dB；实际点估计各有偏移，四条区间宽度约 0.678 dB（半宽约
   0.339）；这是联合 Bonferroni 区间，不是单点置信区间。
8. **T0 历史数字与复测**：T0 的 0.57066 s init / 0.82681 s 槽是优化前
   记录；T7 同配置复测为 init 0.01843 s / 槽中位 0.619184 s，差异来自
   初始真空分配/校验实现改进及本地环境，原配置未切换；两组均保留在文档，
   不以历史数字冒充最终实测。

## 5. 复现命令与质量门

```powershell
uv run --no-sync python -m examples.tdm_loop
uv run --no-sync python -m examples.tdm_xingqi --mode theory --case baseline --slots 257
uv run --no-sync python -m examples.tdm_xingqi --mode sample --case baseline --slots 257 --repeats 4096 --seed 0 --batch-size 4096 --output docs/architecture/cvsim-p2-sampling-report.json
uv run --no-sync python -m benchmarks.benchmark_tdm_p2 --slots 257 514 1028
uv run --no-sync python -m pytest tests/test_tdm_xingqi_network.py tests/test_tdm_local_gates.py tests/test_tdm_retention.py tests/test_tdm_moments.py tests/test_tdm_xingqi_theory.py tests/test_tdm_xingqi_sampling.py tests/test_tdm_budget.py -q
uv run --no-sync mypy cvsim/
uv run --no-sync ruff check cvsim/ tests/ examples/ scripts/
uv run --no-sync python -m pytest tests/ -q
node --test <tests/*.test.mjs 完整路径>
git diff --check
git status --short
gh run list --limit 3
```

- T1–T4/T7 + 配置/全展开定向回归：`100 passed in 13.93s`（包含既有 P1 配置/
  全展开测试，命令见上）。T5/T6/测量/续接拆分定向回归：`28 passed in
  195.73s (0:03:15)`（`tests/test_tdm_xingqi_theory.py`、
  `tests/test_tdm_xingqi_sampling.py`、`tests/test_tdm_measurement.py`、
  `tests/test_tdm_resume.py`）。按计划原文的 T1–T7 合并定向命令：
  **`66 passed in 206.28s (0:03:26)`**（`test_tdm_xingqi_network.py`、
  `test_tdm_local_gates.py`、`test_tdm_retention.py`、`test_tdm_moments.py`、
  `test_tdm_xingqi_theory.py`、`test_tdm_xingqi_sampling.py`、
  `test_tdm_budget.py`）。
- 新增测试文件收集：`test_tdm_xingqi_network.py` 8、`test_tdm_local_gates.py`
  18、`test_tdm_retention.py` 10、`test_tdm_moments.py` 7、
  `test_tdm_xingqi_theory.py` 9、`test_tdm_xingqi_sampling.py` 6、
  `test_tdm_budget.py` 8，共 **66** 个新测试。
- mypy：`Success: no issues found in 84 source files`。
- ruff：`uv run --no-sync ruff check cvsim/ tests/ examples/ scripts/` →
  `All checks passed!`。
- Node：收集 `tests/*.test.mjs` 12 个文件，`node --test` → `tests 216`、
  `pass 216`、`fail 0`（1.25 s 左右）。
- `git diff --check` 退出 0；`git status --short --branch` 显示
  `## master...origin/master [ahead 24]`，本轮改动未提交（含未跟踪文件）。
- 远端 CI：`gh run list --limit 3` 最近 3 条均为旧提交 failure；最新
  run `37767054887`（`fix(lab): 补齐 1cbe44e 引入的 lint/类型欠账`）的
  `headSha=40ef0f8951ec582bcdacd2615d2c1a883a4e62b9`，不是本地 HEAD
  `8e4aa3f`；本轮未 push，不能把该旧失败算作本次改动引入，本地质量门和
  基线按实测。
- 示例入口：`python -m examples.tdm_loop` 退出 0（两条延时示例
  expanded/runtime max_abs_diff=0、resume_ok=True）；`python -m
  examples.tdm_xingqi --mode theory --case baseline --slots 257` 21.4 s，
  `valid_window=True`、`unfinished_reason=None`、四条 dB 4.869825496966695 /
  4.869838577078525、A/B 2.0789232491583776 / 2.0948726834731195，
  133 模峰值/129 模末态、求解方式为 bounded local slot moments。
- 完整 pytest 最终结果：`uv run --no-sync python -m pytest tests/ -q` →
  **`2024 passed, 12 skipped, 7 warnings in 740.04s (0:12:20)`**
  （退出码 0；相对 T0 基线 `1958 passed, 12 skipped, 7 warnings` 恰好多出
  66 个新测试，跳过/警告数相同，无未解释回归）。

### 清理与收尾记录

- 已删除本轮一次性探针目录 `.probe-t0-baseline/` 与 T0 临时日志
  `.t0-*.log`；正式文档中的 T0 数值已抄录保留，不以临时日志作为唯一证据。
- 计划 `docs/superpowers/plans/2026-12-15-cvsim-p2.md` 的任务复选框已按
  已验证项勾选；P2 计划/提示文档为原未跟踪文件保留。
- 未提交、未推送 Git；最终 `git status --short` 不包含探针或临时日志。

## 6. 未覆盖与限制

- 本阶段只实现 P2 计划范围：不开发画布、动态分组、完整缓存、持久化实验
  管理、分数延时、工程 ADC 或跨表示执行。
- 统计结论为一次预声明、固定 seed 的有限样本结果；未对无限样本/所有参数
  做覆盖保证，未进行换种子挑优。
- 进程内存仅在 Windows 隔离子进程用 psapi 观测；tracemalloc 只覆盖 Python
  分配，不覆盖 numpy 原生数组；`ndarray.nbytes` 单独分账，不将分配器缓存
  当作泄漏证据。
- 远程 CI 不能复现本轮未提交改动；只按本地基线判断，最终答复注明旧提交
  CI 状态；不提交、不推送。
