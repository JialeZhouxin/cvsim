# CVSim P8.4 修复与验收基线记录

> 日期：2026-12-23。分支 `fix/cvsim-p8-review`，HEAD `18b9815`（完整 SHA `18b98152c106a17de506e463569b819fc4c386c1`）。所有改动仍在工作区，未提交、未推送，未启动 P9。P8.1、P8.2、P8.3 的基线、探针报告、截图和长程证据保留原件。

## 1. 工作区、范围与证据

- 开始现场：分支 `fix/cvsim-p8-review`，HEAD `18b98152c106a17de506e463569b819fc4c386c1`，已跟踪文件无修改，工作区只有两份未跟踪的 P8.4 计划文件 `docs/superpowers/plans/2026-12-23-cvsim-p8-4.md` 与 `docs/superpowers/plans/2026-12-23-cvsim-p8-4-prompt.md`。
- 结束现场：4 个已修改文件为 `cvsim/lab/static/analysis_panel.js`、`tests/analysis_state.test.mjs`、`tests/lab_recompute_probe.mjs`、`tests/test_lab_recompute_api.py`，`git diff --stat` 为 4 files changed, 1800 insertions(+), 60 deletions(-)。未跟踪新增为 `docs/architecture/cvsim-p8-4-baseline.md`、`cvsim-p8-4-recompute-probe.json`、`cvsim-p8-4-signal-probe.json`、`cvsim-p8-4-long-closed-loop.json`，以及原有的两份 P8.4 计划文件。四张截图已生成，但 `.gitignore` 第 70 行 `docs/architecture/*.png` 忽略未跟踪 PNG，因此只存在于当前工作区。
- 本轮验证全部使用临时目录、合成夹具、独立 SQLite 实验库和空闲端口。测试生成的 `.scratch-p84-*`、`.probe-p84-*` 在收尾前清理；P8.4 证据另存到 `docs/architecture/`。未改动 SQLite 表结构、服务端幂等规则、物理模型或用户实验库。
- 开始时 `gh run list --limit 3`：仍为 2026-10-08 的 master 旧提交失败（37767054887、37739747618、37736654149），对应旧提交，不是当前分支 `18b9815`。`gh run view 37767054887 --log-failed` 显示该旧 run 的 headSha 为 `40ef0f8951ec582bcdacd2615d2c1a883a4e62b9`，失败项为 `tests/test_lab_golden.py` 的多项 golden 数值漂移；本轮未提交推送，未产生当前分支的新 CI 运行。旧 CI 与本次本地结果分列，不用旧失败掩盖或替代本轮结论。

本轮证据：

- [cvsim-p8-4-recompute-probe.json](./cvsim-p8-4-recompute-probe.json)：38/38 检查通过，浏览器 `Edg/159.0.4402.72`，无页面脚本异常、无控制台错误、无外部请求；截图 [cvsim-p8-4-recompute-panel.png](./cvsim-p8-4-recompute-panel.png)，仅本地存在。
- [cvsim-p8-4-signal-probe.json](./cvsim-p8-4-signal-probe.json)：43/43 检查通过，无页面脚本异常、无控制台错误、无外部请求；截图 [cvsim-p8-4-signal-panel.png](./cvsim-p8-4-signal-panel.png)、[cvsim-p8-4-signal-dual-chain.png](./cvsim-p8-4-signal-dual-chain.png)、[cvsim-p8-4-signal-error.png](./cvsim-p8-4-signal-error.png)，仅本地存在。
- [cvsim-p8-4-long-closed-loop.json](./cvsim-p8-4-long-closed-loop.json)：四路闭环 x/p 各 257 槽、槽 129 暂停恢复的长程结果。

## 2. A，固定反例与修复前失败记录

- 在 `tests/analysis_state.test.mjs` 复用 `p83PanelHarness`、`p83ReadoutResponder` 与可手动释放的 Promise，新增 P8.4 用例：`p84_lost_reply_restore`、`p84_success_restore`、`p84_inflight_restore`、`p84_execute_exception_releases_lock`、`p84_changed_request`、`p84_late_response`，夹具摘要服务对相同请求返回相同摘要、对不同请求返回不同摘要。
- 修复前定向命令 `node --test --test-name-pattern="p84_|p83_" tests/analysis_state.test.mjs`：6 passed、5 failed。失败记录：
  - A1 `p84_lost_reply_restore`：首次执行命令号 `ui-recompute-mxzj97nh-i86h-1`，改回 50 MHz 重新预览并重试后命令号为 `ui-recompute-mxzj97nh-i86h-2`，同请求被分配新号，断言实际 `ui-recompute-mxzj97nh-i86h-1`、预期 `ui-recompute-mxzj97nh-i86h-2` 失败。
  - A2 `p84_success_restore`：首次确认成功后改回 50 MHz 重新预览，执行按钮 `disabled` 为 `false`，预期 `true`。
  - A3 `p84_inflight_restore`：首个执行在途时改回 50 MHz 重新预览，执行按钮 `disabled` 为 `false`，预期 `true`。
  - `p84_execute_exception_releases_lock`：执行客户端抛出 `synthetic execute exception`，旧实现未捕获导致锁未释放。
  - A5 `p84_late_response`：旧响应到达后的视图保护断言为 `false !== true`，迟到响应未被正确隔离或回原请求后未识别状态。
  - A4 `p84_changed_request` 修复前已通过：旧实现也会在真正改值、窗口来源、选区或父提交变化时分配新号，本用例用于防止修复后退化为错误复用。
