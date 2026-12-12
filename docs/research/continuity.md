# 玄织下一步：人不在时，停下的工作该不该继续？

2026-12-12 · 公开需求研究与本地实验，不是已发布功能

**先服务同时用两种以上编程助手、经常把构建和测试留到夜间的个人开发者与小团队。** 先解决一件事：工作因额度停下，原进程可能已退出，下一位协作者能否找到原任务，知道该继续哪一步、为什么现在可以继续，以及哪些动作不能重做。

第一件要验证的不是“能不能在某个时间发送继续”，而是**多个执行器之间能否只交接给一个合适的人或程序，同时保留最新的停止决定**。如果只用一个客户端、只需要订个闹钟，现成方案更合适。项目现有三条公开 Issue（[#3](https://github.com/norviglc-rgb/Xuanzhi-Core/issues/3)、[#5](https://github.com/norviglc-rgb/Xuanzhi-Core/issues/5)、[#7](https://github.com/norviglc-rgb/Xuanzhi-Core/issues/7)）均由仓库所有者提交，不算外部客户验证。

## 用什么判断

取 2026 年 6 月 1 日至 11 月 30 日（六个完整月）公开 GitHub Issue。每仓单独按 reactions 降序，保留开闭两种状态，不含 PR。先看标题含 resume 的前 10 条，再去掉关键词，另看前 15 条标题作对照。样本编号见文末。

- 30 条定向样本来自 30 个不同账号。明确要求“额度恢复后自动续做”的有 6 条，来自 Codex 5 个账号（[#28931](https://github.com/openai/codex/issues/28931)、[#31386](https://github.com/openai/codex/issues/31386)、[#34188](https://github.com/openai/codex/issues/34188)、[#48392](https://github.com/openai/codex/issues/48392)、[#43605](https://github.com/openai/codex/issues/43605)）和 [OpenCode 1 个账号](https://github.com/anomalyco/opencode/issues/43126)。补查有 [OpenAI 社区同类请求](https://community.openai.com/t/feature-request-automatically-resume-goal-tasks-after-usage-limits-reset/1411242)，[中文社区也有人报告额度用完后任务中断](https://www.v2ex.com/t/1242585)。补查不计入样本，也不能假定相互独立。
- **对照中 45 个标题没有一条直接提出这个要求**。额度、稳定性、权限和界面问题不能一概算作续做需求。不能把 6/30 当作总体比例，更不能据此推算付费人数。不同仓的排序、标题用词和客户端内建能力都会影响取样。
- 为什么不只做额度提醒？[Codex #62611](https://github.com/openai/codex/issues/62611) 把等待构建、额度和子任务一起提了出来；[OpenCode #65481](https://github.com/anomalyco/opencode/issues/65481) 需要区分不同执行器的进程和会话；[Claude Code #97055](https://github.com/anthropics/claude-code/issues/97055) 希望交接时不再手点新会话。[Codex #33398](https://github.com/openai/codex/issues/33398) 报告交接后原目标被忘记。这些是不同诉求的交集，**跨执行器愿不愿采用玄织仍是待验证的假设**。
- 为什么不能一律自动续做？[OpenCode 用户](https://github.com/anomalyco/opencode/issues/56032) 报告重启后无意消耗额度，[另一位](https://github.com/anomalyco/opencode/issues/51213) 报告第二个进程接走仍在运行的会话，[已关闭的 #54180](https://github.com/anomalyco/opencode/issues/54180) 记录拒绝后又恢复的情形。[Claude Code #98012](https://github.com/anthropics/claude-code/issues/98012) 报告单机 11 次同名限流错误中有 2 次并非可等到恢复的窗口。这里引用的是当时的用户报告，不断言现在仍有这些缺陷。

## 已有选择，以及不做什么

| 用户真正想做的事 | 已有选择 | 玄织的决定 |
|---|---|---|
| 同一会话等额度恢复 | [Claude Code 2.1.339 变更记录](https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md) 已涉及自动继续和用户叫停；[Rewake](https://github.com/codizelabs/agent-rewake) 支持多个客户端、额度等待与工作区变动检查；[agent-autoresume](https://github.com/StylesDevelopments/agent-autoresume) 提供终端监视和无界面包装 | 不再造键盘模拟器，不把一个计时器包装成新产品 |
| 带着上下文换工具 | [AgentCarry](https://github.com/Jettlin927/agentcarry) 能交代上下文在转移时丢了什么 | 不复制完整聊天，试验只带任务版本、原执行编号、检查点和结果核对依据 |
| 关联任务和分派 | [Beads](https://github.com/gastownhall/beads) 支持依赖图、就绪查询和原子认领 | 不竞做通用看板，优先验证中断后的任务能否被正确接回 |
| 定时、持久执行、等待事件 | [Temporal](https://docs.temporal.io/durable-execution) 已处理进程失败后的工作流恢复 | 复用已有执行器。玄织的实验只回答“这次谁能接、为什么”，不新建定时服务 |

这些来自项目自身文档，不是横向实机性能排名。更强的竞争对手可能是用户继续只用原工具。

## 可复现实验：先复查，后接手

在仓库根目录运行：

```sh
python -m benchmarks.continuity_trial
```

[实验脚本](../../benchmarks/continuity_trial.py) 创建临时账本，写入 16 个合成情形，关掉写连接，再用只读连接核验。也可用已安装 [v0.6.0](https://github.com/norviglc-rgb/Xuanzhi-Core/releases/tag/v0.6.0) 的环境运行 `python -I benchmarks/continuity_trial.py`。不使用账号、不读取真实业务数据或连接供应商、不发消息。

| 观察 | 结果 |
|---|---|
| v0.6.0 原有五个队列 | 仅 1 项进入中断核对队列；已到期且已恢复的资源等待仍不会被领取。这是原始语义，不是漏记。 |
| 试验：快照 + 明确等待原因、恢复时间、检查点、允许续做、当前可用性和副作用状态 | 1 项候选，2 项查额度，1 项继续等，2 项先核对结果，1 项有人持有，9 项保持原状。 |
| 关键反例 | 取消和已完成的任务原本也有到期记录；只看旧闹钟会误判。欠费、模糊错误、缺少新信号也不能当作恢复。 |

这里的“候选”不是已经恢复、也不是执行授权。实验验证的是输入与分流规则的一致性，不是预测准确率。可用性和恢复时间来自模拟数据，真实接入仍需验证其来源、时效、账号和会话是否相符。正式接手须把任务版本和租约复核放在同一写事务中；外部动作的去重依然要在目标系统完成。

## 下一轮只看用户行为，不靠多加功能证明价值

1. 优先试验能给出结构化信号的执行器，先接只读观察。对每次真实中断记录匿名编号、等待原因、可继续时间、首次有效进展、手工催促次数、误恢复和重复外部动作。不给用户发送测试消息，不上传会话、代码或密钥。
2. 以同一使用者、同类任务在原客户端或现有插件上的表现作对照。以供应商确认可用为起点，**出现新测试结果或新产物**才算续做成功，不把发了“继续”算作进展。只比较原本允许自动续做的任务，另列无法确定恢复条件的比例。
3. 预先设定试点决策：至少 3 名独立使用者、20 次可对照中断，人工催促率至少减半、恢复至有效进展的中位耗时下降、零误续和零重复外部操作，且至少 2 人在第二周主动复用，才推进正式集成。出现误续就先停自动动作。若主要需求已被单客户端覆盖，或真实复用不足，保留为交接接口示例，不单独做产品。**尚无该试点数据，也未验证付费需求。**

## 样本记录

GitHub Issues 查询为 `repo:OWNER/REPO is:issue created:2026-06-01..2026-11-30 resume in:title`，按 reactions 降序；对照去掉 `resume in:title`。反应数和标题可变，以下为本次取样时的顺序，可按编号复核，编号并非客户数。

- openai/codex：[28931](https://github.com/openai/codex/issues/28931)、[40819](https://github.com/openai/codex/issues/40819)、[37403](https://github.com/openai/codex/issues/37403)、[48230](https://github.com/openai/codex/issues/48230)、[64667](https://github.com/openai/codex/issues/64667)、[31386](https://github.com/openai/codex/issues/31386)、[34188](https://github.com/openai/codex/issues/34188)、[48392](https://github.com/openai/codex/issues/48392)、[43605](https://github.com/openai/codex/issues/43605)、[27731](https://github.com/openai/codex/issues/27731)。
  - 对照：59060、28224、28879、25719、30364、34035、28969、48195、58530、31814、55744、48074、28058、35058、48237。
- anthropics/claude-code：[112408](https://github.com/anthropics/claude-code/issues/112408)、[92183](https://github.com/anthropics/claude-code/issues/92183)、[74662](https://github.com/anthropics/claude-code/issues/74662)、[94369](https://github.com/anthropics/claude-code/issues/94369)、[83809](https://github.com/anthropics/claude-code/issues/83809)、[66005](https://github.com/anthropics/claude-code/issues/66005)、[107881](https://github.com/anthropics/claude-code/issues/107881)、[93021](https://github.com/anthropics/claude-code/issues/93021)、[75579](https://github.com/anthropics/claude-code/issues/75579)、[82969](https://github.com/anthropics/claude-code/issues/82969)。
  - 对照：107757、65697、77136、73125、84862、85891、65961、97074、91870、73365、89673、87647、83033、65833、66504。
- anomalyco/opencode：[43126](https://github.com/anomalyco/opencode/issues/43126)、[56032](https://github.com/anomalyco/opencode/issues/56032)、[48915](https://github.com/anomalyco/opencode/issues/48915)、[39196](https://github.com/anomalyco/opencode/issues/39196)、[31813](https://github.com/anomalyco/opencode/issues/31813)、[54180](https://github.com/anomalyco/opencode/issues/54180)、[65481](https://github.com/anomalyco/opencode/issues/65481)、[51213](https://github.com/anomalyco/opencode/issues/51213)、[46135](https://github.com/anomalyco/opencode/issues/46135)、[36654](https://github.com/anomalyco/opencode/issues/36654)。
  - 对照：36140、32157、37012、34498、38281、39875、38528、37564、37852、31122、36942、33742、48811、48882、59387。
