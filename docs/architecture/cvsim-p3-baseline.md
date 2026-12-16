# P3 自由光路工作台与计算评估验收基线

记录日期：2026-12-16（Asia/Shanghai）；工作区：`E:\02_Projects\turingQ\cv-photonic-notes`。
本轮只完成计划 `docs/superpowers/plans/2026-12-16-cvsim-p3.md`（P3A）与
`docs/superpowers/plans/2026-12-16-cvsim-p3b.md`（P3B）；未开发 P4 的组合器件封装、机器配置、
实验批次管理、暂停续跑、检查点和分支存储，未实现自动分组、缓存或近似，未提交、未推送 Git。

## 1. 环境与开工基线

| 项 | 记录 |
|---|---|
| 平台 | Windows 10（`win32`），PowerShell / Git Bash，Python 3.13.5 |
| 数值环境 | numpy 2.5.1，scipy 1.18.0；使用 `uv run --no-sync`（`.venv` 固定 Python 3.13） |
| Node | v24.11.0；Node 内置测试 `node --test tests/*.test.mjs` |
| 浏览器 | Edge `Edg/159.0.4402.55`（headless CDP），常规视口 1440×900；另测 1280×900 与 760×900 |
| Git | 分支 `master`，HEAD `2095d3b40167295982cb008b11cb84a4692fc352`，相对远端 ahead 27；本轮改动均在未提交工作区 |
| 线程配置 | P3B 正式测量在导入数值库前固定 `OPENBLAS_NUM_THREADS=1`、`MKL_NUM_THREADS=1`、`OMP_NUM_THREADS=1` |
| 远端 CI | `gh run list --limit 3` 显示最近三条均为旧提交 failure；最新 run `37767054887` 的 `headSha=40ef0f8951ec582bcdacd2615d2c1a883a4e62b9`，不是本地 HEAD `2095d3b`。该 run 的 `--log-failed` 为旧提交 Python 3.10 测试 6 failed / 1583 passed，与本轮未提交改动无关，不能当作本轮结果 |
| 旧工作台入口 | `/static/index.html` 继续使用 `circuit_v1` 与 `/run`、`/sample`、`/batch`、`/scan`、`/fidelity`；新增 `/static/network.html` 使用 `optical_network_v1` 与 `/network/*` |

T0 已核对 P2 交接记录：P2 基线记录 `2024 passed, 12 skipped, 7 warnings`（P2 记录时
HEAD `8e4aa3f`，本轮当前 HEAD `2095d3b`）。
本轮新增 P3A/P3B 测试后，本地全量结果见第 6 节；旧版计数只作对照，不作为 P3 硬性门槛。
示例入口复跑：`uv run --no-sync python -m examples.tdm_loop` 退出 0，延时 1/3 两条示例
`expanded_runtime_max_abs_diff=0`、`resume_ok=True`；`uv run --no-sync python -m examples.tdm_xingqi
--mode theory --case baseline --slots 257` 退出 0，`valid_window=true`、`unfinished_reason=null`，
四条零化子 dB 为 `4.869825496966695 / 4.869825496966695 / 4.869838577078525 / 4.869838577078525`，
A/B 方差为 `2.0789232491583776 / 2.0948726834731195`，与第 3 节浏览器结果和 P0 夹具一致；
示例未传 `--output`，没有覆盖 P2 报告。

## 2. 分任务实现摘要（P3A 与 P3B）

### 2.1 P3A 交付文件

- 内核与文件层：新增 `cvsim/tdm/catalog.py`（12 种器件设备表、端口、参数、版本与运行适用性）、
  `cvsim/tdm/network_io.py`（`optical_network_v1` 解析、校验、序列化与 `Network` 构建）；
  扩展 `cvsim/tdm/errors.py`、`cvsim/tdm/compiler.py` 保留原有异常并以结构和端口定位诊断。
- 运行层：新增 `cvsim/lab/network_run.py`（`prepare_run` / `iter_run`，理论矩与单轮采样共用 TDM 内核，
  预算预检、有界/全历史、星启版角色和 x/p 两轴设置）、`cvsim/lab/network_jobs.py`（单活动任务、
  后台线程、整槽取消、终态释放、过期回收、分页结果）、`cvsim/lab/network_api.py`（`/network/*`
  HTTP 契约）；`cvsim/lab/server.py` 在静态挂载前注册独立路由并保留旧接口。
- 前端静态资源（同层 `cvsim/lab/static/`，零构建原生 ESM + SVG）：`network.html`、`network.css`、
  `network_app.js`、`network_canvas.js`、`network_graph.js`、`network_params.js`、`network_results.js`；
  `index.html` 增加工作台入口，`editor.js`、`ops.js`、`staff.js` 补全旧 Gaussian 复数与引用增益无损编辑。
