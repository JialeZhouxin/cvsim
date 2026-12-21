# CVSim P8 实现与验证基线（T0、A1、A2、B1、B2、C1、C2、D1、D2、D3、E1、E2）

记录日期：2026-12-19（Asia/Shanghai）；工作区：`E:\02_Projects\turingQ\cv-photonic-notes`。
本文件记录 P8 全部批次的工作区基线、实现范围、测试证据、未验证项和文档与代码冲突。
本次保留全部既有 P7 未提交与未跟踪改动，未提交、未推送 Git；各批实现、验收与未验证项按批次记录如下。

## 1. 环境与工作区基线（T0）

| 项 | 记录 |
|---|---|
| 平台 / 工具 | Windows 10（`win32`），Git Bash；Python 通过 `.venv` 与 `uv run --no-sync` 运行；中文输出前启用 UTF-8 |
| 分支 / HEAD | `feat/cvsim-p5-engineering`，`1825d0fdfc22c453c4e527f4857a42d2ff6bbe99` |
| 改代码前工作区 | 29 个已修改跟踪文件，21 项 P7 未跟踪文件，均在实施前后保留；未回退 P7 修复 |
| 改代码前 CI | `gh run list --limit 3` 三条均为 2026-10-08 `master` 既有失败：`37767054887`、`37739747618`、`37736654149`，与本次分支无关 |
| 完成后 CI | `gh run list --limit 3` 仍为上述三条旧 `master` 失败记录；本次未提交、未推送，未触发新运行 |
| 交接用例复跑 | 计划指定 8 份测试 `91 passed, 1 warning in 11.61s`（计划 §2 记录为 76 项，以本次实测为准）；告警为既有 Starlette `httpx` 弃用提示 |
| 交接关键证据 | P7 原生分支正例 `test_native_policy_branch_prefix_and_first_instruction`、`test_native_policy_branch_matches_segmented_reference_event_by_event` 通过；旧工程控制拒绝 `test_engineering_feedback_is_explicitly_isolated` 通过；ADC 码字与饱和 `test_adc_real_config_codes_windows_and_delivery_timing`、`test_adc_real_config_saturation_and_missing_reported` 通过；检查点恢复 `test_pending_delivery_survives_checkpoint_roundtrip` 通过；局部精算 `test_local_from_committed_session_matches_continuous_run`、`test_recompute_readout_fallback_and_pending_cases` 通过 |

T0 交接命令（改代码前运行）：

```powershell
uv run --no-sync python -m pytest -q tests/test_lab_recompute_feedback.py tests/test_lab_recompute_plan.py tests/test_lab_recompute_local.py tests/test_lab_recompute_api.py tests/test_lab_engineering_delivery.py tests/test_tdm_engineering.py tests/test_tdm_digitizer.py tests/test_tdm_receiver.py
```

T0 参照输入与独立参照：

- 新增 `tests/fixtures/p8/two_branch_v2.json`：双支路工程 v2，`hd1` 展开为信号图接收链，`hd2` 保留旧快捷配置，`pm1` 相位受控。
- 新增 `tests/fixtures/p8/two_path_loop_v1.json`：由 P5 `receiver.json` 派生的两路循环工程 v1。
- 新增 `tests/fixtures/p8/four_way_shared_lo.json`：基于 P5 `xingqi_v1.json` 包装的四路共享本振输入。
- 复用 `tests/fixtures/p7/adc_voltage_project.json` 与 P5 `receiver.json`、`six_path_v1.json`、`xingqi_v1.json`；`six_path_v1.json` 已在 A2 新增用例中作为光学计划输入实际编译验证。
- 新增 `tests/p8_reference.py`：独立复振幅矩阵、逐样本加权和、ADC 码字中心与量化、手写控件交付时间表、固定角度严格相干态参照；不调用待测调度器生成唯一期望值。

## 2. A1：信号端口与工程项目往返

实现文件：

- 新增 `cvsim/tdm/signal_graph.py`：`parse_signal_graph` 与 `dump_signal_graph`，定义 `optical/analog/digital/control` 四类信号端口，校验重复 ID、缺输入、方向、负时延、布尔数值、非有限增益、光学扇出需显式分束、模式匹配证据、跨阻单位传播、数字只读扇出、跨层绑定、版本及组合定义递归；错误带源端与目标端实例/端口和位置。
- 扩展 `cvsim/tdm/catalog.py`：新增独立 `SIGNAL_CATALOG_VERSION` 与 `signal_device_catalog()`，包含本振源、混频分束器、光学分束器、光电二极管、差分放大、跨阻、线性滤波、ADC、积分器、线性控制器、相位驱动、加法器、信号延时与控制延时；未改变旧 `device_catalog()`。
- 扩展 `cvsim/tdm/engineering.py`：支持 `engineering_v2` 与 `engineering_project_v2`，新增 `pack_signal_project`、`unpack_signal_project`；旧入口对 v2 明确拒绝且不改写原文件；校验信号图与旧快捷配置不重复定义同一物理接收链；`internal_photocurrent` 能力同时要求绝对响应度与 `pd_output` 参考面。
- 扩展 `cvsim/lab/static/engineering_state.js`：`configToProject` 支持 v2，`configFromProject` 兼容 v1/v2，新增 `signalGraphFromProject` 与 `validateSignalGraphShape`。
- 新增 `tests/test_tdm_signal_graph.py`：覆盖 `test_signal_project_roundtrip_preserves_physics`、`test_signal_mismatch_locates_both_ports` 及四类信号元数据、重复 ID、缺输入、方向、负时延、布尔数值、非有限增益、未知器件、光学扇出、模式不匹配、缺模式证据、模拟单位不兼容、跨层绑定、数字只读扇出、未知版本等负例。
- 扩展 `tests/engineering_state.test.mjs`：新增 `signal_project_v2_roundtrip_and_shape_guard`。

状态：通过。

## 3. A2：信号依赖、因果顺序与项目预览

实现文件：

- 新增 `cvsim/tdm/signal_compiler.py`：`compile_signal_graph` 与 `fold_signal_graph`，展开组合器件并解析物理叶路径，逐端口对计算直通依赖与最早响应时间，未知依赖按可能直通，严格正延时打断瞬时环，报告完整依赖路径环路；拒绝槽内控制、递归组合、重复控制目标、非法目标与原生 `ReadoutRef` 参数争用；输出接收链、窗口来源、共享本振、控制目标、外部绑定解析、分项预算、分项能力与诊断。
- 衔接 `cvsim/tdm/engineering.py`、`cvsim/tdm/compiler.py`、`cvsim/tdm/hierarchy.py` 与 `cvsim/lab/project_api.py`：项目预览支持 v2 信号图，返回 `signal_capabilities` 与 `signal_plan`，分别声明读出、工程窗口控制、可见后验能力；存在控制目标而工程窗口控制未接入执行时，强制 `can_run=False` 并返回 `engineering_window_control_unavailable` 与替代路径；提交接口拒绝携带信号图。
- 新增 `tests/test_tdm_signal_compiler.py`：覆盖 `test_direct_filter_cycle_rejected`、`test_history_only_output_breaks_cycle`、`test_nested_target_maps_to_physical_leaf`、未知依赖、正延时、改参后新闭环、递归封装、控制目标冲突、槽内控制拒绝、非法目标、原生 `ReadoutRef` 冲突、分项能力与不可运行结论，以及 `six_path_v1.json` 物理接收链编译。

状态：通过；工程窗口控制执行未接入，能力已隔离。

## 4. B1：工程器件接入现有接收链

实现文件：

- `cvsim/tdm/signal_compiler.py` 将混频分束器、光电二极管、差分、跨阻、线性滤波、ADC、积分器、线性控制器与相位驱动编译为现有 `ReceiverMap`、`ResponsePlan`、`AdcSpec`、`WindowSpec` 链条；支持快捷配置、展开器件、再次折叠三路等价，未知拓扑拒绝；仅差分输出时单管电流能力按参考面判定为不可用。
- `cvsim/tdm/receiver.py` 默认请求输出补充 `internal_photodiode_current`；`efficiency.pd_polarity` 变化触发 `review_required` 复核警告。
- `cvsim/lab/engineering_run.py` 接入信号编译计划、窗口覆盖、存储重建与能力汇总；`engineering_v2` 校验共享本振并合并快捷接收链，冲突拒绝。
- 新增 `tests/test_lab_signal_chain.py`：覆盖快捷/展开/折叠三路等价（码字、窗值、波形、滤波尾部、标定指纹、极性）、50:50 改 55:45、单管响应度变化、极性失效与详细模型/新标定恢复、ADC 超量程窗口无效、未知拓扑拒绝、仅差分参考面单管电流不可用。

状态：通过。

## 5. B2：控制器可读窗口事件与交付

实现文件：

