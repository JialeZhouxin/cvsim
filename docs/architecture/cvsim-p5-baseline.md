# CVSim P5 工程联合仿真验收基线

记录日期：2026-12-18（Asia/Shanghai）；工作区：`E:\02_Projects\turingQ\cv-photonic-notes`。
本文件按 `docs/superpowers/plans/2026-12-17-cvsim-p5.md` 和
`2026-12-17-cvsim-p5b.md` 记录 P5 的已实现内核、Lab 工程会话、浏览器工程面板、
独立线性参照与验证证据、失败与未覆盖范围。
P5 只覆盖 Gaussian、xxpp、真空方差 1/2、强相干本振线性化、矩形时间模、
亚槽延时投影、因果线性响应、合成 ADC 与线性高斯可见后验；所有无实测数据的参数
均为**合成参数，仅用于软件验证**，不能据此得出真机达标结论。
工作树保留既有 P5 改动与新增验收文件，未提交、未推送。

## 1. 环境与命令基线（T0）

| 项 | 记录 |
|---|---|
| 平台 / Python | Windows 10（`win32`），Git Bash；`.venv` Python 3.13 + numpy 2.5.1；`uv run --no-sync` |
| 分支 / HEAD | `master`，`f44ca2a`（工作树保留 P5 新增、Lab 集成与验收文件，未提交、未推送） |
| 计划文档 | 三份未跟踪文档 `2026-12-17-cvsim-p5*.md` 保持原样 |
| 基准脚本 | `benchmarks/benchmark_tdm_p5.py`；报告归档 `docs/architecture/cvsim-p5-benchmark.json` |
| 存储模型 | 4 路 × 257 槽 × 40 点 = 41120 点；单轴 float64 一列 328960 B；波形列 + 元数据 = 822400 B；133 模稠密态 566048 B；仅历史总计 598944 B，保留波形总计 1421344 B |
| 工程估算 | `estimate_engineering_components` 分列 mode/cross/container/filter/ADC/temporary/archive/archive_store/sqlite_log；按 `chunk_slots` 分块控制工作 ADC 块；`enforce_engineering_budget` 预算不足抛 `BudgetError`；不改变无工程 `estimate_stream_memory` 的 `estimated_peak_bytes == sum(breakdown_bytes)` 不变量 |

`tests/test_tdm_p5_budget.py` 验证 P4 估算无法区分“仅存窗口”和“保留波形”：
`storage_lower_bound_bytes` 把状态、历史窗口、采样 float64 列、时间戳/码字元数据分列，
`test_engineering_budget_separates_history` 断言 41120 点、328960 B 与差额等于波形字节。
`measure_case(case, persist, capture)` 用真实计时比较纯会话与临时 SQLite（16 槽，3 次重复）：
报告字段包括 `advance_s/encode_s/commit_s/restore_s` 的中位数、p95、标准差，线程环境、
主机名、`db_bytes`、`log_bytes`。实测（本机 2026-12-17）：纯会话推进中位数约
0.18–0.21 ms/槽，编码约 0.80 ms/槽，恢复约 1.7–1.9 ms；持久化 SQLite 提交约
4.1 ms/槽，16 槽库文件 180224 B，日志 240 B。单次测试时间仅用于记录，不设硬门槛。
`test_engineering_stream_budget_columns_and_chunking` 与
`test_estimate_stream_memory_reports_engineering_extra` 验证分块与工程扩展列。

## 2. 交付模块与接口

