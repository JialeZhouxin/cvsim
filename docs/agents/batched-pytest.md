# 全量 pytest 分批运行说明

适用仓库：`cv-photonic-notes`（Windows 开发机 16 GB 物理内存，`.venv` Python 3.13 + numpy 2.5.1）。

## 结论

全量 Python 回归**不要在一个 pytest 进程里跑完**。按测试文件列表均衡拆成约 6 批，
每批约 400–430 条测试、串行执行，每批结束进程退出后再启动下一批：

- 降低单个 Python 进程的 RSS 高水位和内存碎片；
- 每批结束把内存归还系统，避免长时间后台运行后因空闲内存不足被系统终止；
- 失败只影响当前批次，修复后只需重跑当前批或相关测试文件。

2026-12-18 实测：`pytest tests/ -q --tb=short` 单进程运行到约 12% 时被 Claude Code
因“会话空闲期间系统严重内存不足”停止（killed，非测试失败）；改为 6 批串行后
**2281 passed, 12 skipped**，累计约 14m43s，无失败。12 个 skip 是 `thewalrus`
未安装导致的既有跳过。逐批明细见
`docs/architecture/cvsim-p5-baseline.md` 第 4 节。

## 为什么测试会消耗较多内存

1. **大数组峰值叠加**：Gaussian 协方差、Fock/Bosonic 截断态、零差网格、hafnian
   及部分大矩阵测试会在单个测试中分配较大的 NumPy 数组。
2. **Python/NumPy 分配器不立即归还页面**：对象释放后进程 RSS 往往保持在历史峰值附近，
   多个重型测试累积后单进程水位偏高。
3. **单进程累积导入与缓存**：pytest 会一次性导入全部测试模块和 `cvsim` 子模块，
   模块级缓存、夹具和测试状态都留在同一进程内。
4. **本机空闲内存偏紧**：16 GB 机器在后台工具或浏览器探针运行后可用物理内存可能只有
   2–3 GB；单进程全量测试在高水位阶段更容易触发系统内存压力。

分批运行不是修复测试失败，而是控制资源峰值；不能因为某批失败就跳过其余批次。

## 推荐做法

### 1. 按测试数量均衡分批

先收集每个测试文件的用例数，再按累计约 420 条切分。下面命令在 Git Bash、
仓库根目录运行，收集后串行执行每个批次；任一批失败会立即返回非零退出码：

```bash
uv run --no-sync python - <<'PY'
import collections
import glob
import subprocess
import sys

collected = subprocess.run(
    ["uv", "run", "--no-sync", "python", "-m", "pytest", "tests/", "--collect-only", "-q"],
    capture_output=True,
    text=True,
    encoding="utf-8",
).stdout
counts = collections.Counter()
for line in collected.splitlines():
    if "::" in line:
        counts[line.split("::", 1)[0].replace("\\", "/")] += 1

files = sorted(f.replace("\\", "/") for f in glob.glob("tests/test_*.py"))
batches, current, total = [], [], 0
for path in files:
    if current and total + counts[path] > 420:
        batches.append((current, total))
        current, total = [], 0
    current.append(path)
    total += counts[path]
if current:
    batches.append((current, total))

for index, (paths, count) in enumerate(batches, 1):
    print(f"=== batch {index}/{len(batches)}: {count} tests / {len(paths)} files ===")
    result = subprocess.run(
        ["uv", "run", "--no-sync", "python", "-m", "pytest", *paths, "-q", "--tb=short"]
    )
    if result.returncode != 0:
        sys.exit(result.returncode)
PY
```

也可以手动按 `tests/test_*.py` 字母序分成 6 组，每组约 400–430 条，保持同样原则：
**一次 pytest 进程只跑一批，批次之间串行**。

### 2. 运行纪律

- 跑全量回归前关闭或等待浏览器探针、uvicorn 服务和多余 Edge 进程结束，避免与测试争内存。
- 不把全量测试放到会话空闲时长时间后台运行；优先前台逐批执行。
- 某批失败时先看失败文件，修复后重跑该文件或该批；不要直接跳过失败批。
- 临时目录、探针报告和本次生成的临时数据库在核对证据后及时清理。
- 不要因为单进程被内存压力终止就判断“测试失败”；按批次重跑确认。

## 与其他文档的关系

- 测试文件说明和浏览器探针入口：`tests/README.md`
- P5 全量分批实测证据与限制：`docs/architecture/cvsim-p5-baseline.md`
- 协作规则引用：`AGENTS.md`
