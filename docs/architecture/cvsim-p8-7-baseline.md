# CVSim P8.7 跨平台修复与验收基线记录

> 2026-12-28 实施。分支 `fix/cvsim-p8-review`，起始提交 `0ea32477d1dc3e52aaaa2912ca572fb1f3ae01c5`。本文记录提交前的本地验收，后续远程验证以对应提交的 GitHub Actions 记录为准。

## 1. 开工现场、环境与失败复现

开工时 `git status --short --branch` 只有三个未跟踪文件：`docs/architecture/cvsim-p8-closeout-probes.json`、`docs/superpowers/plans/2026-12-28-cvsim-p8-7.md`、`docs/superpowers/plans/2026-12-28-cvsim-p8-7-prompt.md`，已跟踪文件无改动。`.probe-p8-linux-compare/`（含 `numpy.whl` 和 `wheel/`）保持原样。既有未跟踪文件与本地实验库未动，现有服务未启停。

`gh run list --limit 3` 开工记录为：运行 `51714162226`（`CI`，`fix/cvsim-p8-review`，`workflow_dispatch`，12m8s，failure，2026-12-25T03:05:06Z）、运行 `51713567500`（同一分支，42s，failure，缺少 `hypothesis` 的旧提交，已在 `0ea3247` 修复）、运行 `37767054887`（master，2026-10-08 旧提交）。远程原始失败日志保存在本轮临时目录核对后清理，关键结论如下：

| 远程任务 | 结果 | 首次失败项 |
|---|---|---|
| Test (Python 3.10) | 4 failed，2511 passed，87 skipped，656.30s | 四项全败：相位精确相等、峰值内存 `0 > 0`、网格误差 `0.0 < 0.0`、Wigner n=9 逐位漂移 |
| Test (Python 3.11) | 2 failed，2513 passed，87 skipped，690.79s | 峰值内存、网格误差 `5.55e-16 < 1.11e-16`；相位与 Wigner 通过 |
| Test (Python 3.12) | 4 failed，2511 passed，87 skipped，434.76s | 四项全败；网格误差 `0.0 < 0.0` |
| Test (Python 3.13) | 4 failed，2511 passed，87 skipped，532.68s | 四项全败；网格误差 `0.0 < 0.0` |
| Test (gbs extra，Python 3.12) | 4 failed，2519 passed，79 skipped，704.48s | 四项全败；网格误差 `0.0 < 0.0` |

远程相位日志中 3.10 与 3.12 实际值为 `original=2.1253906249999996`、`new=6.076171874999998`、`difference=3.9507812499999986`，预期为 `2.125390625`、`6.076171875`、`3.95078125`。Wigner 失败断言均为 `n=9: vectorized grid drifted`，首个状态为压缩态 `squeeze(0, r=0.6)`。

### 本地双端环境

| 项 | Windows 本机 | 隔离 Linux（WSL2） |
|---|---|---|
| 系统 | Windows 10 Pro 10.0.19045 | Ubuntu 24.04.4 LTS，内核 6.18.58.1-microsoft-standard-WSL2，x86_64 |
| CPU | Intel Core i5-7400（AVX2、FMA3，无 AVX-512） | 同一主机 CPU，4 逻辑核 |
| Python | 3.13.5（MSC v.1943） | 3.12.3（GCC 13.3.0） |
| NumPy / SciPy | 2.5.1 / 1.18.0 | 2.5.1 / 1.18.0 |
| BLAS | scipy-openblas 0.3.33.112.0，USE64BITINT DYNAMIC_ARCH NO_AFFINITY Haswell MAX_THREADS=24 | 同版本，MAX_THREADS=64 |
| 线程配置 | 测试进程默认未设置线程变量；分批回归显式将 OMP/OPENBLAS/MKL/NUMEXPR/VECLIB 设为 1 | 同左 |
| 环境位置 | 仓库 `.venv` | `~/cvsim-p87/src` 独立源码副本与独立 `.venv`，`uv sync --frozen --python 3.12 --extra dev`，未改 `uv.lock` |

两个环境均从仓库根目录执行任务 0 的五节点命令：