| 计划项 | 文件 | 状态 |
|---|---|---|
| T1 工程配置与绑定 | `cvsim/tdm/engineering.py` | 已实现 `parse_engineering`、`bind_engineering`、`pack/unpack_engineering_project`；接收链 `unit` 字段在选择工程输出单位时被接收，不传给只接受自身字段的 TDM 接收链解析器 |
| A1 物理时钟与正交基 | `cvsim/tdm/timebase.py`、`temporal_modes.py` | 已实现 `SampleClock/sample_times/SampleGrid`、`orthogonalize/ModeBasis` |
| A2 亚槽延时与真空补空间 | `cvsim/tdm/temporal_delay.py` | 已实现 `SlotWindowBasis/project_delay/DelayBoundary/DelayProjection` 与 xxpp 通道 |
| A3 流式延时与独立参照 | `cvsim/tdm/engineering_runtime.py`、`tests/p5_reference.py`、`tests/xingqi_engineering_ref.py` | 已实现 `compile_delays/advance_delays/delay_output_joint` 与矩形交集独立参照；新增星启版线性块参照（因果 Cholesky 噪声因子） |
| B1 强本振与标定 | `cvsim/tdm/receiver.py` | 已实现 `resolve_receiver/linearize_receiver/ReceiverDecision/ReceiverMap` |
| B2 响应与跨槽噪声 | `cvsim/tdm/response.py` | 已实现 `ResponsePlan/advance_response/response_matrix/readout_covariance/joint_noise_covariance` |
| B3 ADC 与时间模提取 | `cvsim/tdm/digitizer.py` | 已实现 `AdcSpec/digitize/SampleBlock/extract_windows/WindowBlock` |
| B4 可见后验 | `cvsim/tdm/visible.py` | 已实现 `predict_visible/condition_visible/VisibleState/visible_full_variance` |
| B5 因果前馈 | `cvsim/tdm/engineering_runtime.py` | 已实现 `EngineeringRunPlan/advance_engineering/slot_control_overlap` 与直接通路环路检查；支持 `external_samples/external_meta` 注入公开理想样本 |
| B6 工程检查点 | `cvsim/tdm/checkpoint.py` | 追加 `encode/decode_engineering_checkpoint`（独立版本 v2，旧 v1 解码拒绝）；Lab 会话检查点使用外层 `cvsim_engineering_checkpoint_v1`（`kind=lab_engineering_session`），嵌套 v1 session bundle 与工程状态 |
| 示例 | `examples/tdm_temporal_delay.py`、`examples/tdm_engineering.py` | 均可运行并输出来源槽/权重、真空检验、波形片段、窗口、条件均值与时刻 |
| C1 Lab API/SQLite | `cvsim/lab/engineering_run.py`、`engineering_checkpoint.py`、`experiment_session.py`、`experiment_store.py`、`experiment_commands.py`、`experiment_api.py`、`project_api.py`、`experiment_export.py`、`budget.py` | 已实现共享 `prepare_engineering_run`（展开、机器绑定、覆盖只应用一次、标定决策、预算分块与身份）；工程配置与身份摘要持久化于 `prepared_json`，重建只依赖存储内容并校验 plan fingerprint、响应系数 content_hash 与身份；`/network/projects/validate`、`POST /network/experiments` 支持 `engineering`；批量 `tasks` 与临时入口显式拒绝；55:45 标定待复核返回 409 并禁用运行；SQLite 单事务写检查点、record/moment/window 结果与显式 `waveform_blocks`；`advance` 按会话工程运行分派，背景 `event` 推进携带槽内待用理想样本；结果支持 kind/device/time/info 过滤；导出绑定固定提交上界并含 checksum、工程窗口行与波形 CSV；旧 v1 实验库兼容；Lab 工程会话包装留在 `cvsim/lab/engineering_checkpoint.py`，TDM 模块不反向依赖 Lab |
| C2 前端画布 | `cvsim/lab/static/engineering_panel.js`、`engineering_state.js`、`engineering_waveform.js`、`network.html`、`network.css`、`network_app.js`、`experiment_panel.js`、`network_component_panel.js` | 已接入工作台下方工程面板：延时线与接收链选择、名义槽数/带符号偏差/总时延、共享本振一次定义、分束比/PD/跨阻/带宽/输出单位/参考面/效率标定/ADC、显式保留波形；后端校验/预览是唯一物理量来源；配置撤销重做；55:45 标定待复核门控；创建/单槽/运行/暂停/恢复/导出 JSON 与 CSV；共享物理横轴 SVG 波形（缺样断线、饱和标记、窗口条与码字/窗口列表）；结果并列对比、后验依据与截止；导入星启版/六路按实际器件动态绑定；页面刷新后命令 ID 使用会话 nonce 避免旧命令冲突 |
| C3 统计与独立参照 | `docs/architecture/cvsim-p5-statistics.md`、`tests/test_tdm_engineering_statistics.py`、`tests/test_lab_engineering_acceptance.py`、`tests/xingqi_engineering_ref.py` | 已完成预声明统计与独立线性块参照；星启版基线 nullifier dB、127 槽偏移、tap 互换、±0.1 ns 邻槽交叉协方差、有限带宽单极点数字频率响应与同链真空归一化均有测试证据 |

