# CVSim P4 开发提示词

~~~text
请先读 AGENTS.md、docs/cvsim-system-architecture.md 和 docs/architecture/cvsim-p3-baseline.md，再按 docs/superpowers/plans/2026-12-16-cvsim-p4.md 和同目录 2026-12-16-cvsim-p4b.md 开发并验收 P4。

复用现有画布和 TDM 内核，先完成组合器件封装、展开和两种 MZI 对账，再实现虚拟机器、重复实验、暂停恢复、检查点、未来控制分支与导出。保留旧文件、五线谱和 P3 临时运行。

先写测试再实现。跑真实浏览器、进程重启、故障注入和全量回归，把 V03a、V08b、V10b、V14b 的证据与未验证项写入 docs/architecture/cvsim-p4-baseline.md。只做 P4，保留已有改动，不提交、不推送，全程用中文。
~~~
