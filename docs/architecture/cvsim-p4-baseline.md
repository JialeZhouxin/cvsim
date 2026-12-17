# P4 组合器件与可恢复实验验收基线

记录日期：2026-12-16（Asia/Shanghai）；工作区：`E:\02_Projects\turingQ\cv-photonic-notes`。
本文件按 `docs/superpowers/plans/2026-12-16-cvsim-p4.md` 与
`docs/superpowers/plans/2026-12-16-cvsim-p4b.md` 逐项记录 P4 的证据、失败与未覆盖范围。
每项保留版本、输入、执行命令、期望、实测、误差、失败原因和未覆盖能力。P4 只覆盖
Gaussian、正交离散时间模、整数槽延时、xxpp、真空方差 1/2；不包含 P5 的有限带宽、
本振功率、光电流、ADC、分数延时或工程后验。

## 1. T0 环境、CI 与基线

| 项 | 记录 |
|---|---|
| 平台 / Python | Windows 10（`win32`），Git Bash；`.venv` Python 3.13.5；`uv run --no-sync` |
| Node / 浏览器 | Node v24.11.0；Edge `Edg/159.0.4402.55`（P4 探针实测） |
| 分支 / HEAD | `feat/cvsim-p3-network-workbench`，`f4ff84d`（未提交、未推送） |
| 远端 CI | `gh run list --limit 3` 最近三条均为旧 `master` 失败提交（最新 `37767054887`），与本地分支无关 |
| 隔离条件 | 浏览器探针与集成测试使用临时实验库、临时本地目录和独立端口；未接管用户运行中的 Lab |

### 1.1 T0 复跑记录

| 命令 | 期望 | 实测 | 结论 |
|---|---|---|---|
| 全量 Python 回归（最终轮） | 全部通过 | 见 §7 | 见 §7 |
| `node --test tests/*.test.mjs` | 全部通过 | 250 passed，0 failed（含新增 `experiment_state.test.mjs` 5 项） | 通过 |
| `git diff --check` | 无空白错误 | 无输出 | 通过 |
| `PROBE_REPORT_DIR=.probe-p4-t0 node tests/lab_network_probe.mjs` | P3 探针不覆盖归档目录 | 见 §2.2；报告写入 `.probe-p4-t0` 后删除 | 见 §2.2 |

### 1.2 交接差异核对

- 计划要求表示包不反向导入 Lab。初始 `cvsim/tdm/checkpoint.py` 内局部导入
  `cvsim.lab.experiment_session.Session`，被 `test_tdm_imports_only_gaussian_and_shared_modules`
  捕获。已改为由 Lab 在导入时调用 `register_session_class(Session)` 注册会话类型，
  `tdm/checkpoint.py` 不再导入 `cvsim.lab`。
- 浏览器 `JSON.parse` 会把定义中的 `0.0` 归一为 `0`，导致 `optical_network_v2`
  定义 `content_hash` 在浏览器保存重开后与服务端复算不一致。已将
  `definition_hash` 的规范化数字中整数值浮点统一为整数，并重新生成夹具
  `tests/fixtures/p4/loop_project.json` 的摘要。
- 为保持 P3 `lab_network_probe.mjs` 的错误提示断言，`normalizeProject` 与
  `normalizeLoadedDesign` 保留原文案“缺少有效的 design_id”。

## 2. T0 修正与基线

### 2.1 P3 错误文案与浏览器兼容

- `network_load` 的 `design_id` 缺失文案恢复为“缺少有效的 design_id”，
  与 `tests/lab_network_probe.mjs` 的 A7 错误文件断言兼容。
- 新增 `tests/fixtures/p4/loop_project.json` 与 `feedforward_v1.json` 供 P4
  项目与分支策略接口/探针复用；所有夹具均为脱敏合成参数。

### 2.2 P3 网络探针基线