```text
uv run --no-sync python -m pytest -q --tb=short tests/test_tdm_p8_benchmark.py::test_benchmark_p8_smoke_report_and_metrics tests/test_tdm_timebase.py::test_weighted_gram_rank tests/test_lab_feedback_recompute.py::test_p82_first_command_vs_phase tests/test_wigner_plane.py::test_plane_matches_legacy_scalar_loop_bitwise tests/test_lab_p83_four_way_feedback.py
```

修复前结果：Windows 上另加相邻两项的七节点命令 7 passed，159.83s；Linux 隔离环境的四节点（不含四路闭环）为 2 failed、2 passed，50.56s，失败为 A 的 `assert 0 > 0` 和 B 的 `assert np.float64(5.551115123125783e-16) < np.float64(1.1102230246251565e-16)`，对应远程 3.11。C、D 在本机 AVX2 的 Windows 与 WSL 均未复现，远程原始日志已保留，限制见第 4、5 节。

## 2. A，Linux 进程峰值内存

- `benchmarks/benchmark_tdm_p8.py` 新增 `_parse_proc_status_memory()` 与 `_read_proc_status_memory()`，Linux 的 `_peak_working_set_bytes()` 读取当前进程 `/proc/self/status`：`VmHWM` 作为 `peak_working_set_bytes`，`VmRSS` 作为 `working_set_bytes`，按 proc(5) 的 kB（即 KiB）乘以 1024 换算为字节。`VmPeak`、`VmSize` 是虚拟地址空间计数，不冒充常驻峰值或页面文件峰值；Linux 没有直接测得的页面文件/提交峰值，结果中不出现 `peak_pagefile_bytes`。Windows 的 psapi `GetProcessMemoryInfo` 实现原样保留，仍返回当前工作集、峰值工作集和峰值页面文件三项。
- 调用点核对：`_p83_four_way_closed_loop_report()`、`_isolated_case()`、`run_all()` 在未测得字段时输出 `None`（JSON `null`）而非 `0`；`peak_measurement` 按平台标为 `process_high_water_in_process`、`process_high_water_proc_status`、`isolated_subprocess_psapi`、`isolated_subprocess_proc_status` 或 `unavailable`。Linux 也启用 `isolated=True` 的真实子进程峰值路径。
- 核对隔离子进程时发现 Windows 上子进程 JSON 含中文备注，父进程以 UTF-8 读取 cp936 管道会失败；`_isolated_case()` 的输出改为 ASCII 转义，父进程可正常解析，字段语义不变。
- `tests/test_tdm_p8_benchmark.py` 保留原正整数检查，并新增两个用例：`test_linux_proc_status_memory_units_and_unavailable_sources` 用 `VmHWM: 204800 kB`、`VmRSS: 102400 kB` 断言换算结果为 `209715200`、`104857600` 字节，并显式断言 `peak_working_set_bytes != 204800`，因此把 KiB 当字节会失败；缺失或格式错误输入、空文件、不存在路径均返回 `None`；Linux 下把 `_PROC_STATUS_PATH` 指向不存在文件时 `_peak_working_set_bytes()` 返回 `None`。`test_peak_working_set_is_real_process_measurement` 用 `resource.getrusage(RUSAGE_SELF).ru_maxrss * 1024` 和 `/proc/self/statm` 页计数乘页大小交叉核对量级与单位；原冒烟用例另新增对 `peak_measurement` 标签的检查。

实测数据：

| 测量 | Windows | Linux |
|---|---|---|
| 进程内直接测量 | `peak=62435328`，`current=62431232`，`pagefile=148459520` 字节 | `peak=68706304`，`current=68706304` 字节，无 pagefile 字段 |
| 独立读数核对 | psapi 三项均正整数 | `ru_maxrss=66560 KiB` 即 68157440 字节（峰值比 1.008 倍）；`statm` 16774 页 × 4096 = `68706304`，与 `working_set_bytes` 逐字节相等 |
| 隔离 `--isolated-case loop_8 --smoke --repeats 1 --warmup 0` | `peak=69197824`，`current=67530752`，`pagefile=86728704` | `peak=77107200`，`current=77107200`，`pagefile=null` |
| 父进程 `_run_isolated(["loop_8"])` 解析子进程 JSON | `peak=69996544`，`current=68096000` | `peak=77074432`，`current=77074432`，`pagefile=null` |
| 四路闭环 `--p83-four-way-closed-loop --smoke` | `peak=80687104`，1.424s | `peak=88637440`，2.061s |