## 3. 验收证据

### 3.1 V03b 探测模型

| 证据 | 输入与期望 | 实测 |
|---|---|---|
| `tests/test_tdm_receiver.py::test_receiver_power_polarity` | 平衡 `T=0.5, g∓=1`；`\|β\|²=PΔt/(hν)`；归一化增益 √2\|β\|，真空散粒方差 1/2；功率 ×4 增益 ×2、电流方差 ×4、归一化方差 1/2；反接极性翻转均值与控制符号、方差不变；负/非有限功率拒绝 | 通过 |
| `tests/test_tdm_receiver.py::test_unbalance_invalidates_efficiency` | `T=0.5→0.55` 同响应泄漏系数 `L=g+T−g−(1−T)` 从 0 到 0.1；效率单独声明时 `L/G` 保持 0.1/(2√(0.55·0.45))；改 PD2 响应后 `calibration_status=review_required` 且切换到显式线性模型；缺完整参数时请求电流拒绝 | 通过；失效模型 `strong_lo_linear_unbalanced_v1` |
| `tests/test_tdm_receiver.py::test_one_loss_only` | 0.95 已在光路 `E_port` 计入再声明为重复计损时拒绝 `duplicate_loss`；显式替换只乘一次 √0.95 | 通过 |
| `tests/test_tdm_receiver.py::test_unknown_pd_current` | 只有量子效率时归一化输出可用，`photocurrent/voltage` 标记不可用并给理由；显式请求电流/电压/波形拒绝 `unknown_pd_current`；未匹配本振拒绝；未知字段拒绝 | 通过 |
| `tests/test_tdm_engineering.py` | `bind_engineering` 按稳定物理 ID 绑定到 `homodyne`/`delay`，保留来源路径；布局移动不改指纹，改变物理参数改变指纹；空配置走旧指纹；光直连 ADC、错误 kind、缺失频响、负功率、非有限值、错误单位、未知版本均带位置拒绝 | 4 项通过 |
| `tests/test_lab_engineering_acceptance.py::test_fractional_delay_and_detector` | 重复计损拒绝；平衡输出归一化；55:45 同响应泄漏 0.1 | 通过 |
| `tests/test_lab_engineering_api.py::test_receiver_output_unit_and_reachable_delay` | 链级 `unit="A"/"V"` 选择 `photocurrent`/`voltage` 且不再被 TDM 接收链解析器以未知字段拒绝；六路网络中未经过延时线的 `hd_a` 允许 `delay_id=None`，经过延时线的 `hd_b` 绑定 `dly` | 通过 |
| `tests/test_lab_engineering_api.py`（标定复核与批量拒绝） | 55:45 验证返回 `can_run=false` 与 `calibration_review_required` 诊断、创建返回 409；`tasks` 批量与临时项目提交显式拒绝；`engineering_project_v1` 共享身份一致 | 4 项通过 |
| `tests/lab_engineering_probe.mjs`（标定门控） | 默认接收链含 0.95 效率声明，`T=0.55` 后校验状态变为待复核且创建/运行按钮禁用；改回 0.5 后恢复可创建 | 通过 |

### 3.2 V08c 可见后验