- 修复后定向用例 11/11 通过（含既有 `p83_*`），`node --test tests/analysis_state.test.mjs` 29/29 通过，全量 Node 301/301 通过。

## 3. B，面板命令生命周期修复

### 3.1 改动

- `cvsim/lab/static/analysis_panel.js`：用按完整执行请求键索引的 `executeRecords` Map 替代单一 `pendingExecute`，状态为 `inflight`、`unknown`、`completed`。`executeRequestKey(view, change, ctx)` 仍由路径和规范化请求体组成，只排除待分配的 `command_id`，不按摘要、输入事件或 `contextKey` 换号。
- `invalidateSelection` 只递增序号、清空当前预览与挂起标志，不再清空命令记录和 `executedRequestKey`。`executeDecision` 统一返回 `invalid_change`、`no_preview`、`stale`、`invalid_context`、`completed`、`inflight`、`unknown`、`new`，由 `renderPreview` 和 `onExecute` 共用，覆盖服务端 `stale_preview` 与 `head_conflict` 需重新预览的情况。
- `onExecute` 在首次异步等待前登记 `inflight`，相同请求在途时只发一次，直接调用执行方法同样被拒绝；`unknown`（回包丢失、网络错误、5xx、客户端异常）保留命令号与原请求内容，用户重试时同号重发；成功标记 `completed`，改回原请求重新预览后仍禁用并显示统一提示“本次重算已完成。修改参数并重新预览后可再次执行。”；4xx 明确拒绝删除记录并要求重新预览，不自动执行。
- 响应返回时先按发出时的请求键和命令号登记结果，再按当前上下文和序号决定能否显示。迟到成功不把另一分支或新选区标为完成，迟到失败不清掉新请求的 `inflight` 记录；`finally` 只释放本次发送的锁，异常路径同样释放。
- 服务端未改：仍只按显式 `command_id` 幂等，不按预览摘要合并不同命令，物理模型不变。

### 3.2 覆盖用例

- `p84_lost_reply_restore`：丢包后中间预览 B、清空输入无效、恢复 50 MHz 原样预览并重试，两次执行路径和请求体逐字段相同且命令号相同；预览不携带 `command_id`，输入无效或预览失败时不能执行。
- `p84_success_restore`：首次成功后改回并重新预览，按钮保持禁用，标题和提示使用统一完成文本，总执行请求数为 1。
- `p84_inflight_restore`：挂起首次执行，改回原值后重复点击与直接调用执行方法只发 1 次；释放成功后保持禁用；释放网络失败后允许同号重试；请求结束后可发起新请求。
- `p84_execute_exception_releases_lock`：执行异常被捕获并按网络未知处理，锁释放后可再次操作。
- `p84_changed_request`：保留 B 或更换窗口来源、选区、父提交后，仅用户真正执行时分配新号；数值等值输入和对象键顺序不改变请求身份。
- `p84_late_response`：A 在途时切换分支或选区并释放旧响应，新视图的预览、报告和执行状态不被覆盖；回到原请求可识别已完成或待确认；`stale_preview` 与 `head_conflict` 要求重新预览并禁止自动执行。

## 4. C，从页面核对到持久化结果

### 4.1 真实 API 与独立 SQLite

