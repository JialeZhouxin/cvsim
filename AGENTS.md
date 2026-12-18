# cvsim 协作规则

- 始终用中文沟通，尽量用大白话，先说结论。
- 开始前读 `CONTEXT.md` 统一术语，解释前读 `user-model.md` 了解沟通偏好。不熟悉的模块先查 `.pi/dreaming/_index.md`。这些本地资料和 Trellis 工具在当前环境缺失时可跳过。
- 当文档与现有代码存在冲突时，应遵循代码的写法，并在最后回复中列出发现的所有冲突点。
- 改代码前后各用 `gh run list --limit 3` 查看 CI，失败时用 `gh run view <run-id> --log-failed` 查原因。核对提交号，按改动范围在本地验证，区分已有问题和本次引入的问题。
- 一次性探针和审计脚本放在仓库根目录的 `.probe-<名字>/` 或 `.scratch-<名字>.py`。汇报前删除本次脚本和探针生成的临时文件、目录。

## 按需查阅

- 启动和验证见 [README](README.md)、[测试与浏览器探针](tests/README.md) 和 [CI 配置](.github/workflows/ci.yml)。
- 测试运行与内存：全量 Python 回归按 [分批运行 pytest](docs/agents/batched-pytest.md) 串行分批执行，避免单进程内存高水位；不要一次跑完整个 `tests/`。
- 修改模块先读对应设计文档，[Gaussian](docs/vision-gaussian-simulator.md)、[Fock](docs/vision-fock-simulator.md)、[Bosonic](docs/vision-bosonic-simulator.md)、[MBQC](docs/vision-mbqc-simulator.md)、[Lab](docs/vision-gaussian-lab-ui.md)。
- 设计约定见 [领域文档指引](docs/agents/domain.md)、[架构决策](docs/adr/) 和 [API 稳定性](docs/api-stability.md)。评审时读 [代码评审指南](CODE_REVIEW_GUIDE.md)。
- 用 `gh` 管理 [GitHub Issues](docs/agents/issue-tracker.md) 和 [分类标签](docs/agents/triage-labels.md)。部署前读 [服务器说明](docs/agents/server.md)。

<!-- TRELLIS:START -->
# Trellis Instructions

These instructions are for AI assistants working in this project.

This project is managed by Trellis. The working knowledge you need lives under `.trellis/`:

- `.trellis/workflow.md` — development phases, when to create tasks, skill routing
- `.trellis/spec/` — package- and layer-scoped coding guidelines (read before writing code in a given layer)
- `.trellis/workspace/` — per-developer journals and session traces
- `.trellis/tasks/` — active and archived tasks (PRDs, research, jsonl context)

If a Trellis command is available on your platform (e.g. `/trellis:finish-work`, `/trellis:continue`), prefer it over manual steps. Not every platform exposes every command.

If you're using Codex or another agent-capable tool, additional project-scoped helpers may live in:
- `.agents/skills/` — reusable Trellis skills
- `.codex/agents/` — optional custom subagents

Managed by Trellis. Edits outside this block are preserved; edits inside may be overwritten by a future `trellis update`.

<!-- TRELLIS:END -->
