# CVSim P8.2 修复与验收基线记录

> 日期：2026-12-21。分支 `feat/cvsim-p5-engineering`，HEAD `1825d0f`。所有改动仍在工作区，未提交、未推送，未启动 P9。旧验收记录与旧探针报告均保留原件。

## 1. 工作区与范围

- 开始及结束时 `git status --short`：43 个已修改文件、64 个未跟踪文件（含 P7 至 P8.1 的既有工作，以及本轮新增的 P8.2 基线、探针报告与截图）。本轮只修改与 P8.2 相关的源码、测试与探针，未删除或覆盖既有未提交工作。
- `gh run list --limit 3`：仍为 2026-10-08 的 master 旧提交失败（37767054887、37739747618、37736654149）；本轮未提交推送，未产生新 CI 运行。
- 本轮验证全部使用临时目录、合成夹具与独立 SQLite 实验库；未接触现有服务、未改动用户数据。
- 临时脚本与探针目录在结束前清理：`.scratch-p82-*`、`.probe-p82-*` 已删除；新探针报告和截图复制为下列本轮命名文件。
  - [cvsim-p8-2-recompute-probe.json](./cvsim-p8-2-recompute-probe.json)，31/31 通过，截图 [cvsim-p8-2-recompute-panel.png](./cvsim-p8-2-recompute-panel.png)。
  - [cvsim-p8-2-signal-probe.json](./cvsim-p8-2-signal-probe.json)，43/43 通过，截图 [cvsim-p8-2-signal-panel.png](./cvsim-p8-2-signal-panel.png)。

## 2. 逐项证据

### ① 时间模失配

- **输入与复现**：复用 `tests/test_lab_signal_project_api.py` 的 `_doc()`、`_settings()`，用 `tests/fixtures/p8/two_branch_v2.json` 保持 `hd1` 物理基底不变，只改 `port_metadata`；覆盖 `lo.out`、`mix.lo`、`mix.signal` 的基底别名与两类失配。
- **代码位置**：
  - `cvsim/tdm/temporal_modes.py:34`、`cvsim/tdm/temporal_modes.py:46`：共享模式身份规范，`slot_rect`/`rectangular` 归一，`discrete_orthogonal` 作为容器保留。
  - `cvsim/tdm/signal_graph.py:1363`：光学连线按共享规则比较基底。
  - `cvsim/tdm/signal_compiler.py:1204`：`_lo_summary` 保留 `mix.signal` 元数据、物理实例、端口、基底、宽度、版本证据。
  - `cvsim/tdm/reference_field.py:1291`、`cvsim/tdm/reference_field.py:1445`：混频器同时检查信号光与本振，信号端与 LO 端双向失配均拒绝，未知失配模型保留 `mode_mismatch_model_unavailable` 与缺失条件。
- **修复前失败（复审定位及本轮复现）**：
  - API 行 2 `can_run` 为 `True`，本应拒绝的 `fourier_mode` 组合仍通过校验。
  - 编译别名测试抛 `SignalGraphError: ... basis: lo.out (rectangular) 不能驱动 mix.lo (slot_rect)`，等价名称被误拒。
  - 参考场传播对信号端失配 `DID NOT RAISE`，本应拒绝的输入未在抽样前拦截。
- **独立预期**：矩形与 Fourier 两个方向失配均在预览、创建实验和运行前拒绝；宽度、基底版本、波长、偏振失配与未知模型拒绝；别名双向通过且首条读数与匹配对照一致。
- **修复后实测**：
  - 新增测试：
    - `tests/test_lab_signal_project_api.py:305` `test_p82_mixer_signal_lo_match`：五组基底表中仅匹配通过；宽度 20/40 ns、版本 v1/v2、波长 1550/850 nm、偏振与直接运行路径均验证，读数与匹配对照一致。
    - `tests/test_tdm_signal_compiler.py:437` `test_p82_mixer_signal_basis_alias_and_compile_evidence`：等价别名通过并产出信号端证据。
    - `tests/test_tdm_reference_field.py:503` `test_p82_mixer_signal_port_mode_matrix`：双向失配、宽度、版本、波长、偏振、未知模型全部按预期拒绝。
  - `-k p82` 定向与相邻回归：34 passed（组 1）。
