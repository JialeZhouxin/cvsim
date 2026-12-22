# CVSim P8.3 修复与验收基线记录

> 日期：2026-12-21。分支 `fix/cvsim-p8-review`，HEAD `07623e0`。所有改动仍在工作区，未提交、未推送，未启动 P9。P8.1、P8.2 的基线、探针报告、截图和原始四路夹具均保留原件。

## 1. 工作区、范围与证据

- 开始现场：分支 `fix/cvsim-p8-review`，HEAD `07623e0`，22 个已修改文件，另有 2 个未跟踪的 P8.3 计划文件。本轮只操作当前工作区，未覆盖已有未提交工作，未运行或改动用户服务。
- 结束现场：`git status --short` 为 24 个已修改文件；本轮新增的未跟踪文件为 `docs/architecture/cvsim-p8-3-baseline.md`、三份 P8.3 JSON 证据、`tests/p83_four_way.py`、`tests/test_lab_p83_four_way_feedback.py`。`git diff --stat` 为 24 files changed, 6270 insertions(+), 576 deletions(-)。相对初始状态，新增修改了 `benchmarks/benchmark_tdm_p8.py` 和 `tests/lab_signal_probe.mjs`；其余 22 个文件包含之前的复审修复，本轮只做增量修改。
- 本轮验证全部使用临时目录、合成夹具、独立 SQLite 实验库和空闲端口。测试生成的临时脚本、`.scratch-p83-*`、`.probe-p83-*` 在收尾前清理；P8.3 证据另存到 `docs/architecture/`。四张 P8.3 截图已生成，但 `.gitignore` 忽略未跟踪 PNG，因此只存在于当前工作区。
- `gh run list --limit 3`：仍为 2026-10-08 的 master 旧提交失败（37767054887、37739747618、37736654149），对应旧提交，不是当前分支 `07623e0`。`gh run view 37767054887 --log-failed` 显示该旧 run 的 headSha 为 `40ef0f8951ec582bcdacd2615d2c1a883a4e62b9`，失败项为 `tests/test_lab_golden.py` 的 golden 数值漂移；本轮未提交推送，未产生当前分支的新 CI 运行。旧 CI 与本次本地结果分列，不用旧失败掩盖或替代本轮结论。
- P8.2 历史边界：`cvsim-p8-2-baseline.md` 记录的是其当时分支 `feat/cvsim-p5-engineering`、HEAD `1825d0f`、43 个已修改文件和 64 个未跟踪文件的状态，原件未改。该基线中“策略分支已完成但报告写入失败时由 `empty_report_trace` 拒绝而不是隔离重放恢复”的描述对应 P8.2 当时版本；本轮区分并验证了策略 API 创建子分支与底层策略重放两条路径，没有把“创建分支 API 返回完整报告”当作要求。

本轮证据：

- [cvsim-p8-3-signal-probe.json](./cvsim-p8-3-signal-probe.json)：43/43 检查通过，浏览器 `Edg/159.0.4402.72`，无页面脚本异常、无控制台错误、无外部请求；截图 [cvsim-p8-3-signal-panel.png](./cvsim-p8-3-signal-panel.png)、[cvsim-p8-3-signal-dual-chain.png](./cvsim-p8-3-signal-dual-chain.png)、[cvsim-p8-3-signal-error.png](./cvsim-p8-3-signal-error.png)。
- [cvsim-p8-3-recompute-probe.json](./cvsim-p8-3-recompute-probe.json)：33/33 检查通过，无页面脚本异常、无控制台错误、无外部请求；截图 [cvsim-p8-3-recompute-panel.png](./cvsim-p8-3-recompute-panel.png)。
- [cvsim-p8-3-long-closed-loop.json](./cvsim-p8-3-long-closed-loop.json)：四路闭环 x/p 各 257 槽、槽 129 暂停恢复的长程结果。

## 2. A，重算回包丢失后的重复执行

### 2.1 复现与根因

