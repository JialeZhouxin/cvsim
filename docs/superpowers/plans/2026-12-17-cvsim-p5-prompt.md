# CVSim P5 开发提示词

```text
先读 AGENTS.md、docs/cvsim-system-architecture.md 和 docs/architecture/cvsim-p4-baseline.md，按 docs/superpowers/plans/2026-12-17-cvsim-p5.md 及同目录 2026-12-17-cvsim-p5b.md 开发并验收 P5。

复用现有画布、TDM 内核和实验库。先做时间模与亚槽延时，再接强本振、探测带宽、ADC、可见后验和因果前馈，最后验证暂停恢复、导出和浏览器主流程。保留旧实验兼容性，禁止重复计噪、使用隐藏读数控制或把合成参数当实测。

先写测试再实现。跑全量回归，把 V03b、V08c、V09a、V09b 的证据和未验证项写入 docs/architecture/cvsim-p5-baseline.md。只做 P5，保留已有改动，不提交、不推送，全程用中文。
```
