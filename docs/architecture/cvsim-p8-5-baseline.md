# CVSim P8.5 修复与验收基线记录

> 日期：2026-12-24。分支 `fix/cvsim-p8-review`，HEAD `18b9815`（完整 SHA `18b98152c106a17de506e463569b819fc4c386c1`）。所有改动仍在工作区，未提交、未推送、未合并，未启动 P9。P8.1 至 P8.4 的计划、基线、探针报告、截图和长程证据均保留原件。

## 1. 开工现场、范围与证据

- 开工现场：分支 `fix/cvsim-p8-review`，`git rev-parse HEAD` 为 `18b98152c106a17de506e463569b819fc4c386c1`；`git diff --cached --stat` 为空；P8.4 未提交改动 4 个文件 `cvsim/lab/static/analysis_panel.js`、`tests/analysis_state.test.mjs`、`tests/lab_recompute_probe.mjs`、`tests/test_lab_recompute_api.py`，当时 `git diff --stat` 为 4 files changed, 1800 insertions(+), 60 deletions(-)；未跟踪为 P8.4 两份计划、基线、长程 JSON、两份探针 JSON 和本地截图。P8.5 只叠加改动，未覆盖 P8.4 的四个文件原件内容。
- 结束现场：5 个已修改文件新增了 `cvsim/lab/static/analysis_state.js`（P8.5 回执分类与结果应用纯函数），其余四个文件在 P8.4 基础上叠加 P8.5 用例与探针场景；`git diff --stat` 为 5 files changed, 4277 insertions(+), 104 deletions(-)（含 P8.4 与 P8.5 的累计差异）。未跟踪新增 `docs/architecture/cvsim-p8-5-baseline.md`、`cvsim-p8-5-long-closed-loop.json`、`cvsim-p8-5-recompute-probe.json`、`cvsim-p8-5-signal-probe.json`；本地截图 `docs/architecture/cvsim-p8-5-recompute-panel.png`、`cvsim-p8-5-signal-panel.png`、`cvsim-p8-5-signal-error.png`、`cvsim-p8-5-signal-dual-chain.png` 被 `.gitignore` 第 70 行 `docs/architecture/*.png` 忽略，仅本地可见。
- 截图原名与另存名：重算探针原名 `cvsim-p7-recompute-panel.png`，另存为 `cvsim-p8-5-recompute-panel.png`；信号图探针原名 `cvsim-p8-signal-panel.png`、`cvsim-p8-signal-error.png`、`cvsim-p8-1-dual-chain.png`，另存为 `cvsim-p8-5-signal-panel.png`、`cvsim-p8-5-signal-error.png`、`cvsim-p8-5-signal-dual-chain.png`。
- 范围：仅同一页面生命周期内的重算回执分类、结果显示与导出、明确拒绝后的重新预览约束。未改请求格式、服务端幂等规则、SQLite 结构、物理模型与已有实验兼容性；只用合成夹具、独立 SQLite 实验库、独立报告/本地目录和空闲端口，未触碰用户服务或前台窗口。探针临时目录 `.probe-p85-recompute-*`、`.probe-p85-signal-*` 和批跑脚本 `.scratch-p85-batches.py/.log` 已在收尾前清理。
- CI 核对：开工前后运行 `gh run list --limit 3 --json databaseId,headSha,headBranch,conclusion,url`，结果一致，均为 2026-10-08 的 master 旧提交失败：`37767054887`（`headSha=40ef0f8951ec582bcdacd2615d2c1a883a4e62b9`，master，failure）、`37739747618`（`a45a209c918fc39f494935905cbd830fdcde5dfb`，master，failure）、`37736654149`（`7bb104aa7aa308238ef8e3d724459b99c368d4d2`，master，failure）。`.github/workflows/ci.yml` 只在推送到 `main`/`master`、目标为 `main`/`master` 的 PR 或 `workflow_dispatch` 时触发，当前修复分支普通推送不触发；本轮未提交推送，没有当前分支的新 CI 运行。旧 CI 失败属于旧提交，不用它替代或掩盖本轮本地结论。

