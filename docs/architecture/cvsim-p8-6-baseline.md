# CVSim P8.6 修复与验收基线记录

> 2026-12-24 实施，2026-12-25 续验。分支 `fix/cvsim-p8-review`，HEAD `18b98152c106a17de506e463569b819fc4c386c1`。本轮验证包含未提交的工作区改动。未提交、推送或合并，未启动 P9。

## 1. 开工现场、范围与证据

12 月 24 日开工时，P8.4 和 P8.5 已有 5 个文件未提交，新增 4277 行，删除 104 行。12 月 25 日恢复任务时仍是这 5 个文件，累计新增 7598 行，删除 163 行。另有 P8.4 至 P8.6 的计划、提示词和基线草稿，P8.4 和 P8.5 的两份长程报告和四份探针报告。续验时暂存区为空，保留全部旧证据。

只在合成夹具和临时 SQLite 库中运行。前端变更覆盖结果切换、来源、列表、导出和打开派生实验。服务端接口、命令幂等、数据结构和物理模型保持原样。下列报告的原始文件均来自本次独立运行。

- [重算探针](./cvsim-p8-6-recompute-probe.json) 由 `cvsim-p7-recompute-probe.json` 原样另存。查阅 `checks`、`p86.d1` 至 `p86.d5`、`p86.reopen` 及 `console`。
- [信号图探针](./cvsim-p8-6-signal-probe.json) 由 `cvsim-p8-signal-probe.json` 原样另存。
- [四路长程闭环](./cvsim-p8-6-long-closed-loop.json) 与 [P8.5 长程结果](./cvsim-p8-5-long-closed-loop.json) 对照。

## 2. A，先固定反例与修复前失败记录

在 `tests/analysis_state.test.mjs` 复用 `p83PanelHarness`、`p84Deferred`、`p84SetBandwidth`、`p84DigestService`、`p85Responder`、`p85Receipt`、`p85Report`、`p85Exports`，新增 P8.6 辅助（选项值、来源节点、受保护点击、离线与历史响应）和五个用例：`p86_delayed_report_list`、`p86_failed_after_success`、`p86_offline_after_execute`、`p86_history_after_execute`、`p86_late_result_sources`。测试只通过输入事件、按钮和面板公开方法驱动，没有直接改写内部视图。

修复前执行：

```powershell
node --test --test-name-pattern="p86_" tests/analysis_state.test.mjs
```

结果 5 tests、0 passed、5 failed。每条首次失败的断言、预期值与实测值：

| 反例 | 修复前首次失败断言 | 预期 | 实测 | 当时页面请求数 |
|---|---|---|---|---|
| A1 `p86_delayed_report_list` | B 成功后挂起列表 GET，下拉框应选择 B | `report-B-22222222` | `report-A-11111111` | A、B 各 1 次预览与执行；B 执行已成功并读取报告，B 后的列表 GET 挂起 |
| A2 `p86_failed_after_success` | 挂起的 B 开始执行后旧 A 显示应清空 | `null` | `report-A-pending_success` 报告对象 | A、B 各 1 次预览与执行（B 在途） |
| A3 `p86_offline_after_execute` | 离线分析读取期间旧 A 报告应清空 | `null` | `report-A-33333333` 报告对象 | 1 次预览、1 次执行、1 次离线分析 POST（在途） |
| A4 `p86_history_after_execute` | 打开历史 H 后旧 A 回执应清空 | `null` | A 的已完成命令回执 | 1 次预览、1 次执行、1 次历史 GET（成功） |
| A5 `p86_late_result_sources` | 历史读取挂起时旧 A 报告应清空 | `null` | `report-A-late1` 报告对象 | 1 次预览、1 次执行、1 次历史 GET（挂起） |

同期修复前对照组 `node --test --test-name-pattern="p85_|p84_|p83_" tests/analysis_state.test.mjs` 的 17 条既有断言全部通过（`p83_*` 5 条、`p84_*` 6 条、`p85_*` 6 条），未修改生产行为制造失败。

修复后执行：

```powershell
node --test --test-name-pattern="p86_" tests/analysis_state.test.mjs
node --test tests/analysis_state.test.mjs
```

结果 5/5 通过；完整 `analysis_state.test.mjs` 为 40/40 通过（P8.5 为 35，新增 5 条 P8.6 用例）。全量 Node 测试为 312/312 通过（P8.5 为 307，新增 5 条）。