- **影响范围**：光学连线校验、信号图编译、参考场传播及工程模式元数据；旧项目默认值保留，不覆盖显式冲突。
- **回滚方法**：回退上述 `canonical_mode_identity`/`mode_identity_matches`、信号端证据与 `propagate_reference` 信号端检查改动；不改动既有未提交工作。
- **未验证项**：无新增未验证核心路径；未知物理失配模型的误差上界仍需具体模型实现（本轮按要求拒绝并报告缺失条件）。

### ③ 双链同名窗

- **输入与复现**：`_dual_chain_doc(slots=8)`，`integ.shared` 为 `[0,20) ns`，`integ2.shared` 为 `[10,30) ns`；显式 `plan_recompute` 选择 `main`、`detector="hd2"`、槽 `[2,4)`，原样提交 `integ2.shared` 的 `[10,30) ns`。另用前端真实页面选择 `hd2` 发送同名窗。
- **代码位置**：
  - `cvsim/lab/engineering_run.py:1763`、`cvsim/lab/engineering_run.py:1805`、`cvsim/lab/engineering_run.py:2370`、`cvsim/lab/engineering_run.py:3051`：窗口生成与重提按接收链实际来源积分器生成，结果带 `window_source_device`、`window_index`。
  - `cvsim/lab/experiment_analysis.py:583`：`_match_original` 按来源设备和名称匹配；旧记录缺来源且同名多条时标记 `ambiguous_original_window`/`ambiguous_window_source`，不按首条、末条、顺序或修改后区间猜测。
  - `cvsim/lab/engineering_local.py:144`：`resolve_window_change_bindings` 按绑定/来源解析目标积分器，冲突或歧义拒绝。
  - `cvsim/lab/experiment_recompute.py:1340` 附近：窗口变更只更新目标来源；未绑定通道拒绝。
  - `cvsim/lab/static/analysis_state.js:429`：`buildRecomputeChange` 的 window 分支携带所选 `channel`，空值明确报错。
  - `cvsim/lab/experiment_compat.py:70`：历史空报告标记 `empty_report_trace`，不误判合法无交付报告。
- **修复前失败（本轮复现数据）**：
  - 未修复时 hd2 报告有 32 条窗口行，槽 2 的 `shared` 同时出现 `[80,100) ns` 的 `-0.5439453125 V` 与 `[90,110) ns` 的 `-0.56640625 V`，槽 2、3 虚报差值约 `-0.0224609375`、`+0.0322265625`。
  - 前端旧 `buildRecomputeChange` 不发送 `channel`，同名窗请求因来源歧义预览返回 422。
- **独立预期**：槽 2、3 `shared` 原值与新值均有效、差值为零，双方来源为 `integ2`；改窗到 `[5,25) ns` 只影响第二链，第一链配置与来源不变；交换设备、绑定、记录顺序结果一致；页面请求携带 `channel=hd2`；保存重开与 JSON/CSV 数值一致；历史歧义记录保留原件并标记需重算。
- **修复后实测**：
  - `tests/test_lab_feedback_recompute.py:2431` `test_p82_same_name_window_identity`：原样提交两槽差值为 0，`window_source_device` 与 `original_window.window_source_device` 均为 `integ2`，槽 2 追溯 `[90,110) ns`；改窗 `[5,25) ns` 与独立改 `integ2` 后从头运行一致，第一链 `integ` 参数与全部绑定不变；设备/绑定/连接倒序结果一致；重开数据库与 JSON/CSV 导出数值一致（原值/新值 `-0.56640625`、差值 0）。
  - `tests/analysis_state.test.mjs:837` `p82_window_change_carries_selected_channel` 通过。
  - `tests/lab_recompute_probe.mjs` 新增真实页面段：加载双链夹具，选择 `hd2` 提交同名窗 `shared [10,30) ns`；抓到的 `/preview` 与 `/execute` 请求均含 `change.channel="hd2"` 和 `windows[0]` 精确秒值；导出报告 `rows[0]` 的 `shared` 原/新值相等、差值 0、来源 `integ2`、`original_window.start_s=90 ns`、`stop_s=110 ns`；刷新重开报告并重新导出 JSON/CSV，数值一致。
  - 探针报告 `cvsim-p8-2-recompute-probe.json`：31/31 通过。