- 原版面板的 `onPreview` 在发送预览请求时清空 `pendingExecute`。服务端已经写入并提交时，页面收到网络错误，旧命令号被清掉；用户原样重新预览后再执行，`resolveExecuteCommand` 只能分配新号，导致服务端把它们当成两条独立命令。
- 修复前回归复现：`tests/analysis_state.test.mjs` 的新增 P8.3 面板路径在旧代码上失败，同摘要重新预览后的两次执行请求分别使用 `ui-recompute-mxx50ep5-ryb8-1` 和 `ui-recompute-mxx50ep5-ryb8-2`，失败断言保存后作为反例。修复后两次均为 `ui-recompute-mxx50ep5-ryb8-1`，请求体逐字段一致；既有“已执行完成”断言改为统一提示文本，未放宽幂等条件。

### 2.2 最小修复与覆盖

- `cvsim/lab/static/analysis_state.js`：统一完成提示 `EXECUTE_COMPLETED_NOTICE`，以规范化 JSON 的路径加执行内容生成 `executeRequestKey`，比较时排除待分配的命令号；`resolveExecuteCommand` 和 `buildExecuteCommand` 共用请求构造，保留原接口。服务端仍只按显式 `command_id` 幂等，不按预览摘要合并不同命令。
- `cvsim/lab/static/analysis_panel.js`：`onPreview` 保留待确认命令，预览失败、迟到响应和无实际改值的输入事件不清空原号；预览和执行单飞；只有确认成功后才清理待确认请求；成功后同摘要重新预览仍禁用执行并提示“本次重算已完成。修改参数并重新预览后可再次执行。”；只有实质变更后的新预览才允许分配新命令号。
- Node 新增 5 个 P8.3 面板与状态用例：
  - `p83_lost_reply_direct_and_same_preview_retry_reuse_command_id`：直接重试、原样预览一次或多次后重试同号同内容，预览不携带 `command_id`，成功后禁用并显示统一提示。
  - `p83_preview_failure_and_late_responses_preserve_pending_command`：预览失败期间禁用，恢复同摘要后仍用原号；迟到响应不覆盖分支状态。
  - `p83_confirmed_success_blocks_same_preview_and_allows_substantive_change`：成功后同摘要重新预览不解除禁用，无变化输入事件不失效预览。
  - `p83_substantive_changes_allocate_new_command_ids`：增益、窗口来源、选区、父提交等实质变化获得新号。
  - `p83_request_key_includes_execution_semantics_and_single_flight`：请求键包含执行语义，执行中重复点击只发一次。
- 真实接口回归 `tests/test_lab_recompute_api.py::test_p83_lost_reply_same_preview_reuses_result`：6 槽工程实验，选择 `main/hd1`、`x`、槽区间 `[2,4)`，对 `b_phase` 执行 `control_gain` 增益 6、偏置 0，`execution == "feedback_resim"`。预览只读且不增加实验或报告；首次执行 `duplicate == false` 并忽略回执；原样重新预览摘要相同，用原命令号重试 `duplicate == true`，派生实验 ID、报告 ID、完整报告相同。最终相对初始值只增加 1 个派生实验 `p83-lost~r~cmd-p83-lost-same` 和 1 份报告，父提交、父分支、父 lineage 与父结果不变。关闭并重开同一数据库后同号重试仍返回原 ID 与原报告，派生 lineage 为 13。同号修改增益为 5 返回 409 `command_conflict`，不新增写入；独立数据库使用不同命令号 `cmd-p83-control-other` 正常生成不同派生实验和报告，自身重试返回 `duplicate == true`，证明不会误合并。
- 真实浏览器探针 `tests/lab_recompute_probe.mjs` 的 `p83-retry` 独立双链改窗场景：第一次真实执行成功写入数据库并读取完整成功响应后，向页面注入 `network_error：Failed to fetch`；页面保留命令号 `ui-recompute-mxx6z0mb-i20z-1`，随后原样预览再执行仍发同号同内容请求。两次执行回执分别为 `duplicate: false` 与 `duplicate: true`，报告 ID 均为 `42f3fd2d5cba64ff7cb9d7b4cb484844`，派生实验均为 `p83-probe~r~ui-recompute-mxx6z0mb-i20z-1`；页面中部与结束后的实验集合均为该 1 个派生实验，报告集合均为该 1 份报告，父提交未变；成功提示与禁用按钮标题均为统一完成提示。重算探针最终 33/33 通过。

