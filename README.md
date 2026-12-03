# blenderctl

> A structured, multi-instance Blender control channel for AI agents.
> 一个给 AI agent 用的 Blender 控制通道：结构化返回、出错带行号、自动 undo、多实例不串台。

MCP server + Blender addon。让 agent 能真正"看清状态、安全动手、精确指定改哪一台 Blender"，
而不是把 Python 代码丢进 Blender 里靠 `print` 猜结果。

- **18 个工具**：上下文快照、对象总表、对象详情、结构化执行、operator 安全调用、
  undo、选择、侧边栏定位、材质、截屏、预览渲染、正式渲染、批量改名、场景体检、批量执行
- **多实例**：每实例一个端口（9877+）；多开时**从不猜**，未指定目标直接报错并列候选
- **可诊断**：执行出错返回行号 + 源码行 + traceback；每个响应带 `pid / file / scene` 身份
- **防重复**：`idem_key` 幂等键，超时重试重放结果而不是重跑（避免模型导入两遍）
- **零遥测**：不发任何数据出去

---

## 为什么需要它

用现成的 `blender-mcp` 时，agent 会撞上三堵墙：

| 问题 | 后果 |
|---|---|
| `execute_code` 只回 stdout，`return` 被丢弃 | 想取一个值就得 `print` 再解析字符串，多轮往返、多烧 token |
| 出错只回 `str(e)`，没有行号/traceback | agent 无法自我修正，只能靠猜重写代码 |
| 服务端只有一个全局连接，且插件用 `SO_REUSEADDR` | Windows 下第二个 Blender 能绑同一端口且**不报错** → 命令可能落到另一个实例，改错文件 |

blenderctl 针对这三点重写：结构化返回值、错误定位到行、端口独占 + 身份校验。

## 架构

```
┌─────────────────┐  MCP / JSON-RPC over stdio   ┌──────────────┐
│  Agent (MCP     │ ───────────────────────────► │  server.py   │
│  client: DSH /  │                              │  (this repo) │
│  Claude / ...)  │ ◄─────────────────────────── │              │
└─────────────────┘                              └──────┬───────┘
                                                        │ NDJSON over TCP
                                                        │ 127.0.0.1:9877+
                                                 ┌──────▼───────────────┐
                                                 │ Blender addon        │
                                                 │ blender_ctl          │
                                                 │ (queue → main thread)│
                                                 └──────────────────────┘
```

关键设计：**网络线程永不碰 `bpy`**。socket 线程只往队列塞请求，主线程的定时器统一取出执行，
所以响应是有序的、不会在后台线程里崩。`area`/`region` 在定时器上下文里是 `None`，
需要区域的 operator 由 `op(area_type=...)` 显式 `temp_override`。

## 环境要求

- Blender **4.0+**（在 5.1 / Python 3.13 上开发验证；`SO_EXCLUSIVEADDRUSE` 仅 Windows 生效）
- Python **3.10+** 给服务端用（推荐独立 venv）
- 一个支持 stdio MCP 的客户端（DSH / Claude Desktop / Cursor / Cline …）

## 安装（3 步）

### 1. 装 Blender 插件

把 `addon/blender_ctl/` 整个文件夹复制到 Blender 的插件目录：

```
<blender>/portable/scripts/addons/blender_ctl/     # portable 版
%APPDATA%\Blender Foundation\Blender\5.1\scripts\addons\blender_ctl\   # 安装版
```

在 `编辑 > 偏好设置 > 插件` 里搜索 **Blender Control Bridge** 并勾选。

3D 视图按 `N` → **BlenderCtl** 侧边栏：

- 端口：默认 `9877`（多开时每个实例改成不同端口）
- ☑ **启动 Blender 时自启 MCP**：勾上后不必每次手点
- 点 **连接 AI** 开始监听

### 2. 装服务端

解压后的目录就是服务端（不需要 clone）。建议用独立 venv：

```powershell
cd <解压目录>\blenderctl-mcp-1.1.0
uv venv --python 3.11 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
```

> 版本务必锁 `mcp==1.27.2`（`requirements.txt` 已锁）：`mcp` 2.x 把 `fastmcp` 移到了
> `mcp.server.mcpserver`，本项目的导入路径是按 1.x 写的。