- 新增 `cvsim/tdm/window_control.py`：`DeliveredWindow`、`make_window_event`、`dedupe_window_events`、`due_window_events` 与 `window_control_value`。事件保存来源、设置、轮次、物理通道、槽、窗名、样本编号、权重、单位、标定版本、有效性/原因、`measured_s`、`available_s`、`triggers_control`、`binding_id`、量化与码字重建标记。
- 数字窗从真实码字按 code-center 重建，模拟窗使用校准后采样值；完成时间取槽末与最后依赖样本实际时刻较晚者，再叠加接收链延迟与 ADC 延迟各一次，读取已含 ADC 延迟的 `delivery_times_s` 不重复叠加；无效窗 `value=None`、`triggers_control=False`，不按零处理；事件身份去重且不合并不同来源同值读数。
- 扩展 `cvsim/lab/engineering_run.py`：`advance_lab_engineering` 在槽末产生新窗口事件并入队，新增 `deliver_due_window_events` 在打开新槽前交付到期旧窗，检查点保留待交付队列与已交付事件身份；仅显式 `window_control_bindings` 才赋 `binding_id` 资格，旧 `flip_phase` 路径未改动。
- 扩展 `cvsim/lab/experiment_session.py`：会话在打开新槽前交付到期窗口，向工程推进传入实验来源，工程输出包含 `delivered_windows` 与汇总计数。
- 新增 `tests/test_tdm_window_control.py`：覆盖已交付窗口才可驱动、码区间内控制不变与跨量化边界变化、无效窗不触发、3 ns/83 ns 延迟、主次通道、已含 ADC 时间戳不重复叠加、抖动、缺样、饱和、缺码、失效与复核标定、重复去重、会话集成、检查点恢复及显式绑定目标限定。

状态：通过；控制调度与光学事件生效未接入，能力已隔离。

## 6. 验证命令与结果

全部命令在仓库根目录执行，Python 统一使用 `uv run --no-sync`。

| 验证项 | 命令 | 结果与状态 |
|---|---|---|
| A1 新旧定向 | `uv run --no-sync python -m pytest -q tests/test_tdm_signal_graph.py tests/test_tdm_network.py tests/test_tdm_project_io.py tests/test_tdm_engineering.py tests/test_tdm_compiler_fixes.py` | `76 passed in 2.24s`；通过 |
| 前端工程状态 | `node --test tests/engineering_state.test.mjs` | 8 项通过、0 失败；通过 |
| A2 定向 | `uv run --no-sync python -m pytest -q tests/test_tdm_signal_compiler.py` | 8 项通过，1 条既有 Starlette 弃用告警；通过 |
| B1 定向 | `uv run --no-sync python -m pytest -q tests/test_lab_signal_chain.py` | 3 项通过；通过 |
| B2 定向 | `uv run --no-sync python -m pytest -q tests/test_tdm_window_control.py` | 5 项通过；通过 |
| 最终新增与受影响定向集合 | 28 份测试文件（A1/A2/B1/B2 新增文件，加工程、接收、响应、数字化、层级、编译器修复、项目 IO、工程 API/交付/本地/存储/验收、实验分析/API/分支/会话、重算反馈/计划/本地/API） | `232 passed, 1 warning in 48.28s`；通过 |
| Ruff | `uv run --no-sync ruff check .` | `All checks passed!`；通过 |
| Mypy | `uv run --no-sync mypy cvsim/` | `Success: no issues found in 127 source files`；通过 |
| 全量 pytest | 按用户要求本次不运行 | 未运行 |
| 浏览器探针与截图 | 本批不涉及 E 项 | 未运行 |
| P8 性能基准 `benchmark_tdm_p8.py` | 本批不涉及 E2 | 未运行 |
| C1/C2 本振传播与量子光场交接 | 本批不实施 | 未运行 |
| D1/D2/D3 控制调度、持久化与闭环重算 | 本批不实施；控制执行入口保持未接入 | 能力已隔离 |

## 7. 未验证项与阻碍

- C、D、E 各批次按用户要求未实施也未验证，P8 计划的 `cvsim-p8-benchmark.json`、`cvsim-p8-signal-probe.json` 与浏览器证据未生成。
- 未运行全量 pytest；只运行了交接、新增和受影响的定向集合。
- 工程窗口控制尚未接入实际调度与光学事件执行，因此 `triggers_control` 只表示资格，不代表已发令或已改变相位；该部分属于 D1/D2，状态为能力已隔离。
- Windows 平台未运行隔离进程性能基线与浏览器窄屏检查，属于 E2/E1 未运行。
- 既有三条 CI 失败均为 2026-10-08 旧 `master` 提交记录；本次未提交、未推送，无法以新 CI 运行核对，状态为失败（既有历史记录，与本次改动无关）。

## 8. 文档与代码冲突点

1. P8 计划 §2 提到“旧 filter 可声明直通依赖，器件目录未将其列为可运行器件”；当前代码 `network.filter_instance` 存在，但 `SUPPORTED_DEVICE_KINDS` 与 `device_catalog()` 均不包含旧 filter，P8 线性滤波器件以信号目录中的 `linear_filter` 表达。实现遵循代码现状，旧 filter 不在本轮开放运行。
2. P8 计划 §2 记录 T0 8 份交接测试 76 项通过；本次实际复跑为 `91 passed, 1 warning`，以本次实测为准。
3. 旧工程项目入口原本只接受 `engineering_v1`，`engineering_state.js` 的 `configFromProject` 原本只认 v1；按 P8 A1 要求已扩展为兼容 v1/v2，同时旧入口对 `engineering_project_v2` 明确拒绝且保留原文件，符合旧入口保护要求。
4. P8 计划要求工程窗口控制未接入执行时不得宣称可运行；代码在项目预览中以 `signal_capabilities.engineering_window_control.available=False`、`can_run=False` 与错误码 `engineering_window_control_unavailable` 强制拒绝，并与既有 `requires_review` 复核门控并列。
5. P8 计划 B2 要求“每个窗口只允许一个交付入口”；代码中窗口事件只由 `advance_lab_engineering` 槽末产生、由 `deliver_due_window_events` 唯一交付，旧快捷 `flip_phase` 路径未新增入口也不重复调度。
6. P8 A2 要求仅能求差值时单管电流不可用；代码通过 `internal_photodiode_current` 能力要求两只光电二极管均具备绝对响应度且参考面为 `pd_output` 才可用，旧 `photocurrent` 能力仍表示绝对响应度可得，两者边界不同。
7. `tests/README.md` 中历史测试数量与当前磁盘文件数存在差异，前端叶测试集合以 `tests/test_frontend_leaf_suite.py` 当前扫描结果为准。

## 9. C1/C2/D1 第二批实现与验证证据（2026-12-19）

本批在保留全部既有未提交与未跟踪改动、未提交未推送的前提下完成 C1、C2 与 D1；所有合成参数仅用于软件验证。

### 9.1 C1：本振分束、传播和相位参考

实现文件与范围：

- 新增 `cvsim/tdm/reference_field.py`：`ReferenceField` 保存复包络、`|a|²=power_w` 功率归一化、波长/频率、偏振、参考相位、时刻、随机源身份、路径、极性、透射率、损耗/相移记录、假设与来源。`propagate_reference(plan, slot, process_state, ...)` 复用 `U_beamsplitter`、`S_phase` 和新增 `processes.resolve_reference_inputs`，支持显式本振光路（源、分束器、相移器、损耗、混频器 LO 端）与旧版单一 `lo` 配置；共享参考源每槽按缓存采样一次，分支器件误差按设备单独记账，零本振暗端仍可传播。
- 修改 `cvsim/tdm/receiver.py`：`resolve_receiver` 与 `linearize_receiver` 对 `power_w <= 0` 抛出 `ReceiverError(code="zero_lo")`，拒绝归一化输出；实际到达探测器的本振功率/相位经 `ReferenceField.receiver_lo()` 进入 `linearize_receiver`。
- 修改 `cvsim/tdm/processes.py`：新增 `resolve_reference_inputs` 与 `relative_phase_angle`，沿用 `phi_eff = phi_set + ΔLO - ΔSignal` 约定，信号相位已入态时不重复扣除。
- 修改 `cvsim/tdm/signal_compiler.py`：`_lo_summary` 保留原有 `shared/sources/paths` 并新增 `reference` 子图（源、LO 光学器件、连接、混频器接收者映射），供参考场传播直接消费。
- 修改 `cvsim/tdm/catalog.py`：扩展 `lo_source` 可选功率/相位/波长/频率/偏振/参考相位/模式/态声明字段，以及 `optical_beamsplitter` 极性、`optical_phase`、`optical_loss`、控制器计算延迟；未改变旧 `device_catalog()` 默认输出。
- 修改 `cvsim/lab/engineering_run.py` 与 `cvsim/lab/experiment_session.py`：准备阶段按槽 0 传播参考场并把每探测器实际 LO 功率/相位交给 `linearize_receiver`；每个槽打开前按该槽推进过程状态传播参考场，将其实际相位冻结到 `SlotInputs.lo_phases`，使修改本振相位真实改变非零相干输入的测量分布。
- 新增 `tests/test_tdm_reference_field.py`：`test_split_power_and_phase_match_complex_transfer` 覆盖暗端、互换端口、不等分束、1 mW→两臂 0.5 mW→四路 0.25 mW、相移、损耗与极性；`test_shared_reference_is_sampled_once` 验证共享源只采样一次、分支误差只改对应臂并记录来源；`test_zero_lo_rejects_normalized_output` 验证零本振拒绝归一化、暗端与 `receiver_map_from_reference` 实际功率/相位接入。

状态：通过。

### 9.2 C2：经典本振与量子光场交接

实现文件与范围：