- 命令：`PROBE_REPORT_DIR=.probe-p4-t0 CVSIM_LOCAL_DIR=.probe-p4-t0/local node tests/lab_network_probe.mjs`
- 期望：全部 P3 浏览器用例通过，报告不写入 `docs/architecture/`。
- 实测：见 §7 最终回归记录（探针日志位于 `.probe-p4-t0/run.log`，汇报前删除）。
- 备注：P4 新增实验面板在页面加载时会自动调用 `/network/machines` 与
  `/network/experiments`，使 P3 探针的服务器进程在未显式配置实验库时
  默认创建 `.cvsim-local/experiments.db`。隔离复跑使用
  `CVSIM_LOCAL_DIR=.probe-p4-t0/local` 避免写入项目目录；默认服务仍使用
  `CVSIM_EXPERIMENT_DB` 或 `.cvsim-local/experiments.db`。

## 3. V03a 组合器件与两种 MZI

| 证据 | 内容 | 结果 |
|---|---|---|
| `tests/test_tdm_project_io.py` | `optical_network_v2` 解析、无损 v1 导入、深冻结、canonical hash、草稿/有损拒绝 | 通过 |
| `tests/test_tdm_hierarchy.py` | 两级嵌套、实例独立覆盖、端口映射、跨边界 readout/控制重写、边界依赖、等价模型 | 通过 |
| `tests/test_tdm_component_models.py` | 逐件展开、`mzi_equivalent` 与 `mach_zehnder` 两种 MZI 约定、U 分解、标定复核与回退 | 通过 |
| `tests/test_lab_project_api.py` | `/network/projects/validate` 与 `/network/projects/runs`、展开来源、模型选择、参数覆盖与身份变化 | 通过 |
| `tests/test_lab_experiment_integration.py::test_v03a_project_validate_and_two_mzi_fixture_roundtrip` | 真实 uvicorn 进程：v2 项目校验、展开事件来源、组合项目创建持久实验、v1 临时运行回归 | 通过 |
| `tests/network_hierarchy.test.mjs`（新增 2 项） | `scopeDefinitionView` 只读查看不升版本不修改项目；`applyScopedEdit` 首次修改定义才生成本实例局部版本，同作用域后续修改更新该版本，仅观测/运行默认值修改不升版本，纯布局变动不改根项目 | 通过（含 `network_graph`、`experiment_state` 三文件合计 22 passed） |
| `tests/lab_experiment_probe.mjs`（V03a 段） | 真实浏览器载入 `loop_project.json` 校验通过；进入组合作用域、内部参数编辑与撤销、展开与撤销折叠、保存 v2 文件；页面无脚本异常、无控制台错误、无外部请求 | 通过（20/20 检查含 V14b 段） |

- 两 MZI 对账与内部损耗、标定失效定位在 `tests/test_tdm_component_models.py`
  与 `tests/test_lab_project_api.py` 的单元/接口测试中验证；浏览器探针使用
  `loop_project.json` 验证层级交互与保存重开，未单独在浏览器中切换两种 MZI
  模型，因此浏览器层面的“两 MZI 切换”列为未单独验证，数值对账由上述测试覆盖。
- 进入/退出组合器件内部作用域按只读查看处理：不生成新定义版本、不标脏、不丢总览
  选择与撤销记录；只有作用域内首次修改定义内容时才为该实例生成一个局部版本，同一
  作用域内后续修改更新该版本；退出有修改的作用域后同步根项目并标脏。
- 浏览器探针在 headless Edge 中真实点击两次未合成 `dblclick`（指针捕获影响），
  对进入组合作用域使用了一次页面事件派发回退；报告
  `docs/architecture/cvsim-p4-experiment-probe.json` 的 `v03aInteraction.dblFallback`
  记录该事实。

## 4. V08b 机器与随机过程