## 3. B、C，结果切换、来源与操作保护

- `cvsim/lab/static/analysis_state.js` 新增 `replaceDisplayedResult(view, result)`：`result=null` 时在同一次更新中清空 `report`、`selectedReportId`、`comparison`、`execution`、`executedRequestKey`、`childBranch`、`childExperiment`、`originalOnly`、`branchComparison`、`branchComparePending` 和来源字段；有值时按 `source` 明确为 `recompute`、`offline` 或 `history`，同步设置全部关联字段。`applyCompletedReceipt` 与离线分析成功路径共用它。视图新增 `resultSource`、`resultPrevious`、`resultEpoch`，`createAnalysisView`、`syncAnalysisContext` 和探测器切换同步处理。
- 执行清空时机：`beginExecute` 在预检通过、请求已生成并登记 `inflight` 后，首次异步等待前清空旧显示；`acceptExecuteResponse` 与 `onExecute` 先按发送时命令号与请求键判定结果，再决定是否显示。未知结果保留原命令号、路径和请求体，仅释放本次发送锁；明确拒绝删除本次记录并要求重新预览。重复点击、无有效预览和已完成请求被拦截时不清掉正在查看的合法结果。
- 仅预览或修改参数：`beginPreview` / `acceptPreviewResponse` / `invalidateSelection` 保留已显示的已完成重算结果，标记 `resultPrevious=true`，结果区独立显示“上次已完成的结果”和报告 ID；导出与入口仍属于该结果，预览区显示新预览；命中已完成记录时由 `applyCompletedReceipt` 立即切换并清除“上次”标记。
- `onExecute` 接受成功或拒绝回执后先更新视图并 `renderSelection()`，再发起 `loadReports()`；列表刷新只更新 `reportList` 和下拉选项，内部捕获异常与 503，不改写执行结论、不触发重试、不占用发送锁。新增“刷新报告列表”按钮 `#analysis-reload-reports-btn` 作为页面重载入口。
- `renderReportOptions` 按完整 ID 为当前重算或历史报告补临时选项，正常列表返回后按 `report_id` 去重；离线报告永不加入已保存列表；离线结果时下拉框保持空值。新增结果区节点 `#analysis-result-source`（`dataset.source/reportId/previous/hasResult`），来源文字与下载会覆盖的 `notice` 分离。
- 离线分析：`beginRequest` 经校验后清空旧显示并进入读取状态；`acceptAnalysisResponse` 直接取 `result.body` 作为 L，验证非空 `report_id`，设置来源 `offline`、`selectedReportId=null`、不继承旧对比和派生入口，导出 JSON 的 `report_id` 为 L；失败保留“离线分析失败”与错误，不保留可误导出的旧报告。
- 历史报告：`onOpenReport` 读取前固定 ID、实验、分支和上下文，递增结果序号并清空旧显示；成功时校验外层 `report_id` 与报告自身 `report_id` 一致，兼容缺失内部 ID 的旧报告与 `kind`/`needs_recompute`/`compatibility` 旧标记；外层与报告 ID 矛盾、404、空正文或缺少报告均提示“重新打开报告失败”并清空无效选择。成功只显示 H 和 H 自带的对比，不继承旧实验入口。
- 交错响应：`resultEpoch` 作为跨来源共同序号，在离线分析、历史读取、预览、执行、恢复已完成结果、探测器切换和上下文切换时递增；各令牌同时校验 `seq`、`contextKey` 与 `resultEpoch`。列表刷新只更新选项；过期响应只增加 `staleIgnored`，不修改新提示、选项、表格或等待状态。迟到的执行回执仍按发送时身份登记到 `executeRecords`，重回同一已完成请求仅预览即可恢复。
- 操作保护：结果不可用时 JSON/CSV/查看原记录按钮禁用且处理函数直接返回，打开子目标按钮隐藏并禁用且无回调；修复了 `viewOriginalAction` 与回调参数同名导致的递归问题。合法的独立分支对比 JSON 导出（仅无报告时）和公开时间线导出保持可用；无报告但合法重算目标（策略子分支/冻结参数）仍提示“尚无分析报告可导出”。

## 4. D，真实浏览器、API 与独立 SQLite

