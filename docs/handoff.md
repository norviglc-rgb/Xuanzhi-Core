# 让下一位接手：一份交接包，两种读法

场景：A 负责实现，B 只负责评审。两人或两个 Agent 共享同一份本地账本，没有共同的聊天历史。以下是演示数据，不会部署产品、花费额度或联系任何人。

## A 把任务交到等评审状态

在仓库根目录逐行运行；已经安装的环境可以把 `python -m xuanzhi` 换成 `xuanzhi`。

```shell
python -m xuanzhi --db review.sqlite create R17 "验证小组能否接手离线安装包" --key r17-1
python -m xuanzhi --db review.sqlite transition R17 intake --expected 1 --key r17-2
python -m xuanzhi --db review.sqlite transition R17 planning --expected 2 --key r17-3
python -m xuanzhi --db review.sqlite transition R17 planned --expected 3 --key r17-4
python -m xuanzhi --db review.sqlite transition R17 running --expected 4 --key r17-5
python -m xuanzhi --db review.sqlite transition R17 waiting_review --expected 5 --key r17-6 --actor implementer
```

## B 从一条调用恢复事实

```shell
python -m xuanzhi --db review.sqlite handoff R17 --limit 2
python -m xuanzhi --db review.sqlite handoff R17 --limit 2 --format json
```

对应的只读 MCP 工具是 `task_handoff`，参数 `{"task_id":"R17","limit":2}`。三个入口给的是同一账本的事实，而不是三段独立的推测：

- 版本 6，等待评审；应显示最后 2 条、折叠前 4 条，全部 6 条及其回执均已核验。
- 合法后继及其必要依据直接来自状态机。等待评审**不是**已经评审通过。B 阅读外部报告后，再选择是否批准、要求返工、继续推进或升级处理。
- `integrity.head_hash` 是最后一个已核验事件的 SHA-256。如果两位协作者在不同时间交接，比较 task_id、revision 和此散列可区分核验的快照。不代表外部评审者确实签署了报告。

如果 B 读完后其他协作者已经推进，必须在下一次真正写入时带上刚看到的 `expected=6`；发现冲突即重读，而不是把旧判断套到新版本上。这个报表不会自动替人选择或执行下一步。

交接格式目前是 `schema_version=1`，包含 task、integrity、recent_events、omitted_events、next。已加入限时认领管理的任务还会附同一快照下的 `lease`（持有者、代数与认领状态）；能走某条状态边不代表手里持有写权限。默认展示最近 8 条，可设置 1 至 50；完整核验需要读取全部历史，因此成本随该任务的事件数增长，输出窗口不会跳过早期损坏。仅需轻量查询当前状态时用 `get` 或 `next`。