两端隔离值与直接值处于同一数量级（约 62–89 MB），单位一致；Linux 的不可用来源按降级返回 `None` 并有测试覆盖。四路 smoke 两端均 `content_matches`、`records_match`、`controls_match`、`windows_match`、`tail_controls_match` 为真，调度 4 次、生效 2 次。

Linux 另跑完整 257 槽四路闭环（`--p83-four-way-closed-loop --out ...`，输出放在临时探针目录）：`peak_working_set_bytes=206639104`、`peak_working_set_before_bytes=75898880`、`peak_pagefile_bytes=null`、`peak_measurement=process_high_water_proc_status`，墙钟 117.452s。x/p 各调度 255 次、生效 254 次，合计调度 510 次、生效 508 次；连续与恢复内容 SHA-256 均为 `748e00d9c14980dabbe73cc939d2cad8c336259e90ab21e5051edf72e37690a9`，五项匹配标记全部为真，`decoded_matches_paused`、`loaded_matches_paused`、`resumed_matches_paused` 均为真。Windows 本轮没有重跑 257 槽全量，已有 P8.6 记录保留，本轮 Windows 四路闭环由 3 条用例与 smoke 覆盖。

## 3. B，解析精度与网格收敛分开

只修改 `tests/test_tdm_timebase.py`。原 `[0,0.3)` 与 `[0.2,0.7)` 矩形窗在 100、200、400、800 中点网格上边界全部对齐，离散交叠与解析值 `0.1 / sqrt(0.3 * 0.5)` 仅差舍入，继续用 `errors[-1] < errors[0]` 会把已经精确的结果误判为不收敛。现在保留原窗口、解析值和秩检查，对每档断言绝对误差 `< 1e-12`；原有秩、正交、Gram 重构和重复窗口折叠检查均保留。

新增 `_assert_grid_convergence()` 与 `test_weighted_gram_midpoint_grid_convergence()`：在 `[0,1]` 中点网格、均匀权重上取函数 `1`、`t`，逐行归一后调用 `orthogonalize()`，连续归一化交叠为 `sqrt(3)/2`，断言每加密一级误差严格下降且末档 `< 2e-7`；用例内用重复粗网格调用同一断言辅助函数，确认会抛出 `AssertionError`，新断言能抓住不收敛。

| 网格 | 对齐窗绝对误差（Windows） | 对齐窗绝对误差（Linux） | 平滑基误差（两端一致） |
|---:|---|---|---|
| 100 | `1.1102230246251565e-16` | `1.1102230246251565e-16` | `1.082552e-05` |
| 200 | `3.3306690738754696e-16` | `3.3306690738754696e-16` | `2.706342e-06` |
| 400 | `5.551115123125783e-17` | `5.551115123125783e-17` | `6.765831e-07` |
| 800 | `0.0` | `5.551115123125783e-16` | `1.691456e-07` |

平滑基四档误差与计划给出的 12 月 28 日实测值（`1.08e-5、2.71e-6、6.77e-7、1.69e-7`）一致。修复前 Linux 失败，修复后 `test_weighted_gram_rank` 与新增用例在两端通过，各档误差均远低于 `1e-12`。

## 4. C，相位数值与控制时序

对照 `cvsim/lab/experiment_recompute.py` 的 `_first_phase_difference()` 与测试中独立轨迹 `_strict_trace()`：根据远程失败值与独立轨迹检查推断，差异位于窗口加权和等数值路径的 BLAS 点积舍入，跨 CPU 相差 1 至 3 个浮点末位；本机 AVX2 未直接观测到远程中间量差异。远程 3.10/3.12 三元组与预期值之差分别为 `-4.440892098500626e-16`（1 ulp）、`-1.7763568394002505e-15`（2 ulp）、`-1.3322676295501878e-15`（3 ulp），远小于生产代码 `abs(delta) > 1e-12` 的判定阈值；时序、目标、发令槽、生效槽、延迟和在途状态未变，未发现实际时序或轨迹缺陷，生产结果未取整。