| 证据 | 输入与期望 | 实测 |
|---|---|---|
| `tests/test_tdm_visible.py::test_visible_three_efficiencies` | `two_mode_squeeze(vacuum(2),0.6,0,1)` 测 A 的 x，折回输入面读数 0.4。η=1、0.5、1e-9 三档 B 的 x 条件均值/方差/全方差与独立公式给定值对照；对照 loss+homodyne 与输入面等效 R 两条参照路径不叠加；η=0 直接无信息不除零 | 通过：η=1 均值 0.333461842804862、方差 0.276143077139102；η=0.5 均值 0.214819826799214、方差 0.500000000000000；η=1e-9 均值 6.037845416754078e-10、方差 0.905327782522950；三档全方差均为 0.905327783662187 |
| `tests/test_tdm_visible.py::test_information_cutoff` | 输出可用时刻 40 ns/80 ns；40 ns 截止只吸收第一条，改未来 80 ns 值不改变 40 ns 后验与后续控制；延迟交付 `available_s=100 ns` 在 50 ns 截止前不吸收 | 通过 |
| `tests/test_tdm_visible.py::test_duplicate_and_inconsistent_observations` | 同记录 ID 重复不二次收缩；同值新 ID 秩 0 标记无新信息；奇异不一致观测抛 `InconsistentObservationError`；相关电子噪声直接使用实际 `D=Cov(B,y), S=Cov(y)` | 通过 |
| `tests/test_tdm_visible.py::test_nonlinear_posterior_unavailable` | 量化/饱和/隐藏随机相位返回 `posterior_unavailable`，保持原均值协方差并保留 `last_available_s`，后续线性记录不静默恢复精确更新 | 通过 |
| `tests/test_lab_engineering_acceptance.py::test_visible_control_after_restart` | 工程状态检查点重启后槽 1 在 43 ns 交付记录、在 43 ns 更新可见后验（方差收缩并与直接条件化一致），50 ns 控制生效并按 `[40,80)` 在 50 ns 切成前 10 ns/后 30 ns，原模系数 −0.5、互补系数 √0.75；未来输入改变不改已提交控制 | 通过 |
| `tests/test_tdm_engineering_runtime.py::test_hidden_sample_never_drives_control` | 槽 0 内部隐藏样本存在但 40 ns 前无公开记录、无控制；槽 1 在 43 ns 交付后控制 50 ns 生效，控制值等于已交付公开值而非隐藏状态 | 通过 |
| `docs/architecture/cvsim-p5-statistics.md` + `tests/test_tdm_engineering_statistics.py` | N=1024，α=0.01（每项 0.005），主种子 1000..2023，独立复验 5000..6023。真空方差 0.5、压缩 r=0.3 方差 0.2744058180 | 通过：真空主验 0.501156 [0.4442, 0.5693]、复验 0.484241 [0.4291, 0.5500]；压缩主验 0.275040 [0.2438, 0.3124]、复验 0.265757 [0.2355, 0.3019]；无换种子放行 |
| C1 公开交付 | 工程实验槽 0 内部样本不成为公开行，槽 1 在 43 ns 后只交付 slot 0 的工程记录与窗口；窗口结果带单位/量纲/轴/有效性，`valid=true`；未归档时波形块为空 | `test_lab_engineering_api.py::test_no_hidden_rows`、`test_lab_engineering_acceptance.py` 通过 |

### 3.3 V09a 时间模与传播

