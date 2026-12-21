# CVSim P8.1 验收基线与证据

> 生成日期：2026-12-20
> 分支：`feat/cvsim-p5-engineering`
> HEAD：`1825d0f`（`feat(p6): 实现增量重算、严格分组、局部精算、受控近似与跨表示扩展`）
> 工作方式：保留 T0 已有 P7/P8 未提交与未跟踪改动；未提交、未推送、未开始 P9。全部测试参数与夹具均为合成数据。

## 1. 结论摘要

| 审查项 | 结论 | 直接证据 |
|---|---|---|
| T0 现场保留与复现 | 通过 | 保留 T0 文件清单全部条目；7 项均以最小失败用例先复现，再落最小修复；临时脚本与探针目录已清理 |
| A1 数字窗口一对多 | 通过 | `test_window_fanout_survives_binding_permutation`、`test_window_fanout_duplicate_target_and_legacy_payload`、双目标分发 8/32/128 槽实测与检查点恢复 |
| A2 隔离 x、p、重复轮次与分支 | 通过 | `test_feedback_report_keeps_setting_when_order_reversed`、`test_feedback_report_setting_persistence_export_and_history`；双设置两种顺序逐槽、控制、交付、相位、JSON/CSV 对账一致 |
| B1 共享本振过程准备、恢复与重放 | 通过 | `test_engineering_shared_lo_fixed_and_memory_processes_roundtrip`、`test_engineering_shared_lo_process_branch_and_recompute`、`test_create_with_start_processes_preview_and_step` |
| B2 对称校验时间模与失配拦截 | 通过 | `test_reference_mode_compatibility_is_symmetric`、`test_mode_mismatch_pre_rejection_and_linearization_boundary`、`test_receiver_mode_metadata_and_unknown_model_rejected`、`test_signal_project_preview_rejects_mode_mismatch_and_unknown_model` |
| C1 别名规范解析贯穿预览执行导出 | 通过 | `test_feedback_alias_preview_execute_export`、`test_feedback_alias_preview_execute_retry_export` |
| C2 选区、配置生效、重算起点与首次分歧 | 通过 | `test_selection_does_not_move_frozen_model_start`、`test_future_gain_preserves_issued_controls`、`test_preview_position_separates_selection_model_effective_and_recompute_start`、隔离浏览器探针 |
| D1 多链按选中链路与稳定绑定编辑 | 通过 | `test_window_source_edit_targets_selected_integrator_only`、`dual_integrator_and_driver_edits_are_selection_scoped_and_duplicate_target_safe`、`lab_signal_probe.mjs` 双链夹具 7 项检查 |
| E1 旧数据、旧版 flip_phase 与历史报告保护 | 通过 | `test_legacy_flip_phase_replayed_delivery_once`、`test_legacy_report_compatibility_marker_preserves_original`；检查点/命令/分支回归 26 passed |
| E2 系统验证与回滚 | 通过 | ruff/mypy/Node 全过；6 批全量 pytest 2553 passed / 12 skipped / 0 failed；完整基准 304.19 s；7 个隔离浏览器探针全部通过；`git diff --check` 返回 0 |

## 2. 证据文件与哈希

本次新增或更新的 P8.1 证据：

| 文件 | SHA-256 | 说明 |
|---|---|---|
| `docs/architecture/cvsim-p8-1-benchmark.json` | `dac48f0305972ba2e04e77c54f3d90911ddf17b583e7bb7178dbbc567e155ac3` | `benchmark_tdm_p8.py` 完整输出，`wall_seconds=304.19` |
| `docs/architecture/cvsim-p8-1-signal-probe.json` | `8bb9ddd66f2084274dfff3b818f6affe714dd7c90f619bfe7a415d8249f0a2ae` | 信号探针 43/43，`status=passed` |
| `docs/architecture/cvsim-p8-1-recompute-probe.json` | `60c96a0a8a32f900e7895a8de810c06d5e6f61ca3994c3dea39a3fa938ff2f8f` | 重算探针 27/27，`status=passed` |
| `docs/architecture/cvsim-p8-1-engineering-probe.json` | `746ace40b1e04fde6df1671b8bc7613b6a7212bb9ea829691bd7e9a33c946dc1` | 工程探针 24/24，`status=passed` |
| `docs/architecture/cvsim-p8-1-experiment-probe.json` | `d303fd27e937b8dbe814de98b6065d59daac947248083462f4d92c4e8434d840` | 实验探针 20/20，`status=passed` |
| `docs/architecture/cvsim-p8-1-network-probe.json` | `ee79fdb6965d5821cf4fce8589889df72a60ad7f5a3c7b53596898dbd13a763d` | 网络探针 124/124，`checks` 无失败 |
| `docs/architecture/cvsim-p8-1-dual-chain.png` | `8f47a0c9bd9f627a8cdea4a63d04a5d77b4f6710220020351c943e121f9d2528` | 双链编辑后真实页面截图 |
| `docs/architecture/cvsim-p8-1-recompute-panel.png` | `0653b9362f1fcfcdd10cdda8b4eb0fa9cf22365e4fd4e1b88647a25cade03c97` | 重算探针截图 |
| `docs/architecture/cvsim-p8-1-signal-panel.png` | 本次重跑复制 | 信号面板截图 |
| `docs/architecture/cvsim-p8-1-signal-error.png` | 本次重跑复制 | 信号诊断截图 |

