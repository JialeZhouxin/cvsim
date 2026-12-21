# CVSim P7 开发提示词

```text
先读 AGENTS.md、docs/cvsim-system-architecture.md 和 docs/architecture/cvsim-p6-baseline.md，核对当前代码，按 docs/superpowers/plans/2026-12-18-cvsim-p7.md 分批开发并验收 P7。

先打通真实 ADC 配置和已存波形换窗，再做重算预览、局部精算、前馈分支和结果对比，最后补齐资源与浏览器验收。保护父实验，默认严格全量，逐项与独立参照对账。近似和跨表示只复核支持范围。

先写测试再实现，Python 全量回归按仓库规则串行分批。把证据、失败和未验证项写入 docs/architecture/cvsim-p7-baseline.md。保留已有改动，不提交、不推送，全程中文。
```