本轮证据：

- [cvsim-p8-5-recompute-probe.json](./cvsim-p8-5-recompute-probe.json)：44/44 检查通过，浏览器 `Edg/159.0.4402.78`，无页面脚本异常、无控制台错误、无外部请求。
- [cvsim-p8-5-signal-probe.json](./cvsim-p8-5-signal-probe.json)：43/43 检查通过，无页面脚本异常、无控制台错误、无外部请求。
- [cvsim-p8-5-long-closed-loop.json](./cvsim-p8-5-long-closed-loop.json)：四路闭环 x/p 各 257 槽、槽 129 暂停恢复的长程结果。

## 2. A，固定反例与修复前失败记录

在 `tests/analysis_state.test.mjs` 复用 `p83PanelHarness`、`p83ExecuteReceipt`、`p84ReadoutResponder`、`p84Deferred`、`p84SetBandwidth`；夹具增加可选 `download`、`onOpenBranch`、`onOpenExperiment` 回调，原调用方式保持不变。新增 `p85_restore_export`、`p85_invalid_receipt_retry`、`p85_reject_requires_preview`。

修复前执行：

```powershell
node --test --test-name-pattern="p85_|p84_|p83_" tests/analysis_state.test.mjs
```

结果 14 tests、11 passed、3 failed（通过项为既有 p83_* 5 条、p84_* 6 条，含 `stale_preview`、`head_conflict` 对照）。三条反例修复前实际结果与预期：

| 反例 | 修复前实际结果 | 预期结果 | 修复前请求数 |
|---|---|---|---|
| A1 `p85_restore_export` | 50、51 MHz 依次预览并执行后再预览 50，视图 `report.report_id` 仍为 `report-B-22222222`（B），导出仍为 B | 第三步恢复 A `report-A-11111111`，显示、选择、对比、JSON、CSV、派生入口均回到 A | 3 次预览、2 次执行 |
| A2 `p85_invalid_receipt_retry` | 首次 `{ok:true,status:200,body:null}` 被标记完成，`execution` 非空，重试被禁用 | 首次标记结果未知、无报告、允许同号手动重试，收到有效回执后才禁用 | 失败时 1 次执行；修复后 2 次同号同体执行 |
| A3 `p85_reject_requires_preview` | 409 `command_conflict` 后执行按钮 `disabled=false`，直接调用可再发新号 | 按钮与直接调用都不能发送，必须重新预览且仅用户再次点击才分配新号 | 失败时 1 次执行；修复后重新预览前仍 1 次，手动重试后 2 次 |

## 3. B，回执分类与命令记录

- `cvsim/lab/static/analysis_state.js` 新增并导出 `classifyExecuteResult(result, commandId, change, preview)`，返回 `{kind, reason}`，`kind` 为 `success`、`unknown`、`rejected`。
  - 成功必须同时满足：HTTP 2xx（排除 202）、正文为对象、`body.command_id` 与发送时命令号完全相同、`body.status === "completed"`，并按发送时的变更与预览校验结果：普通读出/离线改窗要求 `detail.report` 为对象、非空 `detail.report_id` 与 `report.report_id` 一致；预览为 `feedback_resim` 的闭环重算（含带宽、改窗）额外要求非空 `detail.new_experiment_id`；`policy` 要求 `detail.branch` 含非空 `branch` 和 `branch_id` 且允许无报告，策略优先于反馈预览；`parameter` 要求非空 `detail.new_experiment_id` 且允许无报告；报告若携带 `execution.command_id` 必须与发送命令号一致；`duplicate=true` 的重复回执同样接受。
  - 网络异常、连接中断、HTTP 5xx（含 503 `storage_failure`）、空正文、截断或无效 JSON、命令号缺失或不符、202 未完成、结果缺失或矛盾均判 `unknown`；4xx 缺少可识别 `detail` 的中断响应也按 `unknown` 处理。
  - 明确的结构化 4xx（409 冲突、422 参数校验失败等）判 `rejected`，保留错误码。