- 在 `cvsim/tdm/reference_field.py` 新增 `CoherentMode`、`MixedReference`、`DetectionResult`、`coherent_mode_from_reference`、`reference_to_coherent_state`、`mix_reference_with_signal`、`reference_homodyne_detection`、`request_reference_use` 与 `validate_reference_mode`。已知相干态按 `|α|²=PΔt/(hν)` 与 `α=√|α|²e^{iφ}` 换算，协方差取真空 `I/2`；显式 Gaussian 输入经 `GaussianState.product` 与 `S_beamsplitter` 联合演化，保留模式身份与均值/完整协方差；仅功率、未知涨落或外部纠缠拒绝恢复，同一份光同时作未衰减本振与独立信号以 `reference_reused_as_signal` 拒绝；波长、偏振、时间模失配在运行前预拒绝，显式失配模型仅记录假设。
- 修改 `cvsim/tdm/network.py`：新增 `coherent_input_from_reference` 与 `input_from_reference`，把显式已知相干参考场转为网络 `InputState.coherent`。
- 修改 `cvsim/tdm/processes.py`、`cvsim/tdm/signal_compiler.py` 与 `cvsim/lab/engineering_run.py`，接入共享/相对相位、模式预校验、实际 LO 场及强本振线性化/P7 槽内波形合成边界记录。
- 新增 `tests/test_lab_reference_interference.py`：`test_reference_used_for_detection_or_coherent_injection` 覆盖终端强本振零差、混频后继续传播两种请求，并与独立显式 Gaussian 输入的均值/完整协方差/模式身份对照；`test_homodyne_phase_signs_and_common_vs_relative_phase` 覆盖 0/π/2/π、反接极性、共用相位抵消与已入态信号漂移不重复扣除；`test_mode_mismatch_pre_rejection_and_linearization_boundary` 覆盖波长/偏振/时间模预拒绝、失配模型记录与边界记录；`test_engineering_session_uses_arriving_lo_power_and_phase` 经真实项目/会话验证 LO 光路损耗/相移改变接收链功率/相位与读数分布。

状态：通过。

### 9.3 D1：已交付窗口驱动后续光学事件

实现文件与范围：

- `cvsim/tdm/window_control.py`：新增 `ScheduledControl`、`schedule_window_control`、`select_boundary_controls`、`freeze_boundary_controls`，实现 `gain*window+offset` 相位增量、`available_s+计算延迟+驱动延迟` 最早生效、严格晚于来源槽的首个整槽边界、隐藏/无效/失配/槽内不可表达/迟到拒绝、同边界按 `(delivered_s, source_slot, stable id)` 覆盖并保留覆盖记录与 `slot_hold` 保持。
- `cvsim/tdm/runtime.py`：新增只读 `SlotInputs`，`step_event`/`step_slot` 可选接收；在 `_resolve_params` 解析原参数后、`resolve_event_inputs` 随机过程漂移前合入相位增量与 homodyne LO 相位；无输入时保持旧行为。
- `cvsim/lab/engineering_run.py` 与 `cvsim/lab/experiment_session.py`：`deliver_due_window_events` 为唯一公开窗口交付入口并兼容旧版固定翻相；槽边界分离旧窗交付与新窗产生；`freeze_slot_inputs` 锁定本槽相位增量、LO 相位与参考场；会话打开新槽前交付到期窗并冻结输入，槽内逐事件续步复用同一冻结输入，过渡工程载荷在仅发生边界交付时也保留交付与调度记录。
- `cvsim/tdm/engineering_runtime.py`：旧版固定翻相控制按稳定 `id` 去重，重复投递或恢复不会再次调度或重复生效。
- 新增 `tests/test_tdm_window_scheduler.py` 与 `tests/test_lab_engineering_feedback.py`（保留 `tests/test_lab_recompute_feedback.py` 的 v1 负例和原生前馈正例）：覆盖手算时序表（周期 40 ns，源槽 0；延迟 0/3/83 ns 与 0/7/37/37.1 ns 得到目标槽 1/2/2/3/4）、相位夹具（窗值 0.25、增益 2、偏置 0.1、原角 0 → 0.6 rad；PM1 后 `pre_measure` 均值 `(√2 cos0.6, √2 sin0.6)`、协方差 `I/2`）、真实 ADC 与连续值窗两个正例、隐藏样本/无效/饱和/迟到/重复/槽内不可表达拒绝、逐事件与逐槽一致，以及真实会话中后续光学相移与 HD2 读数变化。
- 更新 `tests/test_tdm_signal_compiler.py::test_project_preview_signal_capabilities_and_not_runnable`：D1 接线后 `two_branch_v2` 预览为 `can_run=True` 且 `engineering_window_control.available=True`。

状态：通过。

### 9.4 本批验证命令与结果

| 验证项 | 命令 | 结果与状态 |
|---|---|---|
| 改代码后 CI 记录 | `gh run list --limit 3` | 仍为 2026-10-08 旧 `master` 三条既有失败 `37767054887`、`37739747618`、`37736654149`；本次未提交未推送 |
| C1/C2/D1 新增与受影响定向 | `uv run --no-sync python -m pytest -q tests/test_tdm_reference_field.py tests/test_lab_reference_interference.py tests/test_tdm_window_scheduler.py tests/test_lab_engineering_feedback.py tests/test_tdm_window_control.py tests/test_tdm_signal_compiler.py tests/test_tdm_signal_graph.py tests/test_lab_signal_chain.py tests/test_lab_engineering_delivery.py tests/test_lab_engineering_api.py tests/test_lab_engineering_acceptance.py tests/test_lab_engineering_store.py tests/test_lab_recompute_feedback.py tests/test_lab_recompute_plan.py tests/test_lab_recompute_local.py tests/test_lab_recompute_api.py tests/test_tdm_processes.py tests/test_tdm_receiver.py tests/test_tdm_network.py tests/test_tdm_engineering.py tests/test_tdm_engineering_runtime.py tests/test_tdm_engineering_checkpoint.py tests/test_lab_experiment_session.py tests/test_lab_experiment_api.py tests/test_lab_experiment_branch.py tests/test_lab_project_api.py` | `231 passed, 1 warning in 48.11s`；通过（告警为既有 Starlette `httpx` 弃用提示） |
| 新增核心定向复跑 | 上述前 8 份测试 | `63 passed, 1 warning in 6.55s`；通过 |
| Ruff | `uv run --no-sync ruff check .` | `All checks passed!`；通过 |
| Mypy | `uv run --no-sync mypy cvsim/` | `Success: no issues found in 128 source files`；通过 |
| 受影响 Node 状态测试 | `node --test tests/engineering_state.test.mjs tests/analysis_state.test.mjs` | 21 项通过、0 失败；通过 |
| 全量 pytest | 按用户要求本次不运行 | 未运行 |
| 浏览器探针/截图与 E1/E2 性能基准 | 本批不涉及 | 未运行 |

### 9.5 未验证项与阻碍

- C/D/E 其余批次（D2、D3、E1、E2）尚未实施，未生成对应检查点、闭环重算验收、浏览器与性能基准证据。
- 未运行全量 pytest；仅运行新增与受影响的定向集合。
- 本机未进行真实光学硬件标定；本振功率、损耗、失配模型、模式声明均为合成参数，仅证明软件语义与边界。
- 强本振线性化与 P7 槽内波形合成的边界按声明记录，不包含有限本振精确光子计数或槽内任意波形合成。
- 三条既有 CI 失败仍为旧 `master` 提交记录，本次未提交未推送。

### 9.6 文档与代码冲突点（本批新增）

1. 原 `tests/test_tdm_signal_compiler.py` 断言 `two_branch_v2` 预览 `can_run=False` 且工程窗口控制不可用；D1 接入后实际能力为可运行，本轮已按新语义更新该测试断言，计划中“未接入时不得宣称可运行”的结论不再适用于已接入后的 D1。
2. 现有 `tests/fixtures/p8/four_way_shared_lo.json` 顶层含 `note` 字段，`unpack_engineering_project` 对顶层未知字段严格拒绝；测试若直接传入该夹具需先移除 `note` 或由调用方清洗，本轮未改写既有夹具。
3. 旧版单一 `lo` 配置没有显式分束拓扑，C1 按“共享同一源参考场”传播到各接收链，各接收链功率均取共享 `lo` 配置；需要物理分束功率分配时必须使用显式信号图 LO 子图（如 `lo_source -> optical_beamsplitter/optical_phase/optical_loss -> mixer_beamsplitter`）。
4. 时间模匹配边界：`validate_reference_mode` 与 `propagate_reference` 将 `slot_rect`/`rectangular` 视为已声明的槽矩形模，允许其与端口 `basis="discrete_orthogonal"` 对齐；显式非矩形模（如 `fourier_mode`）与端口声明不一致时按 `mode_mismatch` 预拒绝。该取舍与 P7 槽矩形时间基保持一致。
5. 旧版固定 `flip_phase` 去重已在 `engineering_runtime.py` 按稳定控制 `id` 实现，并由既有 v1 隔离用例和 `test_duplicate_delivery_attempt_is_idempotent` 间接覆盖；尚未单独构造重复 `flip_phase` 指令回放用例，D2 检查点恢复用例应补充验证。

## 10. D2/D3 第三批实现与验证证据（2026-12-19）

本批完成持久化/恢复/未来策略分支（D2）与闭环重算验收（D3），保留全部既有未提交与未跟踪改动，未提交未推送；测试与夹具参数均为合成数据。

### 10.1 D2：持久化、暂停恢复和未来策略分支

实现文件与范围：