## 3. B，星启版四路共享本振闭环对照

### 3.1 夹具与拓扑

- 原始 `tests/fixtures/p8/four_way_shared_lo.json` 保持 `engineering_project_v1` 原样，测试通过 `tests/p83_four_way.py` 深复制后转换为 `engineering_project_v2` 和显式 `signal_graph_v1`，没有覆盖旧夹具。
- 光路：一台 1550 nm、1 mW 合成已知相干本振 `lo` 进入三级 50:50 分束器（`theta=-pi/4`），树形连接为 `lo -> bs0`，`bs0` 两路到 `bs1`、`bs2`，四输出分别经独立 `optical_phase`（`ph_A` 至 `ph_D`）进入四个独立混频器、探测器对、差分放大器、1000 欧跨阻、截止 1e8 Hz 单极点滤波器、8 位 ±5 V ADC 和整槽积分器 `[0,40) ns`。每路接收链与 `HD_A` 至 `HD_D` 一一绑定。三级分束器的未使用输入由三个零功率暗 `lo_source` 驱动，因为显式信号图没有真空源类型；只有 `lo` 有功率，不存在同一光学输出直接扇出。
- 反馈：在原始样例的 `E_B.out -> HD_B.in` 之间插入相移器 `pm_fb`，`HD_A` 的整槽窗口经 `ctrl_A` 线性控制器和 `drv_A` 相位驱动器（`hold="slot_hold"`）驱动 `pm_fb.theta`。交付延迟 3 ns，整槽窗 `[0,40) ns`。

### 3.2 光路、反馈与过程隔离实测

- `test_p83_four_way_feedback_is_active` 通过：原始夹具仍为 v1，v2 副本经项目校验、解析和编译，运行时图 fingerprint 与编译结果一致；四接收链来源正确；四路参考场各 0.25 mW，误差相对容差 `1e-12`，总功率 1 mW；活跃 LO 只有 `lo`，无光扇出；四个探测器 x/p 每设置各 6 槽，每设置 24 条光学记录，窗口全部有效且来源为对应 `integ_A` 至 `integ_D`；独立交付时间表下每设置交付 16 个窗口、尾部在途 8 个窗口。
- 驱动延迟 0、增益 2、偏置 0 时，每设置 4 条 `window_control_scheduled` 与 4 条 `window_control_applied`，目标槽等于来源槽加 2，发令槽等于目标槽，控制值等于窗口电压乘增益，前两槽无相移，生效槽相位增量等于控制值，`lo_phases` 为 0。增益从 2 改为 6 后，首个不同控制发令槽 2、目标槽 2、来源槽 0，首条不同相移在槽 2，首条不同测量也在槽 2 且仅为 `HD_B`，满足发令槽小于等于相移槽并等于测量槽。
- `test_p83_shared_lo_and_independent_arms` 通过：无扰动时四路复振幅与 `tests/p8_reference.py` 的独立复矩阵计算一致，幅度误差 `abs <= 1e-15`，相位 `abs <= 1e-12`，功率 0.25 mW；固定分路相移 0.1、0.2、0.3、0.4 rad 的符号和端口映射一致。共享过程 `LO_AR` 为 AR(1)，`a=0.8`、`sigma=0.2`、初值和均值 0，绑定 `lo phase`；四个 `independent` 过程 `ARM_A` 至 `ARM_D` 各自 `sigma=0.05`，绑定 `ph_A` 至 `ph_D optical_phase theta`。
- 过程推进计数：4 槽内参考场 `advance_processes` 每槽只调用一次，槽序列为 0、1、2、3；底层 `_step_process` 对 5 个过程共调用 20 次，每个过程每槽恰好一次。逐槽四路本振相位等于分束固定相位、公共 `LO_AR` 项和本路扰动之和，误差 `<= 1e-12`。单独把 C 路固定偏移增加 0.37 rad，A、B、D 不变，C 按 0.37 rad 变化，误差 `<= 1e-12`；关闭分路扰动后，扣除分束固定相位后的四路残余公共项最大值与最小值差 `<= 1e-12`。短序列只证明绑定、相位映射和随机流复现，不用样本相关宣称统计独立，也不把探测器读数隔离当作 LO 相位隔离。

