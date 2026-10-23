# Deploy target: Oracle Cloud 服务器

本仓库有一个长期运行的部署环境，用于在云端跑完整的测试套件、提供 Lab 的 Web 服务，以及脱离本机做长时间计算。

## 关于本文的占位符

本文**故意不含**服务器 IP、主机名、私钥路径等具体值 —— 仓库是公开的，那类信息只留在本机 `~/.ssh/config`。

| 占位符 | 真实值在哪 |
|---|---|
| `<SERVER_IP>` | 本机 `~/.ssh/config` 的 `Host oracle1` 段；或 OCI 控制台实例页 |
| `<PRIVATE_IP>` | 同上（VCN 内网地址，通常 `10.0.0.x`） |
| `<HOSTNAME>` | 同上（形如 `instance-<创建日期>-<时分>`） |
| `<PRIVATE_KEY_PATH>` | 本机 `~/.ssh/config` 的 `IdentityFile` 行 |

需要具体值时执行 `ssh -G oracle1 | grep -E 'hostname|identityfile|user'`。

## 连接

**一律用别名 `oracle1`**：`ssh oracle1` / `scp <本地文件> oracle1:/tmp/`。
不要把 IP 和 `-i 私钥路径` 展开写进命令 —— 用户首次提问里给的
`ssh -i <私钥> opc@<IP>` 只是"能不能连"的说明，不是推荐形式。用别名一次省约 90 字符，
且 IP/私钥轮换时无需改任何命令或文档。

> 实证（2026-10-10 会话）：87 次 ssh/scp 调用**全部**照抄了展开形式，0 次用别名——
> 别名早就在 `~/.ssh/config` 配好了、本文也在写"`ssh oracle1` 直接进"，
> agent 仍然从用户原文出发。所以这条要求写在**最前面**。

真实 IP 与私钥路径只存在那份本机配置里，**不写进仓库**。配置形状如下（值用占位符）：

```
Host oracle1
    HostName <SERVER_IP>
    User opc
    IdentityFile <PRIVATE_KEY_PATH>
    IdentitiesOnly yes
    ServerAliveInterval 30
    ServerAliveCountMax 4
```

- 私钥：Oracle 控制台生成的那把 RSA 2048（真实路径见本机 config）
- 主机密钥已写入本机 `known_hosts`，不会弹 `yes/no`
- **用户名是 `opc`，不是 `ubuntu`**。这台机器的 `ubuntu` 用户不存在，试它会得到 `Permission denied (publickey)`；`opc` 才是 Oracle Linux 镜像的默认用户（`sudo -n` 免密到 root，属镜像默认行为）

## 规格

| 项 | 值 |
|---|---|
| 主机名 | `<HOSTNAME>`（OCI 控制台可见） |
| 公网 IP | `<SERVER_IP>` |
| 私网 IP | `<PRIVATE_IP>`（VCN 内网） |
| OS | Oracle Linux Server 9.8 |
| 内核 | `6.12.0-206.104.4.4.el9uek.x86_64` |
| 架构 | x86_64 |
| CPU | 2 核 |
| 内存 | **498 MiB** + 4.5 GB swap |
| 磁盘 | 30 GB（约 12 GB 已用） |
| systemd | 内存 cgroup 已设护栏，见下 |

**498 MiB 内存是这台机器最重要的约束**。任何 `dnf` 操作实测需要 341 MB RAM + 2665 MB swap，因此所有工具都装在 `~/.local` 下（静态二进制），不走系统包管理。

## Oracle 闲置回收规则与保活

### 官方规则（原文出处）

**实例回收** — `https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm#compute__idleinstances`

> Idle Always Free compute instances may be reclaimed by Oracle. Oracle will deem virtual machine and bare metal compute instances as idle if, during a 7-day period, the following are true:
>
> - CPU utilization for the 95th percentile is less than 20%
> - Network utilization is less than 20%
> - Memory utilization is less than 20% *(applies to A1 shapes only)*

**账户回收** — `https://www.oracle.com/cloud/free/faq/`

> Accounts left idle for 30 days or more may be deemed abandoned and become eligible for suspension or termination.

要点：

- 只看**资源利用率**，不看进程是否存在。挂一个空转进程不影响指标。
- 三条是 **AND**：全部低于阈值才判 idle。
- 本机是 `VM.Standard.E2.1.Micro`，**内存那条不适用**；网络 15 天累计 RX/TX 约 4.4 GB，平均约 20 kbps，离 20% 门槛差两个数量级 → 实际只需顶住 CPU。
- 95 百分位读的是"第 95 百分位那个值"，不是平均值。要让这个数超过 20%，需要约 5% 以上的采样点落在高负载 —— 偶尔跑一下不够，7 天里约需 8.4 小时。