- **影响范围**：窗口结果结构新增来源字段（加法兼容），旧记录缺来源时标记需重算；CSV 表头保持不变。
- **回滚方法**：回退窗口来源标签、按来源匹配、窗口变更通道解析与前端 `channel` 传递；保留旧报告原件。
- **未验证项**：未对更早、无 `window_source_device` 的历史数据库做批量迁移（按要求保留原件并标记 `needs_recompute`）。

### ④ 变更解析

- **输入与复现**：`_doc()` 基础上准备前设置 `ctrl.params.computation_delay_s=50e-9`、`drv.params.delay_s=0`；对 `b_phase` 依次覆盖缺窗定义、`value=0`、`control_delay_s=0`、只改 `driver_delay_s=0`、同义延迟冲突、显式离线/闭环冲突以及别名。
- **代码位置**：
  - `cvsim/lab/experiment_recompute.py:390`：`_normalize_delay_change` 区分总延迟覆盖与仅改驱动延迟，冲突报 `conflicting_change_fields`。
  - `cvsim/lab/experiment_recompute.py:503`：`_normalize_change` 统一类别别名，显式离线与显式闭环冲突报 `conflicting_change_kind`。
  - `cvsim/lab/experiment_recompute.py:1340`：`_feedback_preview_fields` 缺窗定义报 `missing_field` 且不生成派生实验。
  - `cvsim/lab/engineering_local.py:283`：`build_feedback_run_variant` 消费同一份规范化结果，只修改目标积分器/延迟参数。
- **修复前失败（本轮复现数据）**：
  - 缺窗定义的 `{"kind":"feedback_window","binding_id":"b_phase"}` 预览未抛 `RecomputeError`（`DID NOT RAISE`），可继续执行。
  - 旧预览对 `value=0` 显示总延迟 0，实际派生配置仍为 50 ns 且首目标在槽 3。
  - 只改驱动延迟时未保留原 50 ns 计算延迟。
- **独立预期**：缺窗定义、同义冲突和离线/闭环冲突在预览拒绝；`value=0` 与 `control_delay_s=0` 等价，计算与驱动延迟均归零、首目标槽 2；`driver_delay_s=0` 保留计算延迟 50 ns、总延迟 50 ns、首目标槽 3；预览、派生图、实际发令日志、回执与导出逐项一致。
- **修复后实测**：
  - `tests/test_lab_feedback_recompute.py:2665` `test_p82_feedback_change_contract`：四组标准名与别名 `kind/type/category` 的 `plan.to_dict()` 完全相等；`value=0` 与 `control_delay_s=0` 报告控制日志、相移、光学记录一致，派生图 `ctrl.computation_delay_s=0`、`drv.delay_s=0`，首条 `b_phase` 日志目标槽 2、`compute/driver/control_delay_s` 均为 0；仅驱动延迟变更保留 `computation_delay_s=50 ns`、总延迟 50 ns、首目标槽 3；缺失窗定义、延迟字段冲突、离线/闭环冲突分别返回 `missing_field`、`conflicting_change_fields`、`conflicting_change_kind`。
  - `tests/test_lab_recompute_api.py:1227` `test_p82_feedback_change_contract`：真实 API 预览与执行复验，缺失窗定义/冲突返回 422 且不生成派生实验，`value=0` 与仅驱动延迟执行成功并核对目标槽与延迟。
- **影响范围**：变更规范化、反馈预览与派生工程配置构建；旧请求兼容字段保留。
- **回滚方法**：回退 `_normalize_delay_change`、窗口操作冲突分支与 `build_feedback_run_variant` 延迟消费改动；保留原有别名与离线换窗行为。
- **未验证项**：无核心未验证项。

### ② 首次差异

