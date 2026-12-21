# tests/fixtures/p7 — P7 合成输入与来源

全部参数为合成参数，仅用于软件验证，无实测数据。

- `adc_voltage_project.json`：由 `tests/fixtures/p5/receiver.json` 派生的两路循环网络。
  - 网络：`src` 相干源 `alpha = [1.0, 0.0]`，50:50 分束器 `theta = -pi/4`，输出一路进入
    `hd` 零差接收链，另一路经 3 槽延时 `dly` 回到分束器；`dly` 名义延时 3 槽、
    `deviation_s = 1e-10`、参考面 `delay_out`。
  - 时钟与采样：40 ns 槽周期，1 GS/s（每槽 40 点），`clock_v1` 合成时钟，无抖动/漂移。
  - 接收链 `hd`：分束器 `T = 0.5`，两路单管响应度 `2e-8 A/W`、极性 `+1`，跨阻
    `1000 Ω`，单极点带宽 100 MHz，输出单位 `V`（`synthetic-v1` 标定），参考面
    `optical_input`；本振 1 mW、1.55 μm、`matched = true`。
  - ADC：8 位 ±5 V 等宽编码、带饱和、`delivery_latency_s = 2 ns`；工程交付延迟
    `3 ns`，所以槽结束后的交付时刻为 +5 ns。
  - 积分窗：`full = [0, 40) ns` 与 `inner = [10, 30) ns`；波形保留（`retain_waveforms = true`）。
  - 运行默认：采样模式、`acquisition_slots = 8`、`seed = 0`、`repeat = 0`、无预热。
- 期望值不写入夹具，由测试中的独立手算（加权积分、ADC 码字反算、连续会话重跑）生成，
  避免用待测实现自己当参照。