- 测试与证据：`tests/test_tdm_network_io.py`、`tests/test_lab_network_run.py`、
  `tests/test_lab_network_api.py`、`tests/network_graph.test.mjs`、`tests/network_params.test.mjs`、
  `tests/network_results.test.mjs`、`tests/lab_network_probe.mjs`、`tests/fixtures/p3/`；
  报告 `docs/architecture/cvsim-p3-network-probe.json` 与截图 `docs/architecture/cvsim-p3-*.png`。
- 文档：更新 `docs/vision-gaussian-lab-ui.md`、`tests/README.md`、`README.md`，新增本文件。

### 2.2 P3B 交付文件

- `benchmarks/benchmark_tdm_p3.py`：统一对照矩阵、交替顺序预跑、`summarize` 统计、独立子进程峰值、
  预算预检与 `--run-expanded` 显式开关；命令行支持 `--profile smoke|full`、`--repeats`、
  `--output`、`--budget-bytes`、`--time-budget-s`。
- `benchmarks/tdm_group_probe.py`：按 `Plan.events` 输入绑定做不分裂分组结构推演，
  测 xxpp 合并、索引重排与完整交叉块扫描。
- `tests/test_tdm_p3_benchmark.py`（9 项）、`tests/test_tdm_group_probe.py`（8 项）；
  报告 `docs/architecture/cvsim-p3-benchmark-report.json`（19 个用例，其中 15 个实测、4 个长程组合标记
  `not_run`；扩展评估单独列账）。
- P3B 未改动生产执行器、P2 报告或 P2 基线文件；临时 `.probe-p3-bench/` 运行后已清理。

## 3. 四项验收逐条放行表

所有数值先比较原始结果，再检查界面显示；界面显示的四舍五入值只用于阅读。
四项均以提交号 `2095d3b` 加本轮未提交工作区作为被测状态，工作区改动未 commit。