- **输入与复现**：复用 `_doc(slots=8)` 冻结增益与未来策略场景：父实验完成 8 槽，对 `b_phase` 提交 `control_gain` 增益 6、偏置 0；另建驱动延迟 120 ns 与 200 ns 场景，提交 `future_gain` 策略。独立对照为父配置继续到槽 8 的逐步发令、相移与测量记录。
- **代码位置**：
  - `cvsim/lab/engineering_run.py:2554`、`cvsim/tdm/window_control.py:633` 等：记录 `issuance_slot` 边界交付槽。
  - `cvsim/lab/experiment_recompute.py:3749`：`_first_control_difference` 按语义来源事件与绑定对齐已发指令，区分新增、消失、变化、在途，合并同一指令 scheduled/applied 仅计一次。
  - `cvsim/lab/experiment_recompute.py:3857` 及后续：`recompute_feedback_session` 分别求 `control`、`phase`、`measurement` 首次差异，顶层 `slot` 保留首次光学变化含义 `first_phase_or_measurement_change`，另有 `first_control_issuance_slot`、`first_control_target_slot`；仅指令差异时 `reason="control_only_difference"`。
  - 报告配对范围：冻结配置从槽 0 全量重算，预览 `paired_slots=[0,total)`、`unchanged_prefix_slots` 执行后按首个实际差异槽（含发令槽）填入。
  - `cvsim/lab/experiment_export.py:1194`：导出回退位置补充首次指令发令槽与目标槽。
  - `cvsim/lab/static/analysis_state.js:844`：`comparisonSummaryText` 分开显示首次相移槽、测量槽、首次指令差异（发令槽、目标槽、目标、原/新值、在途）及原因。
- **修复前失败（本轮复现数据）**：
  - 冻结增益报告 `unchanged_prefix_slots=[0,1,2,3]`（随选区漂移），`first_actual_difference.control` 直接复制相移槽 2。
  - 120 ns 场景 `control` 复制槽 7 的相移结果，未区分发令槽与目标槽。
  - 200 ns 场景报告 `no_observable_difference` 且 `control` 为空，漏报在途指令。
  - 前端摘要合并指令与相移，仅指令差异时易被读成“无差异”。
- **独立预期**：
  - 冻结增益：槽 2 的 PM1 从 `2.125390625` 变为 `6.076171875 rad`；`control` 发令槽 2、目标槽 2，未变化前缀仅 `[0,1]`。
  - 120 ns：源槽 2 的新指令在槽 4 调度，目标槽 7；首次相移与测量差异均为槽 7，`control` 与两者独立。
  - 200 ns：源槽 2 的新指令在槽 4 调度，目标槽 9，8 槽内 `phase`/`measurement` 无差异，但存在在途 `control` 差异，`reason="control_only_difference"`，不得报无差异。
  - 相同增益偏置负对照三者均无变化；策略生效前已发指令不变。
- **修复后实测**：
  - `tests/test_lab_feedback_recompute.py:2894` `test_p82_first_command_vs_phase`：
    - 冻结增益：`first_actual_difference.control.issuance_slot=2`、`source_slot=0`、`target_slot=2`，`original=2.125390625`、`new=6.076171875`；`first_different_phase` 槽 2；配对前缀 `[0,1]`。
    - 120 ns：`control.issuance_slot=4`、`source_slot=2`、`target_slot=7`，`original=1.8236328125`、`new=2.58544921875`；相移与测量首次差异均为槽 7。
    - 200 ns：`control.issuance_slot=4`、`source_slot=2`、`target_slot=9`、`applied=false`、`still_in_flight=true`；`phase=None`、`measurement=None`、顶层 `slot=None`、`reason="control_only_difference"`。
  - `tests/test_lab_recompute_plan.py:889` `test_p82_frozen_pairing_scope_independent_of_selection` 通过：不同选区（`[2,4)`、`[4,6)`）配对范围与计算起点不漂移。
  - `tests/analysis_state.test.mjs:878` `p82_first_difference_display_separates_command_phase_measurement` 通过：展示分离三类差异并显示发令槽/目标槽与在途标记。
  - 浏览器探针：P7 读数重算与双链同名窗页面对比摘要均显示“首次实际差异：首次相移槽 … · 测量槽 … · 首次指令差异：无 … 原因 no_observable_difference”；31/31 通过。
  - 旧字段兼容：顶层 `slot` 保留首次相移或测量含义，新增字段为加法；CSV 表头未改。