| 证据 | 内容 | 结果 |
|---|---|---|
| `tests/test_tdm_machine.py`（6 项） | 同机器不重抽、重新标定保留旧机器、重复组件独立偏差、旧实验不受设计编辑影响、零偏差匹配 P3、扁平项目偏差独立 | 6 passed |
| `tests/test_tdm_processes.py`（9 项） | 共享源每槽一次、读取不抽随机数、重复只换样本、热态相位不变、相关过程槽内恢复、相对相位与信号相位、零噪声匹配 P3、预声明抽样 | 9 passed |
| `docs/architecture/cvsim-p4-random-predeclaration.md` | 先于正式运行写定：N=4096，Bonferroni α=0.005，Fisher 接受区间 r_zero∈[-0.043848,0.043848]、r_half∈[0.466377,0.532180] | 已归档 |
| `docs/architecture/cvsim-p4-random-report.json` | 正式 seed 20261216：r_zero=-0.0011621、r_half=0.494359；独立复验 seed 20261217：r_zero=-0.0191342、r_half=0.476664；探索 seed 17 异常 r_half=0.4599734 保留且不作为验收 | 正式与复验均落入预声明区间 |
| `tests/test_lab_experiment_batch.py`（5 项） | 批量规划身份唯一与分块不变、失败隔离、独立重复与单跑对照、路由选择、聚合 `E[V]+Cov(μ)` 不重复计入直接读数 | 5 passed |

- 机器零偏差、无过程声明时与 P3 config/RunState 指纹一致（`config_fingerprint`
  仅在 `processes` 非空时追加哈希）。
- 未验证范围：机器参数标定与随机过程的组合仅做单元级合成夹具验证；未接入真实
  硬件参数或工程后验。

## 5. V10b 命令、恢复与分支

| 证据 | 内容 | 结果 |
|---|---|---|
| `tests/test_lab_experiment_session.py`（9 项） | 与 `iter_run` 对照、理论窗口、暂停不 finalize、cutoff 保留最后提交、部分槽、跨设置冷启动、机器偏差绑定、过程跨设置与恢复、`start.parameter_overrides` 生效与无机器拒绝 | 9 passed |
| `tests/test_tdm_checkpoint.py`（5 项） | 四事件边界重启、新进程恢复、未完成 joint moment、zero modes 与 retired ids、篡改/不兼容拒绝 | 5 passed |
| `tests/test_lab_experiment_store.py`（5 项） | 提交/加载/重启、数组写失败与结果后头前故障回滚、损坏提交阻断推进并给最后有效提交、子进程 `os._exit(73)` 半写入、分支/机器/命令辅助 | 5 passed |
| `tests/test_lab_experiment_commands.py`（7 项） | 同 ID 并发重试只推进一次、两次合法单步推进两次、旧游标/异参冲突、应答丢失重试、运行中暂停释放共享计算名额、暂停后单步继续、重启标记 `needs_verification` | 7 passed |
| `tests/test_lab_experiment_branch.py`（9 项） | 未改分支匹配父、排队增益不追溯、零延时同槽前馈、配对随机不复制读数、过程与测量随机策略记忆继承、父不可变与交错调度、拓扑拒绝、带策略检查点校验、四路未完成窗口同模型分支 | 9 passed |
| `tests/test_lab_experiment_acceptance.py::test_v10b_v14b_four_path_long_arm_resume_matches_reference` | 四路星启版 x/p 双轴，预热 128、采集 129、总 257 槽；在第 129 槽后与 x→p 设置切换处检查点编解码中断；两轴各 257 槽，末槽 256；四条零化子 dB 与 P0 夹具绝对差 ≤1e-10，恢复结果与不中断参照协方差/均值一致 | 通过 |
| `tests/test_lab_experiment_integration.py::test_branch_policy_via_http_does_not_rewrite_parent` | 真实 HTTP：前馈网络前进一槽后分支把 `disp.alpha` 增益改为 1.0，父分支提交头与版本不变；拓扑变更返回 422 `changed_topology_requires_new_experiment` | 通过 |

- 分支策略只影响尚未生成的跨槽控制值与同槽零延时路径；已排队 `pending_controls`
  与父历史不改写；策略指纹随检查点保存。
- 未单独验证：六路全历史在途恢复的浏览器端命令路径；六路保留态由
  `test_v14b_six_path_retained_state_survives_resume` 在会话/检查点层验证。

## 6. V14b 完整实验、故障注入与导出

