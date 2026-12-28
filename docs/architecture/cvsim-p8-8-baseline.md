# CVSim P8.8 覆盖率补齐验收记录

> 生成日期：2026-12-28｜起点提交：`fix/cvsim-p8-review` @ `362436c2842cb15c3a0bbedf2e9bd66a038d4024`｜基线远程运行：[`52266490047`](https://github.com/JialeZhouxin/cvsim/actions/runs/52266490047)

## 1. 结论

在隔离 WSL Ubuntu Linux Python 3.12 开发依赖环境（`uv sync --frozen --python 3.12 --extra dev`，CPython 3.12.3，44 个锁定包，无 JAX / GBS）中，仅通过在 `tests/` 下新增 **79** 个 `*p88*.py` 测试文件（**220** 条新增测试用例），未修改任何生产代码、原测试断言、CI 配置、锁文件或覆盖分母/排除规则：

- **最终干净全量串行分批验收（`round3_final`，7 批一次性全部 `rc=0`，零补跑）**：**`2741 passed, 87 skipped, 0 failed, 0 errors`**（281 文件 / 2827 条收集，耗时 `2028.75s`；跳过数与基线 `87` 完全一致，零新增跳过）。
- **综合覆盖率（语句 + 分支出口）**：从基线 **`82.08%`**（`40421 / 49246`）经首轮 **`90.02%`**（`44333 / 49246`）及复核修订轮 **`90.08%`**（`44363 / 49246`），最终提升至 **`90.20%`**（`44418 / 49246`，未取整 **`90.196158%`**），较基线净增 **`+3997`** 项，较首轮净增 **`+85`** 项，超出 90.00% 门槛（`44322`）**`+96`** 项。`coverage combine --keep`、`coverage json`、`coverage report --precision=2`（均未加 `--fail-under=0`）退出码全部为 **`0`**。
- **Windows 复跑与静态检查**：Windows `.venv`（`uv run --no-sync python -m pytest`）复跑全部 79 个 `*p88*.py` 得 **`220 passed, 1 warning in 56.62s`**（零失败、零跳过）；`uv run --no-sync ruff check .`（0 错）、`uv run --no-sync mypy cvsim/`（129 源文件 0 错）、`git diff --check`（0 错）。

> 注：本地验收采用串行分批独立进程 + `coverage combine --keep` 合并（按 `docs/agents/batched-pytest.md` 控制单进程内存高水位），不等同于远程 GitHub Actions 单进程覆盖率运行；远程 CI 仍需在包含本轮测试的新提交上触发确认。

## 2. 本轮复核修订清单（相对首轮）

1. **`tests/test_lab_p88_iter39_api_cmd_gaps.py`**：完全移除对 `_recompute_source_mapping`、`plan_recompute`、`plan_digest` 的 monkeypatch 与 `SimpleNamespace` 假计划对象；改用 `tests/fixtures/p7/adc_voltage_project.json` 与 `tests/fixtures/p4/feedforward_v1.json` 真实合成实验、真实 `plan_recompute` 预览与 `plan_digest` 摘要，通过 `CommandService.submit_command` 覆盖正常 `readout` 执行、非法 `change`、缺失摘要、`stale_preview`、`window` 缺失 `windows`、`head_conflict`、旧摘要冲突以及真实 `delay` 冻结变更 `derived_experiment_unsupported`，并断言拒绝路径不写入新报告/不改提交。所有 `TestClient`、`ExperimentStore` 与默认服务均及时关闭/重置。
2. **`tests/test_p88_iter49_finish90_gaps.py`**：完全移除对 `store.get_branch` 和 `store.get_report` 的 monkeypatch 与伪造报告；仅注入临时 SQLite `ExperimentStore`，写入真实工程实验并通过真实 `plan_recompute` + `CommandService.submit_command` 生成非空重算报告，校验缺失报告（`404`/`unknown_report`）、JSON 导出（schema/校验和/来源/非空行与配对比较）、CSV 导出（表头 `original`/`original_valid`、行数与槽位同 JSON 一致）及无效格式（`422`/`invalid_request`）。及时关闭 `TestClient`、`ExperimentStore` 与默认服务。
3. **`tests/test_p88_iter50_over90_gaps.py`**：删除遍历与条件 `pytest.skip`，直接读取 `tests/fixtures/p7/adc_voltage_project.json` 并调用 `prepare_engineering_run(doc["project"], settings, None, None, doc["engineering"])`（缺失即失败）；及时关闭 `TestClient` 与 `ExperimentStore`。
4. **`tests/test_p88_iter53_margin_gaps.py`**：删除 `if False ... else ...` 死分支；及时关闭 `ExperimentStore`。
5. **新增 7 个无 mock 真实工程与实验重算测试文件（+20 条用例）**：
   - `tests/test_lab_p88_round2_recompute_paths.py`（`build_readout_overrides` / `_build_clock_patch` / `validate_feedback_readout_overrides` / `_validate_variant_readout_channel`）
   - `tests/test_lab_p88_round2_delay_and_windows.py`（`_normalize_delay_change` / `_normalize_change` / `_windows_from_change` / `_validate_window_ranges` / `_normalize_report_windows`）
   - `tests/test_lab_p88_round2_eng_local_errors.py`（`resolve_window_change_bindings` / `retain_lab_checkpoints` / `build_feedback_run_variant`）
   - `tests/test_lab_p88_round2_recompute_helpers.py`（`_recovery_values_match` / `_recovery_rows_match` / `_json_safe` / `_phase_record` / `_first_phase_difference` / `_control_issue_slot` / `_collect_control_instructions`）
   - `tests/test_lab_p88_round2_eng_state_io.py`（`deserialize_lab_state` 往返与版本/完整性/指纹校验、`estimate_lab_state_memory`）
   - `tests/test_lab_p88_round3_eng_and_recompute.py`（`engineering_project_v1` 整包准备、`CommandService` 后台 `run` worker 跑完工程实验、`plan_recompute(policy)` 边界、`recompute_readout` 全 6 类失配原因）
   - `tests/test_lab_p88_round3_eng_misc_gaps.py`（`engineering_run._json_safe` / `_unit_for_chain` / `NetworkRunError` + 工程 `BudgetError`、`_grid_changed`、工程双分支 `/compare`）

## 3. 环境、参数与前后多轮对比

- **隔离环境**：WSL Ubuntu `~/cvsim-p88/src`（`git archive HEAD` + 79 个 `tests/*p88*.py`），`uv sync --frozen --python 3.12 --extra dev`，单线程 BLAS 环境变量（`OMP_NUM_THREADS=1` 等），`PATH` 前置 `~/.local/bin`（含 `node` 与 `uv`），每轮独立全新 `COVERAGE_FILE`。

| 指标 | 基线 CI `52266490047` | 首轮 (`final`) | 修订中间轮 (`round2_final`) | 最终干净全量 (`round3_final`) | 较基线变化 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 新增 `*p88*.py` / 用例 | 0 / 0 | 72 / 200 | 77 / 215 | **79 / 220** | +79 / +220 |
| 语句已覆盖 / 总数 | 29607 / 34424 | 31790 / 34424 | 31805 / 34424 | **31837 / 34424** | +2230 |
| 未覆盖语句 | 4817 | 2634 | 2619 | **2587** | -2230 |
| 语句覆盖率 | 86.01% | 92.35% | 92.39% | **92.48%** | +6.47% |
| 分支已覆盖 / 总数 | 10814 / 14822 | 12543 / 14822 | 12558 / 14822 | **12581 / 14822** | +1767 |
| 未覆盖分支 | 4008 | 2279 | 2264 | **2241** | -1767 |
| 部分覆盖分支 (`BrPart`) | 3256 | 2043 | 2026 | **2011** | -1245 |
| 分支覆盖率 | 72.96% | 84.62% | 84.73% | **84.88%** | +11.92% |
| 排除行 (`excluded_lines`) | 39 | 39 | 39 | **39** | 0 |
| 综合分子 / 分母 | 40421 / 49246 | 44333 / 49246 | 44363 / 49246 | **44418 / 49246** | **+3997** |
| **综合覆盖率（精确）** | **82.08%** (`82.0798%`) | **90.02%** (`90.0236%`) | **90.08%** (`90.0845%`) | **90.20%** (`90.196158%`) | **+8.12%** |
| 相对 90.00% (`44322`) 余量 | -3901 | +11 | +41 | **+96** | +3997 |
| 全量测试结果 | `2521 passed, 87 skipped` | `2721 passed, 87 skipped` | 注¹ | **`2741 passed, 87 skipped, 0 failed`** | +220 passed / 0 skip 增量 |

> 注¹：`round2_final` 首次运行时 `batch 5` 因未将 `~/.local/bin` 加入 `PATH` 导致 `tests/test_lab_ui.py` 7 条缺 `node` 失败，补跑 `tests/test_lab_ui.py`（`36 passed`）后与 `batch 6/7` 合并得 `90.0845%`；该轮仅作中间定位，最终验收结果以一次性 7 批全部 `rc=0` 的 `round3_final` 为准。

## 4. 最终验收（`round3_final`）7 批明细与可复现分批方式

完整逐批文件清单见 [cvsim-p8-8-round3-batches.json](./cvsim-p8-8-round3-batches.json)。按[分批说明](../agents/batched-pytest.md)先用 `pytest tests/ --collect-only -q` 统计各文件用例数，按 `tests/test_*.py` 字典序分批，每批上限 420 条。串行独立进程运行 `coverage run --branch --source=cvsim -p -m pytest -q --tb=short <本批文件>`，全部结束后执行 `coverage combine --keep`、`coverage json`、`coverage report --precision=2`。

| 批次 | 文件数 | 收集 | 结果 | 耗时 | 退出码 |
| --- | ---: | ---: | --- | ---: | ---: |
| batch 1/7 | 24 | 405 | `354 passed, 51 skipped, 5 warnings` | 112.26s | 0 |
| batch 2/7 | 32 | 419 | `392 passed, 27 skipped, 1 warning` | 105.63s | 0 |
| batch 3/7 | 32 | 413 | `413 passed` | 73.51s | 0 |
| batch 4/7 | 25 | 398 | `398 passed, 1 warning` | 545.98s | 0 |
| batch 5/7 | 62 | 415 | `415 passed, 1 skipped, 1 warning` | 743.23s | 0 |
| batch 6/7 | 42 | 413 | `413 passed, 1 warning` | 119.85s | 0 |
| batch 7/7 | 64 | 364 | `356 passed, 8 skipped, 1 warning` | 328.29s | 0 |
| **合计** | **281** | **2827** | **`2741 passed, 87 skipped, 0 failed, 0 errors`** | **2028.75s** | **0** |

复核时将 7 批清单与仓库中的 281 个 Python 测试文件逐一比对，没有重复或遗漏。第 5 批包含 [test_optim.py](../../tests/test_optim.py#L30)，在缺少 JAX 的环境中，`pytest.importorskip("jax")` 会在收集阶段跳过整个模块。该次跳过计入 87 项跳过，未计入 2827 条已收集用例，因此通过与跳过合计为 2828。

## 5. 核心模块最终覆盖情况（`round3_final`）

| 模块 | 覆盖 / 总项 | 综合覆盖率 | 语句 | 分支 |
| --- | ---: | ---: | ---: | ---: |
| `cvsim/lab/experiment_recompute.py` | 3197 / 3778 | 84.62% | 2239 / 2554 | 958 / 1224 |
| `cvsim/lab/engineering_run.py` | 1830 / 2057 | 88.96% | 1325 / 1437 | 505 / 620 |
| `cvsim/lab/engineering_local.py` | 1272 / 1442 | 88.21% | 847 / 932 | 425 / 510 |
| `cvsim/lab/experiment_commands.py` | 1051 / 1230 | 85.45% | 796 / 906 | 255 / 324 |
| `cvsim/lab/experiment_api.py` | 787 / 918 | 85.73% | 604 / 686 | 183 / 232 |
| `cvsim/lab/experiment_store.py` | 1252 / 1394 | 89.81% | 939 / 1014 | 313 / 380 |
| `cvsim/lab/experiment_export.py` | 674 / 747 | 90.23% | 507 / 541 | 167 / 206 |
| `cvsim/lab/experiment_analysis.py` | 577 / 651 | 88.63% | 415 / 459 | 162 / 192 |
| `cvsim/tdm/project_io.py` | 1304 / 1419 | 91.90% | 891 / 945 | 413 / 474 |
| `cvsim/tdm/reference_field.py` | 1513 / 1681 | 90.01% | 1033 / 1115 | 480 / 566 |
| `cvsim/tdm/signal_graph.py` | 1255 / 1372 | 91.47% | 794 / 852 | 461 / 520 |
| `cvsim/tdm/checkpoint.py` | 834 / 934 | 89.29% | 584 / 648 | 250 / 286 |
| `cvsim/tdm/incremental.py` | 946 / 1093 | 86.55% | 708 / 783 | 238 / 310 |
| `cvsim/optim.py` | 0 / 113 | 0.00% | 0 / 91 | 0 / 22 |

> 注：`cvsim/lab/experiment_commands.py` 较首轮（`1058 / 1230`）小幅回落 7 项，系移除 `iter39` 人为构造假组合后还原的真实覆盖；同时通过 `round3` 后台 `run` worker 路径新增了真实工程事件循环覆盖。

## 6. 发现的生产缺陷与待确认语义（均未修改生产代码）

### 缺陷 1（已独立复现）：`cvsim/tdm/reference_field.py` L2351–2361 `mix_reference_with_signal(..., polarity=-1)` 索引偏移错误
- **现象与最小复现**：在 `xxpp` 布局（总模式数 `m + 1`）中误用 `m + ix`、`m + ilo` 作为 `p` 块偏移（正确应为 `(m + 1) + ix`、`(m + 1) + ilo`）。当 `m=1, signal_mode_index=0, ilo=1` 时，`rbar[1]`（`x_lo`）被双重取反恢复为正，`rbar[3]`（`p_lo`）未被取反。
  - 调用：`mix_reference_with_signal(field, GaussianState.coherent(0.2+0.1j), window_s=1e-9, T=0.5, polarity=-1)`。
  - 实测：`minus.state.rbar = [-0.19729348, 0.20270652, -0.09930891, 1.0069109e-1]`，对比 `plus.state.rbar = [0.19729348, 0.20270652, 0.09930891, 0.10069109]`。
- **处理**：保留 `polarity=+1` 与非法 `polarity=0` 断言，未将错误结果写成预期，不修改生产代码。

### 缺陷 2（已独立复现）：`cvsim/lab/fock_backend.py` L53–58 `_fock_mean_photon` 未捕获 3 模 `FockDensity` 的 `ValueError`
- **现象与最小复现**：`_fock_mean_photon` 注释写明 `m>2` 时回退到 `_fock_mode_probs`，但仅 `except IndexError:`。对 3 模 `FockDensity`（`cutoff=3, nmode=3`）调用 `_fock_mean_photon(rho3, 0)` 时，`cvsim/fock/observables.py` L45 `_dens_joint_pn` 执行 `p.reshape(N, N)` 抛出 `ValueError: cannot reshape array of size 27 into shape (3,3)`。
- **处理**：`tests/test_p88_iter48_gold_gaps.py` 保留了 `_fock_mode_probs(rho3, 2)` 的正确断言，未断言错误的异常为正常行为，不修改生产代码。

### 待确认的接口语义：`cvsim/lab/experiment_commands.py` L2120–2124 `_cancel_command` 在 `completed` 阶段被拒绝
- **现象**：`_cancel_command` 对 `session.phase in ("completed", "settled")` 设 `reason = "cancelled"` 并调用 `finish_session(session, reason)`；但 `cvsim/lab/experiment_session.py` L889–890 对 `session.phase in ("completed", "cancelled")` 直接抛 `SessionError("session_finished", "会话已结束（completed）")`。因此只有 `"settled"` 阶段可成功取消，`"completed"` 阶段会被 `CommandError("session_finished")` 拒绝。
- **说明**：在仓库正式文档中未查到规定 `completed` 阶段调用 cancel 必须成功的契约，故归为**待确认的接口语义**（而非定性为生产缺陷）；测试按现状记录，不修改生产代码。

### 其他观察
1. `cvsim/lab/engineering_run.py` L3208–3218 `reextract_window_rows`：`_sample_column_array([True, 1], ...)` 经 `numpy` 转为 `int64 [1, 1]`，导致后续 `isinstance(item, bool)` 对混合 bool/int 列表无法触发。
2. `cvsim/tdm/reference_field.py` L1606/1656/1706：`pol = int(resolved.get("polarity") or 1)` 会将显式传入的 `polarity=0` 静默视为 `+1` 而非报 `invalid_value`。

## 7. 未验证项与剩余风险

1. **远程单进程 CI 尚未在新提交上复核**：本轮严格只在本地工作，未提交、未推送、未触发远程 GitHub Actions；远程 CI 单进程运行与 3.10/3.11/3.13 矩阵仍需后续提交验证（当前余量 `+96` 项已较首轮 `+11` 项显著拓宽）。
2. **未覆盖可选依赖模块**：`cvsim/optim.py`（91 stmts + 22 branch = 113 项，0%）依赖可选 `jax`，隔离环境中未安装 `jax` / `gbs`。
3. **本机 Windows 全量未重跑**：Windows 环境仅复跑全部 79 个 `*p88*.py`（`220 passed`）及全仓静态检查；全量 7 批回归在 WSL Linux Python 3.12 隔离环境中完成。