### 不确定性（官方未说明，别当成事实）

- E2.1.Micro 的 CPU 利用率分母是 1/8 OCPU 基线还是整机 vCPU，文档没写。下面按保守假设（分母 = vCPU）取参。
- "升级成 PAYG 账户可免回收"只是社区共识，官方 FAQ 未确认。
- 官方没承诺回收前的通知或宽限期。唯一可靠反馈是 **OCI 控制台 → 实例 → Metrics → CPU utilization**（从 VM 内部读不到 OCI 的 host metrics）。

### 保活实现

`oci-keepalive.timer` → `oci-keepalive.service`。仓库内源文件：`scripts/systemd/oci-keepalive.{service,timer}` + 负载脚本 `scripts/nightly.py`（复用 `scripts/oci_keepalive.py` 的 `burn()`），测试 `tests/test_oci_keepalive.py`。

**2026-10-23 起：烧的 CPU 换成了有用功。** Oracle 只看 CPU *利用率*，不看在算什么，所以同一份配额改跑夜间属性测试 + benchmark，反空闲效果完全不变（脚本跑完还会用 `burn()` 把剩余时间填满）。原来那份代码见 `scripts/oci_keepalive.py` 的 `burn()`。

| 项 | 值 |
|---|---|
| 触发 | 每天 `00:30 GMT`，跑 3.5 小时（`12600` 秒） |
| 负载 | `CPUQuota=50%`（自设上限），但**真正卡住的是 OCI 的 CPU 积分桶** —— 见下 |
| 实测长期负载 | 连续烧 30 s 的平均只有 **17%** 单核；前 5 s 给 40%，随后衰减到 E2.1.Micro 基线 12.5% |
| 内存 | `MemoryMax=300M`（2026-10-23 从 64M 上调），实测 pytest 峰值 **~102 MB** |
| 优先级 | `Nice=19` + `CPUWeight=10`，实测负载期间 Lab 健康检查 200（1.3 s）、SSH 往返 0.03 s |
| SELinux | `ExecStart` 用 `/bin/bash -c` 包一层（`~/.local` 里的 venv python 是 `user_home_t`，`init_t` 直接 exec 会被拒） |

3.5 h/天 = 一天约 15% 的采样点在高位，高于 95 百分位所需的 5%，留有余量。

#### ⚠️ CPU 积分桶：所有耗时的基准都要按"积分耗尽"来读

E2.1.Micro 的 CPU 是**积分桶**制的，不是稳定的 1/8 OCPU。实测（2026-10-23，`burn()` 连跑并每 5 s 采样）：

```
t= 5s  avg 40.0%     ← 桶里还有积分，跑得动
t=10s  avg 25.7%
t=15s  avg 21.1%
t=20s  avg 19.7%
t=30s  avg 17.3%     ← 稳定在基线 12.5% 之上一点
空闲 60 s 后：立刻回到 50%
```

**这意味着：**

- 任何"跑 N 秒"的基准，在**连续跑**时测出的耗时可能是空闲状态下的 3–5 倍。同一份全量 pytest 套件实测 **604 s（冷）→ 2744 s（积分耗尽）**，代码没变。
- 判断"是不是我把机器搞慢了"，先 `sleep 60` 再单跑一次；不复现就是积分问题，不是代码问题。
- `test_oci_keepalive.py::test_burn_consumes_cpu` 在积分耗尽时**会红**（实测 `used=0.030s in 0.488s wall`，阈值 `wall/6`）。这是测试环境问题，不是 `burn()` 坏了 —— 隔离单跑 10/10 通过。

**每夜跑什么**（`scripts/nightly.py`）：

```
循环，直到 3.5 h 用尽：
  pytest tests/test_property_equivalence.py --hypothesis-profile=nightly
                                                     # 12 个属性，500 examples 各
  benchmarks/benchmark_m100.py                       # 性能回归看门狗
用 burn() 填满剩余时间
```

一轮约 21 秒（积分充足时），积分耗尽后会拉长到 60–70 s。**按积分桶实测，3.5 h 大约 200–600 轮**（取决于积分状态），即每晚约 10 万–30 万个随机用例。每轮换一个 hypothesis seed，所以不重放。失败不中断（保持 CPU 忙是第一职责），结束时汇总。

**看昨夜结果**：

