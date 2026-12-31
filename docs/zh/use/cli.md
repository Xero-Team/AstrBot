# CLI 指令

AstrBot CLI 用于初始化运行目录、启动 AstrBot、修改常用配置和管理插件。当前 fork 不发布独立 PyPI 包，因此本页假设你已经按[源码部署](/deploy/astrbot/cli)完成 `uv sync`，并在仓库根目录执行命令。

下文表格用 `astrbot` 表示命令名；在源码 checkout 中请使用完整前缀：

```bash
uv run astrbot --help
```

## 顶层指令

| 指令                      | 用途                                                              |
| ------------------------- | ----------------------------------------------------------------- |
| `astrbot init`            | 将 CLI runtime root 初始化；默认当前目录，`ASTRBOT_ROOT` 可覆盖。 |
| `astrbot run`             | 在前台启动 AstrBot。                                              |
| `astrbot install-browser` | 安装本地文转图所需的 Playwright Chromium。                        |
| `astrbot conf`            | 查看或修改常用配置项。                                            |
| `astrbot password`        | 交互式修改 WebUI 登录密码。                                       |
| `astrbot plug`            | 创建、安装、更新、删除或搜索插件。                                |
| `astrbot client`          | 只读查询运行中的 AstrBot Dashboard API。                          |
| `astrbot help`            | 查看 CLI 帮助。                                                   |
| `astrbot --version`       | 查看 CLI 版本。                                                   |

## 初始化与启动

CLI 模式第一次运行时：

```bash
uv run astrbot init
uv run astrbot run
```

`init` 会创建 `.astrbot` 标记、`data/` 子目录并检查 Dashboard。`astrbot init --yes`（或 `-y`）仅跳过首次安装目录确认，不会跳过文件锁、初始密码设置或其他后续确认。直接使用 `uv run main.py` 的源码启动流程不要求这个标记。

CLI 解析 runtime root 时优先使用 `ASTRBOT_ROOT`，未设置时才用当前工作目录。这与 `main.py` 一致；CLI 不使用 Desktop 包的家目录默认根。

`astrbot run`、`uv run main.py` 和镜像 `CMD` 共用 `data/astrbot.lock`。一个 `data/` 只允许一个进程；第二个实例会在打开数据库前失败退出。这是咨询锁（advisory lock）：进程退出后由操作系统释放，磁盘上残留的锁文件本身不占锁。POSIX 上还会 `flock` `data/` 目录，因此删掉正在持有的 `astrbot.lock` 不能让第二个进程进来。旧的 `<root>/astrbot.lock` 已不再使用。`astrbot init` 在确认安装目录之后使用同一把锁。

`run` 常用选项：

| 选项                | 用途                                           |
| ------------------- | ---------------------------------------------- |
| `-p, --port <PORT>` | 临时覆盖 WebUI 端口。                          |
| `-r, --reload`      | 启用插件自动重载。                             |
| `--reset-password`  | 启动时重置随机初始密码，并显示在连接的终端中。 |

```bash
uv run astrbot run --port 6185
uv run astrbot run --reload
uv run astrbot run --reset-password
```

CLI 没有远程监听快捷参数。远程访问仍需设置 `dashboard.host` 或 `ASTRBOT_DASHBOARD_HOST`，详见 [WebUI](/use/webui)。

源码入口也支持密码重置：

```bash
uv run main.py --reset-password
```

也可以只为本次启动设置环境变量 `ASTRBOT_RESET_DASHBOARD_PASSWORD=1`。`astrbot run` 和 `python main.py` 都支持这种方式。通过 WebUI 重启时不会再次重置密码。

> [!WARNING]
> 如果在 Shell 或容器配置中长期保留这个变量，每次从外部启动 AstrBot 都会再次重置密码。重置后请从启动环境中移除它。

## 本地文转图浏览器

启用 T2I 或插件 HTML 渲染前执行一次：

```bash
uv run astrbot install-browser
```

该命令调用当前 Python 环境中的 Playwright 安装 Chromium。它不会启动 AstrBot。

