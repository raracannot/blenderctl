# INSTALL — blenderctl 快速安装（Windows）

> 这是 **blenderctl v1.1.0** 的离线发布包。解压即用，不需要 clone 仓库、不需要联网
> （只有第一次装 Python 依赖时需要 PyPI）。
>
> 完整设计说明看 [README.md](README.md)；给 agent 的操作守则看 [AGENTS.md](AGENTS.md)。

## 它是什么

```
MCP 客户端（DSH / Claude Desktop / Cursor …）
   │  MCP · JSON-RPC over stdio
   ▼
server.py                        ← 本包的服务端（一个普通 Python 进程）
   │  NDJSON over TCP · 127.0.0.1:9877+
   ▼
Blender 插件 blender_ctl         ← 装进 Blender 的 addon
```

一句话：让 agent 用 `mcp__blenderctl__*` 工具精确操控 Blender，返回值是结构化的，
出错精确到行号，多个 Blender 同时开也不会改错文件。

## 安装（4 步，约 5 分钟）

### 第 1 步：装 Blender 插件

任选一种：

**A. 用 Blender 自带的安装器（推荐）**

`编辑 > 偏好设置 > 插件 > 右上角 ⚙ > 从磁盘安装…` → 选本包里的
`blender_ctl-1.1.0-blender-addon.zip`（如果你拿到的是单独的那个 zip），
或把 `addon/blender_ctl/` 整个文件夹手动复制到插件目录后重启 Blender。

**B. 手动复制**

| Blender 类型 | 目标目录 |
|---|---|
| portable 版 | `<blender>/portable/scripts/addons/blender_ctl/` |
| 安装版 | `%APPDATA%\Blender Foundation\Blender\<版本>\scripts\addons\blender_ctl\` |

复制后目录里应该直接看到 `__init__.py`（即 `.../addons/blender_ctl/__init__.py`）。

然后在 `编辑 > 偏好设置 > 插件` 搜索 **Blender Control Bridge** → 勾选。

### 第 2 步：连接 Blender

3D 视图里按 `N` → 侧边栏 **BlenderCtl**：

- **端口**：默认 `9877`。多开时每个 Blender 改成不同端口（9878、9879…）。
- ☑ **启动 Blender 时自启 MCP**：勾上就不用每次手点。
- 点 **连接 AI**，状态变成已监听即可。

> 想让 agent 连上，这一步必须做。插件装好但没点「连接 AI」，服务端会报
> `没有发现运行中的 Blender`。

### 第 3 步：装服务端依赖

在解压出来的目录里（要求 Python 3.10+）：

```powershell
cd <解压目录>\blenderctl-mcp-1.1.0

# 有 uv（推荐）
uv venv --python 3.11 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt

# 没有 uv
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

`requirements.txt` 里钉死了 `mcp==1.27.2`，不要升级到 2.x（导入路径变了）。

### 第 4 步：注册到你的 MCP 客户端

**DSH**：把 `examples/dsh-cordis.patch.yml` 的内容合并进
`~/.dsh/profiles/<profile>/cordis.patch.yml`，把里面的路径改成你的解压位置，
然后**重启 DSH**。

**Claude Desktop**：把 `examples/claude_desktop_config.json` 的内容合并进
`%APPDATA%\Claude\claude_desktop_config.json`，改路径，重启 Claude。

**Cursor / Cline / 其他**：照抄同样的 `command` + `args`（`transport` 选 `stdio`）即可。

工具名会带服务器前缀，例如 `mcp__blenderctl__run`。

## 验证

```powershell
# 1) 能看到几个 Blender（不经过 MCP，最直接）
.venv\Scripts\python.exe server.py --targets

# 2) 全链路自测：握手 / ctx / 执行 / 报错定位 / 截图 / batch
.venv\Scripts\python.exe server.py --selftest

# 3) 从 MCP 协议层验证（会打印 18 个工具）
.venv\Scripts\python.exe tools\test_mcp.py
```

`--targets` 期望输出里有 `"port": 9877`、`"pid": <blender 的 pid>`。

## 常见问题

| 现象 | 处理 |
|---|---|
| `没有发现运行中的 Blender` | 插件面板没点「连接 AI」；或端口被改过（`--targets` 看） |
| `端口 9877 已被占用` | 另一个 Blender 占着，改成 9878 再点连接 |
| `ModuleNotFoundError: mcp` | 客户端里配的解释器不是这个 `.venv` 的 |
| `ImportError: cannot import name 'fastmcp'` | mcp 装成了 2.x，`pip install mcp==1.27.2` |
| 工具列表里没有 `blenderctl` | 客户端没重启；或 `command`/`args` 用的不是绝对路径 |
| Blender 卡住"未响应" | 长任务（render / 大文件导入）在主线程跑，等它结束，别重试 |

## 包内容

```
blenderctl-mcp-1.1.0/
├── README.md            完整说明（架构 / 工具 / 多实例 / 安全模型）
├── INSTALL.md           本文件
├── CHANGELOG.md         版本记录
├── LICENSE              MIT
├── requirements.txt     依赖（mcp==1.27.2）
├── server.py            MCP 服务端
├── addon/blender_ctl/   Blender 插件源码
├── docs/PROTOCOL.md     底层 NDJSON 协议（自己写客户端时看）
├── examples/            MCP 客户端配置示例
└── tools/               三个自测脚本
```

## 卸载

1. 客户端配置里删掉 `blender-ctl-mcp` 这一项；
2. Blender 偏好设置里取消勾选（或删掉 `addons/blender_ctl/` 目录）；
3. 删掉 `.venv` 和本目录即可，没有写注册表、没有后台服务。

## 安全提醒

服务端口只绑 `127.0.0.1`，但**没有鉴权**：本机任意进程连上 9877 就能在 Blender 里执行任意
Python。这是本地自动化工具的固有取舍 —— 不要把端口映射到局域网，也不要在不可信的机器上常开。