| 验收 | 对应任务 | 输入与操作步骤 | 命令 | 期望 | 实测 | 最大差异 | 截图/报告 | 未覆盖范围 | 结论 |
|---|---|---|---|---|---|---|---|---|---|
| **V01b 参数** | A5、A7 | 新页：`tests/network_params.test.mjs` 与 `tests/editor.test.mjs` 往返；旧页：默认两 displace 改 `alpha=[0,1]`、改实虚部、空输入、点击托盘加分束器并设 `theta=-π/4`、交换不等幅输入、保存下载、关闭重开；压缩 `r=±0.4` 与轴切换；多测量载入顺序与 `$ref/gain`，改增益、非法增益、空引用，保存重开；新旧文件互投 | `node --test tests/network_params.test.mjs tests/editor.test.mjs`；`node tests/lab_network_probe.mjs`（119/119 checks） | 类型、实虚部、角度、轴、测量顺序和引用无损；`alpha=[0,1]` 得 `〈x〉=0,〈p〉=√2`；`out0=(in0−in1)/√2`、`out1=(in0+in1)/√2`，交换输入差端变号且和端不变；`r=+0.4` 压 x、`r=-0.4` 压 p；合法引用增益往返；非法增益/空引用就地报错且不回写；旧页拒绝新格式、新页拒绝旧格式并提示入口 | 旧页 `alpha=[0,1]` 的 JSON 保留 `[0,1]`，rbar 显示 `mode0.x=0`、`mode1.x=1.4142`、`mode0.p=1.4142`；编辑 `[0.3,-0.4]` 与 `√2·alpha` 一致；空虚部报“虚部不能为空”且原值不变；分束器 `theta=-0.7853981633974483` 全精度保留，a=1.3/b=0.4 时差端 0.9、和端 1.7，交换后 -0.9/1.7；压缩 `r=+0.4` 得 `Vxx=0.22466`、`Vpp=1.1128`，`r=-0.4` 对角互换，重开 `r=-0.4` 保留；测量顺序 `d0,h0,h1`、名称 `first,second` 保留，`phi={$ref:"first",gain:2}` 载入后编辑增益 0.75 保存往返为 `{$ref:"first",gain:0.75}`；非法增益 `1e999` 报“增益必须是有限数值”，空引用报“引用名称不能为空”，状态 JSON 不回写；旧页载入新文件提示“载入失败: schema 必须是 circuit_v1”，新页载入旧文件提示“这是旧五线谱 circuit_v1 文件”，当前画布不变；旧页三种后端 fock/bosonic/gaussian 均 `ok`；旧页与新页控制台零错误、零外部请求 | 数值/顺序/精度逐字比较无舍入回写；rbar 显示按 `toPrecision(5)` 核对，`maxDiff=0`（交换与 theta）；非法输入不回写 | `docs/architecture/cvsim-p3-network-probe.json` 的 `old` 段；`docs/architecture/cvsim-p3-a7-narrow.png`；旧页 probe 日志 | 未支持的非 `{$ref,gain}` 引用形态保持原有只读/阻止有损行为，未扩展到旧 IR 全部 op；不改旧 `circuit_v1` 格式 | **通过** |
| **V02b 两路** | A2、A4、A6、A7 | 新页从空白搭建相干源 0.7 到分束器 `in0`，`out0` 接零差，`out1` 经 3 槽延时回 `in1`；保存、移动/改名、关闭重开、校验、8 槽单轮运行；错误直连触发回路诊断后恢复；理论模式逐槽检查延迟返回（`start_slot=0..3`，窗口长 `k+1`） | `node --test tests/network_graph.test.mjs tests/network_results.test.mjs`；`python -m pytest tests/test_lab_network_run.py -q`；`node tests/lab_network_probe.mjs` | 4 实例 4 根线；移动/改名不改变指纹和同种子轨迹；8 槽运行成功；槽 0 写入的模式在槽 3 首次返回（前 3 槽无返回，第 4 槽出现）；回路可定位并可恢复 | 4 实例 4 连线，校验“校验通过 · 可运行”；保存文件 `untitled.json` 含 4 节点/4 线，指纹 `e3b817e2…` 编辑前后相同；8 槽单轮 `rows=8`，总时长 320 ns、末槽时间 280 ns；理论单槽窗口均值 `[0.7, 0.7, 0.7, 0.20502525316941672]`，第 4 槽首次返回 `0.7×(1−1/√2)`；选择器零回退 | 延迟返回 `maxDiff=1.1102230246251565e-16`；节点/连线/指纹精确一致 | `docs/architecture/cvsim-p3-network-probe.json` 的 `two` 段；`docs/architecture/cvsim-p3-network-two-path.png` | 不覆盖分数延时、工程 ADC；延时只能配置整数槽 | **通过** |
| **V02b 六路** | A2、A4、A6、A7 | 新页从空白搭建六相干源、四个分束器、两槽延时、相移、两个零差、两个保留和两个丢弃端；有限全历史 8 槽；核对终端绑定、两路读数、保留态均值和交叉协方差 | `python -m pytest tests/test_lab_network_run.py -q`；`node tests/lab_network_probe.mjs` | 18 实例 16 根线；峰值 22 模、槽末 18 模；不得受四路预设限制；读数与保留态对照 Python | 18 实例 16 线，峰值 22 模、末槽 18 模；8 槽全历史；两目标各 8 条读数共 16 行记录；保留态 8 个槽的 16 个稳定模式键（xxpp 顺序）均值/协方差与 Python 一致 | 读数 `maxDiff=0`；保留态均值 `meanDiff=0`、协方差 `covDiff=0` | `docs/architecture/cvsim-p3-network-probe.json` 的 `six` 段；`docs/architecture/cvsim-p3-network-six-path.png` | 只验证 8 槽冷启动全历史；长程保留态增长由预算评估覆盖，不在浏览器长跑 | **通过** |
| **V02b 四路星启版** | A1、A2、A6、A7 | 按 P2 网络从空白手搭 40 ns、4 个 10 dB 源、5 分束器、14 段损耗、4 个 0.95 效率通道、1/128 槽延时、4 个零差；x/p 两轴各 128+129 槽理论运行；核对 128/256/257 槽窗口；故障场景：延时 127 读出偏移仍 128、交换输出 A/B 损耗、真空极限、无损极限 | `python -m pytest tests/test_lab_network_run.py tests/test_tdm_network_io.py -q`；`node tests/lab_network_probe.mjs` | 33 实例 34 线；峰值 133 模、末态 129 模；四零化子顺序 `δp1,δx1,δp2,δx2`，八输出 `A_k,B_k,C_k,D_k,A_{k+1},B_{k+1},C_{128},D_{128}`；128/256 槽无完整基线窗口，257 槽首次完整；基线 dB 约 `4.869825497,4.869825497,4.869838577,4.869838577`；延时 127 最差约 `-3.349940485` dB 且末态 128 模；交换 A/B 损耗后 A/B 方差互换；真空约 0 dB，无损约 10 dB | 33 实例 34 线；x/p 各 257 槽均显示有效区间 `[128,257)`、结束槽不含、总时长 10280 ns；四卡片顺序和八输出顺序正确，A_0/B_0 方差 2.0789232491583776 / 2.0948726834731195；基线四条 dB `[4.869825496966695,4.869825496966695,4.869838577078525,4.869838577078525]`；延时 127 四条 `[-3.336836617282948,-3.349940484704078,-3.3499385139415168,-3.336834640565069]`，末槽 128 模；交换后四条仍在基线、A/B 方差互换为 2.0948726834731195 / 2.0789232491583776；真空四条 0 dB、A/B 方差 0.49999999999999994 与 0.49999999999999994；无损四条 10.000000000000044 dB、A/B 方差 2.5250000000000012；128 槽无窗口，256 槽标记 `incomplete` 且无 dB；界面标注真空归一化 2 与 dB 公式，输出卡片不显示 dB | 基线四条对夹具 `maxDiff=1.9539925233402755e-14`；A/B 方差 `maxDiff=1.7763568394002505e-15`；延时 127 `maxDiff=4.440892098500626e-15`；交换 `maxDiff=7.993605777301127e-15`、方差 `1.7763568394002505e-15`；真空对夹具 `2.410818666383218e-15`、对 0 `0`、方差 `3.3306690738754696e-16`；无损对夹具 `8.526512829121202e-14`、对 10 `4.440892098500626e-14`、方差 `1.3322676295501878e-15` | `docs/architecture/cvsim-p3-network-probe.json` 的 `xg` 段；`cvsim-p3-network-xingqi-baseline.png`、`-tap-swap.png`、`-vacuum.png`、`-lossless.png` | 只覆盖软件 P2 物理模型与计划内五场景；不据此认定真实设备达标；不包含 P4 封装/批次 | **通过** |
| **V14a 完整使用** | A4、A6、A7 | 三张图均从空白页单独搭建、保存、关闭、重开、校验、预热采集和查看；A7 另注入错误接线/起点、诊断定位、复制带外部引用、撤销重做、删除恢复、长显示名、6 类坏文件、预算不足、迟到结果、忙碌 409、取消、释放、窄窗口可达性 | `node tests/lab_network_probe.mjs`（119/119 checks，25 项 a7 检查）；`python -m pytest tests/test_lab_network_api.py tests/test_lab_network_run.py -q` | 重开后复现结果；能查到有效区间、单位、运行语义和错误位置；错误不丢当前画布/撤销栈；运行中修改设计旧结果标历史；并发返回忙碌且原任务继续；取消进入取消终态且释放可用；窄窗口无横向溢出且端口/长名/参数/结果可达 | 三张手搭图保存重开与运行均通过（共 119 checks，零失败）；A7 检查全部通过：扇出/重复驱动/经典输出起线/输入起点拒绝且画布保持 5 节点 4 线；未连接相移诊断“已定位：phase.in”；复制相移得到 `phase_copy` 并提示外部引用仍指向 `homodyne`；撤销/重做恢复完整节点/线；Delete 后 Ctrl+Z 恢复、Ctrl+Y 删除；长名 title/输入保留全名、显示省略号、ID 不变；6 类错误文件均提示原因且指纹 `3d907e6c…` 不变；错误文件后撤销栈仍回退编辑；预算 1 字节校验/运行拒绝并显示“预估 4656 + 预留 9216 = 13872 字节”；迟到结果保留旧 `run_id`、4000 条记录并显示历史横幅，重跑后新 `run_id`、16 条记录且横幅消失；忙 409 显示“已有运行任务占用计算资源”，原任务继续；取消后状态“取消”、取消按钮禁用、释放按钮可用；释放后界面“已释放”、结果区“等待结果数据...”、服务端 GET 404 `run_released`；释放后可再运行 8 槽 16 条记录；1280×900 `scrollWidth=1265`，760×900 `scrollWidth=745`，长名/theta `-0.7853981633974483`/端口 pending 按钮/16 行结果表可见；a7 控制台零错误、零外部请求；原生 select 零回退 | 节点/线/指纹/记录数/预算字节逐项精确；`scrollWidth` 均小于视口宽度加 1；A7 错误数组、console 数组、external 数组均为空 | `docs/architecture/cvsim-p3-network-probe.json` 的 `a7` 段；`docs/architecture/cvsim-p3-a7-narrow.png`、`cvsim-p3-network-*.png` | 不做 P4 的器件封装、机器配置、批次管理、暂停续跑、检查点和分支存储；窄窗口只测 760×900 与 1280×900，不承诺手机布局；P3A 的旧工作台入口不改变旧页 `circuit_v1` 协议 | **通过** |
| **V13b 计算评估** | B1、B2、B3、B4 | 在独立基准脚本中复跑 133 模整槽/长程、目标统计、窗口、归档、采样、分组结构推演、合并/扫描微基准，以及 1157 模展开预算评估 | `python -m pytest tests/test_tdm_p3_benchmark.py tests/test_tdm_group_probe.py -q`（17 passed）；`python -m benchmarks.benchmark_tdm_p3 --profile smoke --output .probe-p3-bench/smoke.json`；`OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 OMP_NUM_THREADS=1 python -m benchmarks.benchmark_tdm_p3 --profile full --repeats 3 --budget-bytes 536870912 --time-budget-s 300 --output docs/architecture/cvsim-p3-benchmark-report.json` | 报告区分 `estimated/measured/rejected/not_run/failed`，单因素对照逐项成立；物理对账通过；分组表与计划第 1 节一致；1157 模单矩阵 42,836,768 B、三份额外临时副本 128,510,304 B、内核估算峰值 171,347,072 B；大展开仅在预算和时间允许时显式运行，否则标记未运行并给出拒绝依据 | full 报告 19 个用例中 15 个 `measured`、4 个长程组合 `not_run`，wall 747.57 s；133 模 257 槽 x 零化子 `local/slot/bounded` 槽中位 0.0276481 s、槽 P95 0.0350388 s、整程中位 7.42288 s；同配置 `dense` 槽中位 0.0950327 s、整程中位 25.5426751 s（约 3.44×）；`strict→slot` 四槽整程中位比约 0.073，固定 `slot/bounded` 下 `dense/local` 整程比约 2.54；八输出与两零化子整程比约 0.997；514 槽固定窗口整程中位 14.7086474 s，逐槽滑窗 54.2194115 s（槽中位约 4.39×），滑窗在途峰值 129、槽末 128；257/514/1028 固定窗口同起点结果最大差 0；采样两路 8 个唯一读数键、四路 16 个；分组探针复现计划表（两路 192 B、六路 1280 B、星启第 0 槽 5216 B、星启 127/128/256/513/1027 槽 566048 B）；星启稳态单组无分组存储收益；1157 模按 10 个校准探针估算约 60,371.56 s，超过 300 s 时间预算，状态 `rejected / not_run / time_budget_exceeded`、`allocation_attempted=false`，最大实际完整展开 131 模，回退证据为 133 模有界流式 257 槽物理核对 | 物理对账最大差：零化子/投影 dB `1.9539925233402755e-14`；端口方差 `1.7763568394002505e-15`；八输出投影 dB `1.1546319456101628e-14`；均值 `0.0`；4 槽 dense/local 末态协方差差 `1.665e-16`；窗口投影协方差 `1.22e-15` | `docs/architecture/cvsim-p3-benchmark-report.json`；`tests/test_tdm_p3_benchmark.py`、`tests/test_tdm_group_probe.py` | 4 个长程严格/组合用例未运行并在报告列明原因；1157 模完整展开未执行（时间预算拒绝），不是物理对账通过；分组仅为结构估算与复制/扫描微基准，没有完整分组执行器，不宣布整机加速；峰值数字为 Windows 隔离子进程 psapi 观测和内核估算，不是跨平台 RSS 证明 | **通过** |