- `cvsim/lab/engineering_run.py`：工程状态独立版本化为 `lab_engineering_state_v2`，兼容旧 `lab_engineering_state_v1` 原语义（旧载荷不从缺失历史猜测控制指令）。v2 原子保存信号图与 `signal_plan_fingerprint`、`engineering_fingerprint`、`prepared_fingerprint`、未完成 `pending_ideal`、待交付 `pending_windows` 与去重 `delivered_window_ids`、待生效/已应用/被覆盖控制、当前保持量 `held_phase_increments`、本槽冻结输入、随机过程位置与去重信息；`deserialize_lab_state` 校验摘要并重建冻结参考场中的 `ReferenceField`；新增 `estimate_lab_state_memory` 将运行时常驻状态和历史归档（`archive_ids`、已应用/覆盖控制与 `control_log`）分开计费。
- `cvsim/lab/engineering_checkpoint.py`：检查点顶层与嵌套 extra 元数据写入 `lab_state_version`、信号计划/信号图摘要、工程版本；解码强制校验信号图/计划指纹与随机过程位置一致性，损坏、未知版本或不一致分别以稳定错误码拒绝。
- `cvsim/lab/experiment_branch.py`、`cvsim/tdm/policy.py`：`fork_branch` 继承父提交、策略版本及随机策略/标签；`normalize_control_policy(..., engineering_run=...)` 将原生 `plan.feedforward` 校验与工程 `signal_plan.window_control_bindings` 校验分离，未知工程目标拒绝。
- `cvsim/lab/engineering_run.py` 与 `cvsim/lab/experiment_session.py`：`deliver_due_window_events` 按发令槽解析已生效策略，`advance_lab_engineering` 与边界交付传递当前控制策略；已排队指令保留旧值，迟到命令以 `control_arrives_late` 拒绝。
- 新增 `tests/test_lab_signal_checkpoint.py`：覆盖 v2 元数据持久化与损坏拒绝、v1 旧语义、冻结参考场重建、常驻/归档分开计费；槽内单通道已测、窗口待交付/已发未生效、PM1 目标门前后、切换设置恢复与不间断逐事件一致；fork 保留已排队旧相位而新窗口按新策略、不同目标隔离、原生与工程绑定独立校验；发令槽策略生效与迟到拒绝；同命令重试、写入中断回滚、丢失应答重试与损坏提交回退到最后一个完整提交。

状态：通过。

### 10.2 D3：闭环重算、局部精算验收与 V11b

实现文件与范围：

- `cvsim/lab/experiment_recompute.py`：`plan_recompute` 新增 `preview_kind` 区分 `original_record`、`offline_window`、`readout_only`、`policy_branch`、`feedback_resim`，输出最早失效位置、检查点与响应历史、首个可能受影响工程控制目标、`output_range`/`display_range`/`actual_compute_range`、可配对区间与预算估计，预览保持只读。冻结工程配置变更的受影响目标扫描全部来源槽并在实验截止内列出，控制延迟变更同时保留被替换的旧目标槽。
- 新增 `recompute_feedback_session(store, plan)`：复用正常 `open_session`/`advance`/`finish_session`/`store.commit` 路径与命令幂等。未来策略建立/复用子分支并从父提交非零前缀继续（报告记录 `checkpoint_used`、`truly_reused_slots`、`recomputed_from_slot`）；冻结工程配置变更通过 `build_feedback_run_variant` 重建信号图、冻结配置、计划指纹与标定，生成带父来源元数据的独立派生实验并从槽 0 完整推进；响应模型变化重新建立新模型历史，旧检查点仅显示候选并标记不兼容，无可靠检查点时保留 `no_checkpoint_before_start` 原因。报告包含逐槽窗口、真实光学记录、控制时间线、首相位差、首光学差、活跃态、待交付窗口/记录与待生效控制，明确 `samples.regenerated=true`、`reused_ideal_samples=false`，不重放旧分支固定理想样本。
- `cvsim/lab/engineering_local.py`：新增 `build_feedback_run_variant`，支持控制窗、接收带宽/读出、控制延迟与控制器增益变更，重建校准并保留父工程只读；重编信号图时传入项目 `source_map` 绑定以支持物理别名。
- `cvsim/lab/experiment_commands.py`、`experiment_api.py`、`experiment_export.py`：`_validate_recompute` 放行已证明为 `feedback_resim` 的工程闭环计划，同时保留旧 v1 `requires_feedback_recompute` 拒绝；执行路径调用 `recompute_feedback_session`、存储 `recompute_feedback` 报告并支持同命令重试幂等对账；API 预览工程实验可省略 detector（按主接收链与已提交范围解析）；比较/导出回退位置带出 `preview_kind`、控制目标、响应历史、输出范围、派生实验与分支信息。
- 新增 `tests/test_lab_feedback_recompute.py`：8 槽实验选择 `[2,4)`，覆盖控制窗、接收带宽、控制延迟与未来增益策略分支；验证五类预览只读与字段、至少一个受影响控制目标在槽 4 及之后；控制窗/带宽/延迟分别与从槽 0 运行的独立严格会话对照事件序列、有效窗口、控制时序、逐槽相位、活跃态、后续读数与未交付队列，并断言 HD2 真实光学读数变化；覆盖非零前缀策略复用正例、无可靠检查点全量回退正例、关闭反馈（增益/偏置归零）复现移除相位绑定的开环参照、v1/未知目标/不支持组合拒绝、父实验提交/块/结果保留、命令与 API 幂等重试及导出。

V11b 状态：本批 D3 双支路正例通过，首个不同相位和真实光学读数均与独立全量严格会话相符，且影响越过 `[2,4)` 选区；P8 整体仍未结案（E1/E2 未实施）。

### 10.3 本批验证命令与结果

| 验证项 | 命令 | 结果与状态 |
|---|---|---|
| 改代码前后 CI 记录 | `gh run list --limit 3` | 前后均为 2026-10-08 旧 `master` 三条既有失败 `37767054887`、`37739747618`、`37736654149`；本次未提交未推送 |
| D2/D3 新增与受影响定向集合 | `uv run --no-sync python -m pytest -q tests/test_lab_feedback_recompute.py tests/test_lab_signal_checkpoint.py tests/test_lab_recompute_api.py tests/test_lab_recompute_feedback.py tests/test_lab_recompute_plan.py tests/test_lab_recompute_local.py tests/test_lab_engineering_store.py tests/test_tdm_engineering_checkpoint.py tests/test_tdm_window_control.py tests/test_tdm_window_scheduler.py tests/test_lab_engineering_feedback.py tests/test_lab_experiment_commands.py tests/test_lab_experiment_api.py tests/test_lab_experiment_analysis.py` | `114 passed, 1 warning in 32.79s`；通过（告警为既有 Starlette `httpx` 弃用提示） |
| 分支与策略回归 | `uv run --no-sync python -m pytest -q tests/test_lab_experiment_branch.py` | `12 passed in 2.17s`；通过（需用 `python -m pytest` 使仓库根进入 `sys.path`，因 `tests/` 无 `__init__.py`） |
| Ruff | `uv run --no-sync ruff check .` | `All checks passed!`；通过 |
| Mypy | `uv run --no-sync mypy cvsim/` | `Success: no issues found in 128 source files`；通过 |
| 受影响 Node 状态测试 | `node --test tests/engineering_state.test.mjs tests/analysis_state.test.mjs` | 21 项通过、0 失败；通过 |
| 全量 pytest | 按用户要求本次不运行 | 未运行 |
| 浏览器探针与截图、E1/E2 性能基准 | 本批不涉及 | 未运行 |

### 10.4 未验证项与阻碍

- E1、E2 尚未实施：浏览器隔离主流程、画布/信号图界面、系统对账与 `benchmark_tdm_p8.py` 未运行，P8 不能整体结案。
- 未运行全量 pytest；仅运行 D2/D3 新增、受影响工程/重算/实验 API 集合与分支回归。
- V11b 仅对本批双支路合成夹具与上述四类变更、开环参照完成独立严格对照；未外推到循环网络或真实硬件。
- 历史 `flip_phase` 重复投递回放仍缺少独立单列用例；D2 的 v2 检查点恢复与已发控制去重已由新增用例覆盖。
- 三条既有 CI 失败仍为旧 `master` 提交记录，本次未提交未推送，无法以新 CI 运行核对。

### 10.5 文档与代码冲突点（本批新增）

1. `experiment_store.py` 既有原子提交、故障注入和命令行幂等已能满足 D2/D3；信号图与 D1 字段通过 `engineering_checkpoint.py` 的独立工程会话元数据承载，因此未改动 `experiment_store.py` 或 `cvsim/tdm/checkpoint.py` 的协议格式，D2 检查点版本仍为外层 `cvsim_engineering_checkpoint_v1`、内层 `lab_engineering_state_v2`。
2. 旧 `LAB_STATE_VERSION` 在 D1 后已含 D1 字段却未独立版本化；本批将新状态定为 v2，同时把旧 v1 明确定义为“不含 D1/D2 历史字段”的旧语义，缺失字段不反推控制指令。D1 冻结输入中的 `reference_fields` 在恢复时重建为 `ReferenceField`。
3. P7 的 `recompute_readout` 依赖重放旧分支固定理想样本，不适用于反馈闭环；本批保留其 v1 拒绝与局部读出路径，闭环统一走 `recompute_feedback_session` 逐槽重新推进。
4. 工程控制延迟变更只改变 `signal_plan` 指纹、存储配置摘要和 `engineering_identity`，不会改变原有 `engineering_fingerprint`（该指纹覆盖工程通道计划；信号图延迟位于 `signal_plan`/`stored_config_hash`）；派生实验以完整 `engineering_identity` 和父来源元数据区分。
5. 既有 `tests/fixtures/p8/four_way_shared_lo.json` 顶层 `note` 字段仍被严格项目解包拒绝，涉及该夹具的测试继续由调用方先移除 `note`；本批未改夹具。


