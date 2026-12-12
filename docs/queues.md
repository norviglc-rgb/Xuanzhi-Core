# 从任务池领活，而不是先问人拿编号

同一台机器上的多个 Agent 共享一个本地账本。每位协作者只需知道自己负责的阶段，**不需要先拿任务编号再抢同一张卡**。这不是后台守护进程；由你的客户端或工作流发起一次领取。

## 在一个空目录里试两位协作者

安装 [0.6 或更高版本发行包](installation.md)，或在源码根目录把命令中的 `xuanzhi` 改成 `python -m xuanzhi`。

```shell
xuanzhi --db team.sqlite create A "检查离线安装包" --key create-A
xuanzhi --db team.sqlite create B "校对安装文档" --key create-B
xuanzhi --db team.sqlite queue intake
xuanzhi --db team.sqlite claim-next intake alice --ttl 300 --key take-alice
xuanzhi --db team.sqlite claim-next intake bob --ttl 300 --key take-bob
xuanzhi --db team.sqlite queue intake
xuanzhi --db team.sqlite handoff A
```

按上述顺序执行，第一次队列有两项，Alice 得到 A，Bob 得到 B，第二次队列为空。两人并发时先后不固定，但同一时刻不能同时领到相同的任务。领取只占用[限时租约](leases.md)，不改变任务状态或修订号。**队列为空不等于任务都做完了**：用 `brief` 看全局，或用 `handoff` 查看具体任务。

要把 A 交给规划者，先读回租约和任务版本。以下使用新库示例里 Alice 的第一代租约：

```shell
xuanzhi --db team.sqlite transition A intake --expected 1 --actor alice --fence 1 --key intake-A
xuanzhi --db team.sqlite transition A planning --expected 2 --actor alice --fence 1 --key plan-A
xuanzhi --db team.sqlite release A alice --fence 1 --key release-A
xuanzhi --db team.sqlite claim-next planning carol --ttl 300 --key take-carol
xuanzhi --db team.sqlite handoff A
```

最后应看到规划者 Carol 的第 2 代租约和任务版本 3。原样重投 Alice 那次领取只返回她的**历史回执**，不能抢回 A，也不会另领一个任务。

## 选哪个阶段？

| stage | 哪些任务能出现 | 该做什么 |
|---|---|---|
| `intake` | created、intake | 收件、核对目标 |
| `planning` | planning、replanning | 拆解或重新规划 |
| `execution` | planned | 接手已规划任务；先记入 running，再启动实际执行 |
| `review` | waiting_review | 对照验收条件独立检查；通过或退修仍需评审依据 |
| `reconcile` | running 且之前的租约已到期或已释放 | 先拿运行编号或业务凭证核对外部结果；绝不据此直接重做 |

有效租约内的任务不会重复进入任何队列。没采用过租约的 running 任务可能仍由旧客户端处理，不视为失联。暂停、待审批、等人、等待外部、阻塞、已结束等不进入以上队列，不用领取来代替真实条件或决策。进入评审时谁具备独立性由调用方控制，名称并非身份验证。

## 给程序使用

- **先看，非必需**：`task_queue` 接收 `{"stage":"execution","offset":0,"limit":20}`，返回 `items`（每项包含 `task` 和 `lease`）、`total`、`next_offset`，CLI 对应 `queue execution --offset 0 --limit 20`。默认每页 100，最大 500。单次读取共用一个快照和一个时刻；翻页时其他协作者可能已领取，不以页码保证不漏单。
- **直接领取**：写模式 MCP 工具 `task_claim_next` 接收 `{"stage":"execution","owner":"worker-2","ttl":300,"key":"request-271"}`。优先任务更新时间最早者，同一时刻按任务编号排序。查询候选、核验所选任务的事件和回执、分配租约，在同一 SQLite 写事务中完成。已有按编号认领方式不变。从旧版迁移见[升级说明](installation.md#upgrade)。
- **核对再处理**：从领取结果的 `task_id` 调用 `task_handoff`。确认当前状态符合本次分工，租约仍有效，持有者及代数与本次领取一致。不要把回执中的历史状态当作现在有权限。对外动作仍需业务自己的去重和核对机制。
- **空队列**：直接领取没有候选时返回领域错误 `no available task in this stage`（CLI 退出码 3），不记成功回执。等候真实变化后再尝试；不要把所有领域错误都当作空队列。发现事件损坏时不发租约，按[恢复手册](recovery.md)核验。明确无法继续的任务应转到相应等待或阻塞状态，仅释放而不更新任务状态可能让下一位仍领到它。
- **断连**：原样重投同一请求，成功的请求键在整个账本内唯一，不能改阶段、身份或期限复用。下一次新领取用新键。