```bash
ls -lt /var/log/cvsim-nightly/ | head
cat /var/log/cvsim-nightly/nightly-*.json      # 每轮 rc + 耗时 + passed
less /var/log/cvsim-nightly/nightly-*.log      # 完整 pytest/bench 输出
```

**失败会推送手机**（2026-10-23 加）。夜里失败原来是完全静默的：退出码没人接，日志没人看。现在 `nightly.py` 只在失败时往 ntfy.sh 发一条：

| 项 | 值 |
|---|---|
| topic | `cvsim-oracle1-d31549f2e0a6`（在 service 的 `Environment=CVSIM_NTFY_TOPIC=` 里） |
| 触发条件 | 任一轮 `fuzz_rc != 0` 或 `bench_rc != 0`；或预算小到一轮都跑不下（rc=2） |
| 不触发 | 全部通过 → **不发消息**（每晚都发的警报等于没有警报） |
| 失败不影响运行 | `notify()` 吞掉所有异常，告警发不出去也照常收尾 |

订阅方式（二选一）：

```bash
# 命令行盯着
curl -s https://ntfy.sh/cvsim-oracle1-d31549f2e0a6/json

# 手机装 ntfy app，订阅 topic: cvsim-oracle1-d31549f2e0a6
```

⚠️ ntfy 公开 topic **没有鉴权**，谁猜到名字谁就能读、也能往里发。所以 topic 名字带随机后缀，当密码看待；真泄露了就改 `Environment=` 里的值（`systemctl daemon-reload` 生效）。敏感内容别往里放 —— 目前只发轮次号和日志路径。

**调参**：`ExecStart` 里 `12600` 是持续秒数（改这个调反空闲强度）；`--hypothesis-profile=nightly` 的 500 是每属性用例数（在 `tests/conftest.py` 注册）。`CPUQuota` 只是自设上限，实际高度由 OCI 积分桶决定。

#### ⚠️ 别在这台机器上跑全量 pytest 套件

全量套件峰值 RSS **297 MB**，会撞上 `user.slice` 的 `MemoryHigh=300M`（`/etc/systemd/system/user.slice.d/memory-cap.conf`），触发内存回收 + swap（实测 VmSwap 152 MB、`memory.events` 里 `high` 计数持续增长），再叠加积分桶耗尽，一次全量要跑 **40+ 分钟**。

- 夜间任务不受影响：只跑 12 个属性测试，峰值 95 MB，`memory.high` 命中 0 次。
- 需要验证全量套件时，拆开跑或者接受 40 分钟；别以为卡死了。
- 想根治：调高 `MemoryHigh`，但 498 MB 物理内存没有多少余量可调。

### 运行状态与验证

```bash
systemctl list-timers oci-keepalive.timer   # 下次触发时间
systemctl status oci-keepalive              # 运行中 / 上次结果
journalctl -u oci-keepalive                 # 历史
```

负载是不是真被算进"利用率"，只能看 OCI 控制台的 CPU 曲线，本机看不到。

### 账户级：每月登一次控制台

30 天账户闲置这条在服务器上跑负载解决不了。**约定：每月至少登一次 OCI 控制台**（登录即算活动）。

### 回滚保活

```bash
sudo systemctl disable --now oci-keepalive.timer
sudo rm /etc/systemd/system/oci-keepalive.service /etc/systemd/system/oci-keepalive.timer
sudo rm /usr/local/bin/oci_keepalive.py
sudo systemctl daemon-reload
```

只想退回"空转烧 CPU"（不跑测试），把 `ExecStart` 换成：

```ini
ExecStart=/usr/bin/python3 /usr/local/bin/oci_keepalive.py 12600 0.9
```
（`/usr/local/bin/oci_keepalive.py` 那份老副本还在；或从 `scripts/oci_keepalive.py` 重传。）
## 部署了什么

```
/home/opc/cv-photonic-notes        项目源码（git archive 传的，非 git clone）
/home/opc/cv-photonic-notes/.venv  虚拟环境（约 280 MB）
/home/opc/.local/bin/{uv,uvx}      uv 0.12.18
/usr/local/bin/{uv,uvx}            同上副本（SELinux 需要，见下）
/home/opc/.local/node/bin/node     Node v22.23.2（前端 leaf 测试要用）
/home/opc/.local/share/uv/python/  uv 托管的 CPython 3.12.14
/var/log/cvsim-nightly/            夜间属性测试 + benchmark 的日志与汇总
```