- `cvsim/lab/static/analysis_panel.js` 的 `recordExecuteOutcome` 在写入 `completed`、调用成功处理或加载报告之前完成分类：成功保存有效回执并标记 `completed`；明确拒绝结束本次尝试并删除命令记录；未知只置 `unknown`、保留原命令号、路径与请求体，仅释放本次发送锁，不自动发送，提示“暂时无法确认重算结果，重试将使用原命令号”（网络失败同时保留既有“网络错误”和“重试将复用命令标识 <命令号>”文案）。迟到结果先按发送时命令号与请求键更新所属命令记录，再复查当前请求与上下文决定是否显示。
- `acceptExecuteResponse` 对非成功响应统一分为明确拒绝与未知：明确拒绝将当前预览置为过期并提示“请重新预览”，未知保持原预览可手动重试；成功响应经 `applyCompletedReceipt` 共用结果更新。
- 新增 `p85_receipt_shapes` 表驱动测试覆盖上述成功、未知、拒绝形态及 `policy` 优先于反馈预览、报告命令号不符、403/409 缺失 detail、503、202 等；`p85_invalid_receipt_retry` 对空正文、空对象、错误命令号、未完成状态、缺少必需结果、报告 ID 不一致逐个独立初始化面板，确认首次未完成、无报告、允许重试，重试路径同、命令号同、完整请求体深相等，仅合法回执后禁用。

## 4. C，显示、导出与拒绝处理

- `analysis_state.js` 提取纯函数 `applyCompletedReceipt(view, requestKey, receipt)`：每次从同一份回执同步设置 `execution`、`executedRequestKey`、`report`、`selectedReportId`、`comparison`、`childBranch`、`childExperiment`；当前结果没有的字段清为 `null`，同时清空旧分支对比 `branchComparison` 和只看原值 `originalOnly`。首次成功和 `onPreview` 接受有效预览后命中 `executeRecords.get(requestKey)` 的已完成记录时共用该函数；恢复预览直接读取 `record.receipt`，不新发执行请求、不分配命令号，保留 P8.4 完成提示文案。
- `analysis_panel.js` 的 `renderReportOptions` 改为按视图中的 `selectedReportId` 选择，不再沿用上一次 DOM 选中值；保留用户主动打开历史报告的功能。显示成功结果或恢复已完成预览时递增报告加载、报告打开和分支对比令牌，防止旧报告读取或旧对比响应覆盖当前选择。
- 明确拒绝在 `recordExecuteOutcome`、`acceptExecuteResponse`、`executeDecision` 统一处理：删除本次命令记录、当前预览失效、显示服务端原因并要求重新预览；按钮和直接 `execute()` 都被禁用。重新预览失败仍禁用，重新预览成功后仅用户再次点击才分配新命令号，不自动换号重发。
- 新增 `p85_result_targets` 按“子分支 → 派生实验 → 纯报告 → 原子分支”逐次点击入口核对 `onOpenBranch`、`onOpenExperiment` 回调参数与字段清空；无报告时点击导出不产生下载并提示“尚无分析报告可导出”；历史报告手动打开仍正常。
- 新增 `p85_late_result_isolation`：挂起 A 的执行或历史报告读取，在同分支切到 B 并显示 B 后释放 A，分别核对迟到成功、明确拒绝、未知结果不覆盖 B 的报告、执行按钮、提示、预览和锁；切回 A 时只有已确认的 A 恢复结果，被拒绝的 A 必须重新预览后手动点击才发新号，未知的 A 复用原号与原请求体；另覆盖分支切换、父提交变化、重复点击单发、预览失败与迟到响应隔离。

修复后定向验证：`node --test tests/analysis_state.test.mjs` 为 35/35 通过；全量 Node 为 307/307 通过（P8.4 为 301，新增 6 条 P8.5 用例）。

## 5. D，真实 API、浏览器与独立 SQLite

### 5.1 真实 API 与独立 SQLite