### 3.1 关键物理与交互数值摘录

- 两路循环延迟返回：理论窗口 `start=0..3` 的均值依次为 `0.7, 0.7, 0.7, 0.20502525316941672`，
  第 3 槽首次出现回波 `0.7×(1−1/√2)`，证明槽 0 写入模式在槽 3 返回。
- 四路星启版零化子顺序固定为 `δp1, δx1, δp2, δx2`，x/p 两轴各用独立设置，四张理论卡片区间均为
  `[128, 257)`，结束槽不含；输出顺序为 `A_k,B_k,C_k,D_k,A_{k+1},B_{k+1},C_{128},D_{128}`。
- 四路基线实际 dB 为 `[4.869825496966695, 4.869825496966695, 4.869838577078525, 4.869838577078525]`，
  A_0/B_0 方差为 `2.0789232491583776 / 2.0948726834731195`，均满足夹具 `atol=1e-10`、`rtol=0`。
- 星启真空极限（四个源 `r=0`，保留 14 段损耗和 0.95 效率）得到四条 0 dB、A/B 方差约 0.5；
  无损极限（18 个损耗/效率参数置 0 dB / 1.0，恢复 10 dB 压缩）得到四条 10.000000000000044 dB、
  A/B 方差 2.525。两个极限均通过界面真实输入完成并留有截图。