旧验收记录保护核对（探针前后 SHA-256 一致，均未改写）：

- `cvsim-p7-benchmark.json` `1d8844ab2c499bc158d7ec900f3a2fff6523396982a7b0e5c4a04e1a9cbaa6dc`
- `cvsim-p7-recompute-probe.json` `9cc3378d3eed73967d710812fef43be7ce5e7decf876027f772a2e8d6c3711cd`
- `cvsim-p3-network-probe.json` `712edbe61b4ed7ce9dccd58b81e2271800acc35c3673676139c58400dc65fd93`
- `cvsim-p4-experiment-probe.json` `23abe0874647e8375e0a6c1f681e3317c2d158a041846c01f53c4ea05b7e42b4`
- `cvsim-p5-engineering-probe.json` `cffb28b9b092a7d220608e549eff87ed1eae6655bcedb0fa2eeef8dd165f0457`
- `cvsim-p8-signal-probe.json` `17a50e9cf2d10209e303e611840921ba670d6cfe6f8431c71364670e1623a82c`

## 3. T0 现场保留与复现

- T0 记录了当前分支、HEAD、`git status --short`、`git diff --stat` 与未跟踪清单（临时记录已清理，内容与当前工作区一致，新增仅为 P8.1 修复与证据文件）。
- 既有修改与旧验收记录全部保留；P8.1 期间没有执行 `git commit`、`git push`、`git checkout -- .` 或工作区整体回退。
- 7 项均先构造最小失败测试复现原问题，再修改实现；每项完成后复跑新旧用例，记录修复前后差异，再做全量系统验证。
- CI 核对：`gh run list --limit 3` 在本次工作期间仍为 2026-10-08 旧 `master` 三条失败记录 `37767054887`、`37739747618`、`37736654149`；本次未提交未推送，未触发新 CI 运行。

## 4. 逐项修复与验收

### A1　一个数字窗口同时驱动多个控制目标

- **状态**：通过
- **审查编号**：A1（V02a、V10b、V11b）
- **实际文件**：`cvsim/tdm/window_control.py`、`cvsim/lab/engineering_run.py`、`cvsim/lab/engineering_checkpoint.py`；测试 `tests/test_lab_engineering_feedback.py`、`tests/test_tdm_window_control.py`、`tests/test_lab_signal_checkpoint.py`
- **输入**：`tests/fixtures/p8/two_branch_v2.json` 构造的两个接收链共用 `integ` 数字窗，分别绑定 `pm1.theta` 与 `pm2.theta`，不同增益、偏置和驱动延迟；交换绑定、器件与连线顺序
- **修复前表现**：`(channel, window_name) -> binding_id` 为单值索引，同一数字窗只能看到并驱动一个目标，第二条控制链丢失
- **独立期望**：同一物理数字窗每槽只产生并交付一次源事件；按绑定分别调度两条指令，发令去重键包含源事件和绑定身份；源槽 0 在 43 ns 交付时，驱动延迟 0 与 50 ns 分别在槽 2、槽 3 生效；两目标的门参数和测量前状态逐项独立对账；暂停恢复、交换顺序、重试同一交付不丢发不重发
- **实测差异**：新增测试与全量批次通过；双目标 8 槽产生 39 个事件、12 个已交付窗口、23 条窗口控制记录、11 条已应用控制；32 槽 159 事件 / 60 窗口 / 119 控制 / 59 应用；128 槽 639 事件 / 252 窗口 / 503 控制 / 251 应用；检查点恢复与连续运行摘要一致（`matches_uninterrupted=true`）；重复目标仍报 `duplicate_control_target`，旧单绑定载荷可兼容读取
- **复跑命令**：`uv run --no-sync python -m pytest -q tests/test_lab_engineering_feedback.py tests/test_tdm_window_control.py tests/test_lab_signal_checkpoint.py`
- **资源变化**：双目标分发 8/32/128 槽中位耗时 0.1033 / 0.7697 / 6.7189 s，p95 0.1073 / 0.8673 / 6.7220 s；在途队列峰值 0、工程待交付峰值 2、待交付窗口峰值 4、待控制指令峰值 1；检查点 58,070 / 225,002 / 1,441,804 字节；8 槽/128 槽状态估算 51,429 / 661,440 字节
- **回滚方式**：仅回退 A1 在 `window_control.py`、`engineering_run.py` 的绑定集合与事件身份字段及 A1 新增测试；不覆盖既有 P7/P8 改动和旧报告

### A2　隔离 x、p、重复轮次和分支