## 只读查询运行中的实例

`astrbot client` 只作为本机回环地址上现有 `/api/v1` HTTP API 的薄封装，不新增入口边界或独立鉴权。使用前先在 WebUI **设置** 中创建 API Key，并把 Key 放入环境变量 `ASTRBOT_API_KEY`（或显式传入 `--api-key`）；Key 不会写入日志，也不会回显在错误输出中。

| 指令                             | 用途                                   | 所需 scope |
| -------------------------------- | -------------------------------------- | ---------- |
| `astrbot client stats`           | 查看用量与运行统计                     | `stats`    |
| `astrbot client provider-tokens` | 查看 Provider Token 用量               | `stats`    |
| `astrbot client bots`            | 列出可用机器人与平台                   | `im`       |
| `astrbot client sessions`        | 分页列出会话                           | `chat`     |
| `astrbot client status`          | 查看运行版本与启动时间（公开只读接口） | 无         |

```bash
export ASTRBOT_API_KEY="<your-api-key>"
uv run astrbot client --port 6185 stats --sections daily_usage
uv run astrbot client bots --json
```

`--host` 只接受回环地址（`127.0.0.1`、`::1` 或 `localhost`），默认连接 `127.0.0.1:6185`。`--json` 输出原始 JSON 响应便于管道处理；其他情况下输出便于阅读的键值。401、403、超时、非 JSON 响应和超过 4 MiB 的响应都会显示通用错误提示，不打印服务端原文、URL 或 Key。

## 配置

```bash
uv run astrbot conf get
uv run astrbot conf get dashboard.port
uv run astrbot conf set dashboard.port 6185
```

CLI 支持的常用键包括 `timezone`、`log.level`、`dashboard.port`、`dashboard.username`、`dashboard.password` 和 `callback_api_base`。修改密码时会把 PBKDF2 哈希写入 `pbkdf2_password`，并清空遗留的 `password` 字段。不要手工生成哈希值。`conf set dashboard.password` 不接受明文密码参数：省略值会进入隐藏输入提示，传入 `-` 则从标准输入读取。

也可以使用专门的交互式命令：

```bash
uv run astrbot password
uv run astrbot password --username admin
```

## 插件

```bash
uv run astrbot plug list
uv run astrbot plug list --all
uv run astrbot plug search <QUERY>
uv run astrbot plug install <MARKET_NAME>
uv run astrbot plug update [NAME]
uv run astrbot plug remove <NAME>
uv run astrbot plug new <NAME>
```

### 从本地目录安装

v4.26.3 之后，CLI 支持直接复制本地插件目录：

```bash
uv run astrbot plug install ../my-plugin
```

插件目录必须包含 `metadata.yaml`，其中 `name` 必须是合法的单目录名，并且目标 `data/plugins/<name>` 不得已存在。

开发时可以使用 editable 模式创建目录链接，使源目录修改立即可见：

```bash
uv run astrbot plug install --editable ../my-plugin
# 等价短选项
uv run astrbot plug install -e ../my-plugin
```

editable 模式依赖操作系统的符号链接能力和权限；发布或迁移实例时不要把这个链接当成完整插件副本。editable 安装不能用 `astrbot plug update` 原地更新，命令会拒绝并提示重新安装。

### 更新插件

`astrbot plug update` 会在插件目录旁创建隐藏的临时备份，更新成功后删除；更新失败时用该备份恢复原目录。不要手动移动或删除更新期间出现的备份目录，也不要把它当作长期备份。

### 代理

市场安装或更新可以传入 GitHub **URL 前缀镜像**。该值必须是已校验的公开 HTTPS origin，不是普通 HTTP 正向代理：

```bash
uv run astrbot plug install example-plugin --proxy https://gh-proxy.example.com
uv run astrbot plug update --proxy https://gh-proxy.example.com
```

## 帮助

```bash
uv run astrbot help
uv run astrbot help run
uv run astrbot plug --help
uv run astrbot --version
```