## 11. E1 画布、执行界面与浏览器验收证据（2026-12-19）

本批完成 E1：新增信号图画布/面板与时间线，扩展工程/分析面板，补充前端叶测试与隔离浏览器探针。保留全部既有未提交与未跟踪改动，未提交未推送；测试与界面数据均为合成参数，仅用于软件验证。

### 11.1 实现文件与范围

- 新增 `cvsim/lab/static/signal_graph.js`（`signal_graph_v1`）：四类端口与 16 个信号器件目录，端口声明名称、方向、信号类型、单位、时钟、扇出和元数据；支持放置、复制、删除、参数更新、接线/断线、外部绑定、积分器窗口与相位驱动目标；按快捷接收链展开/折叠（HD1 展开为 11 个器件、2 个外部绑定，折叠恢复 `engineering_v1` 快捷配置并可再次展开）；从 `source_instance/source_port/target_instance/target_port/instance/port`、`details.source/targets/edges` 提取诊断端点；按公开分支状态与重算报告归并时间线状态（`pending_delivery` 待交付、`waiting` 等待生效、`applied` 已应用、`overridden` 已覆盖、`invalid` 无效），计算首次生效槽、定位指令来源窗口与受控器件；`signal_timeline_export_v1` 仅输出白名单字段，不导出 `hidden`、`sample_ids`、`weights`、`ideal_samples`、`external_samples`。
- 参数显示换算改为十进制字符串移位（`formatParamForDisplay` 只读显示，`parseParamForDisplay` 仅在显式编辑时写回 SI 值），修复 `100.123456 MHz` 经浮点除法写回为 `100123456.00000001 Hz` 的漂移；显示/回写不按显示精度舍入。
- 新增 `cvsim/lab/static/signal_panel.js`：独立信号面板，使用 `signal-` 类名前缀和独立容器，不改变旧光学画布 `.palette-item`/`.network-node` 计数；提供器件库点击与拖放、端口点击接线、展开/折叠、窗口/目标相移器选择、复制/删除/撤销/重做、参数编辑器（含单位显示）、连线/绑定列表、诊断按钮与摘要；与工程面板共享历史快照。
- 扩展 `engineering_state.js`：历史快照同时保存工程配置与信号图，新增 `updateWorkspace`、`effectiveEngineeringConfig`、`hasActiveSignalGraph`、`engineeringDiagnostics`；`describeEngineeringView` 合并信号计划能力与诊断，兼容旧 `engineering_v1`/旧快照。
- 扩展 `network_canvas.js`：支持 `classPrefix`，端口标签显示方向、名称、类型和单位（title 含扇出），从诊断同时高亮源端/目标端节点与端口、错误连线及瞬时环 `details.edges` 两端。
- 扩展 `engineering_panel.js`：校验、创建、保存、重开透传 `signal_graph` 与 `engineering_v2`；校验失败保留草稿与诊断；刷新实验时把分支、提交、结果行与状态传给时间线；展开接收链后分析探测器列表并入混频器物理叶，避免遗漏已展开接收链。
- 扩展 `analysis_panel.js`/`analysis_state.js`：新增时间线区块并排显示来源槽、窗口值/有效性、交付、指令、实际相移与后续读数；点选指令定位来源窗口、受控相移器和信号控制器；新增 `window` 变更类型与精确秒转换；重算预览增加变更摘要（含控制窗名称与范围）。
- 扩展 `network_app.js`/`network.html`/`network.css`：装配信号面板，支持 `engineering_project_v2` 文件重开恢复信号图并兼容旧 `engineering_project_v1`；新增信号面板与时间线样式及 1100/760 窄屏规则。
- 扩展 `experiment_api.py`/`project_api.py`：创建实验接受 `signal_graph` 与 `engineering_project_v2` 文档（仅给 `signal_graph` 缺 `engineering` 返回 422 `missing_field`）；分支状态增量公开 `applied_controls`、`overridden_controls`、`control_log`、`pending_windows`、`pending_controls_items`、`held_phase_increments`、`frozen_slot_inputs` 等时间线字段（`frozen_slot_inputs` 不含隐藏参考场）；`TdmError` 校验失败响应透传源/目标端点与 `details` 供前端高亮。
- 新增 `tests/signal_graph.test.mjs`（7 项）、`tests/test_lab_signal_project_api.py`（2 项）、`tests/lab_signal_probe.mjs`；维护 `tests/test_frontend_leaf_suite.py` 叶测试集合（20→21，加入 P8 `signal_graph` 叶）。

### 11.2 E1 浏览器探针与证据

探针 `tests/lab_signal_probe.mjs` 使用动态空闲端口、临时实验库，以及仓库根目录下本次新建的 `.probe-p8-<唯一值>/`，定向设置 `PROBE_REPORT_DIR`、`CVSIM_EXPERIMENT_DB`、`CVSIM_LOCAL_DIR`，串行运行；结束后归档报告与截图并清理临时目录。探针全程通过真实页面控件（CDP 指针/键盘/文件输入/下载）操作，未直接调用 API 写入；API 仅用于读取原始记录核对界面数值。

覆盖与结果（36/36 项通过，报告 `generated_at=2026-12-19T09:04:30.442Z`，浏览器 `Edg/159.0.4402.55`，动态端口 53380/53381，报告归档 `docs/architecture/cvsim-p8-signal-probe.json`，截图 `docs/architecture/cvsim-p8-signal-error.png`、`docs/architecture/cvsim-p8-signal-panel.png`，截图按仓库既有约定被 `.gitignore` 忽略）：

1. 从空白画布经光学器件库放置两路非零相干光（`alpha=[1,0]`、`[0.5,0.2]`）、相移器 `phase` 与两个零差接收链 `homodyne`、`homodyne_2`，经端口点击接线；配置 HD1 响应度 `2e-8 A/W`、8 位 `±5 V` ADC 并启用。
2. 信号面板选择接收链 `homodyne`、窗口 `slot` 与目标相移器 `phase`，展开为 11 个独立器件与 2 个外部绑定，`engineering_window_control` 能力可用；画布与检查器显示端口方向、名称、类型和单位。折叠回 0 个器件并通过校验，再展开保留 PD 与 ADC 参数。
3. 器件库放置加法器、复制为 `adder_copy`、撤销/重做、删除恢复校验通过。
4. 四类失败均保留草稿并高亮源端与目标端：光输出 `homodyne_mix.diff` 直连 ADC 输入报 `signal_type_mismatch`；滤波输出单位改 `A` 报 `incompatible_units`（高亮 `homodyne_tia.out` 与 `homodyne_filt.in`）；删本振连线报 `missing_input`（高亮 `homodyne_mix.lo`）；删 `homodyne_ctrl.out → homodyne_drv.in` 后把驱动输出接自身输入报 `causal_cycle`，高亮 `homodyne_drv.out`/`in`。逐项修复后恢复 11 连线、2 绑定并通过校验。
5. 滤波截止频率显示 `100 MHz`，显式编辑为 `100.123456` 后下载保存文件检查为精确 `100123456 Hz`，再改回 `100 MHz`；最终工程 JSON 为 `engineering_project_v2`、`engineering_v2`、11 器件/11 连线/2 绑定、接收链与 ADC 参数完整。经页面文件输入重开恢复 5 个光学器件、11 个信号器件、绑定、`slot` 窗口、`phase` 目标与显示值 `100`。
6. 工程面板创建 `signal-probe`（60 槽、保留波形），运行后暂停在完整提交（`completed_slots=39`，非零且未完成，时间线同时出现 `applied` 与 `pending_delivery` 条目）；重启 uvicorn 后重开工程文件与实验仍恢复暂停状态。
7. 暂停时创建策略分支 `gain-branch`（目标 `phase.theta`、增益 3、随机策略 same、生效槽留空）：预览显示首次受影响槽 39（历史起点槽 39、重算区间 `[39, 60)`、可配对 `same_underlying_random_process_until_policy_change`）；执行后父分支提交 `2aa7bb2e5d9d` 未变，子分支完成后共 58 条应用控制，切分前已排队控制保留旧增益 1，后续项使用增益 3（符合 D2 语义）。
8. 切回 `main` 恢复运行至 60 槽完成，最终提交 `completed_slots=60`；以 `/network/experiments/signal-probe` 的原始 `applied_controls`、窗口行与结果行核对界面：首个应用控制目标槽 2、共 58 条应用控制，界面时间线摘要 `data-first-effective-slot=2`、来源槽/窗口值/有效性与指令值/实际相移/策略版本逐项一致；点选已应用指令定位到来源窗口 `homodyne.slot` 槽 0、受控相移器 `phase.theta` 与信号器件 `homodyne_drv`。
9. 时间线导出 `signal-probe-main-timeline.json`：`signal_timeline_export_v1`、来源实验/分支/`branch_id`/提交一致、首次生效槽 2、应用指令数 58、策略版本 `window_control_policy_v1`，无隐藏样本字段。
10. `gain-branch` 与 `main` 分支对比：配对 179/179 有效，配置差异含 `policy`，首次分歧槽 39（`homodyne_2`，窗口 `slot`，左 `0.21634794` / 右 `-0.473543727`，1560 ns），回退位置 `branch_compare` 复用槽 39；导出 `branch-comparison.json` 含配对依据与首次分歧，不含隐藏样本。
11. 改控制窗 `slot` 为 `[0,30ns]`、选区 `[0,6)` 预览显示 `类别 window`、`执行方式 feedback_resim`、`前馈重算 是`、`新实验 是`、首次受影响槽 0 与变更摘要；执行生成派生实验并保留父分支提交，报告对比可配对、首次分歧槽 0、回退位置 `feedback_resim`（`no_checkpoint_before_start`）；导出 `signal-probe-main-analysis.json` 与 API 原始报告 6 行对比数值一致，无隐藏样本载荷（公开记录的 `hidden:false` 标志不是隐藏样本）。
12. 760px 窄屏无横向溢出，信号面板、画布与时间线仍可读；旧 `engineering_project_v1`（`tests/fixtures/p5/receiver.json`）可打开并在信号面板选择旧接收链，旧五线谱 `index.html` 入口正常加载默认 `circuit_v1`；原生键盘选择无回退，页面无脚本异常、控制台错误或外部请求。