| 工具 | 版本 | 说明 |
|---|---|---|
| Python | 3.12.14 | uv 托管。系统自带的是 3.9.25，**不满足** `requires-python = ">=3.10,<3.15"` |
| uv | 0.12.18 | `~/.local/bin` 与 `/usr/local/bin` 各一份 |
| Node | v22.23.2 | 与 CI 的 `frontend` job 一致（CI 钉 node 22） |
| hypothesis | 6.170.8 | 夜间属性测试用；纯 Python，+1.1 MB |

**这台机器没有 `git`。** `git archive` 传的源码不带 `.git`，系统里也没装 git 二进制。任何需要 `git rev-parse` 的脚本都必须容忍它缺失（`benchmarks/benchmark_m100.py` 已改成 graceful degradation，commit 字段留空）。装 git 要 `dnf`，而 `dnf` 会把机器打挂 —— 见「踩过的坑 1」。

安装的依赖分组：**base + dev + lab**。跳过了三个重量级 extra：

```bash
# 需要时再装（jax 的 jaxlib 很大）
cd ~/cv-photonic-notes && uv sync --extra jax --extra gbs
```

- 跳过 `jax`：导致 `tests/test_backend.py`、`tests/test_fock_ad_f4.py` 的部分用例 skip
- 跳过 `gbs`（thewalrus）：导致 `tests/test_walrus.py` skip
- 跳过 `sf`（strawberryfields）：非运行时依赖

## Lab 服务（SSH 隧道访问）

```
访问方式   ssh -N -L 8000:127.0.0.1:8000 oracle1  →  http://127.0.0.1:8000
systemd    cvsim-lab.service   (enabled，开机自启)
绑定       127.0.0.1:8000     ← 只监听回环，公网不可达
```

```bash
sudo systemctl status cvsim-lab      # 状态
sudo journalctl -u cvsim-lab -f      # 日志
sudo systemctl restart cvsim-lab     # 重启
```

> 冷启动到能服务约 30–40 秒（498M 内存下 uvicorn 慢）。`systemctl start` 立刻返回
> `active` 但端口可能还没起，`curl` 打不通时先等一会儿再判断失败。

改法（2026-10-23 从公网收敛到隧道）：

```bash
# 监听地址 0.0.0.0 → 127.0.0.1
sudo sed -i 's/--host 0\.0\.0\.0/--host 127.0.0.1/' /etc/systemd/system/cvsim-lab.service
# firewalld 撤掉公网放行
sudo firewall-cmd --permanent --remove-port=8000/tcp && sudo firewall-cmd --reload
sudo systemctl daemon-reload && sudo systemctl restart cvsim-lab
```

### 为什么不再对外：这个服务没有任何鉴权

搜遍 `cvsim/lab/*.py` 确认：**没有 token、没有中间件、没有 CORS 配置、没有 TLS**。谁摸到端口谁就能直接提交计算，也能看到你提交的电路参数与返回结果（明文 HTTP）。

公网开放期间的实测（7 天日志）：61 个不同 IP、约 500 次请求，其中最凶的一个 IP 打了 390 次（`/.env`、`/mongodump.tar.gz`、`/mongo.zip` … 全 404），真正成功 200 只有 46 次、POST 仅 1 次且 405。**纯粹扫描噪音，没被打穿**，但没有理由继续挂着。

留着的两层护栏（写在 unit 里，和监听地址无关，可随时撤）：

```ini
# uvicorn：限制并发与空闲连接，避免一个客户端占满 worker 饿死 sshd
--limit-concurrency 32 --timeout-keep-alive 5 --timeout-graceful-shutdown 10

# cgroup：上限低于物理内存才会生效（498M 的机器，服务实测峰值 87 MB）
MemoryMax=300M
MemorySwapMax=1G
OOMScoreAdjust=200
```

**参数边界（实测）** —— 唯一无上界的是 `nmode`，但 numpy 自己兜住了：

| 参数 | 上限 | 代码位置 |
|---|---|---|
| `view.n` | 2–512 | `cvsim/lab/ir.py:252` |
| `cutoff` | 1–30 | `cvsim/lab/schema.py:146` |
| `view.lim` | ≤ 50 | `cvsim/lab/ir.py:248` |
| `shots` | ≤ 100000 | `cvsim/lab/schema.py:155` |
| `rounds` | ≤ 100 | `cvsim/lab/schema.py:156` |
| `nmode` | **无上界**（只查 `>= 1`） | `cvsim/fock/circuit.py:252` |

`nmode` 实压测结果：`8`/`16` → 500；`32`/`64` → 422 `array is too big`；`200` → 422 `maximum supported dimension for an ndarray is currently 64`。内存全程 83 MB 不动。