- 新增 `tests/test_lab_recompute_api.py::test_p84_readout_restore_retry`。复用 `_build_engineering_store` 建 6 槽实验，选择 `hd`、槽区间 `[4, 6)`、`bandwidth_hz=50000000`，断言 `execution == "local"`。
- 50、51、50 MHz 预览只读，摘要相同、不同、相同；首次执行 `duplicate == false`，原样重新预览后用同号重试 `duplicate == true`，关闭并重开 SQLite 后再试仍为 `duplicate == true`，三次报告 ID 与完整报告内容相同，实验集合不变，父提交、版本、lineage 与原始结果数量不变。
- 同号不同参数返回 409 `command_conflict`，不新增写入；不同命令号独立写入并自身重试返回 `duplicate == true`，证明不会误合并。
- 计划 C 指定四文件回归 `tests/test_lab_recompute_api.py`、`tests/test_lab_feedback_recompute.py`、`tests/test_lab_recompute_plan.py`、`tests/test_lab_p83_four_way_feedback.py`：80 passed，用时 270.40 s。

### 4.2 真实浏览器探针

- 在 `tests/lab_recompute_probe.mjs` 保留原 `p83-retry` 与 120 槽 `full_recompute` 断言，新增独立 `p84` 场景。fetch 包装只记录页面自然发出的真实请求和响应副本，仅在向页面交付结果时模拟丢包或挂起，未改写命令号、请求体或成功结果，场景结束恢复原始 `fetch`。
- 浏览器实测（隔离目录、独立 SQLite、空闲端口，38/38 通过）：
  - 读出 A1 `p84-a1`：50、51、50 MHz 预览摘要第 1 与第 3 次相同、第 2 次不同，执行方式均为 `local`，预览无命令号；首次丢包后同号同请求重试，命令号均为 `ui-recompute-mxzu3tdg-b6g1-1`，回执 `duplicate` 依次 `false`、`true`，报告均为 `8f72676d391e45b80b52c4116dcdfe63`，无派生实验，执行前后实验数 7 与 7，报告集合从空到该 1 份，父核心字段不变。
  - 读出 A2 `p84-a2`：首次成功后改回并重新预览，执行请求只有 1 次，命令号 `ui-recompute-mxzu49ib-8ouy-1`，回执 `duplicate=false`，报告 `fba6057bb1955af459b8754215a60525`，按钮保持禁用，标题与提示均为统一完成文本，实验数 8 与 8，父核心字段不变。
  - 读出 A3 `p84-a3`：首个执行挂起时改回原值，按钮处于“相同请求正在执行，请等待响应”且禁用，页面只发出 1 次执行请求，命令号 `ui-recompute-mxzu5bp6-ed4w-1`，释放成功后回执 `duplicate=false`，报告 `3dd25679aa93d73b5ec730711aa6e512`，保持禁用，实验数 9 与 9，父核心字段不变。
  - 双链接收改窗 `p84-dual`：复用 `buildDualChainDoc(6)`，`hd2`、选区 `[2, 4)`、`shared` 窗起点 10、11、10 ns，终点固定 30 ns，执行方式 `feedback_resim`；丢包后同号同请求重试，命令号均为 `ui-recompute-mxzu5r59-rtut-1`，回执 `duplicate` 依次 `false`、`true`，报告均为 `da45c7592145fb4b2616f3528719f7ca`，派生实验均为 `p84-dual~r~ui-recompute-mxzu5r59-rtut-1`，首次提交后与重试后相对初始状态都只新增 1 个派生实验和 1 份报告，父核心字段不变。
  - 重开隔离 SQLite 库 `p84-reopen`：实验 ID 集合一致，4 个实验的提交、版本、分支、检查点、元数据、原始结果与报告 ID 集合均与关闭前一致。
  - 页面无脚本异常、无控制台错误、无外部请求；原生键盘选择回退计数为 0。
- 探针环境说明：本次在长程运行中发现，无头 Edge 的 CDP 标签在运行后期会处于后台隐藏状态，Chromium 会延迟后台标签的网络请求，表现为预览请求在 CDP 网络层已发出但服务端未收到、定时器被节流。探针在每次 P8.4 场景创建和包装 `fetch` 前调用 `Page.bringToFront` 并确认 `document.visibilityState == "visible"`，证据 JSON 的 `p84.visibility` 记录 8 次检查均为 `true`。该调整只影响浏览器探针的页面前台状态，不改变产品代码、请求内容或断言；此前仅裁剪到部分步骤的临时运行全部通过，完整运行在加入前台保持后通过。

## 5. D，回归、静态检查与长程闭环

### 5.1 分批 Python 回归

- 先收集得到 2615 个测试、202 个测试文件，收集本身不计为通过；按 `docs/agents/batched-pytest.md` 以每批约 420 条用独立进程串行运行 7 批，结果：