- **状态**：通过
- **审查编号**：A2（V05b、V11b、V14b）
- **实际文件**：`cvsim/lab/experiment_recompute.py`、`cvsim/lab/experiment_analysis.py`、`cvsim/lab/experiment_commands.py`、`cvsim/lab/experiment_export.py`、`cvsim/lab/experiment_store.py`；测试 `tests/test_lab_feedback_recompute.py`、`tests/test_lab_recompute_api.py`
- **输入**：由 `two_branch_v2.json` 增加 `hd3/hd4` 与星启四角色构造的双设置实验，`x`、`p` 两种设置按 x→p 与 p→x 两种顺序各运行 6 槽；另覆盖中途提交、设置切换、同槽双窗、不同重复轮次、同父提交双子分支
- **修复前表现**：报告读取把当前会话最后一个设置当作查询设置；x/p 两种顺序的报告值互换；按槽号或窗名取最后一条导致跨设置、跨分支补值
- **独立期望**：采集 `Transition` 时记录该步实际设置与重复编号；读取报告以 `plan.setting` 选择；先锁定实验、分支、提交祖先，再按设置、重复、通道、槽和事件身份对齐；同设置下单独运行与两种双设置顺序结果、窗口、控制、交付、相位、首次分歧逐项一致；内存、已存报告、刷新查询、JSON 与 CSV 一致；历史错误报告保留原样，新报告单独复算
- **实测差异**：`test_feedback_report_keeps_setting_when_order_reversed` 中 x 单设置与 x→p/p→x 的同一设置数值、窗口、相位、交付、待交付窗口、控制日志一致；p 同理；x 与 p 首行读数分别 `0.8634418579582799` 与 `0.156770531597689`（差异真实存在）；`test_feedback_report_setting_persistence_export_and_history` 验证持久报告、刷新查询、JSON 导出和 CSV 逐行一致、父提交不变、历史错误报告独立保留
- **复跑命令**：`uv run --no-sync python -m pytest -q tests/test_lab_feedback_recompute.py tests/test_lab_recompute_api.py`
- **资源变化**：不改变单设置路径的物理计算量；报告查询只增加按 `setting/repeat` 与提交祖先锁定字段；全量回归无新增跳过
- **回滚方式**：仅回退 A2 的设置快照、按设置过滤、来源锁定及导出字段改动；不动已有数据库与旧报告行

### B1　统一共享本振过程的准备、恢复与重放

- **状态**：通过
- **审查编号**：B1（V08b、V10b）
- **实际文件**：`cvsim/lab/engineering_run.py`、`cvsim/lab/experiment_session.py`、`cvsim/lab/experiment_api.py`、`cvsim/lab/engineering_checkpoint.py`、`cvsim/tdm/processes.py`、`cvsim/tdm/reference_field.py`、`cvsim/tdm/runtime.py`；测试 `tests/test_lab_reference_interference.py`、`tests/test_lab_signal_project_api.py`、`tests/test_lab_signal_checkpoint.py`
- **输入**：`tests/fixtures/p8/four_way_shared_lo.json` 及 `start.processes` 中的固定 0.5 rad 与 AR1 带记忆共享本振过程
- **修复前表现**：`prepare_engineering_run`、`bind_machine_to_prepared`、`open_session`、`rebuild_engineering_run` 对过程/机器/参数覆盖处理顺序不一致；启动阶段丢过程或重复应用；固定实验能启动但恢复或槽内暂停后事件序列漂移
- **独立期望**：同一过程在准备、启动、分叉和重建中按同一顺序规范化、冻结、重建；共享过程每槽只推进一次，每路只抽样一次；固定 0.5 rad 对账解析均值；AR1 逐事件与 `initialize_processes/advance_processes` 独立期望一致；槽内序列化暂停恢复与连续运行逐事件相同；配对分叉保留父 LO 相位与读数，独立分叉按自身随机策略；故意替换过程或种子仍因指纹不匹配拒绝恢复
- **实测差异**：四路固定 0.5 rad 64 槽解析均值误差 `0.30` 以内符合预期，AR1 6 槽逐事件记录与独立过程推进一致；中途 `serialize_lab_state/deserialize_lab_state` 槽内恢复后事件序列与连续一致；分支与 `control_gain` 派生实验保留 `processes` 且与独立严格会话相位/光学/LO 一致；项目预览、创建与命令入口全通过
- **复跑命令**：`uv run --no-sync python -m pytest -q tests/test_lab_reference_interference.py tests/test_lab_signal_checkpoint.py tests/test_lab_signal_project_api.py`
- **资源变化**：每个共享过程每槽推进一次，不新增按接收链重复过程样本；恢复时仅重建参考场与过程位置，状态字节增长随 `processes` 状态线性，未见异常
- **回滚方式**：仅回退 B1 的过程冻结/重建与参考场重建改动；保留旧无过程实验和旧工程配置语义

### B2　对称校验时间模，拦截无依据的失配