### 11.3 本批验证命令与结果

| 验证项 | 命令 | 结果与状态 |
|---|---|---|
| 改代码前后 CI 记录 | `gh run list --limit 3` | 前后均为 2026-10-08 旧 `master` 三条既有失败 `37767054887`、`37739747618`、`37736654149`；本次未提交未推送 |
| 全部前端叶子 Node 测试 | `node --test tests/*.test.mjs` | `283 passed, 0 failed`（2.5s）；通过（含新增 `signal_graph.test.mjs` 7 项） |
| E1 新增与受影响定向 pytest | `uv run --no-sync python -m pytest -q tests/test_lab_signal_project_api.py tests/test_frontend_leaf_suite.py tests/test_lab_engineering_api.py tests/test_lab_experiment_api.py tests/test_lab_experiment_branch.py tests/test_lab_engineering_delivery.py tests/test_tdm_engineering.py tests/test_tdm_signal_graph.py tests/test_tdm_signal_compiler.py` | `94 passed, 1 warning in 10.31s`；通过（告警为既有 Starlette `httpx` 弃用提示） |
| 闭环重算 API 回归 | `uv run --no-sync python -m pytest -q tests/test_lab_feedback_recompute.py tests/test_lab_recompute_api.py` | `14 passed, 1 warning in 18.02s`；通过 |
| 窗口控制与工程存储回归 | `uv run --no-sync python -m pytest -q tests/test_tdm_window_control.py tests/test_lab_engineering_store.py` | `8 passed in 5.82s`；通过 |
| 上述三组定向集合合并复跑 | 同上 13 个文件一次运行 | `116 passed, 1 warning in 33.45s`；通过 |
| Ruff | `uv run --no-sync ruff check .` | `All checks passed!`；通过 |
| Mypy | `uv run --no-sync mypy cvsim/` | `Success: no issues found in 128 source files`；通过 |
| 隔离浏览器信号探针 | `PROBE_REPORT_DIR=$ROOT/.probe-p8-<唯一值>/report CVSIM_EXPERIMENT_DB=$ROOT/.probe-p8-<唯一值>/experiments.db CVSIM_LOCAL_DIR=$ROOT/.probe-p8-<唯一值>/local node tests/lab_signal_probe.mjs` | `PASSED: 36/36 checks`；通过；报告归档 `docs/architecture/cvsim-p8-signal-probe.json`，临时目录已清理 |
| 全量 pytest、E2 性能基准、旧浏览器探针复跑 | 按用户要求本批不运行，留待 E2 | 未运行 |

### 11.4 未验证项与阻碍

- 本批仅运行上述 E1 定向 pytest 与全部前端叶子 Node 测试，未运行全量 pytest；E2 的性能基准、257 槽星启版实际采样、系统对账与旧探针全套复跑尚未运行，P8 不能整体结案。
- 浏览器主流程自然观察到 `applied` 与 `pending_delivery` 状态；`waiting`、`overridden`、`invalid` 的分类、定位与导出由 `tests/signal_graph.test.mjs` 的 `timeline_classifies_statuses_locates_and_export_hides_samples` 覆盖，未在浏览器内构造后三者的自然实验场景。
- 本探针使用 60 槽并以快速鼠标点击紧接运行启动后发送暂停命令，以便在本地快速执行下可靠命中暂停窗口；旧 P5/P7 浏览器探针的参数与流程未改动。
- 旧 `engineering_project_v1` 重开与旧五线谱入口已检查，但未重新运行 `lab_engineering_probe.mjs`、`lab_recompute_probe.mjs`、`lab_network_probe.mjs` 等旧浏览器探针；留待 E2 统一回归。
- 三条既有 CI 失败仍为旧 `master` 提交记录，本次未提交未推送，无法以新 CI 核对。

### 11.5 文档与代码冲突点（本批新增）

1. 计划 E1 要求“用户全程无需手写 JSON”，探针主链路从空白光学画布开始，经器件库、光学参数检查器、工程面板与信号面板完成搭建、保存、重开、运行、暂停、分支、重算与导出；保存文件仅由浏览器下载后作为页面文件输入重开。旧入口检查才载入既有 `engineering_project_v1` 夹具。
2. 既有 P5/P7 探针按 `.palette-item` 数量 12 与 `.network-node` 计数检查旧界面；信号面板使用独立容器和 `signal-*` 类名前缀，不占用旧计数，避免破坏旧探针。
3. P5 接收链展开后有效接收链由信号图混频器 `physical_ref` 表示，`engineering.config.receivers` 不再包含已展开项；分析面板原仅以 `Object.keys(config.receivers)` 提供探测器选项会遗漏已展开探测器，本批在 `engineering_panel.js` 合并混频器物理叶；后端配置与 `engineering_v2` 语义未变。
4. P7 重算报告对比行使用嵌套结构（`row.left.value`/`row.left.valid`、`row.right.value`/`row.right.valid`），而 UI 对比表为扁平单元格；探针按 API 原始结构核对，未修改后端报告格式。
5. 闭环反馈报告 `recompute.records_by_slot` 与 `delivered_windows` 携带公开布尔标记 `hidden: false`（表示公开记录而非隐藏样本）；本批时间线导出继续严格剔除 `hidden` 键，探针在重算报告导出中只允许布尔 `false` 而拒绝任何隐藏样本键/载荷，避免把公开标记误判为样本泄漏。
6. `project_api._exception_payload` 对 `TdmError` 优先使用 `to_diagnostic()` 以保留信号图源/目标端点与 `details`；旧错误结构仍回退到原有通用字段，保持既有 API 调用方兼容。
7. 工程面板刷新时间线时，来源 `branch_id`/`commit_id` 改为取同一次分支详情响应中的最新分支，而不是实验面板可能落后一槽的旧视图；修复运行完成后时间线摘要和导出仍标记上一提交的问题。

## 12. E2 系统对账、性能和回滚验收证据（2026-12-19）

本批完成 E2 并补齐 P8 整体验收证据。全程保留既有未提交与未跟踪改动、未提交、未推送；所有参数为合成参数，仅用于软件仿真验证，不作真机达标结论。

### 12.1 工作区与环境基线

| 项 | 记录 |
|---|---|
| 分支 / HEAD | `feat/cvsim-p5-engineering`，`1825d0fdfc22c453c4e527f4857a42d2ff6bbe99`，与 T0 基线一致 |
| 工作区 | 原有 P5/P6/P7/P8 未提交跟踪改动和未跟踪文件全部保留；本批新增 E2 文件与改动均未提交、未推送 |
| 改代码前后 CI | `gh run list --limit 3` 在基准运行前后均为 2026-10-08 旧 `master` 三条既有失败 `37767054887`、`37739747618`、`37736654149`；修复后两次遇到 GitHub API `EOF`，重试成功，结果仍为上述三条旧记录 |
| 主机 / 工具 | Windows 10 19045（`Windows-10-10.0.19045-SP0`），主机名 `nqctek20250625DH`，4 逻辑 CPU；Git Bash；Python 3.13.5，NumPy 2.5.1，Node v24.11.0，uv 0.10.2 |
| 线程环境 | 基准在导入 NumPy 前把 `OMP_NUM_THREADS`、`OPENBLAS_NUM_THREADS`、`MKL_NUM_THREADS`、`NUMEXPR_NUM_THREADS`、`VECLIB_MAXIMUM_THREADS` 默认固定为 1；完整基准单独运行，未与探针或测试并行 |

### 12.2 E2 实现文件与范围

- 新增 `benchmarks/benchmark_tdm_p8.py`：支持 `--smoke`、`--repeats`、`--warmup`、`--out` 和 `--isolated-case`。固定 `seed=0`、`repeat=0`、`gate_impl=local`、`check_policy=slot`、`history=bounded`（`six_path` 夹具按运行时校验需要显式 `full`，报告单列原因）、`retain_waveforms=true`、`history=windowed`、预算 128 MiB。对照 P7 开环、P8 未启用控制、P8 已启用控制、检查点恢复和闭环重算；报告预热、重复、中位数、p95、单槽耗时、进程工作集峰值（Windows `psapi` 隔离子进程）、在途与工程待交付队列峰值、单次检查点字节、含 SQLite WAL/SHM 的数据库增量、实际重放槽数和逐槽相位/光学差异。不同物理模型分别报告，不比较加速比；拒绝覆盖 P2/P5/P6/P7 既有基准文件。
- 修改 `cvsim/lab/engineering_run.py`：`prepare_engineering_run` 在信号图编译后检查 `control_targets`，若声明了控制目标但 `engineering_window_control.available` 为假，直接抛出 `EngineeringError(code="engineering_window_control_unavailable")`；项目校验、实验创建和直接准备入口都不能静默退化为无控制开环。
- 新增夹具 `tests/fixtures/p8/two_path_loop_v2.json`（两路循环、PM1 整槽窗口控制与 HD 接收链）和 `tests/fixtures/p8/six_path_v2.json`（六路拓扑、`hd_a` 快捷链与 `hd_b` 展开链、延时 `dly` 动态绑定）。
- 新增 `tests/test_lab_p8_e2.py`（8 项）：系统对账、循环闭环与检查点/重算、六路动态绑定、未支持组合拒绝、预算前拒绝与提交回滚、旧流程回滚保留、预声明随机测量。
- 新增 `tests/test_tdm_p8_benchmark.py`（1 项）：基准 smoke 契约与报告字段。
- 新增 `docs/architecture/cvsim-p8-statistics.md`：独立随机实验预声明，运行前锁定估计量、样本量、置信区间与相关性处理。