不用 `uv` 的话：`python -m venv .venv; .venv\Scripts\pip install -r requirements.txt`。

### 3. 注册到 MCP 客户端

**DSH**（`~/.dsh/profiles/<profile>/cordis.patch.yml`，改完重启 DSH）：

```yaml
- insert:
    - id: blender-ctl-mcp
      name: "@deepseek-ai/dsh-mcp-client"
      config:
        serverName: blenderctl
        transport: stdio
        command: 'E:\path\to\blenderctl\.venv\Scripts\python.exe'
        args:
          - 'E:\path\to\blenderctl\server.py'
        env:
          BLENDERCTL_PORTS: '9877-9886'
        failOnStartupError: false
        toolCallTimeoutMs: 900000
```

**Claude Desktop**（`claude_desktop_config.json`）：

```json
{
  "mcpServers": {
    "blenderctl": {
      "command": "E:\\path\\to\\blenderctl\\.venv\\Scripts\\python.exe",
      "args": ["E:\\path\\to\\blenderctl\\server.py"],
      "env": { "BLENDERCTL_PORTS": "9877-9886" }
    }
  }
}
```

**Cursor / Cline / 其他**：同上，`command` + `args` 两个字段即可，传输方式选 `stdio`。

工具名会带服务器前缀，例如 `mcp__blenderctl__run`。

## 验证

```powershell
# 列出活着的 Blender 实例（不需要经过 MCP）
.venv\Scripts\python.exe server.py --targets

# 全链路自测：握手、上下文、执行、报错定位、截图、batch
.venv\Scripts\python.exe server.py --selftest
```

期望输出包含 `"port": 9877`、`"pid": <blender pid>`、以及各步骤的结果。截图步骤会回
`width/height/bytes`。

## 多实例

```
每个 Blender 一个端口：9877 / 9878 / 9879 …
```

| 行为 | 说明 |
|---|---|
| 端口独占 | 第二个实例抢同一端口会**硬失败**并报出双方 pid/文件，绝不静默共享 |
| `targets()` | 列出所有实例：端口 / pid / 实例 id / .blend / 场景 / 版本 |
| `use(9878)` | 设定"当前实例"，之后不传 target 都打它 |
| 每个工具的 `target` | 端口 / pid / 实例 id / .blend 文件名片段 |
| 目标不明确 | **≥2 个实例且未指定 → 报错并列候选**，不猜 |
| 显式 target | 只影响本次调用，不改"当前实例"（只有 `use()` 会改） |
| 身份校验 | 响应里的 pid 与连接时不一致 → 立即断开报错，不返回数据 |

跨实例一次调用：

```json
{"commands_json": "[
  {\"cmd\":\"ctx\",\"target\":\"9877\"},
  {\"cmd\":\"ctx\",\"target\":\"9878\"}
]"}
```

## 工具

| 工具 | 关键参数 | 用途 |
|---|---|---|
| `targets` | — | 发现实例 |
| `use` | `target` | 切当前实例 |
| `hello` | — | 轻量握手，确认连的是谁 |
| `ctx` | — | 模式 / 活动对象 / 选中 / 区域 / 引擎 / 统计 |
| `overview` | `types`, `name_filter`(正则), `page`, `page_size`, `sort` | 对象总表（无 10 个上限） |
| `object_detail` | `name`（留空=活动对象） | 矩阵、修改器、材质、约束、shape keys、动画 |
| `run` | `code`, `returns`, `undo`, `idem_key` | 结构化执行，出错带行号 |
| `op` | `idname`, `params_json`, `area_type` | 安全调用 operator（先 poll） |
| `undo` | `action=push\|undo\|redo`, `steps` | 撤销栈 |
| `select` | `names`, `active`, `mode`, `mode_set` | 摆正上下文 |
| `material` | `mode=build\|inspect\|list\|assign`, `textures_json` | 材质与贴图接线 |
| `shot` | `area_type`, `max_size` | 截任意编辑器区域，回图片 |
| `preview` | `percentage`, `samples`, `engine` | 低采样快速出图，用完还原设置 |
| `render` | `percentage`, `samples`, `filepath` | 正式渲染 |
| `rename` | `pattern`, `replacement`, `scope`, `dry_run` | 正则批量改名 |
| `npanel` | `category`, `area_type`, `area_index`, `show` | 把侧边栏切到指定 tab（Item/Tool/View…），留空只查询 |
| `check` | `deep`, `limit` | 场景体检 |
| `batch` | `commands_json`, `stop_on_error` | 一次往返多条命令，可跨实例 |