- **状态**：通过
- **审查编号**：B2（V02a、V09a）
- **实际文件**：`cvsim/tdm/reference_field.py`、`cvsim/tdm/signal_compiler.py`、`cvsim/tdm/signal_graph.py`、`cvsim/lab/project_api.py`；测试 `tests/test_lab_reference_interference.py`、`tests/test_tdm_reference_field.py`、`tests/test_lab_signal_project_api.py`
- **输入**：`slot_rect`、`fourier_mode`、`discrete_orthogonal` 容器、已确认同义名 `rectangular -> slot_rect`；不同时间宽度、基底版本、波长、偏振；`declared_overlap_v1` 与任意未知模型名
- **修复前表现**：矩形来源存在通配豁免，方向不对称；缺少宽度/版本或任意非空 `mismatch_model` 被当作有效模型进入计算
- **独立期望**：完全相同基底、容器与其成员 `slot_rect`、已确认同义名通过；`slot_rect` 与 `fourier_mode` 双向拒绝；`fourier_mode` 与容器双向拒绝；时间宽度或基底版本缺失/不一致双向拒绝；波长/偏振失配拒绝；未知模型统一报 `mode_mismatch_model_unavailable`，details 带端口与缺失条件；只读诊断返回 `matched=False` 与原因；P8.1 不新增 Fourier 投影模型
- **实测差异**：对称性矩阵逐项通过；项目预览失配返回 `can_run=false`、`error=mode_mismatch`、诊断端口 `mix.lo` 与缺失条件；`declared_overlap_v1`/`magic_overlap_v9` 全部拒绝并带 `missing_conditions=["implementation","applicability","error_bound"]`；旧 `test_mode_mismatch_pre_rejection_and_linearization_boundary` 已按新语义更新（提供宽度/版本，严格拒绝未知模型）
- **复跑命令**：`uv run --no-sync python -m pytest -q tests/test_lab_reference_interference.py tests/test_tdm_reference_field.py tests/test_tdm_signal_compiler.py tests/test_tdm_signal_graph.py tests/test_lab_signal_project_api.py`
- **资源变化**：信号编译器为 LO/接收端口元数据补充默认 `width_s=period_s` 与 `basis_version=MODE_BASIS_VERSION`，增加少量字符串/数值字段，不改变物理计算规模
- **回滚方式**：仅回退 `reference_field.py` 的对称校验、模型注册表及 `signal_compiler.py` 的默认元数据；不删除旧项目兼容路径
- **未验证/隔离**：Fourier 投影失配模型（能力已隔离，P8.1 仅保留只读诊断拒绝）

### C1　预览和执行共用一次变更类型解析

- **状态**：通过
- **审查编号**：C1（V11a、V11b）
- **实际文件**：`cvsim/lab/experiment_recompute.py`、`cvsim/lab/engineering_local.py`、`cvsim/lab/experiment_commands.py`、`cvsim/lab/experiment_export.py`；测试 `tests/test_lab_feedback_recompute.py`、`tests/test_lab_recompute_api.py`
- **输入**：`feedback_window`、`control_window`、`controller_gain`、`control_gain`、`feedback_delay`、`delay_control` 及 `kind/type/category/change_kind` 字段组合；双支路 8 槽工程实验
- **修复前表现**：预览可执行的别名请求在实际执行阶段因类型名未规范化被拒绝；`setdefault` 保留旧别名覆盖规范类型；预览、摘要、执行、重试、导出对同一操作解释不一致
- **独立期望**：`_normalize_change` 输出唯一规范类别与操作语义贯穿预览、执行、重试、导出；同义请求得到等价计划与物理结果；冲突字段在预览阶段报稳定错误码；window 区分离线换窗与控制窗重算，未来策略 `gain` 与冻结 `control_gain` 区分
- **实测差异**：别名参数化覆盖 window/gain/delay；各别名预览 plan 与标准名称完全相等；冲突 `kind/type` 报 `conflicting_change_kind`；逐别名执行报告、派生 metadata、导出 JSON/CSV 与标准 `_approx` 一致；`future_gain` 走 `policy/future_policy/new branch`，`control_gain` 走 `control_gain/feedback_resim/new experiment`；旧命令 ID 重试幂等与过期预览 `stale_preview` 保持通过
- **复跑命令**：`uv run --no-sync python -m pytest -q tests/test_lab_feedback_recompute.py tests/test_lab_recompute_api.py`
- **资源变化**：规范化仅改变请求解析与 metadata 字段，不增加重算槽数；历史旧回执字段仍可读取
- **回滚方式**：仅回退 `_normalize_change`、`RecomputePlan` 规范操作字段与派生请求字段；旧报告与旧数据库不动

### C2　拆开选区、配置生效、重算起点和首次分歧

