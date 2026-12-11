# 玄织发布记录

## 0.5.0：从安装到灾后交接

- 面向人的下载入口：[GitHub Releases](https://github.com/norviglc-rgb/Xuanzhi-Core/releases)。交付 wheel、源码包及 SHA-256；不在 PyPI 上注册同名项目。
- [安装指南](installation.md)：核心无需第三方运行时。启用 MCP 时再安装官方 Python SDK 和协议校验依赖。
- [恢复指南](recovery.md)：可在运行中生成封存快照；核验之后，作为**新任务**恢复到新账本，不把旧的持有者、租约或外部操作当作当前事实。原库、其他现有文件和已有版本的发行资产不应被替换。
- 跨平台测试使用同一发行包，而不是在每台操作系统分别从工作目录运行不同的源码。确切结果和硬件环境以版本对应的 Actions 日志为准。

## 已合并的基础

| 版本 | 可使用的能力 | 实现和测试 |
|---|---|---|
| 0.4 | 有时限的认领、到期接手、旧代数拒写 | [PR #6](https://github.com/norviglc-rgb/Xuanzhi-Core/pull/6) |
| 0.3 | 两个执行器看到一致、经过完整核验的任务交接 | [PR #4](https://github.com/norviglc-rgb/Xuanzhi-Core/pull/4) |
| 0.2 | 跨进程 MCP 接入，默认只读，显式允许变更 | [PR #2](https://github.com/norviglc-rgb/Xuanzhi-Core/pull/2) |
| 0.1 | 本地事件、状态迁移、证据、可重复投递的命令与中文简报 | [PR #1](https://github.com/norviglc-rgb/Xuanzhi-Core/pull/1) |

这四个版本标识代码里程碑；首次带可下载安装附件的正式发行是 0.5 系列。
