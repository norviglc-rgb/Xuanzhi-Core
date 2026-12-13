# 玄织 · Xuanzhi Core

**让下一位接手工作的 Agent 知道：事情做到哪一步，为什么，以及现在还能做什么。**

玄织是一个给人和 Agent 共用的本地任务账本。执行器可以退出、换人、重复投递；进度不藏在聊天记录里。每次成功写入都留下版本、命令回执和可核对的事件。查看哪些任务被卡住不需要模型、网络或云账号。

需要直接安装？见[发行包下载、校验及 Windows / macOS / Linux 安装说明](docs/installation.md)。备份与事故后接手见[恢复手册](docs/recovery.md)。

## 一分钟跑通

需要 Python 3.10+，无第三方运行时依赖。下载或克隆此仓库，在仓库根目录运行：

```shell
python -m xuanzhi --db demo.sqlite demo
python -m xuanzhi --db demo.sqlite verify demo-review
python -m xuanzhi --db demo.sqlite brief
```

第一条演示如何走完评审：尝试无依据的通过会被拒绝，附上示例评审记录才写入完成状态。再跑一遍不会多记事件。第二条重新核验七个事件和当前快照。第三条用中文列出推进、等待、审核、阻塞和结束的任务。另外可在虚拟环境运行 `python -m pip install .`，同一个入口就叫 `xuanzhi`。构建需要 setuptools；从源码直接运行不需要安装步骤。

## 重启后，忘了任务编号怎么办？

对已有的任务账本运行 `xuanzhi --db work.sqlite resume-plan`，或者让 MCP 客户端调用 `task_resume_plan`。不用翻聊天记录，就能知道哪些任务可一起查额度、何时再检查、哪些要先核对外部结果。**只列计划，不会重跑。** [接入方法、翻页与可复现实验](docs/recovery-plan.md)。

## 额度卡住后，程序自己接手

```shell
python -m examples.continuation
```

这个例子用模拟的额度信号、真实的文件验证跑一遍：先等待，到时间再查额度，符合续做条件才由接手进程核对安装包摘要。重复收到同一通知不会再验证一遍。**整条路径不调用模型。** 已经执行过但结果不明的工作要先核对，不能盲目重做。见[运行示例、接入 CLI / MCP 和异常处理](docs/continuation.md)。

从旧版升级？请先[备份并统一升级客户端](docs/installation.md#upgrade)，不要同时运行混合版本的写入进程。

## 两位 Agent 同时来领任务

给每位协作者指定阶段，不用先告诉它具体编号。以下例子使用一个新账本：

```shell
python -m xuanzhi --db team.sqlite create A "检查安装包" --key create-A
python -m xuanzhi --db team.sqlite create B "校对文档" --key create-B
python -m xuanzhi --db team.sqlite claim-next intake alice --ttl 300 --key alice-1
python -m xuanzhi --db team.sqlite claim-next intake bob --ttl 300 --key bob-1
python -m xuanzhi --db team.sqlite queue intake
```

两项分别有人接手，最后一条显示没有待领取的任务，**不等于两项已完成**。执行中的任务在租约到期或释放后进入单独的结果核对队列，不会直接交给下一个人重新执行。见[阶段定义、跨客户端交接与中断处理](docs/queues.md)。

## 交给另一位协作者

最短的交接入口：

```shell
python -m xuanzhi --db demo.sqlite handoff demo-review --limit 3
```

在一个只读快照里回放全部事件和回执，再生成一页交接：当前目标、可选择的下一步、最近发生了什么、校验位点。更早事件只折叠展示，不会跳过核验。程序接手用 `--format json` 或 MCP 的 `task_handoff`。详见[双客户端交接示例](docs/handoff.md)。

```shell
python -m xuanzhi --db work.sqlite create release-7 "验证离线安装包" --key release7-create
python -m xuanzhi --db work.sqlite next release-7
python -m xuanzhi --db work.sqlite transition release-7 intake --expected 1 --key release7-intake
python -m xuanzhi --db work.sqlite events release-7
python -m xuanzhi --db work.sqlite brief --format json
```

`next` 给出当前版本、合法目标状态及所需证据。不用让 Agent 猜下一步。如果另一个进程先写入，旧版本请求被拒绝：重读再决定，而不是覆盖别人的工作。同一命令因掉线重投时则应使用**原来的幂等键和原来的参数**，会拿到原回执，不会重复推进。

| 现在可用 | 有意不承诺的事 |
|---|---|
| SQLite 持久化、事务内事件与快照、并发版本检查、幂等回执 | 不代替 Temporal 等执行器，不自动运行 shell 或调模型 |
| 跟随仓库状态图判断合法迁移；评审与审批出边检查证据结构 | 不替你判断外部评审报告是否属实，不认证调用者身份 |
| 历史散列链与回放校验、只读查询、中文 Markdown/JSON 简报 | 不是签名日志，不防可改写全部数据库的管理员；不跨机器分布式部署 |

## 让 Agent 直接接手

可选的本地 [MCP 接入](docs/mcp.md)让支持 stdio 的 Agent 直接查询、交接与推进任务。安装 `python -m pip install ".[mcp]"`，将已安装的 `xuanzhi-mcp` 配成客户端的命令，参数为 `--db` 和账本的绝对路径。默认只开放查询、核验、交接及认领状态工具；加 `--write` 后才开放创建、状态推进与认领操作。普通 CLI 仍然无需安装任何第三方运行时。

## 同一项工作只让一个协作者推进

用 [限时认领](docs/leases.md) 解决“大家都看到任务，同时开工”和“上一位掉线，谁来接手”。领取者取得递增代数；掉线后可在到期时接管。旧代数、新的违规写入会被拒绝；对外服务的去重仍由执行器处理。原有不使用认领的任务不受影响。

## 项目导航

- [发布记录](docs/changes.md)：按版本查看实际进入主分支的能力。
- [接口、异常与恢复](docs/runtime.md)：给调用方的具体约定。
- [需求研究与 16 个中断实验](docs/research/continuity.md)：何时应继续、何时必须先核对结果（研究原型，不是自动续跑服务）。
- [重现一次性能实验](benchmarks/)：比较常规状态读取、分页与全链核验的实际工作量。
- [为什么先实现账本](docs/decisions/0001-local-governance-ledger.md) · [原始愿景](docs/design/original-vision.md)
- [正式状态图](policies/state_transitions.yaml) · [旧版工作流提案](workflows/)（提案不等于已连接的服务）
- 运行自动测试：`python -m unittest discover -s tests -v`。测试使用临时数据库，不触碰自己的账本。

Apache-2.0。运行时仅使用 Python 标准库。