| 证据 | 输入与期望 | 实测 |
|---|---|---|
| `tests/test_tdm_timebase.py::test_40ns_half_open`、`test_irregular_clock` | 1 GS/s 对齐 40 ns 为 40 点，窗口左闭右开，40 ns 样本归下一窗；975 MS/s 39 点；987.5 MS/s 连续两窗 40、39；时间从绝对序号计算不累加；抖动只改实际时刻；缺失标记保留；倒序时间需显式 `allow_reversal` | 通过 |
| `tests/test_tdm_timebase.py::test_weighted_gram_rank`、`test_modes_are_not_changed_by_resampling_rate` | 正交矩形窗交叉 0、半窗重叠 0.5、重复窗秩 1；非均匀权重、零范数、复函数拒绝；网格加密误差递减；采样率变化不隐式改变光学模数 | 通过 |
| `tests/test_tdm_temporal_delay.py::test_delay_signed_overlap` | 40 ns 矩形窗 N=128：5120.1 ns 主项 k−128=0.9975、邻项 k−129=0.0025；5119.9 ns 邻项 k−127=0.0025；零偏差还原整数队列；负延时拒绝；任意 ModeBasis 无对偶映射拒绝 | 通过 |
| `tests/test_tdm_temporal_delay.py::test_vacuum_completion_is_correlated` | 固定两行 K；Y 对角 0.00249375、非对角 −0.001246875；`KK†≤I`、同维 `is_cp_channel` 与异维 Ω 完全正性；真空输入输出仍为 I/2；仅对角独立噪声破坏真空不变性；相干脉冲均值、压缩对与远端参考交叉块传播 | 通过 |
| `tests/test_tdm_temporal_delay.py::test_missing_squeezed_boundary` | 未知/拒绝/相关边界显式拒绝；提供足够源范围时接受 | 通过 |
| `tests/test_tdm_engineering_delay.py::test_stream_matches_dense_window` | 1/2/3 槽短延时 × `−0.1/0/+0.1 ns` 共 9 组；流式、分段推进、联合多槽协方差与 `tests/p5_reference.py` 独立矩形交集+有限输入协方差参照在均值/协方差差 ≤1e-12；真空输出物理性；在途子段预算 2 | 9 组通过 |
| `tests/test_tdm_engineering_delay.py::test_early_neighbor_changes_cycle` | +0.1 ns 提前混入邻槽系数 0.0025 改变输出 k=4 均值；槽 2 未受影响；冷启动全真空协方差精确 I/2 | 通过 |
| `tests/test_tdm_engineering_delay.py::test_reject_unsupported_delay_paths` | 负物理延时拒绝；槽内控制未声明细分拒绝；模式预算只计 2 个在途子段而非 128 槽展开；串联/环路重耦合拒绝；缺槽周期不默认 40 ns | 通过 |
| `tests/test_lab_engineering_acceptance.py::test_fractional_delay_and_detector` | ±0.1 ns 邻槽与交叉协方差、独立参照、接收链归一化；单极点响应与频率响应幅相一致 | 通过 |
| `tests/test_lab_engineering_acceptance.py::test_ideal_limit_xingqi` | 复跑星启版 x/p 双轴 257 槽基线，四条零化子与 P0 夹具未舍入值绝对误差 ≤1e-10；理想极限工程接收链（零偏差、单位响应、无额外噪声/量化）还原理想 x_φ | 通过 |
| C3 独立线性参照与星启版 | `tests/xingqi_engineering_ref.py` 用独立输入块系数传播与因果 Cholesky 噪声因子；`test_xingqi_engineering_ideal_limit_and_tap_swap` 复现 P0 基线 nullifier dB（误差 <1e-10），基线端口方差 A=2.078923249158 B=2.094872683473、tap 互换后 A/B 方差互换；`delay_127` 保持 readout offset 128。`test_xingqi_fractional_delay_and_bandwidth` 验证 ±0.1 ns 邻槽交叉协方差约 1.685e-3、nullifier dB 从约 4.869825 变为约 4.8535、单极点数字频率响应 `(1-pole)/(1-pole e^{-jω})` 幅相回归与同链真空归一化 | 6 项通过（含新增 2 项） |

### 3.4 V09b 波形与 ADC

