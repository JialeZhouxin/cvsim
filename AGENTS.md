uv run python -m cvsim.lab可拉起后端 FastAPI 和前端静态页 http://127.0.0.1:8000 。

Edge headless 已能用（C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe）

始终用中文与我沟通，并且最好用大白话回答我问题。

浏览器探针生成的临时的 .probe*\ 文件使用完了就要删除。

一次性探针/审计脚本写在仓库根 `.probe-<名字>/` 或 `.scratch-<名字>.py`（两种都已
gitignore），跑完先删再报告。「跑完」指的是你汇报结论的那一刻，不是下个会话。
 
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

## 认知校准（读 AGENTS.md 必读）

- **术语**（说什么）：[CONTEXT.md](./CONTEXT.md)
- **用户模型**（怎么讲）：[user-model.md](./user-model.md) — 解释前读用户模型，按已知/不确定适配表达（规则在全局技能 `user-model` 内：protocol.md）

## 提交前先看 CI，再动手

改代码前、改完各跑一次 `gh run list --repo JialeZhouxin/cvsim --limit 3`，用
`--log-failed` 看具体报错。**先分清"本来就红"和"我弄红的"** —— 2026-10 期间
master 连续 15 次 run 只有 1 次 green，agent 在本地看到 mypy 报错却判断成
"pre-existing，报告一下"，而 CI 已经为同一行红了好几天。本地复现同款命令：

```bash
uv run --no-sync mypy cvsim/                  # CI: Type Check job
uv run --no-sync ruff check cvsim/ tests/ examples/ scripts/
uv run --no-sync python -m pytest tests/ -q   # CI: Test job
node --test tests/*.test.mjs                  # CI: Frontend job
```

## 知识在哪（按需读，不要全量读）

- **代码评审标准**（judgement call：跨文件一致性、物理正确性、心理安全）：
  [CODE_REVIEW_GUIDE.md](./CODE_REVIEW_GUIDE.md) —— 评审阶段读，写代码时不用读。
- **历史决策与踩坑记忆**（88 条，含 API 签名约定、Lab 启动坑、子代理沙箱限制）：
  [.pi/dreaming/_index.md](./.pi/dreaming/_index.md) —— 开始一个不熟的面之前先 grep 这个索引，
  比 `grep cvsim/gaussian` 快得多。

## Agent skills

### Issue tracker
Issues 跟踪在 GitHub Issues（repo `JialeZhouxin/cvsim`），用 `gh` CLI。见 `docs/agents/issue-tracker.md`。

### Triage labels
五角色默认标签，字符串 = 角色名。见 `docs/agents/triage-labels.md`。

### Domain docs
单上下文：根 `CONTEXT.md` + `docs/adr/`。见 `docs/agents/domain.md`。

### Deploy target
公网部署环境（Oracle Cloud，`ssh oracle1`，498 MiB 内存有特殊性）。见 `docs/agents/server.md`。