只调整 `tests/test_lab_feedback_recompute.py` 中 `test_p82_first_command_vs_phase` 的三个相位比较：严格核对 `by_target["pm1.theta"]` 的键集合为 `{"original", "new", "difference"}`，对原值、新值、差值分别使用 `pytest.approx(expected, rel=0, abs=1e-12)`，并断言 `difference == new - original`（生产中同一减法结果精确成立）。目标槽位 2、发令槽 2、源槽 0、生效槽、延迟与在途状态仍按原精确断言保留。

反例验证：同一断言函数对 Windows 精确三元组与远程 Linux 三元组均通过；把槽位改为 3 时抛出 `AssertionError`，把新相位加 `1e-9`（超出容差）时也抛出 `AssertionError`。两端 `test_p82_first_command_vs_phase` 通过。

## 5. D，Wigner 网格逐位漂移

`tests/test_wigner_plane.py` 的逐位约定与 `tests/test_lab_golden.py` 的跨平台浮点约定保持分离，未重录任何基准值。远程失败为 `test_plane_matches_legacy_scalar_loop_bitwise` 在压缩态、n=9 处逐位不等；本机 Windows 与 Linux（AVX2）修复前该用例均通过，未能直接复现远程中间量差异，限制记录如下。

证据与定位：

- 两条路径的投影 `C = A V Aᵀ`、逆矩阵 `np.linalg.inv`、`det`、`pref` 在 `A` 为单位阵时位级相同；压缩态与位移态的 `rbar` 虚部为零，相位因子为 1。
- 标量路径 `delta @ Vinv @ delta` 经过 NumPy matmul/BLAS dgemv/ddot，网格路径原实现用 `np.einsum` 逐项乘加。本机 AVX2 的 OpenBLAS 两种路径舍入相同（本地 0 处不同），而在不同 ISA 的 BLAS 核上 2 项点积的末位乘加融合方式可能不同；`delta @ Vinv` 的第一行为 `x*Vinv00`，第二行为 `y*Vinv11`，二次型末步的乘加融合会产生 1 ulp 差异。这是基于实现的推断，本机未直接复现远程该差异。
- 用 NumPy 源码 `loops_exponent_log.dispatch.c.src` 的 AVX512F 双精度 exp 算法做本机模拟，压缩态与位移态 n=9 在两种候选协方差末位下均与 libm 无差异（0 个点），在本机模拟下指数核不是可解释 n=9 失败的原因；该模拟不能代替远程指令集上的直接观测，不能据此完全排除远程指数路径差异。同一模拟下，按 FMA 点积与普通乘加对比，n=9 压缩态在 Windows 协方差位型（`V00=0.1505971059561011`）上有 32 个点不同，首个坐标 `(row 0, col 1) = (-3.750000, -5.000000)`，最大 `|Δq|=2.842e-14`，1 ulp；n=32 为 209 点（首个 `(0,6)`），n=64 为 868 点（首个 `(0,3)`）；位移态 n=9 为 0、n=32 为 157、n=64 为 716。Linux glibc 的 `V00` 末位低 1 位（`0.150597105956101`）时 n=9 恰好为 0 点，与两端本机不复现一致。远程日志只保留断言文本，无法直接读取 CI 首个不同中间量，上述只是本机模拟与远程 n=9 现象一致的一种解释，属推断证据。
- `cvsim/wigner.py` 新增 `_quadratic_terms_2x2()`，把 `(d @ inv_cov) @ d` 与 `(d @ inv_cov) @ s` 拆为显式逐项乘加，标量 `wigner_point_gaussian()` 与网格 `wigner_plane()` 共用，在已测 Windows x64 与 Linux AVX2 上消除了 BLAS 核与 einsum 的末位乘加融合差异；其他 CPU（包括远程 AVX-512）是否逐位一致仍需 CI 直接确认。没有让标量参照调用被测网格，也未退回整图逐点双循环。两端对 20 组随机复/实协方差状态、21780 个点比较新旧标量值，0 处不同；20 组随机实协方差状态、1620 个网格点比较网格与标量，0 处不同；压缩态和位移态在 n=9、32、64 上 `wigner_plane == wigner_point_gaussian` 逐点 `array_equal` 为真。补修后另加独立复数高斯解析对照，见第 8 节。