重算探针在无头 Edge 159.0.4402.78 中运行，视口 1440 × 1000。服务端口 61184，调试端口 61185。最终版退出码 0，51/51 项通过。原生选择回退、页面异常、控制台错误和外部请求均为 0。旧例保留 120 槽对照，槽 4 暂停，重启后运行完成。选取槽 2 至 5 时因 `no_compatible_history` 执行 `full_recompute`，从槽 0 重算，实际复用 0 槽。

### 五组可复核结果

下表按 `p86.*.requests` 计数。执行列依次为页面尝试次数和实际发往服务端的次数，列表列也采用相同顺序。单份读取只计页面请求，不含探针为核对数据库而发起的读取。报告及派生实验按每组独立父实验计算。

| 场景 | 预览 | 执行 | 离线 | 列表 | 单份读取 | 新报告 | 新派生实验 |
|---|---:|---:|---:|---:|---:|---:|---:|
| D1 列表挂起 | 2 | 2/2 | 0 | 2/2 | 0 | 2 | 0 |
| D2 空正文 | 2 | 3/3 | 0 | 2/2 | 0 | 2 | 0 |
| D2 模拟冲突 | 3 | 3/2 | 0 | 2/2 | 0 | 2 | 0 |
| D3 离线 | 2 | 1/1 | 1 | 2/2 | 0 | 1 | 1 |
| D4 历史 | 3 | 2/2 | 0 | 3/3 | 1 | 2 | 2 |
| D5 乱序 | 2 | 2/2 | 1 | 4/3 | 1 | 2 | 0 |
| 合计 | 14 | 13/12 | 2 | 15/14 | 2 | 11 | 3 |

以下 ID 展示前八位，完整 ID、路径、请求体、命令号和回执见 JSON 的 `requests` 与 `executes`。

1. **A1 对应 D1**。对 6 槽实验的 `hd` 槽 4、5 依次执行 50、51 MHz。列表挂起时已由 A（`1886fbe5`）切换为 B（`fd05f3ed`）。释放前后，来源均为重算，选中 B，两行表格及对比摘要一致，JSON 都是 B，列表里 B 只出现一次。两份 CSV 的数值碰巧相同，CSV 又不带报告 ID。报告身份由 JSON 和下拉框确认，面板 A1 另以 0.75、0.90 区分导出。
2. **A2 对应 D2**。两组仅预览 B 时都标注 A 为上次结果。执行后遇到故障，报告选择清空，导出和查看原记录禁用，派生入口隐藏。强制派发操作后错误提示未变，下载回调和文件增量都为 0。
   - 第一组服务端已写入 B，仅向页面返回空的 200 正文。手动重试沿用 `ui-recompute-my2cmfwj-skdu-2` 和原请求体，真实回执 `duplicate` 先为 false，再为 true。A 为 `c32fbe95`，两次 B 都是 `de0b7ef8`。
   - 第二组在发送前模拟 409，命令尾号 2 未落库。重复点击与预览均未新增执行，手动执行才使用尾号 3。报告由 A（`eb716400`）增加到 A 和 B（`85736db5`）。实际 API 同号异参冲突另由 `tests/test_lab_recompute_api.py::test_readout_execute_report_idempotent_and_conflicts` 验证。
3. **A3 对应 D3**。双链 `hd2` 槽 2、3 将 `shared` 从 10 至 30 ns 的重算 A（`e56cbfa7`）切到 12 至 30 ns 的离线 L（`b6a6aff5`）。L 两行有效，无缺失，选择为空、无旧对比和派生入口，刷新后仍是 L。重新预览恢复 A 的四行数据、对比和目标 `p86-d3~r~ui-recompute-my2cn1ib-1rl7-1`。
4. **A4 对应 D4**。双链依次重算 10、11 ns 起点，终点 30 ns。历史 A（`452cdbde`）的四行表格、对比、JSON 和 CSV 与首次 A 一致，入口隐藏。再预览恢复 B（`b692d945`），四行表格和导出均属于 B。点击入口后，选择框、状态栏和提示均为 `p86-d4~r~ui-recompute-my2cnfrj-nyzj-2`。
5. **A5 对应 D5**。挂起旧历史读取，完成离线分析 L（`dc423d91`），再释放旧响应。历史响应、模拟列表 503 和重载均未覆盖 L、空选择和提示，重载后 A、B 各一项。槽 4 有一行有效数据，槽 5 保留 `waveform_not_delivered` 缺失原因。下载与实际交付一致。