- A7 预算明细：`预算 1 字节；预估 4656 + 9216 = 13872 字节`；错误文件加载失败后当前指纹和撤销栈保持；
  释放后服务端状态查询返回 404，错误码为 `run_released`。

## 4. 浏览器验收证据与截图

| 证据 | 内容 |
|---|---|
| `docs/architecture/cvsim-p3-network-probe.json` | 119/119 checks 通过，`selectFallbacks=0`；浏览器 `Edg/159.0.4402.55`，视口 1440×900；包含 `two`、`six`、`xg`、`a7`、`old` 证据段与全部检查明细 |
| `docs/architecture/cvsim-p3-network-two-path.png` | 两路循环画布与结果 |
| `docs/architecture/cvsim-p3-network-six-path.png` | 六路网络画布与结果 |
| `docs/architecture/cvsim-p3-network-xingqi-baseline.png` | 四路星启版基线 x 轴理论结果 |
| `docs/architecture/cvsim-p3-network-xingqi-tap-swap.png` | 交换输出 A/B 损耗后的零化子与方差结果 |
| `docs/architecture/cvsim-p3-network-xingqi-vacuum.png` | 真空极限约 0 dB |
| `docs/architecture/cvsim-p3-network-xingqi-lossless.png` | 无损极限约 10 dB |
| `docs/architecture/cvsim-p3-a7-narrow.png` | 760×900 窄窗口下长名称节点、参数与结果表可达性 |

