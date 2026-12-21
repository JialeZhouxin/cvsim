# CVSim P8 开发提示词

```text
先读 AGENTS.md、docs/cvsim-system-architecture.md 和 docs/architecture/cvsim-p7-baseline.md，核对当前工作区的 P7 实现，按 docs/superpowers/plans/2026-12-19-cvsim-p8.md 分批开发并验收 P8。

先接通信号端口、工程器件和积分窗，再验证实际交付的窗值能按时改变后续光学相移和读数。完成共享本振、检查点恢复、分支重算和画布验收。用独立全量结果核对 V11b，不能只看控制日志。

先写测试再实现，Python 全量回归串行分批。证据和未通过项写入 docs/architecture/cvsim-p8-baseline.md。保留已有改动，不提交、不推送，全程中文。
```