- **影响范围**：报告 `first_actual_difference`、配对范围、导出回退位置、前端对比摘要；旧报告仍可打开，旧字段含义记录如上。
- **回滚方法**：回退 `_first_control_difference` 及报告首次差异组装、冻结配对前缀计算、导出新增字段与前端摘要格式；保持旧 `first_different_phase`/`first_optical_difference` 字段可用。
- **未验证项**：P9 的一般槽内调度不在本轮范围；独立随机策略仅按既有负对照覆盖，不把随机差异归因于策略。

### ⑤ 故障恢复

- **输入与复现**：
  - `_four_setting_store(tmp_path, "xp", quadratures=("x","p"), slots=6)`，选 `main`、`setting="x"`、`hd1`、槽 `[2,4)`，对 `b_phase` 执行 `control_gain` 增益 6、偏置 0。
  - 独立库跑无故障对照；另一新库保留 `/preview` 的完整执行请求，仅在 `store._execute` 首次执行 `INSERT INTO reports` 时抛出 `sqlite3.OperationalError("simulated disk full")`，真实 `/execute` 返回 503，此时派生结果已提交、报告未落库；恢复原方法后，用完全相同的 `command_id`、摘要、父提交、游标与请求体重试（覆盖同进程重试和关闭服务/重开同一 SQLite 文件重试），再发第三次重复请求；另注入报告已写但完成回执写入失败后的重试。
- **代码位置**：
  - `cvsim/lab/experiment_commands.py:1071`（反馈重算分支）与 `_find_recompute_side_effect`：报告缺失时回到正常执行路径，已有报告时按命令返回原回执。
  - `cvsim/lab/experiment_recompute.py:3857` 起 `recompute_feedback_session`：派生实验已存在且派生分支已有提交时，从同一冻结 `variant_run` 隔离重放；以提交头状态签名、已提交结果（记录/窗口）序列、提交数和控制日志核对已提交前缀；仅对已提交前缀之后的隔离重放 transition 调用 `store.commit`，不重复追加事件，不拿父数据填空，不串用最后一个设置；核对失败抛 `derived_recovery_failed`，不生成报告。
  - 新增 `empty_report_trace` 保护：未采集到目标设置轨迹时拒绝生成成功报告。
  - `cvsim/lab/experiment_compat.py:70`、`:101`：历史显式空轨迹报告标记 `empty_report_trace`，行来源与重算新实验冲突标记 `source_conflict`，均保留原件并 `needs_recompute=true`；合法无交付（仍有光学轨迹）不误判。
- **修复前失败（本轮修复前内核复现）**：
  - 同一 plan 连续两次调用 `recompute_feedback_session`（固定派生实验 ID、命令 ID、摘要）：第一次 x 报告 `optical_records=24`、`records_by_slot=44`、`delivered_windows=16`、槽 2 读数 `0.8634418579582799 V`、首次相移与测量差异均槽 2；第二次变为 `optical_records=0`、`records_by_slot=0`、`delivered_windows=0`、槽 2 读数为空、首次差异为空，但 `active_state.phase=completed/settled`，被当作成功报告。