旧工作台回归探针结果（均使用 `tests/probe_env.mjs` 的隔离端口和临时 profile，未干扰现有服务）：

- `node tests/lab_interaction_probe.mjs`：8/8 通过，全部布局零读取与扫描选项保持。
- `node tests/lab_undo_probe.mjs`：11/11 通过，撤销/重做与 JSON 编辑链路正常。
- `node tests/lab_staff_probe.mjs`：40/41 通过；失败项为既有断言
  `palette: 3 groups 门/通道/测量 (ADR-0014: 源组已退役), op order kept`，实际托盘为 3 组、
  14 项（9 门 `squeeze,phase,fourier,displace,beamsplitter,mz,two_mode_squeeze,cz,cx` +
  3 通道 `loss,amplifier,phase_noise` + 2 测量 `heterodyne,homodyne`），旧探针仍按 11 项
  （7/2/2）断言，且 `cz/cx/phase_noise` 是 HEAD 已有 `ops.js` 条目，本轮 P3A 未改动托盘集合。
  该项作为既有旧探针期望与现有代码不一致记录，不阻塞 P3A 新旧工作台主链路。
- 第一次串行后台复跑时 `lab_interaction_probe.mjs`、`lab_undo_probe.mjs`、`lab_staff_probe.mjs`
  曾出现 CDP `Network.clearBrowserCache` 30 s 超时，单独重跑后分别通过（staff 仅保留上述既有断言失败），
  记录为本地 headless Edge 启动抖动，不是页面逻辑失败。

## 5. P3B 详细结论与优化建议

完整数据见 `docs/architecture/cvsim-p3-benchmark-report.json`。以下是用于判断 P4/P6A 投入的结论：

1. **133 模稳态耗时主因是逐事件开销和物理性校验，不是局部门矩阵更新。**
   相同 `local/slot/bounded` 下，257 槽 x 零化子槽中位 0.0276481 s；切到 `dense` 为 0.0950327 s
   （约 3.44×），而在四槽阶梯中 `local/strict/full` 与 `dense/strict/full` 的整程中位比约 1.013。
   `strict→slot` 的整程中位比为 0.073，说明校验频率是最大单因素。报告因此明确不能把
   `strict→slot` 的提速归给局部门。
2. **目标统计和目标窗口开销已分离。** 同一理论入口下 2 个零化子与 8 个输出的整程比 0.997，
   八输出投影回两零化子的协方差最大差约 `1.22e-15`；514 槽固定窗口整程中位 14.7086474 s，
   逐槽滑窗 54.2194115 s（槽中位约 4.39×），滑窗在途 129/槽末 128，报告保留两种口径。
   257/514/1028 固定窗口在起点 128 的结果协方差和均值差为 0，514 与 1028 槽无待处理尾段
   分别为 257 和 771 槽。
3. **内存分账。** 257 槽有界基例与显式归档例活跃数组字节同为 534,576 B（协方差 532,512 B、
   均值 2,064 B）；归档 257 个交付块的 moment 数组仅 48 B，单独列账，不计入运行时活跃态。
   独立子进程峰值分别为 58,896,384 B（基例）、63,361,024 B（归档例）、60,723,200 B（514 滑窗）。