- **状态**：通过
- **审查编号**：C2（V10b、V11b）
- **实际文件**：`cvsim/lab/experiment_recompute.py`、`cvsim/lab/experiment_branch.py`、`cvsim/lab/experiment_commands.py`、`cvsim/lab/experiment_export.py`、`cvsim/lab/static/analysis_state.js`、`cvsim/lab/static/analysis_panel.js`；测试 `tests/test_lab_feedback_recompute.py`、`tests/test_lab_recompute_plan.py`、`tests/analysis_state.test.mjs`、`tests/lab_signal_probe.mjs`、`tests/lab_recompute_probe.mjs`
- **输入**：双支路 8 槽实验，选区 `[4,6)`，`control_gain` 改为 6/8（冻结配置）；未来策略槽 4 生效；同增益无差异；提前指定；延迟跨越选区与 120 ns 延迟场景
- **修复前表现**：冻结配置变更把模型生效槽、重算起点与显示选区混在一起，选区 `[4,6)` 时模型从槽 4 开始造成错误重算；报告不能区分首个可能受影响目标与实际首次差异；前端标签不能区分选区、显示区间、模型生效槽与重算起点
- **独立期望**：冻结配置（`control_gain`、控制窗、控制延迟、`feedback_readout`）自槽 0 生效并完整重算，选区只限制结果显示；未来策略从有效检查点恢复，生效前按旧策略重放，已排队指令不变；预览、回执、时间线、报告、JSON/CSV 对同一操作语义一致；独立严格参照核对实际相位与读数
- **实测差异**：选区 `[4,6)` 的冻结增益预览 `selection_range/display_range=[4,6]`、`slot_range=[4,6]`、`actual_compute_range=[0,8]`、`effective_from_slot=model_effective_slot=recomputed_from_slot=0`、`first_affected_slot=first_target.target_slot<4`；报告仅在 `[4,6)` 输出显示行，但物理结果与修改原项目后从头独立严格会话全 8 槽一致（首个实际相位差异槽 2，首个光学差异槽 `<4`，父实验不变）；未来增益槽 4 保留 0..3 槽前缀与已排队旧值，首个实际差异可为槽 4 或无差异 `no_observable_difference`，不可配对时 `unpaired_trajectory`；延迟 120 ns 选中 `[4,6)` 时首个差异槽 7 可晚于生效槽 4 且位于选区外；前端 `previewPosition` 与探针文本显示独立字段
- **复跑命令**：`uv run --no-sync python -m pytest -q tests/test_lab_feedback_recompute.py tests/test_lab_recompute_plan.py`；`node --test tests/analysis_state.test.mjs`
- **资源变化**：冻结配置仍完整重算 0..输出终点，资源按实际范围计；未来策略保留前缀复用，不增加无关历史重算；报告仅增加若干时间字段
- **回滚方式**：仅回退 C2 的时间字段拆分、`first_actual_difference` 与前端 `previewPosition` 展示；保留旧报告原件
- **接口文案变化**：预览 UI 文案由“首次受影响”统一为“首个可能受影响”，旧探针 `lab_recompute_probe.mjs` 与 `lab_signal_probe.mjs` 已同步断言新文案并保留原验证语义

### D1　按选中链路编辑并保存

- **状态**：通过
- **审查编号**：D1（V02b、V11a、V14b）
- **实际文件**：`cvsim/lab/engineering_local.py`、`cvsim/lab/experiment_recompute.py`、`cvsim/lab/static/signal_graph.js`、`cvsim/lab/static/signal_panel.js`；测试 `tests/test_lab_feedback_recompute.py`、`tests/signal_graph.test.mjs`、`tests/lab_signal_probe.mjs`；永久夹具 `tests/fixtures/p8_1/dual_control_chain_v2.json`
- **输入**：双积分器、双驱动器双控制链工程：`integ` 窗口 `win_a/shared` 与 `integ2` 窗口 `win_b/shared`，同名 `shared` 不同来源；`drv.bind pm1.theta`、`drv2.bind pm2.theta`，空闲相位器 `pm3.theta`；浏览器从加载夹具开始，选中第二条链修改窗口与目标，尝试争写 `pm1`
- **修复前表现**：后端派生请求把 `graph_copy` 中所有积分器覆盖为同一组窗，按窗口名不能唯一定位来源；前端表单固定取首项并对全设备循环写入，改第二条链会破坏第一条；重复目标未拒绝并损坏草稿
- **独立期望**：后端用编译计划 `window_control_bindings` 的 `window_source_device/window_name/channel/binding_id/target` 定位实际积分器；同名不同来源无显式消歧报 `ambiguous_window_source`，不猜测；只更新命中积分器的对应窗口，保留其他窗口与其他积分器；派生实验、恢复、报告查询一致；前端按选中链单实例编辑，修改公共积分器展示完整下游影响；争写同目标返回 `duplicate_control_target` 且不改原图；撤销、重做、保存、重开、实际提交图逐字段核对
- **实测差异**：`test_window_source_edit_targets_selected_integrator_only` 验证无显式消歧报 `ambiguous_window_source`，按 `binding_id=b_phase2`/`channel=hd2`/`window_source_device=integ2` 只更新 `integ2` 的 `shared` 窗口并保留 `win_b`，`integ` 参数、其他绑定、父实验 metadata 不变；`signal_graph.test.mjs` 8/8 通过（双积分器/双驱动器选择隔离、争写拒绝、共享积分器双下游影响列表、目标改绑、撤销重做）；浏览器 43/43 通过，双链场景 7 项：加载 7 光学/22 信号并通过校验、选 `integ2` 改 `shared` 仅命中第二条且通知 `pm2.theta（b_phase2）`、`drv2` 改绑 `pm3`、争写 `pm1` 被拒、撤销恢复 `pm2`/重做恢复 `pm3`、下载 JSON 中 `integ` 保持 `["win_a","shared"]`、`integ2` 仅 `["shared"]`、`b_phase` 仍为 `pm1.theta`、`b_phase2` 为 `pm3.theta`、重开 22 节点与绑定一致
- **复跑命令**：`uv run --no-sync python -m pytest -q tests/test_lab_feedback_recompute.py -k window_source_edit`；`node --test tests/signal_graph.test.mjs`；隔离运行 `node tests/lab_signal_probe.mjs`
- **资源变化**：编译计划绑定定位不增加运行槽数；双链夹具加载与编辑只影响草稿与派生配置；检查点元数据随 D1/C2 字段略增（见 E2 基准对比）
- **回滚方式**：仅回退 `resolve_window_change_bindings`、派生变体按来源更新与前端选择解析/重复目标检查；不动旧单链请求路径