- **独立预期**：故障移除后原请求成功，x 报告恢复 24 条光学记录、16 个交付窗、槽 2 读数 `0.8634418579582799 V`、首次相移与测量差异均槽 2；故障重试与无故障对照物理内容一致（排除 `elapsed_ms` 与跨库提交标识）；同一命令只有一份有效派生实验和一份报告，第三次返回相同 ID 且父提交/结果不变，同 ID 改参数仍拒绝；历史空报告或来源冲突报告保留原件并标记需重算，合法无交付不误判。
- **修复后实测**：
  - `tests/test_lab_feedback_recompute.py:3167` `test_p82_retry_after_report_insert_failure`：
    - 独立基线：24 条光学记录、16 个交付窗、槽 2 读数 `0.8634418579582799 V`、首次相移与测量差异均槽 2。
    - 部分提交：第 4 次 `store.commit` 注入失败，派生分支保留 3 槽前缀与 3 条提交；重试通过隔离重放核对并仅提交余下步骤，最终提交数 13、结果行 136，物理报告与基线一致。
    - 完整提交后重试：报告物理内容仍与基线一致，派生实验与父实验均无重复写入（实验列表仅 `xp` 与派生实验）。
    - 交换设置顺序（`p` 在 `x` 前）查询 `p`：物理结果与单设置 `p` 独立运行一致，再次调用结果相同。
    - 历史空报告标记 `empty_report_trace`、`needs_recompute=true`、`original_preserved=true` 且原件未被改写；合法无交付报告 `needs_recompute=false`；来源冲突行标记 `source_conflict`。
  - `tests/test_lab_recompute_api.py:1350` `test_p82_retry_after_report_insert_failure`：
    - 无故障 API 基线：24/16/槽 2 `0.8634418579582799`、首次差异均为槽 2。
    - 首次 `/execute` 注入 SQLite `INSERT INTO reports` 失败返回 503；确认派生实验已完成、报告列表为空。
    - 同请求同进程重试返回 200，恢复 24/16/槽 2 读数/首次差异，`_p82_physical_report` 与无故障基线一致；报告列表、详情、JSON/CSV 导出一致，报告兼容检查 `needs_recompute=false`。
    - 第三次相同请求 `duplicate=true`，同 `report_id` 与派生实验 ID，只有 1 份报告、2 个实验（父与派生），派生 lineage 13；同 ID 修改增益返回 409 `command_conflict`。
    - 关闭服务并重开同一 SQLite 文件后同请求重试通过，物理报告与基线一致，重复请求同 ID 且仅 1 份报告。
    - 报告已写但完成回执写入失败场景：首次返回 503，报告已存在；重试找到报告副作用返回原报告（`duplicate=true`），报告仍只有 1 份。
- **影响范围**：派生闭环重算的恢复路径、报告持久化失败语义与报告兼容检查；旧报告读取与导出接口兼容，报告 JSON 数值不变。
- **回滚方法**：回退 `recompute_feedback_session` 的隔离重放恢复块、`empty_report_trace` 保护，以及 `experiment_compat.py` 的 `_trace_reasons`/`_source_conflict_reasons`；不改动 SQLite 既有表结构与父实验数据。
- **未验证/边界项**：策略分支（policy）若已完成但报告写入失败，当前由 `empty_report_trace` 明确拒绝而不是隔离重放恢复，本轮未将该路径列为 P8.2 前置反例；隔离重放要求派生冻结配置、过程和随机设置可确定性复现，若未来引入非确定外部采样，需改为依赖已持久化轨迹证据。

## 3. 命令与回归结果

### 3.1 定向与相邻回归

| 检查 | 命令（仓库根目录） | 结果 |
|---|---|---:|
| P8.2 新增 Python 测试 | `.venv/Scripts/python.exe -m pytest -q tests/test_lab_signal_project_api.py tests/test_tdm_signal_graph.py tests/test_tdm_signal_compiler.py tests/test_tdm_reference_field.py tests/test_lab_feedback_recompute.py tests/test_lab_recompute_api.py tests/test_lab_recompute_plan.py tests/test_lab_experiment_analysis.py -k p82` | 11 passed, 73 deselected |
| 相邻回归组 1 | `.venv/Scripts/python.exe -m pytest -q tests/test_lab_signal_project_api.py tests/test_tdm_signal_graph.py tests/test_tdm_signal_compiler.py tests/test_tdm_reference_field.py tests/test_lab_reference_interference.py` | 34 passed |
| 相邻回归组 2 | `.venv/Scripts/python.exe -m pytest -q tests/test_lab_feedback_recompute.py tests/test_lab_recompute_api.py tests/test_lab_recompute_plan.py tests/test_lab_experiment_analysis.py` | 58 passed |
| 相邻回归组 3 | `.venv/Scripts/python.exe -m pytest -q tests/test_lab_engineering_feedback.py tests/test_lab_engineering_delivery.py tests/test_lab_signal_checkpoint.py tests/test_tdm_window_control.py tests/test_lab_experiment_commands.py tests/test_lab_experiment_branch.py tests/test_lab_p8_e2.py` | 64 passed |
| Node 叶子测试 | `node --test tests/analysis_state.test.mjs tests/signal_graph.test.mjs tests/engineering_state.test.mjs` | 32 passed |
| 静态检查 | `.venv/Scripts/python.exe -m ruff check .`；`.venv/Scripts/python.exe -m mypy cvsim/`；`git diff --check` | 全部通过；`git diff --check` 退出码 0（仅既有 CRLF 提示） |