### 12.3 系统对账与随机实验

系统对账使用 `tests/p8_reference.py` 独立计算 ADC 码字中心、加权窗值、交付时间表、控制律和固定相位相干态，对 `two_branch_v2` 6 槽逐项核对：

| 量 | 定标容差 | 实测最大绝对误差 | 结论 |
|---|---|---|---|
| 相位 `phase_rad` | `1e-12` | `4.44e-16` | 通过 |
| 均值 `mean` | `1e-10` | `0.0` | 通过 |
| 协方差 `covariance` | `1e-10` | `0.0` | 通过 |
| 时刻 `time_s` | `1e-15` | `2.65e-23` | 通过 |
| 窗值 `window_value` | `1e-12` | `2.22e-16` | 通过 |

同配置重复运行的离散槽号、`event_id`、`control_id`、ADC 码字、有效性与样本编号逐项相同，`identities_match=true`；饱和 ADC 窗口返回 `value=null`、`valid=false` 且不触发控制，工程记录仍保留量化标记和原始码字，未清零读数或降低精度。工程仿真只使用上述定点容差和统计区间，不沿用理想理论 dB 容差。

独立随机实验按预声明执行：固定 `two_branch_v2` 单 `full` 窗、控制器 `gain=0`、`offset=0.1 rad`、ADC 延迟 2 ns、链延迟 3 ns，每轮独立冷启动推进 3 槽取槽 2 `hd2` 原始零差 `x`，每轮核对冻结相位增量 `0.1 rad`（最大相位误差 `0.0`）。预期均值 `E[x]=0.6753370382169548`、方差 `0.5`，`N=128`，`alpha=0.01`，Bonferroni 每尾 `0.0025`：

| 组 | 种子区间 | 实测均值 | 均值 99.5% 区间 | 实测样本方差 | 方差 99.5% 区间 | 覆盖 |
|---|---|---|---|---|---|---|
| 正式 | `30000..30127` | `0.716481042603935` | `[0.5503070129041432, 0.8826550723037268]` | `0.433056545980547` | `[0.31190118287278024, 0.6334523924577782]` | 均值与方差均覆盖 |
| 独立复验 | `40000..40127` | `0.6033091391041607` | `[0.42972727821693113, 0.7768909999913903]` | `0.47252738667322214` | `[0.3403293454656197, 0.6911882671401067]` | 均值与方差均覆盖 |

两组均为每轮独立冷启动，不复用相邻槽样本；结果仅作为工程仿真统计对账，不据此宣布真机达标。

### 12.4 性能基准与物理模型实测

完整基准命令 `uv run --no-sync python -m benchmarks.benchmark_tdm_p8 --out docs/architecture/cvsim-p8-benchmark.json`，参数 `repeats=3`、`warmup=1`（`xingqi_four_receivers` 因 257 槽实际采样按 1 次运行），总墙钟 `358.60 s`；报告已写入 `docs/architecture/cvsim-p8-benchmark.json`。下表耗时均为单次整段会话中位数/ p95，单位为秒；不同物理模型独立报告，受主机负载影响，不据此宣称加速。

| 用例 | 模型/槽数 | P7 开环 | P8 未启用控制 | P8 启用控制 | 工作集峰值字节 | 单次检查点字节 | 数据库增量字节 | 重算重放槽数（策略/窗） |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `loop_two_path_8` | 两路循环 8 槽 | 0.0508 / 0.0594 | 0.0559 / 0.0607 | 0.0671 / 0.2047 | 69,308,416 | 34,944 | 82,400 | 4 / 8 |
| `loop_two_path_32` | 两路循环 32 槽 | 0.2061 / 0.2129 | 0.2479 / 0.2861 | 0.4273 / 0.4665 | 75,665,408 | 102,702 | 156,560 | 16 / 32 |
| `loop_two_path_128` | 两路循环 128 槽 | 1.5789 / 1.7058 | 1.9882 / 2.1424 | 4.8627 / 4.9171 | 93,073,408 | 372,755 | 453,200 | 64 / 128 |
| `two_branch_8` | 双支路 8 槽 | 0.0749 / 0.0757 | 0.1697 / 0.1912 | 0.1217 / 0.1896 | 70,103,040 | 38,001 | 103,000 | 4 / 8 |

两路循环与双支路变体均满足：P7 开环和 P8 未启用控制为 `open_loop`，启用控制为 `closed_loop`，控制目标 1 个，检查点恢复逐条内容与连续运行一致（`matches_uninterrupted=true`），策略分支复用非零前缀且 `samples_regenerated=true`、`reused_ideal_samples=false`，窗变更 `feedback_resim` 从槽 0 重放；在途队列峰值 3（双支路 0）、工程待交付峰值 1（双支路 2），启用控制 128 槽末活跃状态估算 330,063 字节。检查点恢复覆盖 `encode_timing`、`decode_timing`、`commit_timing`、`recovery_timing`；例如 128 槽恢复中位 `0.116 s`，数据库增量包含 `-wal` 与 `-shm` 侧车文件。

- 六路夹具：`feedback_mode=open_loop`，`control_targets=0`、`applied_controls=0`；绑定 `hd_b.delay_id="dly"`、`hd_a.delay_id=null`；将 `hd_b` 与 `dly` 改名为 `det_z` 与 `delay_q` 后绑定随拓扑变为 `det_z.delay_id="delay_q"`、`hd_a.delay_id=null`；运行产生 `records=6`、`windows=8`、`waveforms=6`、`events=19`、`delivered_windows=4`，工作集峰值 64,634,880 字节。
- 星启版四接收链：`slots=257`、`resume_slot=129`，真实持久 `ExperimentStore` + `ExperimentSession` 实际光学采样，未用脚本喂样本；`settings=["x","p"]`，`HD_A/HD_B` 绑定 `DELAY_short`、`HD_C/HD_D` 绑定 `DELAY_long`，报告为 `open_loop`（`control_targets=0`）。连续与暂停重启两组的 `content_matches=true`、`records_match=true`、`windows_match=true`。每组每设置交付：`records=1024`、`windows=1028`、`waveforms=1024`、`controls=0`、`events=1284`、`delivered_windows=1020`、`window_controls=0`；尾部待交付：`progress_pending` 4 条、`pending_delivery_primary` 1 条、`pending_windows` 8 条。连续总耗时 34.2235 s；暂停重启总耗时 33.3014 s（重启后继续 25.4007 s），恢复耗时 0.3179 s，单次检查点 1,248,712 字节（打包 1,399,511 字节），数据库增量 1,400,800 字节，工作集峰值 89,907,200 字节。
- 闭环正例由两路循环与双支路工程提供：`loop_two_path` 的 8/32/128 槽策略分支分别真实复用 4/16/64 槽并重放 4/16/64 槽，窗变更全量重放 8/32/128 槽；`two_branch` 策略分支复用并重放 4 槽、窗变更重放 8 槽，均由独立严格参照和实际光学记录核对。

### 12.5 回滚、预算与旧流程验证

- `test_small_budget_preallocation_and_checkpoint_rollback`：预算设为 1 字节时，准备阶段在分配前以 `budget_exceeded` 拒绝，检查点保留以 `checkpoint budget` 拒绝且不破坏原检查点集合；局部精算回退与完整重算记录和槽状态一致；提交故障注入 `before_head_update` 后回滚到上一完整提交，重试结果一致；篡改检查点摘要后 `load_committed` 报 `corrupted_commit`，`verify_branch("rb/main")` 返回最后有效祖先 `receipt0`。
- `test_rollback_closes_new_entry_and_preserves_new_data_old_flows`：关闭新入口后旧工程 v1 项目校验通过，旧实验 v1 可创建并步进，旧五线谱 `circuit_v1` 经 `/run` 返回 200 和 `nmode/meters`；工程实验仍拒绝 `/network/projects/runs`，旧解包入口拒绝 v2 且不改写原件；P8 v2 数据与实验结果快照逐字节保持不变。
- `test_unsupported_combination_does_not_ideal_fallback_zero_or_downgrade`：声明控制目标但缺少窗口来源的未支持组合在准备、项目校验和实验创建均返回 `engineering_window_control_unavailable`，不会自动退化为理想开环控制；槽内控制请求报 `unsupported_subslot_control`；饱和场景不清零读数、不降 ADC 位数，v1 控制延迟重算仍拒绝 `feedback_unavailable`。

### 12.6 完整验证命令与结果