4. **分组结构结论。** 按计划第 1 节表格逐项复现：两路第 7 槽分组协方差 192 B / 单矩阵 512 B；
   六路第 7 槽 1,280 B / 15,488 B；星启第 0 槽 5,216 B / 566,048 B；星启 127、128、256、513、
   1027 槽均为单组 133 模 566,048 B，稳态没有存储或检查收益。星启基线 1028 槽推演有 4240 次
   不同组合并、900 次同组合并，已测组对覆盖约 91.0%，估算复制成本合计约 1.935 s，最坏实测额外
   峰值 568,176 B；六路 32 次合并估算约 0.00108 s，两路 8 次约 0.00027 s。没有完整分组执行器，
   报告不宣布整机加速。
5. **1157 模完整展开。** `257×4+129=1157` 模，单矩阵 `32×1157²=42,836,768 B`，三份额外临时副本
   `128,510,304 B`，内核估算峰值 `171,347,072 B`（不是整进程峰值）。内存预算 512 MiB 可容纳，
   但 10 个校准探针给出的时间系数 `1.16988e-4 s/(mode²·slot)` 加 1.5 安全系数后估算约
   `60,371.56 s`，超过 300 s 时间预算，因此大展开标记 `rejected / not_run / time_budget_exceeded`、
   `allocation_attempted=false`；实际完整展开只跑到 131 模（四源小网络 32 槽，耗时 4.917 s），
   10 个小探针末态/事件/读数对账通过，并明确 `is_moment_result=false`。回退证据为该报告中的
   133 模有界流式 257 槽结果和通过的无条件零化子物理核对。
6. **P6A 方向建议。** 维持当前单组稠密存储和局部门实现，不在 P3 引入自动分组；后续若继续优化，
   优先研究校验频率、逐槽删模/状态复制和其他稳态热点（剖析显示冷启动槽函数自身耗时合计约
   0.03479 s，稳态第 128 槽约 0.04907 s，主要类别为 other/门/删模/矩递推/校验，热点函数含
   `eigvalsh`、`apply_local_gate_inplace`、`is_physical`），并以本报告同一套单因素对照复测。

## 6. 全量回归与质量门

命令在仓库根目录执行，区分既有警告与新增失败；正式 P3B 测量已在独立轮次完成，避免与浏览器、
全量测试争用 CPU。

| 检查 | 命令 | 结果 |
|---|---|---|
| Ruff | `uv run --no-sync ruff check .` | 通过，`All checks passed!` |
| Mypy | `uv run --no-sync mypy cvsim/` | 通过，`Success: no issues found in 89 source files` |
| Node 全量 leaf | `node --test tests/*.test.mjs` | 15 个文件，233 passed、0 failed |
| 网络浏览器探针 | `node tests/lab_network_probe.mjs` | 119/119 checks 通过，报告已写回 `docs/architecture/cvsim-p3-network-probe.json` |
| 旧浏览器探针 | `node tests/lab_interaction_probe.mjs`、`node tests/lab_undo_probe.mjs`、`node tests/lab_staff_probe.mjs` | 8/8、11/11、40/41；staff 唯一失败为既有托盘期望 11 项与实际 14 项不一致，详见第 4 节 |
| 打包静态资源 | `uv build --wheel --out-dir .probe-p3-build` 后核对 wheel 内容 | `cvsim-0.1.0-py3-none-any.whl` 含 `cvsim/lab/static/` 下 28 个文件，包含 `network.html/css/app/canvas/graph/params/results` 与旧 `index.html/app.js/editor.js/staff.js` 等；`pyproject.toml` 的 `"cvsim.lab" = ["static/*"]` 覆盖新文件 |
| Python 全量测试 | `uv run --no-sync python -m pytest tests/ -q --tb=short` | 见下方最终记录 |
| 空白与工作区 | `git diff --check`、`git status --short --branch` | 见下方最终记录 |

### 6.1 新增测试与全量回归记录

- 新增 P3A 测试文件：`tests/test_tdm_network_io.py`（8 项）、`tests/test_lab_network_run.py`（13 项）、
  `tests/test_lab_network_api.py`（7 项）、`tests/network_graph.test.mjs`、
  `tests/network_params.test.mjs`、`tests/network_results.test.mjs`。
- 新增 P3B 测试文件：`tests/test_tdm_p3_benchmark.py`（9 项）、`tests/test_tdm_group_probe.py`（8 项）；
  两项专项命令共 17 passed。
- 全量 pytest 最终结果：`uv run --no-sync python -m pytest tests/ -q --tb=short` →
  **`2100 passed, 12 skipped, 7 warnings in 756.18s (0:12:36)`**，退出码 0。
  首轮全量曾在无 `PYTHONUTF8` 环境下出现 1 项失败
  （`tests/test_tdm_p3_benchmark.py::test_expanded_result_is_not_moment_result`，子进程标准输出
  含中文时按 UTF-8 解码触发 `UnicodeDecodeError`，报告 `failed / child_process_failed`）。
  已在 `benchmarks/benchmark_tdm_p3.py` 为隔离子进程统一注入 `PYTHONUTF8=1`、
  `PYTHONIOENCODING=utf-8` 并改为 ASCII JSON 输出，父进程解码增加容错；该文件单独复跑
  `8 passed`，P3B 两项专项命令合计 `17 passed`，随后全量重跑得到上述 2100 项全过。