| 证据 | 输入与期望 | 实测 |
|---|---|---|
| `tests/test_tdm_response.py::test_impulse_across_slots` | FIR `y[k]=0.75q[k]+0.25q[k−1]` 冲激跨槽 0.75、0.25；分块推进与整块一致；纯延迟 2 样本；非整数纯延迟、负延时、非正 fc、空 FIR 拒绝 | 通过 |
| `tests/test_tdm_response.py::test_vacuum_neighbor_covariance` | 稳态方差 0.3125、相邻协方差 0.09375；冷启动首项 0.28125；显式核 Gram 补空间只加一次；非真空/相关输入协方差传播；退化 Gram 拒绝 | 通过 |
| `tests/test_tdm_response.py::test_signed_tone_gain_phase` | 单极点衰减 `exp(−2πfcΔt)`；正弦回归幅相与 `frequency_response` 一致；反号输入整段翻转；纯延迟相位；网格加密误差递减 | 通过 |
| `tests/test_tdm_response.py::test_receiver_shared_noise` | 同 `shared_noise_id` 两支路交叉协方差等于共享方差（只注入一次），不同源不相关，对称矩阵 | 通过 |
| `tests/test_tdm_digitizer.py::test_adc_edges_and_missing` | 2 位 `[-1,1)` V：−1→0、−0.5→1、0→2、0.5→3、1→3 且饱和；缺失样本码 −1、NaN、不补零；码中心重建标记量化；显式设备码本；40 点；未知 ADC 字段拒绝 | 通过 |
| `tests/test_tdm_digitizer.py::test_jitter_uses_actual_timestamps` | 抖动 `{1: +0.4 ns}` 后窗口权重按实际时刻 `[0.7,1.0,0.8,1.5]/4` 而非名义值；滤波-采样-提取顺序以实际时间戳回归幅相 | 通过 |
| `tests/test_tdm_digitizer.py::test_overlap_is_not_independent` | 重叠窗交叉协方差非零且等于 `C²WΣWᵀ`；不重叠窗为 0；同链真空标定归一化到 1/2；缺失/饱和/样本不足/LO 关/分母非正/标定失效返回无效原因且不触发控制；量化重建标记且不等于模拟；重提取不耗随机数 | 通过 |
| `tests/test_lab_engineering_acceptance.py::test_fractional_delay_and_detector` | 1 GS/s 对齐 40 点、987.5 MS/s 两窗 40/39、抖动权重、缺失窗口失效、响应分块一致与幅相回归 | 通过 |
| `examples/tdm_engineering.py` | 输出波形片段（时标、码字、缺样、滤波片段）、窗口有效/无效原因、三档可见条件态、43→50 ns 前馈系数（−0.5、0.8660254）和资源记录 | 运行退出码 0 |
| `examples/tdm_temporal_delay.py` | 5 组延时来源槽、权重、最大奇异值、CP、真空误差 0、模式预算与联合矩 | 运行退出码 0 |
| C1 波形/窗口/导出 | 显式 `retain_waveforms=true` 时 `waveform_blocks` 归档并按固定上界导出（`waveform_count`/checksum 稳定）；未显式保留时波形块 0；CSV 含 record/window/waveform 行；结果过滤 `kind/device/time_start_s/time_end_s/info_start_s/info_end_s` 只返回公开行 | `test_lab_engineering_api.py`、`test_lab_engineering_store.py` 通过 |
| C2 浏览器波形 | 真实浏览器提交 2 槽后显示 `探测器 1 · 采样点 40 · 缺样段 0 · 饱和点 0 · 窗口 2`、共享时间轴路径、`valid=true` 窗口与工程/理想并列计数；完成后导出 JSON 含 11 行、3 个波形块、0 无效值与 checksum，CSV 下载成功 | `lab_engineering_probe.mjs` 24/24 通过 |

### 3.5 检查点与可恢复（B6 / C1）

| 证据 | 期望 | 实测 |
|---|---|---|
| `tests/test_tdm_engineering_checkpoint.py::test_restore_partial_window` | 部分窗口（槽 0 内部采样已产生、未交付）编码→字节→解码保持状态与随机位置，续跑与不中断一致；摘要/数组/设计/配置不匹配拒绝 | 通过 |
| `::test_resume_before_delivery` | 待交付记录（43 ns）与队列保留，恢复后同槽交付并安排 50 ns 控制，不重复交付 | 通过 |
| `::test_fork_pending_control` | 已排队控制保留旧值，新策略只影响之后生成的控制；取消标志往返 | 通过 |
| `::test_legacy_bundle` | 旧 v1 `decode_checkpoint` 以 `unsupported_checkpoint_schema` 拒绝工程 v2；工程解码拒绝旧 v1 快照、错误版本与时间倒退 | 通过 |
| `tests/test_lab_engineering_store.py::test_restart_and_fault_atomic` | 事务内检查点、结果与波形块提交；`after_waveforms` fault hook 回滚全部统计与提交头；同 command_id 同 digest 幂等、不同 digest 冲突；关闭重开恢复工程准备与身份并继续与不中断一致；暂停/恢复状态一致；损坏提交数组报 `corrupted_commit` | 通过 |
| `::test_event_by_event_carries_slot_samples` | 后台 worker 按 `event` 推进时槽内理想样本跨提交和检查点保留；槽内重载后续跑到槽关闭与整槽参照读数一致 | 通过 |
| `::test_legacy_store_without_engineering` | 旧库/无工程实验仍走 v1 路径，`get_engineering_prepared` 返回空，工程改动不要求旧库迁移 | 通过 |
| `tests/lab_engineering_probe.mjs`（暂停/重启/恢复） | 真实浏览器单槽 2 槽后暂停（阶段 paused）；重启 uvicorn 进程并刷新页面找回已暂停实验；恢复并运行到 completed（4 槽、3 波形块）；导出绑定完成提交上界；分支切换后工程对比跟随 child 分支 | 通过 |

### 3.6 C2 前端探针与旧探针回归