| 证据 | 内容 | 结果 |
|---|---|---|
| `tests/test_lab_experiment_api.py`（13 项） | 机器创建/读取、拒绝 `db_path/state/executable/callable` 等字段、实验创建列表重启找回、批量独立任务、命令单步/重试/冲突/重启恢复、后台暂停与共享 gate、分支幂等与结果血统、分页与过期游标、固定提交上界导出、复数/目标顺序/无效 null+reason；导出校验摘要可复算、设计与器件版本、运行设置、机器参数来源、分支父子关系与单位透传；生产默认 manager 与实验服务共享同一 `ComputeGate`；`parameter_overrides` 生效并跨重启保持 | 13 passed |
| `tests/test_lab_experiment_integration.py`（3 项） | 真实隔离 uvicorn：v2 项目与临时运行回归；机器→实验→两次单步→重试→检查点→后台运行→分支→分页→导出→P3 临时任务并释放→进程重启找回→CSV→非法命令不改游标；分支策略 HTTP 与父不变 | 3 passed |
| `tests/lab_experiment_probe.mjs` | 真实浏览器（Edge 159）：载入两路 v1、创建机器并显示解析值/来源/偏移/限制、绑定机器创建实验、单槽→v1/1 槽、检查点、后台运行到完成（完成 8 槽、最后槽 7）、下载 JSON 固定上界导出、创建 independent 子分支、刷新页面找回实验与子分支、v2 组合项目交互；20/20 检查通过，页面无错误/无外部请求 | 通过 |
| `tests/test_lab_experiment_acceptance.py::test_v14b_six_path_retained_state_survives_resume` | 六路全历史含两路 `keep`，8 槽 16 条读数，峰值 22 模；第 4 槽后检查点恢复；末态 TDM 18 模，保留态 `mode_keys/output_keys` 与不间断参照一致，保留态 xxpp 顺序一致 | 通过 |
| `tests/test_lab_experiment_store.py::test_fault_injection_array_failure_and_results_rollback` | 故障注入：数组写失败后结果写入前、结果提交后头更新前故障回滚；提交后故障模拟应答丢失仍保留已提交提交，重试按命令 ID 去重不重复推进 | 通过 |
| `tests/test_lab_experiment_store.py::test_force_exit_mid_commit_leaves_no_half_record` | 子进程在提交中途 `os._exit(73)`，数据库无半写记录，原库可读且游标不虚增 | 通过 |
| `tests/test_lab_experiment_store.py::test_corrupted_commit_detected_and_blocks_advance` | 损坏提交被检测并阻断推进，返回最后有效提交 | 通过 |
| `tests/test_lab_experiment_api.py::test_background_pause_and_busy_gate` | 共享 `ComputeGate`：临时任务占用时后台命令返回 409 `compute_busy`，读取路径可用；释放 P3 临时任务后原实验仍可读 | 通过 |

- 故障注入三份证据：单测中的不中断参照、故障前最后完整提交、重启/恢复后游标与
  结果摘要均保存在上述测试断言的同一测试用例内；浏览器探针另留存
  `docs/architecture/cvsim-p4-experiment-probe.json` 与代表截图
  `docs/architecture/cvsim-p4-experiment-panel.png`。
- 导出固定提交上界、只读；无效数值输出 `null` 与 `reason`；保留复数、目标顺序
  与配置摘要；CSV 仅作分析导出，不承诺可恢复。JSON 导出含 `provenance`（展开后
  设计 ID/修订/指纹、器件版本、运行设置与设置身份、`prepared_provenance` 中的
  组合定义与模型选择、机器版本/身份/参数来源、分支父提交与分叉元数据）以及
  `checksum`（SHA-256 覆盖除自身外的全部内容，可用 `export_checksum` 复算）。
  固定提交上界的导出字段不包含会随分支推进变化的当前头版本。

## 7. 全量回归与质量门