16 组配对导出共 42 行，逐行核对探测器、设置、重复号、槽、来源提交和数据块、窗口与起止时间、原值、新值、差值和两项有效标记。独立服务关库并重新打开后，全部 27 个实验的 ID 集合不变。6 个 P8.6 父实验的提交、版本、分支、检查点、原始结果和报告集合不变。逐份读取 11 份报告，内容摘要全部相同。3 个派生实验的来源一致，两次离线分析均未落库。

### 本地截图

原名与另存名相同，放在本文件同目录。仓库忽略 `docs/architecture/*.png`，这些文件仅本地可见。

- [D1 列表挂起](./cvsim-p8-6-d1-list-held.png)
- [D2 空正文](./cvsim-p8-6-d2-empty-failure.png) 和 [D2 模拟冲突](./cvsim-p8-6-d2-conflict-failure.png)
- [D3 离线结果](./cvsim-p8-6-d3-offline.png)
- [D4 历史报告](./cvsim-p8-6-d4-history.png)

### 续验中的失败与修复

- 重算探针首次运行在 D1 汇总时中断，前 41 项通过。探针对 CSV 字符串取 `.rows.length`，已改为复用解析后的行。定向复测又发现 D2 将实验清单保存为 `exps_before`，断言读取 `expsBefore`，现已统一。两组 D2 采用不同下载目录，避免误读上组文件。
- 双链夹具的 `integ2` 同时包含 `win_b` 与 `shared`。原检查把重算的所有行都当作 `shared`，并把历史 JSON 的键序变化判成内容变化。定向运行 9/11 通过，D3、D4 失败。逐字段核对后，重算按每槽两窗验证，离线按每槽一窗验证。历史对照沿用 `canonP82` 对对象键排序，数组顺序、字段和值都要相同。
- 复跑 50/51 通过时，D4 全页截图后没有发出第三次预览，仍停留在历史 A。改用回车激活也未发出请求。最终在全页截图后重新前置无头标签页，等待绘制完成并检查点击位置的命中元素，通过真实鼠标事件激活预览。D4 单独复测 5/5，通过 `isTrusted`、三次预览、两次执行和实际目标核对。探针也按夹具实例 ID 核对画布就绪，四节点读出夹具不再等待不存在的第六个节点。
- 定向 D4 曾打开第二个派生实验，但实验选择框仍是 `p86-d4`，与状态栏不同。[P8.5 的原始记录](./cvsim-p8-5-recompute-probe.json) 中 `p85.d4.open_child` 也有该现象。`experiment_panel.js` 的 `selectExperiment` 只更新内部 ID，现复用 `renderExperimentList()` 同步选择框。P8.5 和 P8.6 的两条入口断言都核对选择框、状态栏和切换提示。
- 一次完整复跑中，P8.2 从 `hd1` 切换 `hd2` 触发一次脚本回退，50/51 通过。现先前置无头页并确认选择框可见、已聚焦，再用原生键盘操作。保留零回退要求，最终两项探针均满足。

## 5. E，回归、静态检查与长程闭环

[分批清单与复测结果](./cvsim-p8-6-regression.json) 保存各批文件、耗时、跳过原因、首轮失败节点及被测文件摘要。限制数值库线程数为 1，独立进程串行执行，重新收集到 202 个文件、2616 条测试。按每个测试的最终一次结果计数，共 2604 通过、12 跳过、0 失败。收集数和跳过数与 P8.5 相同。

| 批次 | 收集 | 通过 | 跳过 | 失败 | pytest 用时（秒） | 说明 |
|---|---:|---:|---:|---:|---:|---|
| 1 | 417 | 417 | 0 | 0 | 594.57 | 包含下列 6 个文件的 99 条定向测试 |
| 2 | 412 | 408 | 4 | 0 | 143.71 | GKP 交叉核对 1 条，后端条件 3 条 |
| 3 | 398 | 398 | 0 | 0 | 83.53 | 清理开工备份后，用原 24 个文件整批重跑 |
| 4 | 407 | 407 | 0 | 0 | 121.32 | 无跳过 |
| 5 | 419 | 419 | 0 | 0 | 287.11 | 无跳过 |
| 6 | 411 | 411 | 0 | 0 | 50.49 | 无跳过 |
| 7 | 152 | 144 | 8 | 0 | 181.21 | 未安装可选依赖 `thewalrus` |