### 3.2 全量分批 pytest

按 `docs/agents/batched-pytest.md` 收集 2576 条测试、201 个文件，拆为 7 批串行执行，每批独立进程：

| 批次 | 文件数 | 结果 |
|---|---:|---:|
| 1 | 24 | 404 passed, 1 skipped |
| 2 | 30 | 409 passed, 3 skipped |
| 3 | 30 | 411 passed |
| 4 | 25 | 379 passed |
| 5 | 36 | 415 passed |
| 6 | 39 | 417 passed |
| 7 | 17 | 129 passed, 8 skipped |
| 合计 | 201 | 2564 passed, 12 skipped，0 failed |

跳过原因：批次 1 为 `FockState.gkp0 not available — GKP cross-check deferred`；批次 2 为 `jax installed` 与 numpy 特定语义 3 条；批次 7 为 `thewalrus` 未安装 8 条。均为既有环境/可选依赖跳过。

### 3.3 全量 Node

`powershell.exe -NoProfile -Command '$testFiles = (Get-ChildItem tests -Filter "*.test.mjs" -File).FullName; node --test @testFiles'`：287 passed，0 failed，0 skipped。

### 3.4 浏览器探针（隔离）

- recompute 探针：独立 `.probe-p82-recompute-*` 目录与端口 `PROBE_PORT=8877`、`PROBE_CDP_PORT=9377`，独立 `PROBE_REPORT_DIR`、`CVSIM_LOCAL_DIR`、`CVSIM_EXPERIMENT_DB`；`node tests/lab_recompute_probe.mjs` 结果 31/31 passed。覆盖真实双链页面选 `hd2` 提交同名窗（请求含 `channel=hd2`）、首次差异展示、报告导出、刷新重开和 JSON/CSV 一致性。
- signal 探针：独立 `.probe-p82-signal-*` 目录与端口 `PROBE_PORT=8879`、`PROBE_CDP_PORT=9379`；`node tests/lab_signal_probe.mjs` 结果 43/43 passed。说明：前端现在随窗口变更发送所选通道，旧探针在未绑定的 `hdB` 上提交窗口变更会被拒绝（`unsupported_feedback_combination`，这是按通道绑定后的预期行为）；探针已改为在绑定通道 `hdA` 上验证闭环控制窗重算并全通过，其余双链面板、时间线、导出与旧入口均通过。
- 两次探针均无脚本异常、无控制台错误、无外部请求；未覆盖旧报告，未接触现有服务或用户数据。

### 3.5 P8.1 保留项与说明

- P8.1 的多目标交付、共享本振启动与恢复、x/p 顺序互换、旧翻相和单绑定检查点测试均在全量批次中通过。
- 特别说明：`tests/test_lab_reference_interference.py:662` 的共享本振固定/记忆过程测试使用双支路、64 槽会话，且仅统计 `hd1` 的均值（解析期望 `sqrt(2)*cos(0.5)`），不能据此推导四路独立扰动下的完整重算结论；本轮未单独实测四路独立扰动完整重算，该结论留作后续实测项。

## 4. 放行判断

- 五项核心反例（①、③、④、②、⑤）均有本轮新增/更新的失败复现依据或修复前复现数据、独立预期与修复后实测，且对应测试与探针通过。
- 故障恢复与无故障对照的物理报告逐项一致；第三次重复提交无重复写入，同 ID 改参数仍拒绝。
- 全量 pytest 7 批 2564 passed / 12 skipped / 0 failed，Node 287 passed，ruff/mypy/diff-check 通过；两套隔离浏览器探针全部通过。
- 未运行/隔离项：未提交推送，未产生本轮远程 CI；四路独立扰动完整重算未单独实测；策略分支已完成但报告未落库场景目前明确失败而非重放恢复，不属于本轮派生实验核心反例。

**结论**：P8.2 五项反例、相邻回归、全量回归、静态检查与隔离浏览器探针均已具备可复查证据，**建议 P9 具备开工条件**；P9 开工另行安排，本轮未开始、未提交、未推送。