| 命令 | 结果 |
|---|---|
| `uv run --no-sync ruff check .` | All checks passed |
| `uv run --no-sync mypy cvsim/` | Success: no issues found in 106 source files |
| `uv run --no-sync python -m pytest tests/ -q --tb=short` | 2218 passed, 12 skipped, 7 warnings（14:26，审查修复轮 EXIT=0） |
| `node --test tests/*.test.mjs` | 252 passed, 0 failed（审查修复轮） |
| `node tests/lab_experiment_probe.mjs` | PASSED: 20/20 checks（报告 `docs/architecture/cvsim-p4-experiment-probe.json`） |
| `node tests/lab_network_probe.mjs` | PASSED: 124/124 checks（隔离 `CVSIM_LOCAL_DIR` 单跑，EXIT=0） |
| `node tests/lab_interaction_probe.mjs` | all probes PASS |
| `node tests/lab_undo_probe.mjs` | 11/11 probes PASS |
| `git diff --check` | 无输出 |
| `gh run list --limit 3` | 仅旧 `master` 失败记录，与本地分支无关 |

### 7.1 最终轮记录

- 全量 pytest 最终轮：顺序单跑通过，2211 passed, 12 skipped, 7 warnings
  （12:07，EXIT=0）。首轮唯一失败项 `test_tdm_imports_only_gaussian_and_shared_modules`
  修复后已包含在本次全量中。
- P3 网络探针最终轮：顺序单跑通过，PASSED 124/124 checks（EXIT=0）。探针在等待终端
  状态后增加结果面板稳定等待，避免读到前端分页刷新中的中间结果。

## 8. 文档与代码冲突、已知限制与放行结论

### 8.1 文档与代码差异

- P4B 计划列出 `cvsim/tdm/checkpoint.py` 并由其调用实验会话；实际为满足
  `cvsim/tdm` 不反向依赖 `cvsim.lab` 的架构守卫，`checkpoint.py` 保持纯内核编解码，
  Session 类型由 `cvsim/lab/experiment_session.py` 导入时注册。功能接口仍由
  `encode_checkpoint/decode_checkpoint` 提供，调用方无感。
- P3 工作台文档称 P3A 不做 P4 能力；本次保留旧页面与 P3 路由，只在工作台追加
  独立实验面板与新路由，未改动旧五线谱协议。
- `definition_hash` 为兼容浏览器 JSON 数值往返，对整数值浮点按整数参与规范化；
  该变更只影响含整数值浮点的定义摘要，测试与夹具均按新函数动态计算。
- 计划文档（`2026-12-16-cvsim-p4.md`、`2026-12-16-cvsim-p4b.md`）中的任务复选框未
  逐项勾选，本基线作为证据与放行依据，计划原文保持不变。

**审查修复轮记录**（本轮重跑了完整 pytest 与全部 Node 用例，未重跑全部浏览器探针；以下为本轮验证结果）：

- 生产默认路径共享计算名额：`NetworkJobManager` 公开 `compute_gate`，默认
  `default_service()` 未显式注入时复用它；新增测试确认未手动注入时两者为同一对象，
  同时保留测试夹具注入独立 gate 的隔离能力。
- 暂停态允许单事件/单槽命令：`_step_command` 在暂停态先恢复再执行一次 `advance`，
  后台 `run` 的暂停语义不变；新增测试覆盖暂停后两种单步只推进一次。
- `start.parameter_overrides` 实际生效并持久化：`bind_machine_to_prepared` 把覆盖值
  写入最终设计参数，`ExperimentStore.create_experiment` 持久化覆盖后的 prepared 设计，
  重开已存实验时不再重复应用；无机器时显式返回结构化错误，未知参数和非法类型沿用
  机器校验。
- 组合器件作用域版本改为延迟生成：只读进入/退出不升版本、不标脏、不丢总览选择与
  撤销记录；首次内部定义修改才为本实例生成本地版本，后续修改更新该版本；仅修改
  观测/运行默认值或纯布局变动不升版本。新增 2 项 Node 用例，浏览器探针 20/20 通过。
- 导出补齐 `provenance` 与 `checksum`（SHA-256 可复算，覆盖除自身外的全部内容），
  固定提交上界导出不随分支推进变化；观测目标显式声明的单位写入结果与导出的
  `units`/`target_units`，无来源目标保持 `raw`。