## 4. C，恢复、完整重算、报告与长程闭环

### 4.1 短例输入与独立严格对照

- 输入均为合成值：周期 40 ns、整槽窗 `[0,40) ns`、交付延迟 3 ns、`seed=0`、`repeat=0`、驱动延迟 50 ns，x 与 p 各 6 槽。父运行增益 2；严格对照在原始项目副本中把控制器增益固定为 6，重新 `prepare_engineering_run` 和 `open_session`，从槽 0 按事件逐槽推进，不调用待测重算或报告恢复函数生成期望。重算选区为 `[2,4)`，目标探测器 `HD_A`，驱动绑定 `b_phase`，冻结配置从槽 0 完整重算，报告只展示目标设置与选区。
- 对齐键为设置、重复编号、槽、设备、窗口来源和控制目标，逐项比较 LO 相位、相位增量、保持相位、已发与已生效控制、待处理窗口、光学记录、工程记录、窗口值、交付时间、控制日志、最终读数和首次差异。
- 所有严格轨迹比较共执行 3442 次浮点映射比较，最大误差为 `0.0`，约定容差 `1e-12`；离散字段、键集合、事件数量和来源设备精确相等。独立相位与读数断言使用 `abs=1e-12` 或 `rel=1e-12` 容差。首次差异按发令到时序独立推导，不从报告反填期望。

### 4.2 恢复、重算与顺序交换结果

- 连续父运行与逐槽严格父运行完全一致。暂停恢复覆盖两个检查点：在途指令检查点位于已完成槽 3、待处理控制目标槽 3、来源槽 0、发令槽 2、值 `0.4990234374999999`；x 切换到 p 的检查点位于 x 末尾待处理控制目标槽 6、来源槽 3、发令槽 5。关库重开后恢复状态为 `paused`，继续到完成的轨迹与连续运行和严格父轨迹一致，两个检查点后的后缀逐槽一致。
- 冻结配置增益 6 的底层重算对 x 与 p 均通过：`plan_recompute` 为 `feedback_resim`、类别 `control_gain`；`recompute_feedback_session` 报告的目标设置包含四个探测器各 6 槽共 24 条光学记录、16 个交付窗、8 个尾部在途窗、24 条最终读数、7 条控制日志，目标槽 6 的控制仍在途；首次指令差异为发令槽 2、来源槽 0、目标槽 3，首次相移差异为槽 3，首次测量差异为槽 3 且为 `HD_B`。派生实验完整轨迹与严格增益 6 轨迹一致；同一冻结计划重复调用返回同一 `report_id` 和相同物理报告，派生 lineage 保持 13，父提交、版本和 lineage 不变。
- 交换设置为先 p 后 x 运行，各自与单设置严格运行对照；p、x 的派生实验和报告均与对应单设置独立运行一致，交换顺序不改变物理轨迹。
- 真实 API 报告路径通过：预览只读、首次执行生成派生实验 `p83-parent~r~cmd-p83-api-x` 与报告；同号重试返回 `duplicate: true` 和原 ID；关闭并重开 SQLite 后报告列表、详情、JSON 导出、CSV 导出（表头、行数、`source_commit_id`、目标设置、原值、新值）与可见行槽 `[2,3]` 均一致，`needs_recompute=false`；第三次同号请求仍返回原报告，不新增实验或报告，父核心提交与结果不变。
- 报告写入故障恢复通过：派生实验已提交完成时，在首次 `INSERT INTO reports` 注入 `sqlite3.OperationalError("simulated disk full")`，真实 `/execute` 返回 503 `storage_failure`，此时实验集合增加 1 个已完成派生实验、报告集合未增加；关库重开并用完全相同命令号 `cmd-p83-api-fault` 重试返回 200，恢复报告与独立严格对照一致，且语义报告与无故障报告的浮点映射最大误差为 `0.0`；第三次同号请求 `duplicate: true`，仍只有 1 个派生实验和 1 份该命令报告，父核心不变。
- 策略路径分别验证：策略 API 的预览为 `execution="branch"`、`preview_kind="policy_branch"`、首受影响槽 4，执行回执只返回 `detail.branch` 分支元数据，不返回完整报告或派生实验 ID，实验分支为 `main` 与 `p83-api-branch`，父分支提交和报告列表不变；底层 `plan_recompute` 加 `recompute_feedback_session` 返回完整策略报告，派生分支 `p83-replay-branch`，检查点槽 4、重算起点槽 4、真实复用 4 槽，完整轨迹与独立分段严格策略轨迹一致，报告行槽 `[4,5]` 的新值与严格值一致。因父分支只提交了槽 0 至 3，槽 4、5 的 `original` 为空且原因 `original_window_missing` 是历史前缀缺失的预期标记，不作为失败。