- 新增 `tests/test_lab_recompute_api.py::test_p85_two_executed_readouts`：复用 `_build_engineering_store`、`_preview`、`_exec_body`、`_execute`，建 6 槽工程实验 `p85-readouts`，探测器 `hd`，选区 `[4,6)`，命令号 `cmd-p85-readout-a`、`cmd-p85-readout-b` 分别执行 50、51 MHz 读出。
- 验证：两次预览只读且摘要不同；报告 ID 不同；各自 `execution` 为 `local`、报告内 `execution.command_id` 与命令号一致；原号重试报告内容相同且 `duplicate` 依次为 `False, False, True, True, True, True`（含关库重开后两次）；同号异参返回 409 `command_conflict` 且报告集合不变；关库重开后实验 ID 集合、两个报告 ID、按 ID 逐一 GET 的报告内容、父提交/版本/lineage/原始结果数量均不变，仅新增两份报告、无派生实验。
- 定向命令结果：`test_p85_two_executed_readouts` 1 passed（7.59 s）；计划四文件回归 `tests/test_lab_recompute_api.py tests/test_lab_feedback_recompute.py tests/test_lab_recompute_plan.py tests/test_lab_p83_four_way_feedback.py` 为 81 passed（258.52 s，含既有读出、离线改窗、反馈重算、策略分支、冻结参数与故障恢复）。

### 5.2 真实浏览器探针

在 `tests/lab_recompute_probe.mjs` 保留 P8.3、P8.4 原场景和 120 槽 `full_recompute` 对照，新增 P8.5 场景记录到 `p85` 独立实验，避免污染原场景计数。`fetch` 包装记录页面自然发出的真实请求、真实响应副本与页面收到的结果；故障只作用于指定执行响应或发送前拦截，并在 `finally` 恢复 `fetch`；未改写页面命令号、请求体或数据库记录。隔离运行 `.probe-p85-recompute-115038`（`PROBE_PORT=51483`、`PROBE_CDP_PORT=9583`、独立报告/本地目录和 SQLite 库）：**44/44 检查通过**，页面异常、控制台错误、外部请求均为空。