| 批次 | 通过 | 跳过 | 跳过原因 | 用时 |
|---|---:|---:|---|---:|
| 1 | 404 | 1 | `test_b3_bosonic_homodyne_exact.py`：`FockState.gkp0` 不可用，GKP 交叉检查延后 | 179.5 s |
| 2 | 409 | 3 | `test_backend.py`：jax 已安装时的错误路径、numpy 特定原地语义与比较 | 70.2 s |
| 3 | 411 | 0 | 无 | 67.5 s |
| 4 | 398 | 0 | 无 | 180.7 s |
| 5 | 413 | 0 | 无，包含 P8.3 四路闭环与 P8.4 API 回归 | 403.0 s |
| 6 | 415 | 0 | 无 | 45.1 s |
| 7 | 153 | 8 | `test_walrus.py` 缺少 `thewalrus` 模块 | 208.8 s |

- 合计 2603 passed、12 skipped、0 failed，与 2615 个已收集用例一致。P8.2 五项反例、P8.3 四路反馈、故障恢复、重算与导出均在相邻批次中复跑通过。

### 5.2 静态检查与全量 Node

- `node --test tests/*.test.mjs`：301 tests，301 pass，0 fail，0 skipped。
- `uv run --no-sync ruff check .`：`All checks passed!`。
- `uv run --no-sync mypy cvsim/`：`Success: no issues found in 129 source files`。
- `git diff --check`：退出码 0，无空白错误。

### 5.3 隔离浏览器探针

- 重算探针 `.probe-p84-recompute-final2-154252`（端口 51371、CDP 端口 9571）：38/38 检查通过，页面异常、控制台错误和外部请求均为空，报告复制为 [cvsim-p8-4-recompute-probe.json](./cvsim-p8-4-recompute-probe.json)。
- 信号图探针 `.probe-p84-signal-155401`（端口 51372、CDP 端口 9572）：43/43 检查通过，页面异常、控制台错误和外部请求均为空，覆盖双链同名窗真实改窗与重开、驱动器和占用冲突、撤销重做、保存重开、时间线导出与信号图重算，报告复制为 [cvsim-p8-4-signal-probe.json](./cvsim-p8-4-signal-probe.json)。
- 两套探针串行运行，各自使用独立临时根目录、SQLite 实验库、本地目录、报告目录与空闲端口，未使用默认报告路径，未触碰用户服务。

### 5.4 四路闭环长程实验

- 入口 `benchmarks/benchmark_tdm_p8.py --p83-four-way-closed-loop`。正式配置为 x/p 各 257 槽、槽 129 暂停并关库重开、增益 2、驱动延迟 50 ns、种子 0、重复编号 0，合成参数仅用于软件验证；为满足 257 槽内存约束，入口使用 512 MB 预算并设 `observe=[]`，记录在 JSON 的 `budget_bytes` 与 `observe` 字段中，不替代短例的逐事件独立严格对照。
- 本次结果保存在 [cvsim-p8-4-long-closed-loop.json](./cvsim-p8-4-long-closed-loop.json)：x 与 p 各 257 槽，实际控制 `window_control_scheduled=510`、`window_control_applied=508`，x 与 p 各为调度 255、生效 254，每设置控制记录总数 509，与 [P8.3 长程结果](./cvsim-p8-3-long-closed-loop.json) 的 510 次调度、508 次生效一致。
- 连续运行与暂停恢复运行的 `content_sha256` 均为 `1e11b5b19e031d5ad1ed3a65c7e0a0cc61d553e2bd53b8a9eb9ba451fa6b0f23`，与 P8.3 一致；`content_matches`、`records_match`、`controls_match`、`windows_match`、`tail_controls_match` 均为 `true`，`per_setting_equal` 中 x、p 的交付、控制、尾部待处理与尾部控制均为 `true`。
- 恢复检查：`recovery_differences` 中 `decoded_matches_paused`、`loaded_matches_paused`、`resumed_matches_paused` 均为 `true`，加载阶段 `loaded_phase` 为 `paused`，恢复推进 `resumed_phase` 为 `acquisition`。
- 尾部在途控制解释：每个设置在末尾有 8 个待处理窗口和 1 条在途控制；该控制在发令槽 256 由来源槽 254 的 `HD_A/full` 生成，目标槽 257、绑定 `b_phase`，因控制按整槽保持并在下一槽生效，结束时仍处于在途状态，连续与恢复运行的尾部待处理与在途控制完全相等，值分别为 x 0.25390624999999667、p 0.17480468749999445。
- 资源与耗时：总墙钟 131.81 s，连续运行 65.30 s，恢复运行 65.26 s（前缀推进 11.41 s、恢复加载 0.892 s、恢复后继续 51.42 s）；单槽耗时中位数约 0.122 s，p95 约 0.189 s，最大约 0.416 s；峰值工作集约 193,167,360 bytes，较运行前 69,603,328 bytes 增长，峰值 pagefile 约 215,879,680 bytes，测量方式为进程内高水位。检查点 bundle 3,660,655 bytes，序列化 3,799,948 bytes，编码 0.228 s、解码 0.659 s、提交 0.476 s；检查点期间数据库文件增量 3,679,160 bytes（1 次提交、776 个状态数组、状态数据 553,152 bytes），总数据库文件增量 17,323,664 bytes（2 次提交、2320 个状态数组、状态数据 1,124,736 bytes）。
- 长程只验证连续与暂停恢复的一致性和实际闭环控制；6 槽独立物理严格对照在 `tests/test_lab_p83_four_way_feedback.py` 中由 `strict_four_way_trace` 覆盖并通过（批次 5 与计划 C 四文件定向回归均包含）。