- 代码卫生：清理会话推进与层级展开中的死表达式/空分支/未使用变量，去掉
  `__import__` 动态导入并把非循环依赖的策略/过程导入移到模块顶层（`config` 因
  循环导入保留函数内导入并注明原因），统一 `decompose_unitary` 实际使用
  `compose_unitary_mesh` 复核重建。

### 8.2 已知限制

- 硬件与模型范围保持 P4 约束：Gaussian、正交离散时间模、整数槽延时、xxpp、
  真空方差 1/2；不包含 P5 有限带宽、本振功率、光电流、ADC、分数延时和工程后验。
- 浏览器探针的 headless Edge 双击事件回退为一次 `dblclick` 事件派发；两 MZI
  模型切换的浏览器级单独验证未覆盖，数值对账由单元与接口测试覆盖。
- 计划 C1 中的完整结果对比界面尚未实现：当前结果页只展示已提交行与分支表单，
  未提供原样重算、同机重做、从检查点分支并列对比，也未展示参数差异、共同前缀、
  随机配对范围与首次生效事件；机器复用起点模式（冷启动、已有标定状态、接续末态）
  也未在 API 与面板中开放，当前实验均按机器绑定后的冷启动创建。面板机器信息只
  展示前 12 项参数，未展示标定待复核状态。
- 计划 B7 要求的定量记录（快照字节、提交耗时、重启恢复耗时、临时峰值、累计磁盘
  增长及与无持久化运行的成对比较）尚未采集，不得据此设速度门槛。
- SQLite 实验库当前没有提交记录自动回收或裁剪策略，长期运行会持续增长；分支引用
  的祖先记录不会被删除，首版也未承诺从导出文件恢复会话。
- 新实验面板自动查询会初始化默认实验库（`.cvsim-local/experiments.db` 或
  `CVSIM_EXPERIMENT_DB`）；隔离脚本/探针需显式指定临时路径。
- 导出不包含恢复所需二进制状态；本地恢复依赖实验库中的检查点数组。首版不承诺从
  CSV/JSON 导出恢复会话。
- 单位：后端结果与导出按 `raw` 约定输出；观测目标显式声明的单位会写入
  `observations.targets` 来源的 `units` 映射，未声明的目标保持 `raw`。前端派生的
  dB 等换算不写入后端结果或导出。
- 旧 `circuit_v1`、`optical_network_v1`、五线谱和 P3 临时运行保留；v2 含组合
  定义时拒绝有损降级为 v1。

### 8.3 逐项判定

| 编号 | 判定 | 依据与未覆盖说明 |
|---|---|---|
| V03a | 通过（含说明） | 组合定义、展开、两种 MZI 数值对账、标定失效与浏览器层级交互均有证据；进入作用域延迟生成局部版本由 Node 用例与浏览器探针覆盖；浏览器两 MZI 切换未单独复测，仅单元/接口覆盖。 |
| V08b | 通过 | 机器与过程单测、预声明正式/独立复验均通过；共享源逐槽确定性检查通过。 |
| V10b | 通过 | 暂停/重启/命令去重/暂停后单步/旧游标冲突/分支策略/四路长臂 257 槽恢复与 P0 夹具 ≤1e-10 均通过；生产默认计算名额共享由接口测试覆盖。 |
| V14b | 通过 | 真实浏览器端到端、真实进程重启、导出固定上界与校验摘要、故障注入、参数覆盖持久化与六路保留态恢复均通过；浏览器端六路在途命令路径、完整结果对比界面与机器复用起点模式未单独覆盖。 |

**放行建议**：P4 四项验收及相关旧回归（ruff、mypy、pytest、Node leaf、旧探针）
在汇报前最终轮全绿的前提下，可进入 P5 立项讨论；上述 C1 界面缺口、B7 定量记录
与存储回收策略需在 P5 前明确取舍。P5 的有限带宽、本振功率、光电流、
ADC、分数延时及工程后验尚未实施与验证。