- **D1 两个已完成的读出**：50、51、50 MHz 三次预览摘要为 `097d4f56efd4…`、`2b7acb46d80d…`、`097d4f56efd4…`（A、B、A），预览均无 `command_id`；执行两次，命令号 `ui-recompute-my11be7n-r87v-1`（50 MHz）、`ui-recompute-my11be7n-r87v-2`（51 MHz），回执 `duplicate=false`，报告 `b40ff2cb319f6145797ac00723ab4da4`（A）与 `753552e865806dc565ff091dd8beecdb`（B）。第三步预览 50 后，选中报告恢复为 A，提示为完成文案，对比与 JSON 与 A 完全一致，恢复导出的 CSV 与 A 逐字节、逐行一致；报告集合从空到 A 再到 A+B，最终仍为 2 份；实验总数 12→12 无派生实验，父提交/版本/分支/检查点/元数据/原始结果不变。CSV 行核对：探测器 `hd`、槽 4、窗口 `full`、原值 `0.24853515625`、新值 `0.23681640624999994`、差值 `-0.011718750000000056`、`new_valid=true`。本次真实 A、B 的 CSV **恰好相同**（50/51 MHz 在该夹具 `full` 窗输出相同，`a_b_csv_identical=true`），已在 JSON 中记录该限制，并用 JSON 报告 ID 身份（`b40ff2…` 与 `753552…` 不同）、恢复导出与 A 完全一致，以及 A1 单元测试的差异数据交叉验证。
- **D2 成功后回执损坏**：两个独立实验 `p85-d2-stream`、`p85-d2-trunc`，包装层先读取真实 200 响应副本并确认已写入，再只损坏交给页面的正文：正文流中断（`ReadableStream` 报错）和截断 JSON（返回一半文本）。真实副本均为 200、`duplicate=false`且服务器已写入报告；页面首次提示“执行结果未确认：HTTP 200；暂时无法确认重算结果，重试将使用原命令号（…）”，执行按钮保持可用、无报告；改到 51 MHz 再改回 50 MHz 重新预览后手动重试，两次执行同路径、同命令号、完整请求体深相等，真实回执 `duplicate` 依次为 `false`、`true`，报告 ID 相同：流中断为 `55f051b5414fef46ce7b2547f121aaa0`（`p85-d2-stream`，实验 13→13），截断为 `1fe5acc6ba36b553736279c7eb946282`（`p85-d2-trunc`，实验 14→14）；每个实验报告集合空→1 份不变，父核心字段不变。
- **D3 明确拒绝**：`p85-d3` 在浏览器包装层拦截一次执行，发送到服务端前直接返回模拟 409 `command_conflict`。首次页面提示“执行被拒绝：command_conflict：…；请重新预览”，按钮禁用；反复点击后页面执行尝试数仍为 1（模拟 1、真实 0），服务端无落库（报告集合空、实验 15→15）。重新预览成功不自动执行，尝试数仍为 1；手动点击后产生唯一真实执行，命令号由 `ui-recompute-my11crgq-29gf-1` 变为 `ui-recompute-my11crgq-29gf-2`，真实写入 1 份报告 `ddc8fe34bc0d3044d21afdcb09193617`，页面尝试共 2 次（模拟 1、真实 1），父核心字段不变。真实同号异参冲突由 API 用例另行验证。
- **D4 双链改窗**：`p85-d4` 复用 `buildDualChainDoc(6)`，`hd2`、选区 `[2,4)`、`shared` 窗起点 10、11、10 ns、终点 30 ns。三次预览执行方式均为 `feedback_resim`，摘要 `A/B/A` 无命令号；两次 `feedback_resim` 执行回执 `duplicate=false`，命令号 `ui-recompute-my11d7sv-znb4-1/-2`，共新增两份报告 `841019455856bccbc42c0d0d9497bee6`、`b829ee0495819ba3468c333c762109a7` 和两个派生实验 `p85-d4~r~ui-recompute-my11d7sv-znb4-1/-2`，实验总数 16→18；回到 10 ns 仅预览后导出第一份报告（`report_id=841019455856bccbc42c0d0d9497bee6`，窗口 `win_b` 10..30 ns），点击入口实际切换到第一个派生实验（`exp-status` 显示 `实验 p85-d4~r~ui-recompute-my11d7sv-znb4-1`，提示“已切换到新实验 …”）。原 P8.4 双链丢包重试仍在同一探针通过：执行 2 次、只新增派生实验 `p84-dual~r~ui-recompute-my11az5l-ja06-1` 和 1 份报告。
- **关库重开**：探针内重启隔离 uvicorn 服务并重开同一 SQLite 库，`p85-d1`、`p85-d2-stream`、`p85-d2-trunc`、`p85-d3`、`p85-d4` 五个父实验的提交/版本/分支/检查点/元数据/原始结果一致，报告 ID 集合与逐份报告内容 SHA-256 一致；`p85-d4` 两个派生实验的 `source_command_id`、`request_digest`、`preview_digest`、父来源、类别与执行方式一致；实验 ID 全集一致。重启只验证持久化结果，不承诺刷新页面自动找回命令。

### 5.3 信号图探针

- 串行运行 `.probe-p85-signal-120334`（`PROBE_PORT=51484`、`PROBE_CDP_PORT=9584`、独立目录和 SQLite 库）：**43/43 检查通过**，覆盖双链同名窗真实改窗与重开、驱动器占用冲突、撤销重做、保存重开、时间线导出与信号图重算；页面异常、控制台错误、外部请求均为空。报告另存为 `docs/architecture/cvsim-p8-5-signal-probe.json`。

## 6. E，回归、静态检查与长程闭环

### 6.1 分批 Python 回归

本轮重新收集得 2616 个测试、202 个测试文件（P8.4 为 2615/202，新增 `test_p85_two_executed_readouts`）；按 `docs/agents/batched-pytest.md` 以每批约 420 条、独立进程串行运行 7 批：