### 静态资源挂在根路径

`server.py` 末行是 `app.mount("/", StaticFiles(directory=_STATIC_DIR, html=True))`，所以：

```
GET /            → index.html
GET /app.js      → 静态 JS
GET /style.css   → 静态 CSS
```

**不是** `/static/app.js`（那样会 404）。

## 访问 Lab：完整教程（忘记怎么用时读这一节）

目标：把云端 `127.0.0.1:8000` 上的 Lab 搬到你本机的浏览器里。

### 前提

- 本机 `~/.ssh/config` 已配好 `oracle1`（见「连接」一节）
- 一条命令就能验证：`ssh oracle1 'curl -s -m5 http://127.0.0.1:8000/health'`
  - 回 `{"status":"ok",...}` → 服务活着
  - 超时/空 → 服务可能刚重启在冷启动，等 40 秒再试；还是不行看 `sudo systemctl status cvsim-lab`

### 第一步：开隧道

**PowerShell / CMD / Git Bash / Linux / macOS 都一样：**

```bash
ssh -N -L 8000:127.0.0.1:8000 oracle1
```

- `-N` = 只转发，不开 shell（这条命令会一直挂着，看起来像卡住，**是正常的**）
- `-L 8000:127.0.0.1:8000` = 本机 8000 → 服务器 127.0.0.1:8000
- 想后台跑：Windows 加 `-f` 不行（OpenSSH for Windows 不支持 `-f`），改用
  `Start-Process ssh -ArgumentList '-N','-L','8000:127.0.0.1:8000','oracle1'`
  或单开一个终端窗口一直留着

### 第二步：浏览器打开

```
http://127.0.0.1:8000
```

看到 `Gaussian Lab · circuit_v1` 就成了。

**注意地址栏必须是 `127.0.0.1`，不是服务器 IP。** 服务器 IP 现在打不开，这是设计如此。

### 第三步：关掉

在跑隧道那个终端按 `Ctrl+C`。浏览器标签页随便留着，下次开隧道刷新就能用。

### 常见问题

| 现象 | 原因 | 解法 |
|---|---|---|
| `bind: Address already in use` | 本机 8000 被占（多半是你自己在跑开发实例） | 换端口：`ssh -N -L 8001:127.0.0.1:8000 oracle1`，然后开 `http://127.0.0.1:8001` |
| 浏览器 502 / 空响应 | 服务器服务还没起完（冷启动 40s），或已挂 | `ssh oracle1 'sudo systemctl status cvsim-lab'` |
| `Connection refused` | 隧道没起，或 ssh 断了 | 重新执行第一步；ssh 长连接掉线时重连即可 |
| 页面能开但提交计算卡住 | 服务器内存紧（498M），有人在跑重活 | 看 `sudo journalctl -u cvsim-lab -f`，等或重启 |
| 想从手机/别人电脑用 | 隧道只对本机有效 | 用 `ssh -L` 的变体：在**那台设备**上装 ssh 客户端并配好 key；或临时按「防火墙」一节重开 8000（**不建议**，无鉴权） |

### 为什么不直接公网开放（历史原因）

2026-10-23 之前是 `0.0.0.0:8000` + firewalld 放行，任何人都能访问。7 天日志里 61 个 IP、约 500 次请求，绝大多数是扫描器找 `/.env` 之类。虽然没被打穿，但服务本身零鉴权零 TLS，没有继续暴露的理由，于是收敛成隧道。

要恢复公网：改 `--host 127.0.0.1` 回 `0.0.0.0` + `firewall-cmd --add-port=8000/tcp`。**恢复前先想清楚谁要访问、怎么鉴权。**

## 本机开发的地址不同

```bash
uv run python -m cvsim.lab     # 只绑 127.0.0.1:8000，仅本机可访问
```

`cvsim/lab/__main__.py` 里 `host` 是硬编码的 `"127.0.0.1"`。服务器上的 systemd 那份现在也绑 `127.0.0.1`，两边一致 —— 要访问云端那个，走 SSH 端口转发：

```bash
ssh -N -L 8000:127.0.0.1:8000 oracle1
```

（本机同时跑着开发实例时端口会撞，把左边的 `8000` 换成 `8001` 即可。）

## 测试

```bash
cd ~/cv-photonic-notes
uv run pytest -q                        # 完整套件（约 15 分钟）
uv run pytest tests/test_lab_golden.py  # 单独看 golden
uv run ruff check cvsim tests examples scripts
node --test tests/*.test.mjs            # 前端 leaf 测试（需要 node）
```