第三批首轮退出码 1，87.35 秒，396 通过、2 失败。`test_frontend_leaf_suite.py` 会扫描全仓库，开工备份内的 `tests/analysis_state.test.mjs` 导致发现 22 个前端测试文件，其中 1 个在 CI 路径以外。核对备份并移入回收站后，原两项和整批均通过。未修改测试、CI glob 或预期数量。最终各批退出码均为 0。

第二批跳过来自 `test_b3_bosonic_homodyne_exact.py:108` 的 `FockState.gkp0` 不可用，以及 `test_backend.py:52/71/112` 的无 JAX 错误路径和两项 NumPy 专用语义。第七批跳过见 `test_walrus.py`。非阻断警告包括 Starlette 测试客户端对 httpx 的弃用提示，以及 Bosonic 零差、外差 PDF 中约 10⁻¹⁸ 量级负值截零。

### API、面板与信号图

- 单独执行 `test_analysis_api_read_only_route`、`test_p85_two_executed_readouts`，2/2 通过，6.47 秒。第一批按文件核对 `test_lab_experiment_analysis.py` 7 条、`test_lab_recompute_api.py` 17 条、`test_lab_feedback_recompute.py` 40 条、`test_lab_recompute_plan.py` 21 条、`test_lab_p83_four_way_feedback.py` 3 条、`test_lab_golden.py` 11 条，合计 99/99。
- 面板 40/40，全量 Node 312/312，均退出 0，无跳过。Ruff 退出 0，mypy 检查 129 个文件，退出 0。`git diff --check` 退出 0。Git 对 `analysis_state.test.mjs`、`test_lab_recompute_api.py` 提示下次操作可能转换 LF 为 CRLF。
- 信号图探针在端口 62735、62736 运行，退出码 0，43/43 通过。包含信号链搭建、错误注入与修正、暂停恢复、前馈、时间线、分支与双链导入重开。类型、单位、本振和环路异常是故意设置的输入。页面异常、控制台错误、外部请求及选择回退均为 0。

### 四路长程和独立短例

在新的 PowerShell 会话运行 `--p83-four-way-closed-loop`，退出码 0，墙钟 138.889 秒，峰值工作集 194129920 字节。x、p 各 257 槽，第 129 槽暂停并重启。两组分别调度 255 次、生效 254 次，共调度 510 次、生效 508 次，末尾每组各留一条在途控制。连续与恢复的内容 SHA-256 均为 `1e11b5b19e031d5ad1ed3a65c7e0a0cc61d553e2bd53b8a9eb9ba451fa6b0f23`，与 P8.5 相同。

`content_matches`、`records_match`、`controls_match`、`windows_match`、`tail_controls_match` 均为 true。两组设置的 `deliveries`、`controls`、`tail_pending`、`tail_controls` 对照全部为 true。解码、加载、恢复三项 `*_matches_paused` 均为 true。两种运行的逐设置内容也分别与 P8.5 一致。

6 槽独立物理对照单列核验。第一批通过 `tests/test_lab_p83_four_way_feedback.py::test_p83_four_way_feedback_is_active` 和 `test_p83_four_way_resume_and_recompute`，包含 `strict_four_way_trace`。长程主要验证暂停恢复和内容一致性。

## 6. 复测命令

以下命令在仓库根目录的 PowerShell 中执行。探针和长程文件先写进新的临时目录，以便保留已有报告。分批测试参见[项目分批说明](../agents/batched-pytest.md)。

```powershell
$env:OPENBLAS_NUM_THREADS = '1'
$env:OMP_NUM_THREADS = '1'
$env:MKL_NUM_THREADS = '1'
node --test --test-name-pattern="p86_" tests/analysis_state.test.mjs
node --test tests/analysis_state.test.mjs
$testFiles = (Get-ChildItem tests -Filter '*.test.mjs' -File).FullName
node --test --test-concurrency=1 @testFiles
uv run --no-sync python -m pytest -q tests/test_lab_experiment_analysis.py::test_analysis_api_read_only_route tests/test_lab_recompute_api.py::test_p85_two_executed_readouts
uv run --no-sync python -m pytest -q tests/test_lab_experiment_analysis.py tests/test_lab_recompute_api.py tests/test_lab_feedback_recompute.py tests/test_lab_recompute_plan.py tests/test_lab_p83_four_way_feedback.py tests/test_lab_golden.py
uv run --no-sync ruff check .
uv run --no-sync mypy cvsim/
git diff --check
```

