# 用 MCP 交接玄织任务

**什么时候用：** 你已从终端创建一个账本，想让另一个支持 MCP stdio 的客户端自行找到任务、理解当前限制，并把结果交还给下一位。无需另外部署数据库服务、启动 HTTP 端口或提供模型密钥。

## 配置一个客户端

从仓库根目录在专用虚拟环境安装：

```shell
python -m pip install ".[mcp]"
xuanzhi --db ./teams.sqlite demo
```

在客户端的 stdio/MCP 设置中，命令填安装后的 **xuanzhi-mcp 绝对路径**，参数为 **--db** 和实际的 **teams.sqlite 绝对路径**。如果使用常见的 mcpServers 配置，下面是形状示例；请替换两处路径。

```json
{
  "mcpServers": {
    "xuanzhi": {
      "command": "/absolute/path/to/venv/bin/xuanzhi-mcp",
      "args": ["--db", "/absolute/path/to/teams.sqlite"]
    }
  }
}
```

Windows 的命令通常是虚拟环境中的 `Scripts/xuanzhi-mcp.exe`。进程通过标准输入输出与客户端握手，不提供浏览器页面；从终端单独启动后安静等待输入是正常现象。不要拿真实项目秘密当作演示参数。

## 只查，或交接并推进

| 工具 | 输入要点 | 返回 |
|---|---|---|
| task_resume_plan | 可选 after、limit | [重启恢复清单](recovery-plan.md)：按额度范围分组、下次检查时间与翻页游标，只读 |
| task_resume_status | task_id | [接手前的下一步判断](continuation.md)，只读，不代查账户 |
| task_resume | task_id、owner、ttl、key、signal | 核对新鲜额度观测并原子接手，仅写模式；仅 resumed 可继续执行 |
| task_queue | stage，可选 offset、limit | [按阶段浏览可领任务](queues.md)，不占用 |
| task_claim_next | stage、owner、ttl、key | 同一事务选取并认领一项，返回租约回执，仅写模式 |
| task_list | offset、limit（可选，单页至多 500） | 一页任务、总数、下一页位置 |
| task_handoff | task_id、可选 limit（1..50） | 一致快照中的已核验交接包，包括完整性锚点、有限尾部和合法后继 |
| task_lease | task_id | 当前认领状态、持有者、代数、到期时间 |
| task_get | task_id | 当前状态、修订号、时间 |
| task_next | task_id | 每个合法后继状态和证据要求 |
| task_events | task_id、可选分页 | 事件及其上下游散列 |
| task_verify | task_id | 回放与当前快照是否一致 |
| task_brief | 无 | 按需处理、待审核、等待、推进、收尾分组 |
| task_create | task_id、title、key | 初始任务快照，仅写模式 |
| task_transition | task_id、state、expected、key，可选 actor、evidence、fence | 成功写入时的快照，仅写模式 |
| task_claim | task_id、owner、ttl、key | 取得限时认领，仅写模式 |
| task_renew | task_id、owner、fence、ttl、key | 续期并保留当前代数，仅写模式 |
| task_release | task_id、owner、fence、key | 释放当前认领，仅写模式 |

**默认是真只读。** 缺失账本不会被创建；未知数据库不会被接管；写入工具不在列表内，直接调用也无效。如果这个客户端本来就应当写入，在它的启动参数末尾添加 `--write`。只能操作启动时指定的数据库，不能通过工具参数另选文件、执行 shell 或传入 SQL。这个开关不是多用户身份验证，谁能启动或修改本地进程仍由操作系统决定。

例如，一位协作者创建 `release-7`，另一位先用 `task_next` 读取修订与合法目标，然后把同一个稳定命令键用于提交和重试。遇到过期修订不能直接用更新的数字盲重试，要先核对其他协作者已经做了什么。对历史做分页时，单个响应是同一数据库快照；多个独立响应之间如有写入，不属于同一快照。

## 返回与兼容性

成功返回 `structuredContent = {"ok":true,"data":…}`，同时附同样的 JSON 文本供基础客户端读取。工具级失败使用 `isError=true` 及结构化错误；不可用工具属于协议错误。接口由官方 MCP Python SDK v1 提供，使用版本协商，已按 **2025-11-25** 协议实测；不声称已适配后续协议代际或所有客户端。

[官方协议：初始化](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) · [官方协议：工具](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) · [Python SDK](https://github.com/modelcontextprotocol/python-sdk)

## 验证

安装可选依赖后在仓库根目录运行 `python -m unittest discover -s tests -p test_mcp_server.py -v`。官方 SDK 客户端测试和独立 JSON-RPC 子进程测试走真实 stdio，不依赖在线模型。只安装基本 CLI 的环境会跳过 MCP 专属测试，这不是 MCP 验收通过。