实测基线（2026-10-23，Python 3.12.14，含新增属性测试）：

```
pytest     : 1666 passed / 0 failed / 86 skipped   （11 分钟）
前 端 leaf : 207 passed
ruff       : All checks passed
```

⚠️ **这台机器上全量套件会从 11 分钟劣化到 40+ 分钟**：峰值 RSS 297 MB 撞 `user.slice` 的 `MemoryHigh=300M`，叠加积分桶耗尽。不是卡死，是慢。详见「别在这台机器上跑全量 pytest 套件」。

86 skipped 里大部分是可选依赖缺失（`thewalrus`、`node` 等），属正常。

### 部署树的同步（2026-10-23 修）

**这台机器上的代码曾经落后本地 14 个提交**，而且没人知道。症状是 6 个 `test_lab_golden.py` 失败，被误当成"跨平台 BLAS 浮点漂移"记进了文档 —— 实际原因是那版 `test_lab_golden.py` 还在做 `assert body == golden` 精确比较，而本地早已改成 `RTOL = 1e-9` 容差。

**同步后：1666 passed / 0 failed。** 那 6 个"经典失败"从来不是环境问题，是部署陈旧。

同步方法（这台机器**没有 git**，`dnf install git` 会 OOM）：

```powershell
# 本地：导出 HEAD 的完整树（不要用工作区，会带上未提交改动）
git archive --format=tar.gz -o _synctree.tgz HEAD
```

```bash
# 服务器：先备份，再 rsync，绝不删 venv
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
tar czf ~/cv-photonic-notes.BACKUP-$STAMP.tar.gz \
  --exclude=.venv --exclude=__pycache__ --exclude=.pytest_cache \
  --exclude=.ruff_cache --exclude=.hypothesis --exclude='*.egg-info' \
  -C ~ cv-photonic-notes

rm -rf /tmp/_stage && mkdir -p /tmp/_stage
tar xzf _synctree.tgz -C /tmp/_stage
rsync -rc --delete \
  --exclude='.venv/' --exclude='__pycache__/' --exclude='.pytest_cache/' \
  --exclude='.ruff_cache/' --exclude='.hypothesis/' --exclude='*.egg-info/' \
  /tmp/_stage/ ~/cv-photonic-notes/

sudo systemctl restart cvsim-lab.service     # 新代码要重启才生效，冷启动 40 s
```

要点：

- `--exclude='.venv/'` 是命根子，漏了就得重装依赖（且 `dnf`/编译在这台机器上很容易 OOM）。
- 先 `rsync -rcn`（dry-run）看一眼再真跑；本例是 56 个变更、0 删除。
- 重启前 `curl /health`、重启后 `curl /health`，两次都要 `200`。
- 服务器现在与本地 HEAD 完全一致（抽查 `test_lab_golden.py` / `lab/server.py` / `bosonic/analyse.py` 的 md5 均相同）。

### 属性测试（cross-representation property tests）

`tests/test_property_equivalence.py` —— hypothesis 驱动的随机用例，断言语义不变量而不是枚举输入。12 个属性：

| 编号 | 不变量 |
|---|---|
| P1 | 任意高斯幺正门序列后态仍 physical 且 pure |
| P2 | 每个门的逆就是取负参数（squeeze/phase/displace/beamsplitter） |
| P3 | Bosonic K=1 与 Gaussian 的 V、r̄ 逐位一致 |
| P4 | 纯态 purity=1；热态 purity=1/(2n̄+1)；**任意 nmode** |
| P5 | Fock 与 Gaussian 的 〈n〉 在低截断泄漏区一致 |

两个 profile（在 `tests/conftest.py` 注册，因为 `--hypothesis-profile` 在模块导入前就被读取）：

```bash
pytest tests/test_property_equivalence.py -q                      # ci: 25 examples, 1.3 s
pytest tests/test_property_equivalence.py -q --hypothesis-profile=nightly   # 500 examples, 15 s
```

**这套测试上线当天就抓到一个真 bug**：`cvsim/bosonic/analyse.py` 的 Wigner 内积核用固定 `2π` 而不是 `(2π)^m` 归一化 `Tr(ρᵢρⱼ)`，所以所有 m≥2 的 purity 都偏了 `(2π)^-(m-1)`（m=2 的真空算出 0.159，应为 1.0）。原有 purity 测试全是 m=1，那里 bug 不可见 —— P4 的 `nmode_str = integers(1,4)` 正是为此设的。已修，`log_lpre` 处有注释指向本文件。