### 4.3 四路闭环长程实验

- 新增独立入口 `benchmarks/benchmark_tdm_p8.py --p83-four-way-closed-loop`，不改变默认 `xingqi` 开环路径和结果。先运行 `--smoke`（4 槽、恢复槽 2）通过，再运行正式规模：`uv run --no-sync python benchmarks/benchmark_tdm_p8.py --p83-four-way-closed-loop --out docs/architecture/cvsim-p8-3-long-closed-loop.json`。正式配置为 x/p 各 257 槽、槽 129 暂停并关库重开、增益 2、驱动延迟 50 ns、种子 0、重复编号 0，合成参数仅用于软件验证。为满足 257 槽内存约束，该长程入口使用 512 MB 预算并设 `observe=[]`，记录在 JSON 的 `budget_bytes` 和 `observe` 字段中；它不替代短例的逐事件独立严格对照。
- 实际控制数：全流程 `window_control_scheduled=510`、`window_control_applied=508`，x 与 p 各为调度 255、生效 254，每设置控制记录总数为 509。连续运行与暂停恢复运行的 `content_sha256` 均为 `1e11b5b19e031d5ad1ed3a65c7e0a0cc61d553e2bd53b8a9eb9ba451fa6b0f23`，`content_matches`、`records_match`、`controls_match`、`windows_match`、`tail_controls_match` 及每设置的交付、控制、尾部待处理、尾部控制相等标志全部为 `true`。
- 恢复检查：恢复槽 129，`decoded_matches_paused`、`loaded_matches_paused`、`resumed_matches_paused` 均为 `true`，加载阶段为 `paused`，恢复推进为 `acquisition`，`recovery_differences` 为空。每个设置在 x 和 p 尾部均有 8 个待处理窗口和 1 条在途控制，目标槽 257、来源槽 254、发令槽 256，连续与恢复一致。
- 资源与耗时：总墙钟 120.513 s，其中连续运行 58.167 s，恢复运行 61.056 s（恢复加载 0.832 s、前缀推进 10.618 s、恢复后继续 48.241 s）；单槽耗时中位数约 0.109 s，恢复运行单槽 p95 约 0.166 s、最大约 0.422 s。峰值工作集约 188,715,008 bytes，较运行前 64,360,448 bytes 增长，峰值 pagefile 约 211,169,280 bytes，测量方式为进程内高水位。检查点 bundle 3,660,655 bytes，序列化 3,799,948 bytes，编码 0.197 s、解码 0.591 s、提交 0.428 s；检查点期间数据库文件增量 3,679,160 bytes（1 次提交、776 个状态数组、状态数据 553,152 bytes），总数据库文件增量 17,348,312 bytes（2 次提交、2320 个状态数组、状态数据 1,124,736 bytes）。

## 5. D，回归、探针与收尾

### 5.1 静态检查与全量测试

- 全量 Python 先收集得到 2614 个测试，收集耗时 9.44 s，收集本身不计为通过；按 `docs/agents/batched-pytest.md` 用独立进程串行分 7 批运行，结果：

| 批次 | 通过 | 跳过 | 跳过原因 |
|---|---:|---:|---|
| 1 | 404 | 1 | `FockState.gkp0` 不可用，GKP 交叉检查延后 |
| 2 | 409 | 3 | `test_backend.py`：jax 已安装时的错误路径、numpy 特定原地语义与比较 |
| 3 | 411 | 0 | 无 |
| 4 | 398 | 0 | 无 |
| 5 | 412 | 0 | 无，包含四路闭环 C 测试 |
| 6 | 415 | 0 | 无 |
| 7 | 153 | 8 | `test_walrus.py` 缺少 `thewalrus` 模块 |