| 验证项 | 命令 | 结果与状态 |
|---|---|---|
| Ruff | `uv run --no-sync ruff check .` | `All checks passed!`；通过 |
| Mypy | `uv run --no-sync mypy cvsim/` | `Success: no issues found in 128 source files`；通过 |
| 前端叶测试 | `node --test tests/*.test.mjs` | `283 passed, 0 failed`；通过 |
| 全量 pytest 收集 | `uv run --no-sync python -m pytest tests/ --collect-only -q` | 201 个 `tests/test_*.py`，共 2543 项 |
| 全量 pytest 第 1 批 | 25 个文件，430 项 | `429 passed, 1 skipped in 248.38s`；通过（跳过 `test_b3_bosonic_homodyne_exact.py:108`，`FockState.gkp0` 不可用，GKP 交叉核对暂缓） |
| 全量 pytest 第 2 批 | 32 个文件，418 项 | `415 passed, 3 skipped in 56.90s`；通过（`test_backend.py:52` jax 已安装故跳过无 jax 错误路径，`:71/:112` 为 numpy 专属语义） |
| 全量 pytest 第 3 批 | 28 个文件，428 项 | `428 passed in 75.18s`；通过 |
| 全量 pytest 第 4 批 | 30 个文件，418 项 | `418 passed in 204.37s`；通过 |
| 全量 pytest 第 5 批 | 39 个文件，420 项 | `420 passed in 188.04s`；通过 |
| 全量 pytest 第 6 批 | 47 个文件，429 项 | `421 passed, 8 skipped in 266.68s`；通过（`test_walrus.py:151/167/185/203/217/230/244/262`，未安装 `thewalrus`） |
| 全量 pytest 合计 | 6 批串行独立执行 | `2531 passed, 12 skipped, 0 failed`，累计 `1039.55 s`（约 17 分 20 秒）；通过 |
| 基准 smoke 与完整运行 | `uv run --no-sync python -m benchmarks.benchmark_tdm_p8 --smoke --repeats 1 --warmup 0`；`uv run --no-sync python -m benchmarks.benchmark_tdm_p8 --out docs/architecture/cvsim-p8-benchmark.json` | smoke 退出码 0；完整运行 `358.60 s`，报告 `cvsim_p8_benchmark_v1`，通过 |
| 浏览器探针（串行隔离） | 见下表 | 7 个探针全部通过；报告归档 `docs/architecture/cvsim-p8-signal-probe.json` 与两张 P8 截图，P3/P4/P5/P7 既有报告哈希保持不变 |
| 清理与残留检查 | `rm -rf` 本次 `.probe-p8-e2-20261219` 与 TEMP 本次探针目录；`Win32_Process` 扫描 | 无本次 `.probe-p8-*`/`.probe-p7-*` 残留，无残留 `cvsim.lab.server` 或 `remote-debugging-port` 进程；通过 |
| 空白检查 | `git diff --check` | 仅既有 CRLF 转换提示，无空白错误；通过 |

浏览器探针统一使用仓库根本次目录 `.probe-p8-e2-20261219/`，各自独立空闲端口、临时实验库与 `PROBE_REPORT_DIR`/`CVSIM_EXPERIMENT_DB`/`CVSIM_LOCAL_DIR`，串行执行：

| 探针 | 端口（服务 / CDP） | 结果 | 报告/输出 |
|---|---|---|---|
| `tests/lab_signal_probe.mjs` | 60855 / 60856 | `PASSED: 36/36 checks`，`status=passed`，`generated_at=2026-12-19T10:03:45.658Z`，浏览器 `Edg/159.0.4402.55` | 归档 `docs/architecture/cvsim-p8-signal-probe.json`，截图 `cvsim-p8-signal-error.png`、`cvsim-p8-signal-panel.png` |
| `tests/lab_recompute_probe.mjs` | 61450 / 61451 | `PASSED: 27/27 checks` | 本次临时目录 `cvsim-p7-recompute-probe.json`，已随临时目录清理 |
| `tests/lab_engineering_probe.mjs` | 62254 / 62255 | `PASSED: 24/24 checks` | 本次临时目录 `cvsim-p5-engineering-probe.json`，已随临时目录清理 |
| `tests/lab_experiment_probe.mjs` | 62492 / 62493 | `PASSED: 20/20 checks` | 本次临时目录 `cvsim-p4-experiment-probe.json`，已随临时目录清理 |
| `tests/lab_network_probe.mjs` | 62624 / 62625 | `PASSED: 124/124 checks` | 本次临时目录 `cvsim-p3-network-probe.json`，已随临时目录清理 |
| `tests/lab_interaction_probe.mjs` | 63930 / 63931 | `all probes PASS` | stdout 记录，本次临时目录已清理 |
| `tests/lab_undo_probe.mjs` | 64023 / 64024 | `11/11 probes PASS` | stdout 记录，本次临时目录已清理 |

既有报告保护核对：`cvsim-p7-benchmark.json`（`1d8844ab...`）、`cvsim-p7-recompute-probe.json`（`9cc3378d...`）、`cvsim-p3-network-probe.json`（`712edbe6...`）、`cvsim-p4-experiment-probe.json`（`23abe087...`）、`cvsim-p5-engineering-probe.json`（`cffb28b9...`）在探针前后 SHA-256 一致；`cvsim-p8-signal-probe.json` 按本次重跑更新（`17a50e9c...`）。探针断言未放宽，全部以真实页面控件或真实 API 读取核对。

### 12.7 E2 四态结论与 P8 整体验收

| 验收项 | 结论 | 依据 |
|---|---|---|
| E2 基准脚本与对照报告 | 通过 | `benchmark_tdm_p8.py` smoke 与完整运行通过，报告字段完整 |
| 两路循环 8/32/128 槽、六路动态绑定、星启版 257 槽暂停重启、开环与闭环正例 | 通过 | 基准 JSON 与 `test_lab_p8_e2.py`、`test_tdm_p8_benchmark.py` 通过 |
| §14.2 定标、确定性逐项一致、预声明随机实验 | 通过 | 系统对账误差全在定标容差内；随机正式与复验均值/方差区间均覆盖；仅软件仿真范围 |
| 小预算拒绝/回退、旧流程回滚保留、未支持组合拒绝与精度保持 | 通过 | `test_small_budget_preallocation_and_checkpoint_rollback`、`test_rollback_closes_new_entry_and_preserves_new_data_old_flows`、`test_unsupported_combination_does_not_ideal_fallback_zero_or_downgrade` 通过 |
| 全量 Python 分批回归、静态检查、Node 叶测试与浏览器探针 | 通过 | 2531 passed / 12 skipped / 0 failed；ruff/mypy/283 项 Node 均通过；7 个探针全部通过 |
| 真实硬件标定与真机指标 | 未运行 | 缺硬件实测频响、群时延、噪声谱、ADC 实际位数与时钟偏差；不作真机达标结论 |
| 历史 `flip_phase` 重复投递独立单列用例 | 未运行 | 仍为前序遗留的独立覆盖缺口；v2 检查点已发控制去重与闭环路径另有现测覆盖 |

P8 整体验收结论：T0、A1、A2、B1、B2、C1、C2、D1、D2、D3、E1、E2 均已完成并有实测证据，P8 在合成参数软件仿真与隔离浏览器范围内通过整体验收；真实硬件与上述未运行项不在本次放行结论内。

### 12.8 文档与代码冲突点（E2 新增）

1. 计划 E2 要求固定保留策略和设置；`six_path_v2.json` 含保留端与观察切面，运行时校验 `bounded_incompatible` 拒绝有界历史，基准按运行时建议对该用例显式使用 `history=full` 并在报告中记录，其余模型保持 `bounded`。
2. A2 原先只在项目预览层用 `can_run=false` 与 `engineering_window_control_unavailable` 表示控制未接入，`prepare_engineering_run` 与实验创建入口仍可能静默按开环准备；E2 按“不静默退化”要求把拒绝前移到准备入口，项目校验与实验创建现在返回同一错误码，旧测试与调用方以新语义为准。
3. `ExperimentStore` 使用 SQLite WAL 模式，提交后主 `.db` 文件仍为 4096 字节，增量位于 `-wal` 文件；基准数据库增量口径改为汇总 `.db`、`-wal`、`-shm` 的总字节并同时报告分项，避免把增量误报为 0。
4. `ExperimentStore.load_committed` 与 `verify_branch` 的 `branch_id` 参数接受完整分支键（如 `rb/main` 或具体分支 ID），不接受裸 `main`；新增回滚用例已按实际接口使用完整键。
5. 旧探针支持程度不同：`lab_interaction_probe.mjs` 与 `lab_undo_probe.mjs` 不写报告文件且使用固定 profile 目录名，`lab_experiment_probe.mjs` 与 `lab_network_probe.mjs` 忽略 `CVSIM_EXPERIMENT_DB`/`CVSIM_LOCAL_DIR` 并自行建立 TEMP 隔离目录；本次对前两者仍通过环境变量隔离实验库，对所有探针设置 `PROBE_REPORT_DIR` 到本次临时目录并清理其 TEMP 产物，未修改旧探针断言。
6. `docs/architecture/cvsim-p8-baseline.md` 标题最初只写第一批（T0、A1、A2、B1、B2），正文已按批次追加至 E2；收尾时已将标题和首段改为覆盖全部批次，路径和归档内容不变。
7. `tests/fixtures/p8/four_way_shared_lo.json` 顶层 `note` 字段仍被严格项目解包拒绝，基准与其他调用方继续在解包前移除该字段。