### E1　兼容性、重试与旧检查点

- **状态**：通过
- **审查编号**：E1（V01a/b、V13a、V14a/b）
- **实际文件**：`tests/test_lab_engineering_delivery.py` 新增 `test_legacy_flip_phase_replayed_delivery_once`；新增 `cvsim/lab/experiment_compat.py`，接入 `cvsim/lab/experiment_store.py`、`cvsim/lab/experiment_api.py`、`cvsim/lab/experiment_export.py`；测试 `tests/test_lab_recompute_api.py` 新增 `test_legacy_report_compatibility_marker_preserves_original`
- **输入**：P7 `tests/fixtures/p7/adc_voltage_project.json` 旧 `engineering_v1` 配置加入 `slot_controls` 固定翻相 `flip_phase=true`（`effective_s=200 ns`）；以及线性闭环 `gain=1.0` 拒绝配置；旧多目标报告缺绑定证据与旧双设置报告行来源混合/缺失构造
- **修复前表现**：旧版固定翻相重复交付没有独立单列用例；历史报告可能缺少可靠的绑定证据或设置来源仍被当作可直接采用的结果
- **独立期望**：旧固定翻相解析为零增益 + 固定 π 偏置；在待交付、已交付、检查点恢复后重复提交同一事件，日志、队列、可见记录/后验更新各只出现一次；原生光学读数不受旧偏置改变；线性闭环仍明确报 `engineering_feedback_unavailable`；历史报告不可变，证据不足时标明需重算并保留原件
- **实测差异**：`test_legacy_flip_phase_replayed_delivery_once` 通过：P7 旧配置 `control_enabled=true`、`control_gain=0`、`control_offset=π`；固定翻相会话与无控制会话 4 槽原生理想读数逐项相同，控制事件值为 π 且 `hd:ctrl:hd:window:0` 只出现一次；B5 状态在待交付复制待交付记录、已交付后重新插入旧记录、编码/解码检查点后再次插入旧记录三种情况下，`public_records/pending_controls/pending_delivery/events/visible.delivered/visible` 与无重复基线快照完全一致；`parse_engineering` 对 `gain=1.0` 报 `engineering_feedback_unavailable`。历史报告兼容标记：旧报告在 list/get/JSON export 返回 `needs_recompute=true` 与 `ambiguous_setting_source`/`missing_binding_evidence` 原因，CSV 导出增加响应头 `X-Report-Needs-Recompute: true`，原 `payload` 逐项相等且数据库未重写；完整证据的新报告 `needs_recompute=false`
- **复跑命令**：`uv run --no-sync python -m pytest -q tests/test_lab_engineering_delivery.py -k legacy_flip_phase`；`uv run --no-sync python -m pytest -q tests/test_lab_recompute_api.py -k legacy_report_compatibility`；`uv run --no-sync python -m pytest -q tests/test_lab_signal_checkpoint.py tests/test_lab_experiment_commands.py tests/test_lab_experiment_branch.py`（26 passed）
- **资源变化**：兼容标记在报告列表/详情/导出时按需计算，不写入数据库，不修改旧报告原件，不增加运行期控制预算
- **回滚方式**：仅移除兼容标记辅助函数与三个接入点以及 E1 新增测试；旧报告数据库结构与既有报告行不需要迁移
- **兼容矩阵复跑**：单绑定旧状态、多绑定新状态、错误指纹、同 ID 不同参数、重试、故障回滚、分支恢复由 `test_lab_signal_checkpoint.py`、`test_lab_experiment_commands.py`、`test_lab_experiment_branch.py` 与全量第 4/5 批覆盖通过；旧存档没有记录的第二条指令未事后伪造，`lab_engineering_state_v1` 仍按旧语义拒绝猜测控制

### E2　系统验证与回滚