同机同输入预热后的网格耗时（200 次重复中位数，修改前 → 修改后）：

| 状态/网格 | Windows | Linux |
|---|---|---|
| squeeze n=9 | 0.1495 → 0.1449 ms | 0.1427 → 0.1381 ms |
| displace n=9 | 0.1465 → 0.1471 ms | 0.1479 → 0.1368 ms |
| squeeze n=32 | 0.2233 → 0.2170 ms | 0.2174 → 0.1937 ms |
| displace n=32 | 0.2213 → 0.2142 ms | 0.2158 → 0.1818 ms |
| squeeze n=64 | 0.4545 → 0.4183 ms | 0.3663 → 0.3135 ms |
| displace n=64 | 0.4323 → 0.3903 ms | 0.3561 → 0.3317 ms |

修改后逐位断言通过，相邻 `tests/test_wigner_plane.py tests/test_wigner.py tests/test_fock_wigner.py tests/test_lab_golden.py` 在 Windows 34 passed（5.71s）、Linux 34 passed（4.22s）。

## 6. E，验收、回归与静态检查

### 七节点与相邻测试

修复后按任务 0 的完整七节点命令（含 `test_lab_p83_four_way_feedback.py`）：

- Windows：7 passed，197.31s。
- Linux 隔离 Python 3.12：7 passed，282.94s。

相邻测试按计划分两组串行执行：

| 命令 | Windows | Linux 3.12 |
|---|---|---|
| `tests/test_tdm_timebase.py tests/test_lab_feedback_recompute.py tests/test_tdm_p8_benchmark.py tests/test_lab_p8_e2.py` | 55 passed，107.52s | 55 passed，192.60s |
| `tests/test_wigner_plane.py tests/test_wigner.py tests/test_fock_wigner.py tests/test_lab_golden.py` | 34 passed，5.71s | 34 passed，4.22s |

四路闭环相关 3 条用例（生效控制、共享本振与独立臂、暂停恢复与重算）均在上述七节点中通过；四路 smoke 长路径见第 2 节。

### 串行分批全量 Python 回归

> 以下七批全量结果是在 2026-12-28 补修前的工作区运行的；补修后的定向复测见第 8 节，本轮没有重复整套全量回归。

按 `docs/agents/batched-pytest.md` 以约 420 条为一批收集并均衡切分，限制数值库线程数为 1，每批独立进程串行执行。当前收集 202 个文件、2619 条测试，比 P8.6 的 2616 条新增 3 条（`tests/test_tdm_timebase.py` 新增 1 条收敛用例，`tests/test_tdm_p8_benchmark.py` 新增 2 条内存用例；`test_lab_feedback_recompute.py` 只改断言，条数不变）。

Windows Python 3.13.5：7 批全部退出码 0，按最终结果合计 2607 通过、12 跳过、0 失败，pytest 累计 1116.40s（18 分 36 秒）。跳过原因为 `test_b3_bosonic_homodyne_exact.py` 的 GKP 交叉核对 1 条、`test_backend.py` 的条件/无 JAX 路径 3 条、`test_walrus.py` 未安装可选依赖 `thewalrus` 8 条，与 P8.6 相同。

| 批次 | 收集 | 通过 | 跳过 | 失败 | pytest 用时（秒） |
|---|---:|---:|---:|---:|---:|
| 1 | 405 | 404 | 1 | 0 | 210.61 |
| 2 | 412 | 409 | 3 | 0 | 98.13 |
| 3 | 411 | 411 | 0 | 0 | 71.25 |
| 4 | 398 | 398 | 0 | 0 | 161.33 |
| 5 | 414 | 414 | 0 | 0 | 367.12 |
| 6 | 417 | 417 | 0 | 0 | 41.98 |
| 7 | 162 | 154 | 8 | 0 | 165.98 |