| 证据 | 期望 | 实测 |
|---|---|---|
| `node --test tests/engineering_state.test.mjs tests/engineering_waveform.test.mjs` | 配置往返、单位换算、延时摘要、撤销重做、晚到结果与分支隔离、待复核门控、共享时间轴、缺样/饱和/窗口与后验依据 | 9 项通过（全量 Node 261 项中） |
| `node tests/lab_engineering_probe.mjs` | 隔离服务/临时库；从空白搭建两路、配置共享 LO 与接收链/延时/ADC、预览/校验、保存工程 JSON 重开、撤销重做、55:45 触发待复核并纠正、创建/单槽/暂停/重启服务/恢复/完成、JSON/CSV 导出、分支切换、导入星启版（4 接收链 2 延时）与六路（2 接收链 1 延时）、窄窗口无溢出、无脚本错误/无外部请求；原生 select 键盘无回退 | 24/24 通过；报告 `docs/architecture/cvsim-p5-engineering-probe.json`，截图 `docs/architecture/cvsim-p5-engineering-panel.png` |
| `node tests/lab_experiment_probe.mjs` | P4 持久实验面板回归（机器、创建、单槽/检查点/运行、结果、分支、导出、刷新找回、组合项目） | 20/20 通过 |
| `node tests/lab_network_probe.mjs` | P3 网络工作台、星启版四路、A7 交互与窄窗口、旧五线谱回归 | 124/124 通过（约 11 分钟，退出码 0） |
| `node tests/lab_interaction_probe.mjs` / `node tests/lab_undo_probe.mjs` | 旧交互与撤销探针；默认 CDP 端口首次启动出现 `Network.clearBrowserCache` 超时，改用空闲备用端口复跑 | interaction 全部 PASS；undo 11/11 通过（无 P5 回归） |

## 4. 全量回归与质量门

（最终轮结果，2026-12-18。）

| 命令 | 结果 |
|---|---|
| `uv run --no-sync ruff check .` | All checks passed |
| `uv run --no-sync mypy cvsim/` | Success: no issues found in 117 source files |
| P5 针对性 Python 回归（15 个 P5 测试文件） | `63 passed, 1 warning`（36.79s；含验收/API/store/预算/统计/内核） |
| 全量 `pytest tests/ -q --tb=short`（6 批串行） | **2281 passed, 12 skipped**（按收集顺序均衡分 6 批，累计约 14m43s，无失败、无 skipped 变化）；单进程整跑曾在约 12% 被系统因空闲内存不足停止，故按用户要求改分批执行 |
| 全量分批过程中新增发现与修复 | ① `test_doc_references.py` 路径正则把 `.json` 截成 `.js`，调整扩展名顺序后恢复；② `test_frontend_leaf_suite.py` 叶子测试计数 17→19，并同步 `docs/review-09-18-module-boundaries.md` 记录 P4/P5 新增叶子；③ `test_tdm_network.py` 禁止 TDM 导入 Lab，把 Lab 工程会话包装从 `cvsim/tdm/checkpoint.py` 移到 `cvsim/lab/engineering_checkpoint.py` 后通过 |
| `node --test tests/*.test.mjs` | 261 passed, 0 failed |
| `node tests/lab_engineering_probe.mjs` | 24/24 checks 通过 |
| `node tests/lab_experiment_probe.mjs` | 20/20 checks 通过 |
| `node tests/lab_network_probe.mjs` | 124/124 checks 通过 |
| `node tests/lab_interaction_probe.mjs` / `lab_undo_probe.mjs` | 全部 PASS / 11/11（备用端口） |
| `git diff --check` | 无输出 |
| `gh run list --limit 3` | 返回最近 3 条 2026-10-08 的 CI `completed/failure` 记录；本轮未提交、未推送，未产生新 CI 运行 |

回滚演练：工程能力是可选分支。不传 `engineering` 字段时旧 P4 验证、创建、命令、导出与恢复
路径保持原行为（`tests/test_lab_engineering_store.py::test_legacy_store_without_engineering`、
`tests/lab_experiment_probe.mjs` 20/20）；工程检查点外层 schema 独立，旧 v1 解码按设计拒绝
（`tests/test_tdm_engineering_checkpoint.py::test_legacy_bundle`）；工程实验不把快照降格写回
旧格式，也不清理或覆盖旧实验库；关闭工程入口只需客户端/路由不再传 `engineering`，已存在工程
实验仍可通过只读导出保留。

