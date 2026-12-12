# 两名协作者争抢、退出和接手时，谁能继续写？

修订号用来回答“任务自我上次观察后变了吗”，不等于“任务现在归谁处理”。需要独占推进的任务可以**主动进入限时认领模式**。一次认领以后，后续状态写入都按这个模式执行，即使上一份认领已经释放。从未认领的任务维持原有工作方式。

## 从同一份本地账本练习

一个新文件即可；示例不联网也不运行实际外部任务。下列命令用安装版 `xuanzhi`，在源码目录可以改写为 `python -m xuanzhi`。

```shell
xuanzhi --db race.sqlite create demo-task "两位协作者核对公开文档" --key start-task
xuanzhi --db race.sqlite claim demo-task alice --ttl 60 --key alice-claim
xuanzhi --db race.sqlite lease demo-task
```

观察认领返回中的 `owner` 和 `fence`。如果这是刚创建的全新任务，此时是 `alice` 和第一代 `1`。在这 60 秒内 Bob 的认领应失败，而 Alice 可以推进。下面数字针对本次新库示例；真实工作中从当前回执读取，不要硬编码。

```shell
xuanzhi --db race.sqlite claim demo-task bob --ttl 60 --key bob-before-release
xuanzhi --db race.sqlite transition demo-task intake --expected 1 --actor alice --fence 1 --key alice-intake
xuanzhi --db race.sqlite renew demo-task alice --fence 1 --ttl 120 --key alice-renew
xuanzhi --db race.sqlite release demo-task alice --fence 1 --key alice-release
xuanzhi --db race.sqlite claim demo-task bob --ttl 60 --key bob-after-release
xuanzhi --db race.sqlite lease demo-task
```

第一行返回非零正是预期，不要用会遇错立刻退出的脚本把整组盲粘为一次动作。Bob 接手得到更高的代数。Alice 若用**新命令键**再次持旧代数提交，即使修订号仍正确，也应被拒；已成功的旧命令若完全原样重投，允许拿回原回执，但不产生新事件。**旧回执不重新授予认领权**。

如果 Alice 连释放都没来得及执行：到期前 Bob 不能抢占；到期后 Bob 以新命令键重新认领即可，无需管理员手工“解锁”。续约不会更换代数，重新取得才会递增。期限按秒，1 至 86400；运行期按本机时间判断，不把多个主机的时钟当同一个可信时钟。

## 从 Agent 操作

只读 MCP 工具 `task_lease` 可看任务是未纳管、当前有人认领、已过期还是已释放；写模式下的 `task_claim`、[`task_claim_next`](queues.md)、`task_renew`、`task_release` 才可以修改认领。推进受管理任务时，`task_transition` 使用当前快照的 `expected`，并携带当前 `actor` 与 `fence`。认领代数、任务修订号是两个不同的数。

v0.3 的已有账本在 v0.4 的只读入口不会为了升级被改写。首次以写方式打开时验证格式并在一个事务内迁移，原任务事件与散列仍可复核。请在重要资料上按自己的备份要求保留旧版副本；已升级的文件不要交给旧版程序写入。

## 两个不可省略的界限

- `owner` 是调用方提供的标识，`fence` 是防迟到写入的序号，不是秘密，不认证本人。受信任本地用户能做什么仍由文件/进程权限决定。
- 账本只约束自己的状态写入。上一位超时不说明外部发布、邮件或订单没有发生。先在目标系统核对，再用目标支持的幂等、去重或围栏机制；不要因租约到期就重复外部副作用。