- **状态**：通过
- **审查编号**：E2（V01a/b、V13a、V14a/b）
- **实际文件**：`docs/architecture/cvsim-p8-1-baseline.md`、`docs/architecture/cvsim-p8-1-benchmark.json`、`docs/architecture/cvsim-p8-1-*.json/png`
- **输入**：仓库全量测试与前端叶测试；`benchmark_tdm_p8.py` 固定合成夹具；双链夹具与旧版探针夹具
- **独立期望**：静态检查零错误；全量 pytest 按约 6 批串行；Node 叶测试全过；基准覆盖两路循环 8/32/128 槽、双目标分发、检查点恢复与重算、六路动态绑定、星启版四路 x/p 257 槽暂停重启；7 个旧/新浏览器探针串行隔离全部通过；旧报告哈希不变；工作区无临时残留
- **实测差异**：
  - ruff：`All checks passed!`
  - mypy：`Success: no issues found in 129 source files`
  - Node：`tests 285 / pass 285 / fail 0`
  - 全量 pytest 收集：201 个 `tests/test_*.py`，共 2565 项；6 批串行：第 1 批 430 项 `429 passed, 1 skipped`（190.86 s，跳过 `test_b3_bosonic_homodyne_exact.py:108`，`FockState.gkp0` 不可用）；第 2 批 421 项 `418 passed, 3 skipped`（45.82 s，`test_backend.py:52/71/112` 为 jax/numpy 环境分支）；第 3 批 425 项 `425 passed`（63.63 s）；第 4 批 433 项 `433 passed`（199.09 s）；第 5 批 425 项 `425 passed`（149.30 s）；第 6 批 431 项 `423 passed, 8 skipped`（225.98 s，8 项为未安装 `thewalrus`）。合计 **2553 passed, 12 skipped, 0 failed**，累计 874.68 s
  - 基准完整运行：`304.19 s`，报告 `cvsim_p8_benchmark_v1`，`repeats=3`、`warmup=1`（星启版按 1 次实际采样）
  - 浏览器探针串行隔离（均 `Edg/159.0.4402.72`）：信号 43/43 `passed`（报告隔离端口 58679/58680，`generated_at=2026-12-20T13:17:35.767Z`）；重算 27/27 `passed`（端口 65205/65206，`13:35:21.828Z`）；工程 24/24 `passed`（65207/65208，`13:36:38.558Z`）；实验 20/20 `passed`（65209/65210，`13:37:03.000Z`）；网络 124/124 无失败（65211/65212）；交互 `all probes PASS`（65213/65214）；撤销重做 `11/11 probes PASS`（65215/65216）
  - 旧报告哈希全部保持不变（见第 2 节）；`git diff --check` 返回 0（仅有既存换行提示）；临时目录与 `.scratch-p81-a2.py` 已删除
- **复跑命令**：见第 6 节完整命令表
- **资源变化**：与 P8 基线（未提交前）同机对比（时间受主机负载影响，不宣称加速）：两路循环 8/32/128 槽 P8 未启用/启用中位耗时 `0.0639/0.0643`、`0.2423/0.3979`、`1.2750/3.9806 s`；在途队列峰值均 3、工程待交付峰值均 1；单次检查点 `35,132 / 102,890 / 372,943` 字节，较 P8 基线 `34,944 / 102,702 / 372,755` 各增加 188 字节（C2/D1 新增时间与绑定元数据）；数据库增量 `82,400 / 156,560 / 453,200` 字节；恢复中位 `0.0228 / 0.0387 / 0.1078 s`；双支路 8 槽检查点 `38,353`（基线 38,001，+352），星启版 257 槽检查点 `1,249,104`（基线 1,248,712，+392）
  - 双目标分发补充实测（临时测量脚本已删除，使用 `benchmark_tdm_p8._measure_variant` / `_measure_checkpoint_restore` 与 `tests/test_lab_engineering_feedback._fanout_doc(with_adc=True)`，repeats=2/warmup=1）：8/32/128 槽事件 `39/159/639`、交付窗口 `12/60/252`、窗口控制 `23/119/503`、已应用控制 `11/59/251`、中位耗时 `0.1033/0.7697/6.7189 s`、p95 `0.1073/0.8673/6.7220 s`、工程待交付峰值 2、待交付窗口峰值 4、待控制峰值 1、检查点 `58,070/225,002/1,441,804` 字节、恢复中位 `0.0288/0.0686/0.4301 s`、恢复一致性均 true
  - 星启版四路 257 槽（开环，x/p）：`content_matches/records_match/windows_match` 全 true；连续 `28.9099 s`，暂停重启总 `29.8594 s`（恢复前 6.4246 s，恢复后继续 22.7956 s，恢复耗时 0.2535 s）；每组每设置交付 `records=1024`、`windows=1028`、`waveforms=1024`、`controls=0`、`events=1284`、`delivered_windows=1020`、`window_controls=0`；检查点 1,249,104 字节（打包 1,399,871），数据库增量 1,400,800 字节，峰值工作集 90,157,056 字节
- **回滚方式**：A/B/C/D 分组回退见各节；整体回滚仅手工撤销对应分组文件/补丁，禁止对未提交工作区执行整树重置；旧报告、旧实验库与旧验收记录不覆盖。探针临时证据已归档至 `docs/architecture/cvsim-p8-1-*`，旧文件保持原哈希

## 5. 未验证项与能力隔离