Linux 隔离 Python 3.12：7 批全部退出码 0，运行结果合计 2519 通过、86 跳过、0 失败，pytest 累计 1095.46s（18 分 15 秒）。`--collect-only -q` 列出 2604 条，加运行时 `test_optim.py` 的模块级跳过 1 条，共 2605 个结果。与 Windows 的差异来自环境而非代码：Windows 本机 `.venv` 额外装有可选 `jax`，Linux 按 `uv sync --frozen --python 3.12 --extra dev` 重建，与 CI 的 `dev` 依赖一致，没有 `jax`。因此 Linux 上 50 条 AD 门测试、26 条后端/Fock AD 测试按“jax not installed”跳过，`test_optim.py` 模块级跳过（其 14 条未收集），另加 GKP 交叉核对 1 条和 `thewalrus` 未安装跳过 8 条；Windows 上这些 `jax` 用例均实际通过，只跳过 GKP 1 条、后端条件 3 条和 `thewalrus` 8 条。两端都没有跳过本次修改及新增用例。

| 批次 | 收集 | 通过 | 跳过 | 失败 | pytest 用时（秒） |
|---|---:|---:|---:|---:|---:|
| 1 | 405 | 354 | 51 | 0 | 69.65 |
| 2 | 412 | 386 | 26 | 0 | 79.81 |
| 3 | 411 | 411 | 0 | 0 | 64.63 |
| 4 | 398 | 398 | 0 | 0 | 275.48 |
| 5 | 412 | 412 | 1 | 0 | 403.97 |
| 6 | 413 | 413 | 0 | 0 | 37.06 |
| 7 | 153 | 145 | 8 | 0 | 164.86 |

### 额外 Linux 版本与 GBS 扩展定向复测

在隔离 Linux 上用 `uv sync --frozen --extra dev` 分别建立独立环境，只跑受影响文件的 20 条定向用例：`tests/test_tdm_p8_benchmark.py`、`tests/test_tdm_timebase.py`、`tests/test_lab_feedback_recompute.py::test_p82_first_command_vs_phase`、`tests/test_wigner_plane.py`。这项复测不包含全量回归，全量回归仅在上述 3.12 `.venv` 执行。四套环境全部退出码 0、20 passed：

| 环境 | Python | NumPy / SciPy | 结果 |
|---|---|---|---|
| `py310` | 3.10.20 | 2.2.6 / 1.15.3 | 20 passed，22.71s |
| `py311` | 3.11.15 | 2.4.6 / 1.17.1 | 20 passed，20.40s |
| `py313` | 3.13.12 | 2.5.1 / 1.18.0 | 20 passed，20.09s |
| `py312gbs`（`--extra dev --extra gbs`） | 3.12.3 | 2.5.1 / 1.18.0，thewalrus 0.22.0 | 20 passed，19.70s |

这些环境的 CPU 仍是本机 AVX2，无法替代远程 AVX-512 机器对 C、D 的直接复现；它们确认了锁定版本矩阵下 A、B、C、D 的修改和新增断言均通过。

### 静态检查

两端均执行 `uv run --no-sync ruff check .`、`uv run --no-sync mypy cvsim/`：Windows 与 Linux 均输出 `All checks passed!`，mypy 检查 129 个文件 `Success: no issues found in 129 source files`；Windows 上 `git diff --check` 退出 0。

## 7. 结论与 P9 建议

**本地通过**。Windows Python 3.13.5（NumPy 2.5.1）和隔离 Linux Python 3.12（NumPy 2.5.1，`uv sync --frozen --python 3.12 --extra dev`）两套环境的七节点全部通过；新增与相邻测试、两端串行分批全量回归（Windows 2607 通过/12 跳过/0 失败，Linux 2519 通过/86 跳过/0 失败）及 ruff、mypy、`git diff --check` 均无未解决失败；Linux 的 3.10、3.11、3.13 与 3.12 GBS 扩展环境另跑 20 条受影响用例全部通过。七节点、全量和额外版本矩阵是补修前记录；补修后按影响范围两端定向复测 45 条通过、相关静态检查通过，详见第 8 节，没有重复整套全量。未改 CI、锁文件、公共接口或历史基准值。