## 5. 文档与代码冲突、已知限制与未验证项

1. **工程检查点 schema**：为保持 `cvsim/tdm` 不反向依赖 `cvsim/lab`，Lab 工程会话外层
   schema 为 `cvsim_engineering_checkpoint_v1`（版本 2，`kind=lab_engineering_session`），
   内部嵌套原 v1 session bundle 与 `encode_engineering_checkpoint` 主状态；包装实现位于
   `cvsim/lab/engineering_checkpoint.py`（TDM 模块不得导入 Lab，由 `tests/test_tdm_network.py`
   边界守卫验证）。旧的 `decode_checkpoint` 路径保持拒绝该 schema（`unsupported_checkpoint_schema`），
   SQLite 读取器按 schema 显式分派。
2. **B5 单步语义**：`advance_engineering(unit="event")` 仍按整槽返回工程事件明细；
   Lab 会话 `advance(session, unit="event")` 支持真正逐事件游标推进，并把槽内尚未关闭的
   理想样本保存在检查点化的 `LabEngineeringState.pending_ideal` 中，供后台 worker 跨调用携带；
   `advance_engineering` 本身不实现逐事件中间物理状态。
3. **可见后验多槽复用**：`EngineeringRunPlan` 的可见后验使用固定 `y_index=0`，
   单槽/单次交付验证通过；连续多槽窗口的每槽独立输出变量未在 Lab 端到端接通。
4. **B1 不平衡模型**：保留泄漏项 L 与共享本振噪声系数，但 `advance_engineering` 的采样路径
   以归一化正交量为主，未将 B1 的 LO 噪声、损耗真空和电子噪声逐项注入联合协方差；
   相关项由 `receiver.py`、`response.py` 接口测试覆盖。
5. **C3 星启版与 Lab 端到端边界**：星启版四路的基线与亚槽/带宽证据来自独立线性块参照
   `tests/xingqi_engineering_ref.py` 和内核验收测试；浏览器探针验证星启版/六路夹具可导入并
   动态绑定 4 接收链 2 延时 / 2 接收链 1 延时并通过工程预览，但未在 Lab 持久会话中整段重放
   星启版 257 槽四路工程采样。六路夹具中 `hd_a` 不经延时线、`hd_b` 经 `dly` 的绑定通过
   API 验收；`delay_schedule` 仅交给可达延时的通道，无延时接收链保持独立。
6. **C1 入口边界**：`POST /network/projects/runs` 临时运行与 `POST /network/experiments/tasks`
   批量任务显式拒绝 `engineering`（`engineering_run_unsupported` / `engineering_batch_unsupported`）；
   工程运行只通过持久实验会话路径；未对旧实验库做 schema 迁移。
7. **C2 交互范围**：工程面板以单接收链选择与编辑为主，所有物理量（模型、单位、标定状态、
   预算、窗口、波形码字）来自后端预览/提交结果，前端只做配置编辑、单位换算、门控与
   SVG 展示；缺样/饱和标记、共享时间轴与窗口条由 Node 单测覆盖，探针对话框/确认由探针
   自动接受，非人工视觉审阅。
8. **B6/C1 原子性**：SQLite 单事务覆盖检查点数组、结果行与波形块；fault hook 与损坏数组
   已覆盖。并发进程同时写同一实验库、网络中断后的真实浏览器重试队列未在本轮压测。
9. **合成参数声明**：`tests/fixtures/p5/*.json`、示例、前端默认值与文档中的功率、响应度、
   噪声、带宽、位数、抖动全部标记为合成参数，仅用于软件验证；禁止从这些结果推出
   真机幅相、群时延、噪声谱、ADC 位数或系统达标结论。
10. **P4/P3 遗留与旧探针端口**：未改动既有 `circuit_v1`、`optical_network_v1/v2` 物理语义、
    五线谱与旧实验库；通用多实验对比和自动清理历史策略不在本轮范围。旧 interaction/undo
    探针在 Windows 默认 CDP 端口遇到 TIME_WAIT 占用时 `Network.clearBrowserCache` 超时，
    换空闲端口通过，属于探针环境端口竞争而非 P5 行为回归。