- 收尾清理：删除 `.probe-network-smoke/`、`.probe-p3-bench/`、`.probe-p3-build/`、
  `docs/architecture/cvsim-p3-quick-probe.json` 及临时浏览器 profile；保留正式报告与截图。
- 未提交、未推送 Git；最终 `git status --short --branch` 应仅包含 P3 正式源码、测试、文档与报告。

## 7. 文档与代码冲突/偏差清单（必须保留）

1. **释放后的 404 错误码**：计划与旧描述只写“任务不存在或过期分别可辨”，代码实际在释放后以
   tombstone 返回 404 `code="run_released"`（`cvsim/lab/network_jobs.py::_lookup_locked`），
   未释放且不存在的 run 才返回 `run_not_found`。浏览器探针按实际 `run_released` 断言并记录。
2. **托盘数量与旧探针期望**：旧 `tests/lab_staff_probe.mjs` 预期 Gaussian 托盘 3 组 11 项
   （7/2/2），实际 `cvsim/lab/static/ops.js` 与页面托盘为 3 组 14 项（9 门/3 通道/2 测量，
   含 `cz`、`cx`、`phase_noise`）；这些条目在 HEAD `2095d3b` 已存在，不是本轮 P3A 引入。
3. **旧工作台引用增益输入类型**：旧页引用编辑新增 `$ref` 与 `gain` 显式输入；`gain` 使用
   `type="text"` 加 `inputMode="decimal"`，以便输入非法内容时就地报“增益必须是有限数值”而
   不改变已有值。原有 `updateParam` 对复数和引用的只读保护保留，旧 `circuit_v1` 的 `$ref`
   按名称解析，新 `optical_network_v1` 的读出引用按稳定实例 ID 绑定，两者不直接互换。
4. **`docs/vision-gaussian-lab-ui.md` 的历史状态口径**：文档顶部旧状态只写 L0–L5 + F7，且 §2.2
   原写“Bosonic UI 仍砍”，而 §6.2 和 `cvsim/lab/schema.py` 已解锁 Bosonic 后端；本轮更新了
   §2.2、§6.2（补充 P3A 可使用的 `cvsim.tdm` 公开模块）、§6.4 与 changelog，以代码为准。
5. **`tests/README.md` 数量口径**：原表写 pytest 110、node leaf 12、CDP 探针 11；本轮实际
   为 146 个 `test_*.py`、15 个 `*.test.mjs`、13 个 `lab_*_probe.mjs`，已更新表格并补充
   `lab_network_probe.mjs` 说明。
6. **`--time-budget-s 300` 与 full 报告总墙钟 747.57 s**：前者用作 1157 模大展开单次评估的
   时间预算阈值，后者是 15 个计时/采样用例和分组探针的完整墙钟总耗时；报告 `expansion` 中
   `time_budget_s=300` 只参与大展开接受判断，二者不是同一指标。
7. **P3B 计划中的长程组合取舍**：计划允许“长程只跑可承担组合”，full 报告将 4 个严格校验或
   稠密长程组合标记 `not_run` 并在 `skipped_cases` 写明原因，未伪造耗时；这符合计划第 3 节
   B2/B1 的跳过原因要求，V13b 的通过结论以已实测 15 个用例、完整物理对账和预算拒绝证据为范围。

## 8. 放行结论与后续边界

- **P3A**：自由光路工作台的两路循环、六路网络、四路星启版和旧五线谱回归均有真实浏览器、
  真实指针/键盘/文件/下载证据，119/119 网络探针检查通过，Node 233 项通过，打包静态文件齐全，
  P3A 具备进入 P4 的条件；P3A 的界面和 `optical_network_v1` 可独立回退，旧工作台入口和协议保留。
- **P3B**：133 模整槽/长程、目标统计、窗口、归档、采样、分组结构、合并/扫描和 1157 模预算评估
  证据齐全；4 个长程组合和 1157 模完整展开明确标记未运行及原因，未将结构估算或预算拒绝冒充
  整机加速或物理实测通过。P3B 为后续 P6A 提供“维持单组稠密存储、优先研究校验/逐槽热点”的
  实测依据。
- 本轮只做 P3，未提前开发 P4，未实现自动分组、缓存或近似，未提交、未推送。