**远程待验证**。本轮未提交、未推送、未合并，也未触发远程任务；收尾 `gh run list --limit 3` 仍为开工时的 `51714162226`、`51713567500` 与 master 旧运行 `37767054887`，当前分支普通推送不自动触发该工作流。远程通过需在获得授权后提交并触发 CI，观察五个 Linux/GBS 任务全部通过。

修复项与改动文件：

- `benchmarks/benchmark_tdm_p8.py`：Linux 用 `/proc/self/status` 的 `VmHWM`/`VmRSS` 以 KiB×1024 报告字节，Windows psapi 保留；未测页面文件字段为 `null`；隔离模式支持 Linux；子进程输出改 ASCII 转义修复 Windows 管道解析；补修后隔离子进程缺失或 `None` 峰值时统一标 `unavailable` 并保留数值 `null`。
- `tests/test_tdm_p8_benchmark.py`：保留原正整数检查，新增单位换算、不可用来源和真实进程测量交叉核对，扩展峰值标签检查。
- `tests/test_tdm_timebase.py`：对齐矩形窗改为逐档绝对误差 `< 1e-12`，新增中点网格平滑基收敛用例与重复粗网格反例。
- `tests/test_wigner_plane.py`：保留原有逐位断言，补修后新增独立复数高斯解析对照用例，覆盖非对角协方差、非零实位移与复中心（见第 8 节）。
- `tests/test_lab_feedback_recompute.py`：只把 `test_p82_first_command_vs_phase` 的三个相位比较改为键集合核对、`rel=0, abs=1e-12` 的 `pytest.approx` 和差值精确关系，时序与在途断言保留。
- `cvsim/wigner.py`：新增 `_quadratic_terms_2x2()`，标量与平面路径共用显式逐项乘加，在已测 Windows x64 与 Linux AVX2 上消除 BLAS 与 einsum 的末位差异；远程 CPU 行为待 CI 确认。
- `docs/architecture/cvsim-p8-7-baseline.md` 与本计划勾选更新；提示词未改。本轮 `.probe-p8-7/` 临时探针、WSL `~/cvsim-p87` 临时源码/虚拟环境和系统临时探针已清理；`docs/architecture/cvsim-p8-closeout-probes.json`（SHA-256 `bb172321...fab2e`）与 `.probe-p8-linux-compare/` 保持原样。

剩余风险与限制：

- 本机为 AVX2，C、D 的远程失败未能直接复现；C 的差异已用远程日志确认在 1 至 3 ulp 内，D 的结论基于本机模拟与远程 n=9 现象一致性的推断证据，指数核在本机模拟中未产生 n=9 差异，但未在远程指令集直接观测中间量，也未对远程 CPU 的逐位一致性作已验证结论。最终需由远程 AVX-512 CI 确认。
- Windows 本机 `.venv` 装有可选 `jax`，Linux 隔离环境按锁文件 dev 依赖重建没有 `jax`，因此两端收集数和跳过数不同，已在第 6 节逐项列出。
- Linux 页面文件/提交峰值没有对应读数，保留 `null`，不与 Windows `PeakPagefileUsage` 对标；峰值读数依赖 Linux `/proc`，不可用时按设计降级为 `None`。

P9 开工建议：本地证据已满足 P8.7 验收条件，可开始 P9 的准备工作；若要求远程通过作为硬门槛，建议先取得提交与触发 CI 的授权，确认包含本次修复的提交在 Linux 3.10/3.11/3.12/3.13 与 3.12 GBS 任务全部通过后再正式启动 P9。

## 8. P8.7 复核补修记录（2026-12-28）

补修前第 2 至 6 节的七节点、相邻、全量回归与额外版本结果保留；补修后按影响范围只做定向复测，没有重复整套全量回归。