完整参数与底层命令见 **[docs/PROTOCOL.md](docs/PROTOCOL.md)**。
给 agent 的操作守则见 **[AGENTS.md](AGENTS.md)**。

### 一个例子

```python
# 工具调用：查当前状态
ctx()

# 建一个带倒角的立方体（结构化返回，不用 print）
run(code='''
bpy.ops.mesh.primitive_cube_add(size=1)
o = bpy.context.object
m = o.modifiers.new("Bevel", "BEVEL"); m.width = 0.02; m.segments = 3
result = {"obj": o.name, "mods": [x.name for x in o.modifiers]}
''')

# 出错会这样回来（精确到行）
# 出错行 3: y = undefined_name
# NameError: name 'undefined_name' is not defined
```

## 安全模型

- **端口独占**：Windows 上用 `SO_EXCLUSIVEADDRUSE`，第二个实例绑不上，而不是"看起来成功"
- **身份校验**：响应必须携带与连接时一致的 pid，否则断开且不返回数据
- **自动 undo**：`run` / `op` / `batch` 执行前 `bpy.ops.ed.undo_push`（`undo=False` 可关）
- **幂等**：`idem_key` 在 15 分钟内重放上次结果，不重复执行
- **无遥测**：不发任何数据；截图/渲染只在本机临时文件里周转，用完即删

> ⚠️ **没有鉴权**：9877 只监听 `127.0.0.1`，但本机任意进程都能连上来执行任意 Python。
> 这是本地自动化工具的固有取舍 —— 不要把端口暴露到局域网，也不要在不可信的机器上常开。

## 已知限制

- **主线程阻塞**：`bpy` 只能在主线程跑。`render`、大模型导入期间 Blender 会"未响应"，
  后续命令排队。这类操作请带 `idem_key`，超时后先 `ctx()` 看状态再决定是否重试。
- **`undo` 的边界**：撤销走 `bpy.ops.ed.undo()`，在定时器上下文里调用不如 UI 内触发稳，
  大批量改动前建议先保存文件。
- **无压缩**：截图以 base64 明文回传，单张上限 12MB。
- Windows 之外的平台上端口独占退化为 `SO_REUSEADDR`（POSIX 语义正确，不会有 Windows 那种"共享"行为）。

## 排错

| 现象 | 原因 / 处理 |
|---|---|
| `没有发现运行中的 Blender` | 面板没点「连接 AI」；或端口改过（默认 9877）；`--targets` 确认 |
| `端口 9877 已被占用` | 另一个 Blender 占着；改成 9878 再启动 |
| `有多个 Blender 实例在跑` | 先 `use(9878)` 或每次传 `target` |
| `poll 失败：模式=EDIT_MESH` | 先 `select(..., mode_set="OBJECT")` |
| 工具列表里没有 `blenderctl` | 客户端没重启；或 `command`/`args` 路径不对（用绝对路径） |
| `ModuleNotFoundError: mcp` | 用了没装 `mcp` 的解释器；确认是 `.venv` 里的那个 |
| `ImportError: cannot import name 'fastmcp'` | `mcp` 装成了 2.x；降到 `1.27.2` |

```powershell
netstat -ano | Select-String ':987[7-9]'    # 谁在监听
server.py --targets                          # 发现了哪些实例
server.py --exec-file some.py --port 9877    # 不经 MCP 直接跑代码
```

## 协议

自己写客户端？看 **[docs/PROTOCOL.md](docs/PROTOCOL.md)**：NDJSON 分帧、响应信封、
15 个底层命令的完整参数、错误结构。

## 许可

MIT。见 [LICENSE](LICENSE)。
