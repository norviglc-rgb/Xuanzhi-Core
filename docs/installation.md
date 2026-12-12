# 用发行包安装玄织

从[本项目的 Releases 页面](https://github.com/norviglc-rgb/Xuanzhi-Core/releases)选择版本。下载该版本下的 `.whl`、`.tar.gz` 和 `SHA256SUMS` 到同一空目录。前者是安装包，后者是可查看、重建的源码包。**不假定 PyPI 上的同名包就是本项目。** 如果看不到对应版本的附件，说明该版本尚未正式发布，仍可使用首页的源码入口。

<a id="upgrade"></a>
## 已有旧账本？

**先停掉旧版写入进程，按[恢复手册](recovery.md)备份并核验，再升级所有客户端。** 0.7 只读查看和备份不改旧版账本。首次以写模式打开时，将旧格式 1 或 2 在单个事务中迁移到格式 3，用于保存拒绝信号的时间。原任务、事件和租约保留。旧客户端不支持新格式，不要通过改版本号来降级。若要保留下线前的可用旧环境，请在所有进程关停后另存完整工作目录（包括可能存在的 SQLite 配套文件）；封存快照不是可直接写入的工作副本。

## 1. 核对下载

- Linux：在下载目录运行 `sha256sum -c SHA256SUMS`。
- macOS：运行 `shasum -a 256 -c SHA256SUMS`。
- Windows PowerShell：在同一目录运行以下命令，成功时会列出两个文件；缺失或被更改时会报错并停止。

```powershell
Get-Content .\SHA256SUMS | ForEach-Object {
  $hash, $name = $_ -split '  ', 2
  if ((Get-FileHash -LiteralPath $name -Algorithm SHA256 -ErrorAction Stop).Hash -ne $hash) {
    throw "校验失败：$name"
  }
  Write-Output "OK: $name"
}
```

SHA-256 是下载完整性验证，不是对作者身份的独立签名。请从本项目发布页同时获取清单与文件。

## 2. 安装并亲自验收

需要 Python 3.10 或更高版本。下面以 0.7.0 为例；选其他版本时替换完整文件名。Windows 使用 `py -3` 创建虚拟环境，macOS / Linux 使用 `python3`。不开启环境也能直接调用：

| | Windows PowerShell | macOS / Linux |
|---|---|---|
| 创建虚拟环境 | `py -3 -m venv .venv` | `python3 -m venv .venv` |
| 安装核心，不访问包索引 | `.\.venv\Scripts\python -m pip install --no-index --no-deps .\xuanzhi_core-0.7.0-py3-none-any.whl` | `.venv/bin/python -m pip install --no-index --no-deps ./xuanzhi_core-0.7.0-py3-none-any.whl` |
| 初次体验 | `.\.venv\Scripts\xuanzhi --db demo.sqlite demo` | `.venv/bin/xuanzhi --db demo.sqlite demo` |
| 核验历史 | `.\.venv\Scripts\xuanzhi --db demo.sqlite verify demo-review` | `.venv/bin/xuanzhi --db demo.sqlite verify demo-review` |

最后应能看到 `ok: true`（JSON），并核验到 7 个事件。断网也能进行核心操作。

## 3. 让 Agent 接入

仅安装核心不会安装第三方 MCP SDK。需要 MCP 时，改用虚拟环境中的 Python 安装带 extra 的**同一 wheel**：

```powershell
.\.venv\Scripts\python -m pip install ".\xuanzhi_core-0.7.0-py3-none-any.whl[mcp]"
```

```sh
.venv/bin/python -m pip install './xuanzhi_core-0.7.0-py3-none-any.whl[mcp]'
```

这一步需要包索引或预先准备好的依赖缓存。客户端配置的命令填虚拟环境内 `xuanzhi-mcp` 的**绝对路径**，不要把终端激活脚本当作 MCP 命令。参数与读写区别见 [MCP 手册](mcp.md)。遇到问题请注明系统、Python 版本、安装包版本、CLI 是否通过；不需要提交账本或任何凭据。

## 支持范围的依据

每次 PR 和 main 构建都从**同一个 wheel**在 GitHub 托管 Ubuntu、Windows、macOS 上运行：校验下载、安装 SDK、用 CLI 建账、MCP 认领并推进、核对两个客户端的交接记录，再封存快照、新建恢复账本并核验任务。跨系统路径验证使用 Python 3.12；Linux 核心另测 Python 3.10、3.12 和 3.14。具体是否全绿以[该版本实际 Actions 运行](https://github.com/norviglc-rgb/Xuanzhi-Core/actions/workflows/test.yml)为准。并不表示测试过所有 Python / 系统组合或第三方 Agent 客户端。发布工作只会在 main 通过这些检查后运行；不会向 PyPI 上传，不替换已有版本。
