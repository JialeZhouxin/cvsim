# P2 T6 独立采样预声明（V06c）

本文件在运行正式统计实验之前写下；正式报告保存于
[`cvsim-p2-sampling-report.json`](cvsim-p2-sampling-report.json)，本文件的
参数与判定规则不在看过正式结果后修改。

## 固定输入与随机身份

- 参考场景：星启版 `baseline`（四源 10 dB、14 段损耗、效率 0.95、短臂 1 槽、
  长臂 128 槽、读出偏移 128）。运行 `[0,257)`，有效窗口为 `k=128`，
  结束槽（排他）`257`。
- 固定四个采集组（每组等量独立重复）：
  | 组 | 源压缩 | 测量象限 | 组种子（`--seed 0`） | repeat |
  |---|---|---:|---:|---|
  | squeezed_x | 四源 baseline | x（零差角 0） | 0 | 0..4095 |
  | squeezed_p | 四源 baseline | p（零差角 π/2） | 1 | 0..4095 |
  | vacuum_x | 同链路/同损耗/同延时，仅四源压缩置 0 | x | 2 | 0..4095 |
  | vacuum_p | 同上 | p | 3 | 0..4095 |
- 每轮独立冷启动。每轮实际采样同一窗口的八个零差事件
  `A_k, B_k, C_k, D_k, A_{k+1}, B_{k+1}, C_{k+N}, D_{k+N}`（按事件键），
  同一轮同轴目标共享这些读数；其余零差输入在该固定线性、无反馈网络中按迹丢弃。
- 随机数按 P1 的事件身份 `event_rng(seed, repeat, "homodyne", readout_key)` 生成；
  组由不同种子区分，轮次由 `repeat` 区分。批处理共享条件协方差与增益，逐轮保留
  独立条件均值；实现见 `cvsim/tdm/sampling.py::sample_batches`。

## 统计量与联合区间

- 每条零化子按架构 §13.4 的固定六项组合逐轮形成实际读数线性组合，再跨
  4096 个独立轮次用 `ddof=1` 估计样本方差。
- 对固定设置、无漂移、组间独立的高斯样本，使用样本方差比
  `r_hat = s_signal^2 / s_vacuum^2` 与 F 分布区间。整体显著性 `alpha=0.05`，
  四条报告同时覆盖，Bonferroni 每尾 `alpha/(2*4)=0.00625`：
  `[r_L,r_U] = [r_hat/F_{1-alpha/8}, r_hat/F_{alpha/8}]`，
  `[D_L,D_U] = [-10 log10 r_U, -10 log10 r_L]`。
  自由度均为 `4096-1=4095`；在比值 1 处预期区间半宽约 0.339 dB。
- 固定顺序：`delta_p_1`、`delta_x_1`、`delta_p_2`、`delta_x_2`。

## 判定规则与样本量依据

- 样本量取 **每组 4096 次**（计划建议的 1024/4096/8192 档中的中间档）。
  本机实测批量采样单组 1024 轮约 11.4 s、4096 轮约 26.9 s（单批 4096，
  257 槽，窗口八事件）；四个约 107 s，加理论参照与开销可接受。因此预先选择
  4096 轮，对应比值 1 处约 0.339 dB 的联合区间半宽。
- **预先判定**：四条区间全部有效，且四条无条件理论 dB 全部落在各自区间内，
  记为 `consistent_with_theory`；任一条无效记为 `invalid_statistics`；任一条
  超界记为 `outside_joint_interval_review_required`，归档并先检查单轮条件态、
  权重、随机独立性与真空链路，不换种子重挑结果、不用后续批次替换本次报告。
- 同时保存实际种子、repeat 编号映射、批大小、实际事件读数键、每条组合的有效数、
  丢失数和原因，以及理论值、采样方差、dB 点值、区间上下端和覆盖结果。

## 复现命令

```powershell
uv run --no-sync python -m examples.tdm_xingqi --mode sample --case baseline --slots 257 --repeats 4096 --seed 0 --batch-size 4096 --output docs/architecture/cvsim-p2-sampling-report.json
```

该示例命令同时运行同一场景的无条件理论参照并写入报告的 `theory` 字段。