每个探针使用新的 PowerShell 会话，先把 `$kind` 设为 `recompute`，完成并核查该实例退出后再用 `signal`。

```powershell
$kind = 'recompute'
$dir = (New-Item -ItemType Directory -Path ('.probe-p86-' + [guid]::NewGuid().ToString('N'))).FullName
$env:PROBE_REPORT_DIR = (New-Item -ItemType Directory -Path "$dir/reports").FullName
$env:CVSIM_LOCAL_DIR = (New-Item -ItemType Directory -Path "$dir/local").FullName
$env:CVSIM_EXPERIMENT_DB = "$dir/experiments.db"
$p = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$q = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
try {
    $p.Start()
    $q.Start()
    $env:PROBE_PORT = $p.LocalEndpoint.Port
    $env:PROBE_CDP_PORT = $q.LocalEndpoint.Port
} finally {
    $p.Stop()
    $q.Stop()
}
node "tests/lab_${kind}_probe.mjs"
```

另开 PowerShell 复跑四路长程。

```powershell
$env:PYTHONPATH = '.'
$out = (New-Item -ItemType Directory -Path ('.probe-p86-' + [guid]::NewGuid().ToString('N'))).FullName
uv run --no-sync python benchmarks/benchmark_tdm_p8.py --p83-four-way-closed-loop --out "$out/cvsim-p8-6-long-closed-loop.json"
```

## 7. 范围、回滚与环境

- 本轮仅验证无头 Edge、独立数据库与合成实验。离线结果不会持久化，关库重开只核对已保存报告。用户实验库和现有服务保持原样。
- 开工备份 `.probe-p86-backup-20261224-141046` 的五个文件相对 HEAD 恰为新增 4277 行、删除 104 行。四个有 P8.6 差异的文件均通过反向补丁检查。备份和本次临时目录已移入回收站，备份里的 `analysis_state.test.mjs` 为避免测试误收加了 `.bak` 后缀。最终工作区相对 HEAD 累计 6 个已跟踪文件变更，新增 7665 行、删除 166 行，暂存区为空。
- 只撤销 P8.6 时，按以下范围逐块核对。相对开工备份，`analysis_panel.js` 为 +261/-59，`analysis_state.js` 为 +162/-32，`analysis_state.test.mjs` 为 +1487/-0，`lab_recompute_probe.mjs` 为 +1510/-4。`test_lab_recompute_api.py` 与开工备份相同。`experiment_panel.js` 另有一行同步选择框的调用。整文件恢复至 HEAD 会丢失 P8.4、P8.5 的未提交修改。
- Windows 上本次 Edge 启动器退出后，部分无头浏览器进程仍然存活。按本轮唯一配置目录和调试端口核对后通过 CDP 关闭。复跑时也要检查端口及进程。没有更改全局浏览器配置。
- 文档差异按实际代码处理。`tests/README.md` 说明服务继承标准输出，两个被测探针实际都设置 `stdio: "ignore"`。重算探针另建仓库下的 `.probe-p7-*` 临时下载目录。`.trellis/spec/frontend/quality-guidelines.md` 中仅单页、`circuit_v0` 的旧描述与现行 `network.html`、`circuit_v1` 不一致。原基线草稿中提前标为已生成和已清理的项目已按现场更正。

## 8. 结论

**P8.6 本地验收通过**。A 至 E 的本地验证已完成。两项探针零回退且无页面异常、控制台错误和外部请求。未启动 P9。

**远程 CI 待验证**。开工和收尾的三条远程记录相同，均为 2026-10-08 的 master 旧提交，已用 `gh run view --log-failed` 复查。[40ef0f8](https://github.com/JialeZhouxin/cvsim/actions/runs/37767054887) 和 [7bb104a](https://github.com/JialeZhouxin/cvsim/actions/runs/37736654149) 包含 Python 3.10 基准值偏差，[a45a209](https://github.com/JialeZhouxin/cvsim/actions/runs/37739747618) 包含 `gaussian_backend.py` 类型错误。当前工作区未提交，CI 只由 main、master 的推送，目标为这两个分支的 PR，或手动触发。本轮没有对应版本的远程结果。