## 6. 失败复测命令

```powershell
# 面板定向与全量 Node
node --test --test-name-pattern="p84_|p83_" tests/analysis_state.test.mjs
node --test tests/analysis_state.test.mjs
$testFiles = (Get-ChildItem tests -Filter '*.test.mjs' -File).FullName
node --test @testFiles

# 真实 API 与计划 C 四文件
uv run --no-sync python -m pytest -q tests/test_lab_recompute_api.py::test_p84_readout_restore_retry
uv run --no-sync python -m pytest -q tests/test_lab_recompute_api.py tests/test_lab_feedback_recompute.py tests/test_lab_recompute_plan.py tests/test_lab_p83_four_way_feedback.py

# 隔离探针（各自使用独立目录、数据库与空闲端口）
PROBE_PORT=51371 PROBE_CDP_PORT=9571 PROBE_REPORT_DIR=<绝对路径> CVSIM_LOCAL_DIR=<绝对路径> CVSIM_EXPERIMENT_DB=<绝对路径> node tests/lab_recompute_probe.mjs
PROBE_PORT=51372 PROBE_CDP_PORT=9572 PROBE_REPORT_DIR=<绝对路径> CVSIM_LOCAL_DIR=<绝对路径> CVSIM_EXPERIMENT_DB=<绝对路径> node tests/lab_signal_probe.mjs

# 静态检查与四路长程
uv run --no-sync ruff check .
uv run --no-sync mypy cvsim/
git diff --check
$env:PYTHONPATH = "."
uv run --no-sync python benchmarks/benchmark_tdm_p8.py --p83-four-way-closed-loop --out docs/architecture/cvsim-p8-4-long-closed-loop.json
```

## 7. 能力边界、未运行项与回滚点

- 本轮未提交、未推送，当前分支没有新的远程 CI；远程 CI 仍只有 2026-10-08 旧 master 失败记录。P9 未制定、未启动。
- 能力边界：同号重试只覆盖当前页面生命周期；刷新页面后沿用现有服务端同号重试能力，不承诺跨页面自动找回命令。四路长程使用合成参数、整槽控制、512 MB 预算与 `observe=[]`，逐事件独立严格对照在 6 槽短例完成。显式信号图没有真空源类型，四路夹具用零功率暗源驱动未使用分束器输入；短序列的过程断言只覆盖绑定、随机流复现和相位映射，不宣称统计独立性。
- 探针环境注意：无头 Edge 的 CDP 标签可能处于后台隐藏状态，P8.4 场景通过 `Page.bringToFront` 保持前台可见并在证据中记录；若 CI 浏览器对 `Page.bringToFront` 行为不同，应先核对该可见性记录。截图因仓库忽略规则仅存于当前工作区，关键结论可从入库 JSON 与本文复查。
- 回滚点：仓库仍停在 `fix/cvsim-p8-review` 的 `18b9815` 未提交工作区，不用 `git reset --hard` 或整文件 `git checkout` 回滚。仅撤回本轮可定向反向修改：`analysis_panel.js` 的 P8.4 命令生命周期改动、`tests/analysis_state.test.mjs` 新增 P8.4 用例、`tests/test_lab_recompute_api.py` 新增 `test_p84_readout_restore_retry`、`tests/lab_recompute_probe.mjs` 新增 P8.4 场景与探针前台可见性、选择稳定等待调整；证据 JSON、基线与本地截图可单独删除。本轮未改 SQLite 表结构，未改服务端幂等规则与物理模型。

## 8. 结论

A 至 C 的反例与修复、真实 API 和独立 SQLite 核对、D 的分批回归、静态检查、两套隔离浏览器探针与四路闭环长程均通过，没有未解决失败，证据可复查。**P8 本地收尾通过**。本轮停在 P8，不制定或启动 P9；当前分支未触发远程 CI，**远程 CI 待验证**。