| 项目 | 结论 | 说明 |
|---|---|---|
| 真实硬件标定与真机指标 | 未运行 | 缺少硬件实测频响、群时延、噪声谱、ADC 实际位数与时钟偏差；本基线仅合成参数软件仿真 |
| Fourier 投影失配模型 | 能力已隔离 | P8.1 不新增模型；未知/缺失失配模型统一报 `mode_mismatch_model_unavailable`，仅保留只读诊断 `matched=False` 与原因 |
| 四路 x/p 257 槽综合闭环性能基准 | 未运行 | 星启版四路 257 槽实测按开环报告（`control_targets=0`、`controls=0`）；A2 双设置闭环数据隔离由 6 槽双设置报告测试独立验证，未用开环基准替代 |
| 新 CI 运行 | 未运行 | 未提交未推送，`gh run list --limit 3` 仍为旧 `master` 历史失败记录；本地静态检查、全量测试与浏览器验收通过 |

## 6. 完整复跑命令与结果

```bash
uv run --no-sync ruff check .
uv run --no-sync mypy cvsim/
node --test tests/*.test.mjs
# 全量 pytest 按 docs/agents/batched-pytest.md 收集 2565 项，均衡拆为 6 批串行执行
uv run --no-sync python -m pytest tests/ --collect-only -q
uv run --no-sync python -m benchmarks.benchmark_tdm_p8 --out docs/architecture/cvsim-p8-1-benchmark.json
# 隔离根目录 .probe-p81-e2-20261220 下逐探针使用独立新库与本地目录串行运行
node tests/lab_signal_probe.mjs
node tests/lab_recompute_probe.mjs
node tests/lab_engineering_probe.mjs
node tests/lab_experiment_probe.mjs
node tests/lab_network_probe.mjs
node tests/lab_interaction_probe.mjs
node tests/lab_undo_probe.mjs
git diff --check
gh run list --limit 3
```

| 检查项 | 结果 |
|---|---|
| ruff | All checks passed! |
| mypy | Success: no issues found in 129 source files |
| Node 叶测试 | 285 passed, 0 failed |
| 全量 pytest 6 批 | 2553 passed, 12 skipped, 0 failed（收集 2565） |
| 基准完整运行 | `cvsim_p8_benchmark_v1`，`wall_seconds=304.19`，所有场景通过 |
| 7 个浏览器探针 | 全部通过（43/43、27/27、24/24、20/20、124/124、all probes PASS、11/11） |
| `git diff --check` | 退出码 0 |
| `gh run list --limit 3` | 2026-10-08 旧 `master` 三条历史失败记录，未触发新运行 |

## 7. 文档与代码冲突点

1. **P8 基线旧时间模边界与 B2 新语义冲突**：`docs/architecture/cvsim-p8-baseline.md` 记录旧版允许 `declared_overlap_v1` 通过且未要求宽度/基底版本；P8.1 按计划 B2 改为双向对称校验，未知或缺少依据的失配模型报 `mode_mismatch_model_unavailable`。旧文档保留为历史验收记录，当前实现与新增测试遵循 P8.1 语义。
2. **C2 文案调整与旧探针断言冲突**：前端预览将“首次受影响”统一为“首个可能受影响”，旧探针 `lab_recompute_probe.mjs` 与 `lab_signal_probe.mjs` 已同步断言新文案并补充模型生效槽/重算起点检查；旧 P8 报告与旧截图保持原样。
3. **旧探针运行长度与当前机器速度冲突**：`lab_recompute_probe.mjs` 原先 10 槽在本地快速运行下会在点击暂停前完成；P8.1 将该探针夹具与设置改为 120 槽以保证暂停/重启路径稳定命中，验证语义未放宽，最终 27/27 通过。
4. **旧报告兼容标记为新增能力**：P8 基线未要求列表/详情/导出返回兼容标记；P8.1 增加 `experiment_compat.py` 与 `needs_recompute/recompute_reasons/compatibility` 字段及 CSV 响应头，同时保持原报告 payload 与数据库结构不变，旧 P7/P8 报告不受改写。
5. **P8 基线测试计数为历史值**：P8 基线记录全量 `2531 passed, 12 skipped`、Node `283`、mypy `128` 个源文件；P8.1 新增兼容模块与测试后为 `2553 passed, 12 skipped`、Node `285`、mypy `129` 个源文件。旧基线文档保留，当前数值以本文件为准。
6. **旧探针环境隔离差异**：`lab_experiment_probe.mjs` 与 `lab_network_probe.mjs` 忽略 `CVSIM_EXPERIMENT_DB`/`CVSIM_LOCAL_DIR` 并自行创建 TEMP 隔离目录；`lab_interaction_probe.mjs` 与 `lab_undo_probe.mjs` 不写报告文件。P8.1 为每个探针分配独立临时库/本地目录与独立空闲端口，串行运行后清理临时根目录；此行为与 P8 基线记录一致，未修改旧探针主断言。
7. **四路开环稳定性与 A2 双设置闭环隔离边界**：星启版 257 槽基准为开环（`control_targets=0`），只证明四路 x/p 开环连续与槽 129 重启稳定；A2 双设置闭环隔离由 `test_feedback_report_keeps_setting_when_order_reversed` 与持久化导出测试独立证明，不能互相替代。