**~~6 个 failed 全部在 `tests/test_lab_golden.py`，是跨平台浮点差异，不是代码 bug。~~**

> **上面这句曾经是错的（2026-10-23 纠正）。** 那 6 个失败的真实原因是**服务器上的代码落后本地 14 个提交**：老版 `test_lab_golden.py` 还在 `assert body == golden`，而本地早已改成容差比较。同步代码后 6 个失败全部消失，一个都没留。教训：**看到"经典已知失败"先查部署版本，别急着归因给平台差异。**

下面这段浮点漂移的量化本身没错（确实是 2.143e-14 的真实漂移），只是它早已被容差比较吸收掉了：

goldens 在 Windows 上生成，服务器是 Linux 的 OpenBLAS，BLAS/LAPACK 后端不同导致末位 ULP 漂移。量化结果：

```
1027 处数值差异
  在 1e-15 内收敛:  246/1027
  在 1e-13 内收敛: 1027/1027    ← 全部收敛
  最大相对误差: 2.143e-14       （1 ULP ≈ 2.2e-16）
```

**已修（2026-10-14）**：`tests/test_lab_golden.py` 不再断精确相等 —— 结构
（键集/长度/类型/字符串）仍精确，**浮点改容差比较**（`RTOL=1e-9, ATOL=1e-12`，
比实测 2.1e-14 留四个量级余量）。同文件 `test_mismatch_comparator_calibration`
是这条容差的红检：喂 2.2e-14 的漂移必须绿、喂 1e-6 的公式回归必须红。
**这个修复直到 2026-10-23 才真正部署到服务器上** —— 之前所有"已知失败"的记录都是在跑老代码。

**CI 现状（2026-10-14 实测）**：修之前 CI 自 2026-09-07 起**连续 15 次 push 全红**
（两个独立原因：上述 golden 精确相等 + `gaussian_backend.py:167` 的 mypy `[index]`
错）。两条都已修，且不再依赖"记得手动跑"——见根目录 `.pre-commit-config.yaml`。

86 个 skip 来自未安装的 extra：`jax not installed`、`could not import 'thewalrus'`。

## 踩过的坑（重建时必读）

### 1. `dnf` 会把整机打挂 —— 已修

`dnf-makecache.timer`（系统自带，每小时跑一次）在 498 MiB 的机器上做 `dnf makecache`，Python 进程吃 327 MB，直接触发内核全局 OOM。OOM 期间整机 swap 抖动，**连 sshd 的 banner 都发不出来**（表现为 SSH 连接卡死）。

boot 内共 4 次 OOM，其中 2 次来自 SSH 会话里的手工 `sudo dnf`（走 `user.slice`），1 次来自定时器（走 `system.slice/dnf-makecache.service`）。

已做的修复：

```bash
# 1. 停掉定时器（反正永远失败）
sudo systemctl disable --now dnf-makecache.timer
sudo systemctl reset-failed dnf-makecache.service

# 2. 加 4G swap —— 这才是真解药
sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

```
/etc/systemd/system/dnf-makecache.service.d/memory-cap.conf
    MemoryMax=400M        MemorySwapMax=3G      OOMScoreAdjust=500

/etc/systemd/system/user.slice.d/memory-cap.conf
    MemoryHigh=300M       MemoryMax=450M        MemorySwapMax=3G