| 批次 | 收集数 | 通过 | 跳过 | 失败 | 用时 | 跳过原因 |
|---|---:|---:|---:|---:|---:|---|
| 1 | 405 | 404 | 1 | 0 | 177.5 s | `test_b3_bosonic_homodyne_exact.py:108`：`FockState.gkp0` 不可用，GKP 交叉检查延后 |
| 2 | 412 | 409 | 3 | 0 | 63.4 s | `test_backend.py:52/71/112`：jax 已安装时的错误路径、numpy 特定原地语义与比较 |
| 3 | 411 | 411 | 0 | 0 | 63.3 s | 无 |
| 4 | 398 | 398 | 0 | 0 | 170.7 s | 无 |
| 5 | 414 | 414 | 0 | 0 | 379.0 s | 无，含 P8.3 四路闭环与 P8.5 API 回归 |
| 6 | 415 | 415 | 0 | 0 | 42.7 s | 无 |
| 7 | 161 | 153 | 8 | 0 | 195.4 s | `test_walrus.py:151/167/185/203/217/230/244/262`：缺少 `thewalrus` 模块 |

合计 2604 passed、12 skipped、0 failed，与 2616 个收集用例一致；无仅个别节点失败项。

### 6.2 全量 Node、静态检查与差异检查

- `node --test tests/*.test.mjs`：307 tests，307 pass，0 fail，0 skipped。
- `uv run --no-sync ruff check .`：`All checks passed!`，退出码 0。
- `uv run --no-sync mypy cvsim/`：`Success: no issues found in 129 source files`，退出码 0。
- `git diff --check`：退出码 0，无空白错误（仅 Git 的 LF→CRLF 提示）。

### 6.3 四路闭环长程实验

- 入口 `benchmarks/benchmark_tdm_p8.py --p83-four-way-closed-loop --out docs/architecture/cvsim-p8-5-long-closed-loop.json`。配置为 x/p 各 257 槽、槽 129 暂停并关库重开、增益 2、驱动延迟 50 ns、种子 0、重复编号 0，512 MB 预算，`observe=[]`（与 P8.4 相同，合成参数仅用于软件验证）。
- 结果保存在 [cvsim-p8-5-long-closed-loop.json](./cvsim-p8-5-long-closed-loop.json)：实际控制 `window_control_scheduled=510`、`window_control_applied=508`，x 与 p 各调度 255、生效 254、控制记录总数 509；`content_matches`、`records_match`、`controls_match`、`windows_match`、`tail_controls_match` 均为 `true`；`per_setting_equal` 中 x、p 的交付、控制、尾部待处理、尾部控制均为 `true`；恢复对照 `decoded_matches_paused`、`loaded_matches_paused`、`resumed_matches_paused` 均为 `true`，加载阶段 `paused`、恢复阶段 `acquisition`。
- 连续与恢复运行的 `content_sha256` 均为 `1e11b5b19e031d5ad1ed3a65c7e0a0cc61d553e2bd53b8a9eb9ba451fa6b0f23`，与 P8.4 基线一致。每个设置在末尾有 1 条在途控制：发令槽 256、目标槽 257、来源槽 254 的 `HD_A/full`、绑定 `b_phase`、值 x `0.25390624999999667`、p `0.17480468749999445`，连续与恢复运行一致，与 P8.4 基线一致。
- 资源与耗时：总墙钟 122.69 s；峰值工作集约 193,875,968 bytes（运行前约 69,189,632 bytes），峰值 pagefile 约 216,162,304 bytes，进程内高水位测量。6 槽独立物理严格对照仍由 `tests/test_lab_p83_four_way_feedback.py` 的 `strict_four_way_trace` 覆盖，本轮四文件定向回归与第 5 批均通过。

## 7. 失败复测命令