### 8.1 隔离子进程未采集峰值的报告组装

- 复核确认：`run_all(isolated=True)` 收到有效 `case_result`、但 `peak_working_set_bytes` 缺失或为 `None` 时，原先仍标记 `isolated_subprocess_psapi` 或 `isolated_subprocess_proc_status`。
- `benchmarks/benchmark_tdm_p8.py` 新增 `_isolated_peak_result()`：仅正整数峰值视为已采集并按平台给出标签；缺失、`None` 或其他无效值统一返回 `peak_working_set_bytes=None` 和 `peak_measurement="unavailable"`，不伪造 0。`_isolated_peak_label()` 对非 Windows/Linux 也返回 `unavailable`。
- `tests/test_tdm_p8_benchmark.py` 新增参数化用例 `test_isolated_report_marks_unavailable_peak`，分别以 `win32` 和 `linux` 平台标签替换 `subprocess.run` 返回的隔离 JSON，经 `run_all(isolated=True)` → `_run_isolated()` 解析 → `_place_case()` 完成端到端报告组装。覆盖 `loop_8`、`xingqi` 正常峰值保留整数和平台标签，`two_branch` 的 `None` 与 `six_path` 缺失键都输出 `peak_working_set_bytes=null`、`peak_measurement="unavailable"`。

### 8.2 Wigner 独立解析对照与措辞修正

- 保留现有逐位断言，同时在 `tests/test_wigner_plane.py` 新增 `_analytic_complex_gaussian_wigner()` 与 `test_gaussian_scalar_and_plane_match_independent_complex_formula()`。独立解析值用 2×2 伴随矩阵求逆与复数高斯指数 `−½ (δ − i s)ᵀ V⁻¹ (δ − i s)` 直接计算，不调用 `cvsim.wigner` 的任何辅助函数；覆盖非对角协方差 `V=[[0.82,0.24],[0.24,1.31]]`、非零实部位移与虚部中心 `r̄=[0.37−0.21j, −0.16+0.29j]`，标量 4 个点和 `wigner_plane` 9×9 网格全部点均满足 `approx(rel=1e-12, abs=1e-12)`。
- `cvsim/wigner.py` 中 `_quadratic_terms_2x2()` 与 `wigner_plane()` 的说明改为：显式逐项乘加在已测 Windows x64 与 Linux AVX2 上验证逐位一致和既有黄金输出不变，远程 CPU（含 AVX-512 CI）仍需确认；不再声称“所有 CPU/所有平台逐位一致”或“无 BLAS/einsum 核差异”。
- 基线第 4、5、7 节同步收窄措辞：BLAS 点积差异标为推断，本机指数核模拟只说明在本机模拟中未解释 n=9 现象，不写成“已排除”，并保留远程中间量未直接观测的限制。

### 8.3 时间模收敛反例只检验下降

`tests/test_tdm_timebase.py` 的重复网格反例改用两次相同的末档误差 `errors[-1]`（约 `1.691456e-07`，低于末档限值 `2e-7`），并先断言该值低于限值。因此即使去掉严格下降检查，`_assert_grid_convergence([repeated, repeated], 2e-7)` 也会通过；当前反例只会因下降断言失败而抛出 `AssertionError`。

### 8.4 补修后定向复测

在两端执行 `tests/test_tdm_p8_benchmark.py tests/test_tdm_timebase.py tests/test_wigner_plane.py tests/test_wigner.py tests/test_fock_wigner.py tests/test_lab_golden.py`（含新增的参数化隔离峰值用例 2 条与独立解析对照片 1 条）：

- Windows Python 3.13.5：45 passed，9.22s。
- Linux 隔离 Python 3.12.3（重新按 `uv sync --frozen --python 3.12 --extra dev` 建立）：45 passed，15.06s。
- 静态检查：Windows 与 Linux 均 `ruff check .` 通过、`mypy cvsim/` 129 个文件通过；Windows `git diff --check` 退出 0（Linux 临时源码副本不含 `.git`，只跑 ruff/mypy）。