```

**两条关键教训**：

- **cgroup 上限必须低于物理内存才会生效**。曾设 `MemoryMax=600M`，而机器只有 498 MiB —— 上限永远触发不了，内核全局 OOM 抢先。实测 dnf 峰值 341 MB，才定到 400M。
- **`MemorySwapMax=0` 会重现原 bug**。它把进程钉死在 RAM 里。实测 dnf 需要 2665 MB swap，所以设 3G。
- `user.slice` 用 **`MemoryHigh`（软限，节流不杀）** 而非硬限。因为 498 − 190（系统基线）≈ 300 MB 可用，而 dnf 需要 341 MB —— 任何"允许 dnf 跑通"的硬上限都必然超过物理内存，于是永远失效。软限让会话里跑重活变慢，但不被杀。

`fstab` 改动前有备份：`/etc/fstab.bak-20260923-021622`。

### 2. systemd 起不来 —— SELinux 拦的，不是文件权限

报错 `Failed to locate executable ... Permission denied`（`status=203/EXEC`）**与文件权限无关**。真正原因是 SELinux（`Enforcing`）的标签：

```
systemd 服务的域   system_u:system_r:init_t:s0
~/.local/bin/uv    标签 user_tmp_t   ← init_t 无法 exec
venv python        标签 data_home_t  ← init_t 无法 exec
```

`ausearch` 能抓到明确的 AVC denial（`avc: denied { execute } ... tclass=file permissive=0`）。

两处修法并用：

1. `uv` 复制到 `/usr/local/bin`（标签自动变为 `bin_t`，任何域可 exec）
2. `ExecStart` 用 `/bin/bash -c '...'` 包一层 —— bash 是 `shell_exec_t`，由它去启动 venv python

```
ExecStart=/bin/bash -c 'exec $HOME/cv-photonic-notes/.venv/bin/python -m uvicorn cvsim.lab.server:app ...'
```

顺带解决了另一个问题：`.venv/bin/python` 是符号链接，指向 `~/.local/share/uv/python/cpython-3.12.../python3.12`，直接指向它同样会被 systemd 拒。

### 3. 别在 SSH 会话里跑长脚本

这台机器上，跑耗时超过几分钟的脚本时 SSH 连接容易 `Connection reset`（内存抖动导致 sshd 拿不到 CPU）。可靠做法是**完全脱离**再轮询结果：

```bash
scp script.sh oracle1:/tmp/ && ssh oracle1 "setsid nohup bash /tmp/script.sh </dev/null >/tmp/out 2>&1 & echo LAUNCHED"
# 之后用短连接轮询 /tmp/out
```

### 4. 传代码用 `git archive`，不要直接传目录

本机项目目录 1.14 GB / 34009 文件，其中 `.venv` 910 MB + `.mypy_cache` 197 MB 都是可重生成的。只传 git 跟踪的 343 文件：

```bash
git archive --format=tar.gz -o /tmp/src.tar.gz HEAD   # 1.28 MB
scp /tmp/src.tar.gz oracle1:/tmp/ && ssh oracle1 "mkdir -p ~/cv-photonic-notes && tar -xzf /tmp/src.tar.gz -C ~/cv-photonic-notes"
```

Windows 上的 venv 在 Linux 用不了，必须重建。

## 防火墙

```
firewalld public 区：ports: (空)   ← 8000 已于 2026-10-23 撤掉
SSH 22：通过 services: ssh 放行
```

现在只剩 `dhcpv6-client` 和 `ssh` 两个服务放行，**没有任何自定义开放端口**。

OCI 侧 Security List 里那条 8000 ingress 还在（无需改云控制台，也没危险 —— 服务已绑回环，包到了也没有监听者）。

```bash
# 查看
sudo firewall-cmd --list-all --zone=public

# 临时重开 8000（不推荐，见下）
sudo firewall-cmd --permanent --zone=public --add-port=8000/tcp && sudo firewall-cmd --reload
```

## 回滚全部改动

```bash
# Lab 服务下线
sudo systemctl disable --now cvsim-lab
sudo rm /etc/systemd/system/cvsim-lab.service && sudo systemctl daemon-reload

# 防火墙收回
sudo firewall-cmd --permanent --zone=public --remove-port=8000/tcp && sudo firewall-cmd --reload

# 内存加固还原
sudo systemctl enable --now dnf-makecache.timer
sudo rm -rf /etc/systemd/system/dnf-makecache.service.d /etc/systemd/system/user.slice.d
sudo systemctl daemon-reload
sudo swapoff /swapfile && sudo rm /swapfile
sudo cp /etc/fstab.bak-20260923-021622 /etc/fstab
```

## 已知遗留问题

1. **`mcelog.service` 会失败**（`enabled` 但 CPU 不支持）：
   ```
   mcelog: ERROR: AMD Processor family 25: mcelog does not support this processor.
           Please use the edac_mce_amd module instead.
   ```
   与本项目无关，只是让 `systemctl is-system-running` 显示 `degraded`。要清干净：`sudo systemctl disable --now mcelog.service`。

2. **OCC 自升级会复发同类内存压力**。Oracle Cloud Agent 用 `runcommand` 跑 `yum install oracle-cloud-agent-*.rpm`，同样吃 330 MB，走 `system.slice` 下的 OCC 单元 —— 两份护栏都盖不到。现在有 4G swap，能扛住不再 OOM，但机器会短暂变卡。

3. **`nmode=8/16` 返回 500 而非 422**。参数校验遗漏被当内部错误抛出，属项目侧小 bug（`cvsim` 代码问题，非部署问题）。

4. **项目目录不是 git 仓库**。用 `git archive` 传的，没带 `.git`。要在服务器上做版本管理需另建，或改用 `gh repo clone`。