- 合计 2602 passed、12 skipped，0 failed。P8.2 五项反例和本轮修复均在相邻回归与全量批次中复跑通过，包括模式失配、双链同名窗、延迟与变更解析、首次发令与相移及测量差异、报告恢复、双链带宽隔离、超大延迟快速拒绝、策略部分提交、父分支前进后重试和 CSV 转义。
- 全量 Node：收集 21 个 `*.test.mjs`，295 tests，295 pass，0 fail，0 skipped。Ruff：`uv run --no-sync ruff check .` 输出 `All checks passed!`。mypy：`uv run --no-sync mypy cvsim/` 输出 `Success: no issues found in 129 source files`。`git diff --check` 退出码 0，仅提示两个既有文件的 LF/CRLF 警告，无空白错误。

### 5.2 浏览器探针

- 两套探针串行运行，各自使用独立的临时根目录、SQLite 实验库、报告目录和空闲端口，未使用默认报告路径，未触碰用户服务。
- 信号图探针 `.probe-p83-final-signal`（端口 51211、CDP 端口 51212）：43/43 检查通过，页面无异常、无控制台错误、无外部请求；覆盖双链同名窗真实改窗与重开、双链驱动器和占用冲突、撤销重做、保存重开、时间线导出与信号图重算，并生成三张截图。报告复制为 [cvsim-p8-3-signal-probe.json](./cvsim-p8-3-signal-probe.json)。
- 重算探针 `.probe-p83-final-recompute`：33/33 检查通过，页面无异常、无控制台错误、无外部请求；保留暂停重启、读数完整重算、双链同名窗和刷新导出检查，并新增独立 `p83-retry` 场景验证丢失回包后同号重试与单次写入。报告复制为 [cvsim-p8-3-recompute-probe.json](./cvsim-p8-3-recompute-probe.json)。

### 5.3 能力边界、未运行项与回滚点

- 未运行项：本轮未提交、未推送，因此当前分支没有新的远程 CI；远程 CI 仍只有 2026-10-08 旧 master 失败记录。P9 未制定、未启动。
- 能力边界：四路长程仅验证连续与暂停恢复的一致性和实际闭环控制，逐事件独立严格对照在 6 槽短例完成；长程为合成参数且采用 512 MB 预算与 `observe=[]`。显式信号图没有真空源类型，四路夹具用零功率暗源驱动未使用分束器输入。策略创建分支 API 按既有契约只返回分支元数据，不返回完整重算报告；策略已完成但报告写入失败的隔离恢复不属于本轮范围，P8.2 基线已记录该历史边界。短序列的过程断言只覆盖绑定、随机流复现和相位映射，不宣称统计独立性。
- 回滚点：仓库仍停在 `fix/cvsim-p8-review` 的 `07623e0` 未提交工作区。初始已有 22 个文件的复审修复，禁止用 `git reset --hard` 或整文件 `git checkout` 回滚，否则会丢失之前工作。仅撤回本轮可定向反向修改：A 回退 `analysis_state.js`、`analysis_panel.js`、新增 p83 Node 用例、`test_lab_recompute_api.py` 中 p83 用例与 `lab_recompute_probe.mjs` 的 p83 场景；B/C 移除 `tests/p83_four_way.py`、`tests/test_lab_p83_four_way_feedback.py` 及 `benchmarks/benchmark_tdm_p8.py` 的闭环入口新增部分；证据文档和三份 P8.3 JSON、四张 P8.3 截图可单独删除。本轮未改 SQLite 表结构，未改现有服务或用户实验数据。

## 6. 结论

A、B、C 的核心反例与独立对照全部通过，D 的系统回归、静态检查和两套隔离浏览器探针无未解决失败，四路闭环长程及恢复对照通过，证据可复查。**P8 收尾通过**。本轮停在 P8，不制定或启动 P9。