```powershell
# 面板定向与全量 Node
node --test --test-name-pattern="p85_|p84_|p83_" tests/analysis_state.test.mjs
node --test tests/analysis_state.test.mjs
$testFiles = (Get-ChildItem tests -Filter '*.test.mjs' -File).FullName
node --test @testFiles

# 真实 API 与计划四文件
uv run --no-sync python -m pytest -q tests/test_lab_recompute_api.py::test_p85_two_executed_readouts
uv run --no-sync python -m pytest -q tests/test_lab_recompute_api.py tests/test_lab_feedback_recompute.py tests/test_lab_recompute_plan.py tests/test_lab_p83_four_way_feedback.py

# 隔离探针（各自使用独立目录、SQLite 库与空闲端口）
PROBE_PORT=51483 PROBE_CDP_PORT=9583 PROBE_REPORT_DIR=<绝对路径>/reports CVSIM_LOCAL_DIR=<绝对路径>/local CVSIM_EXPERIMENT_DB=<绝对路径>/experiments.db node tests/lab_recompute_probe.mjs
PROBE_PORT=51484 PROBE_CDP_PORT=9584 PROBE_REPORT_DIR=<绝对路径>/reports CVSIM_LOCAL_DIR=<绝对路径>/local CVSIM_EXPERIMENT_DB=<绝对路径>/experiments.db node tests/lab_signal_probe.mjs

# 静态检查与四路长程
uv run --no-sync ruff check .
uv run --no-sync mypy cvsim/
git diff --check
$env:PYTHONPATH = "."
uv run --no-sync python benchmarks/benchmark_tdm_p8.py --p83-four-way-closed-loop --out docs/architecture/cvsim-p8-5-long-closed-loop.json
```

## 8. 能力边界、未运行项与回滚点

- 未运行项：未提交、未推送，当前分支没有新的远程 CI；CI 仅由 master/main 推送、目标为 master/main 的 PR 或手动触发，本轮停在本地验收。P9 未制定、未启动。未改 SQLite 结构、服务端幂等规则或物理模型；同号重试与恢复只覆盖当前页面生命周期，不承诺刷新页面后自动找回命令。
- 能力边界：分类与恢复依赖服务端返回的完整命令回执；显式 4xx 拒绝后必须重新预览，同号未知重试保留原命令号与请求体。浏览器探针只作用于无头 Edge 与独立 SQLite 库，不验证用户真实实验库。
- 探针环境说明：无头 Edge 在长探针中可能隐藏标签导致后台网络延迟，P8.4 既有的 `Page.bringToFront` 与可见性记录继续保留并用于 P8.5；若 CI 浏览器对前台行为不同，先核对证据中的可见性记录。截图被仓库忽略规则排除，仅当前工作区可见，关键结论可从 JSON 与本文复查。
- 回滚点：仓库仍停在 `fix/cvsim-p8-review` 的 `18b9815` 未提交工作区，不用 `git reset --hard` 或整文件 `git checkout`。只撤销本轮 P8.5 差异即可回到 P8.4：在 `cvsim/lab/static/analysis_state.js` 移除 `classifyExecuteResult`、`applyCompletedReceipt` 及相关内部判断并恢复原 `acceptExecuteResponse`；在 `analysis_panel.js` 恢复按请求键的旧记录/显示逻辑、旧 `renderReportOptions` 与旧网络提示；在 `tests/analysis_state.test.mjs` 移除 P8.5 六个用例、P8.5 夹具回调扩展与新增导入；在 `tests/test_lab_recompute_api.py` 移除 `test_p85_two_executed_readouts`；在 `tests/lab_recompute_probe.mjs` 移除 P8.5 辅助函数与场景块、撤销 `crypto` 导入；删除新增的 `docs/architecture/cvsim-p8-5-*` 证据与本基线文件及本地 P8.5 截图。P8.4 的四个未提交文件、计划与历次证据保持原样。

## 9. 结论

A 至 E 全部通过：三项反例先失败后修复，回执损坏/不匹配保留原号并允许手动重试，明确冲突必须重新预览且不自动重发；真实 API、浏览器、独立 SQLite、关库重开、分批全量回归、静态检查、两套隔离探针和四路长程对照均通过，没有未解决失败，证据可复查。**P8.5 本地验收通过**。当前分支未触发远程 CI，**远程 CI 待验证**；P9 未启动。
