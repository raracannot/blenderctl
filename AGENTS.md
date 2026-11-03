# AGENTS.md — 给 agent 的操作手册

你通过 MCP 工具 `mcp__blenderctl__*` 操控一台或多台 Blender。
一次调用就是一次真实的 `bpy` 操作，**没有撤销之外的后悔药**。所以：先看状态，再动手。

## 0. 每次会话开始

```
targets()          → 有几个 Blender？
  · 0 个 → 让用户在 Blender 的 3D视图 > N > BlenderCtl 点「连接 AI」
  · 1 个 → 直接干，不必每次传 target
  · ≥2 个 → 必须 use(target)，否则所有工具都会报"多个实例"（这是故意的）
ctx()              → 现在什么模式、选中了什么、活动对象是谁
```

## 1. 五条铁律

1. **动手前先 `ctx()`。** 90% 的 `bpy.ops` 失败是模式不对 / 没选中 / 活动对象类型不对。
2. **首选 `run`，其次 `op`，最后才是拼手写脚本。**
   - `run` 回结构化值（不靠 `print`），出错精确到行号 + 源码行。
   - `op` 会先 `poll()`，失败直接说哪儿不对。
3. **3 条以上连续动作走 `batch`。** 一次往返、一个 undo 点。
4. **不可重入的操作必须带 `idem_key`**（导入模型、批量应用修改器、布尔合并、渲染落盘）。
5. **多实例不要假设。** 每个响应都带 `who.pid`；pid 与预期不符就停下重查 `targets`。

## 2. 工具速查

| 工具 | 关键参数 |
|---|---|
| `targets` | — |
| `use` | `target` = 端口 / pid / 实例 id / .blend 名 |
| `ctx` | — |
| `overview` | `types="MESH,LIGHT"`, `name_filter`(正则), `page`, `page_size`, `sort=name\|type\|verts` |
| `object_detail` | `name`（留空=活动对象） |
| `run` | `code`, `returns`(表达式或列表), `undo=True`, `idem_key` |
| `op` | `idname`, `params_json`, `area_type` |
| `undo` | `action=push\|undo\|redo`, `steps` |
| `select` | `names`, `active`, `mode=REPLACE\|ADD\|NONE`, `mode_set="EDIT"` |
| `material` | `mode=build\|inspect\|list\|assign` |
| `shot` | `area_type`, `max_size` |
| `preview` | `percentage=50`, `samples=16`, `engine` |
| `render` | `percentage`, `samples`, `filepath` |
| `rename` | `pattern`(正则), `replacement`, `scope`, `dry_run=True` |
| `check` | `deep`, `limit` |
| `batch` | `commands_json`, `stop_on_error` |

`run` 的命名空间里可直接用：`bpy` `bmesh` `mathutils` `Vector` `Matrix` `math` `json` `re` `os`
`C`(=context) `D`(=data) `scene`。

## 3. 标准动作序列

```python
# 摆正上下文（选 + 活动 + 模式）
select(names="Cube,Floor", active="Cube", mode="REPLACE", mode_set="OBJECT")

# 干活：结构化返回
run(code='''
for o in bpy.context.selected_objects:
    m = o.modifiers.new("Bevel", "BEVEL"); m.width = 0.02; m.segments = 2
result = {o.name: [x.name for x in o.modifiers] for o in bpy.context.selected_objects}
''')

# 看一眼
shot(area_type="VIEW_3D")
```

## 4. 常用配方

```python
# 材质（含 ARM 贴图）
material(mode="build", name="Steel", metallic=1.0, roughness=0.25,
         textures_json='{"base_color":"C:/t/a.png","normal":"C:/t/n.png","arm":"C:/t/arm.png"}',
         objects="Cube")

# 批量清理命名（先 dry-run，再真改）
rename(pattern=r'\.\d{3}$', replacement='', scope='objects', dry_run=True)
rename(pattern=r'\.\d{3}$', replacement='', scope='objects', dry_run=False)

# 场景体检（导出/交付前必做）
check()

# 跨实例一次性对齐
batch(commands_json='[{"cmd":"ctx","target":"9877"},{"cmd":"ctx","target":"9878"}]')
```

## 5. Blender 5.1 实测坑

- `ShaderNodeSeparateRGB` **已移除** → 用 `ShaderNodeSeparateColor`（输出 Red/Green/Blue）。
- Principled 插槽改名：`Specular`→`Specular IOR Level`、`Transmission`→`Transmission Weight`、
  `Clearcoat`→`Coat Weight`、`Subsurface`→`Subsurface Weight`。
- 引擎枚举只剩 `BLENDER_EEVEE`（`CYCLES` 是动态注册的，别用 `enum_items` 判断可用性）。
- 定时器上下文里 `bpy.context.area` / `region` 是 `None`，只有 `window` / `screen`。
  需要区域的 operator 用 `op(area_type="VIEW_3D")` 补 `temp_override`。
- `bpy.app.timers` 是模块，不可 `len()`。

## 6. 错误怎么读

`run` 失败时：

```
✗ 3ms
NameError: name 'x' is not defined
出错行 2: y = x
--- traceback ---
...
```

| 你看到的 | 该做什么 |
|---|---|
| `出错行 N: <源码>` | 直接改那一行，别整段重写 |
| `poll 失败：模式=EDIT_MESH` | 先 `select(..., mode_set="OBJECT")` |
| `操作符不存在` | `idname` 拼错，或该插件没启用 |
| `有多个 Blender 实例在跑` | `use(端口)` 或每次传 `target` |
| 超时 / 无响应 | 长任务在跑。**别重试**，先 `ctx()` 看状态；重试前确认有 `idem_key` |

## 7. 时间与阻塞

`render`、大文件导入、重计算都在 Blender **主线程**同步跑：期间窗口"未响应"、后续命令排队。

- 长任务前告诉用户"会卡一下"。
- 不要并发发第二条命令。
- 可能超时（默认 120s，`render` 1800s）的操作，务必带 `idem_key`。

## 8. 验证闭环

不要只信返回值：

- `shot(area_type="VIEW_3D")` —— 几何/材质对不对
- `shot(area_type="NODE_EDITOR")` —— 节点接得对不对
- `preview(percentage=50, samples=16)` —— 光/材质整体效果
- `check()` —— 非流形、零面积面、未应用缩放、丢贴图

## 9. 不要做的事

- 不要在没有 `ctx` 的情况下直接调 `bpy.ops`。
- 不要在 `run` 里做耗时超过 1 分钟的操作而不带 `idem_key`。
- 不要假设"只有一台 Blender"。
- 不要把 9877 暴露到局域网（无鉴权，等于任意代码执行）。
- 不要在用户正在用鼠标操作 Blender 时抢着改场景（先问一句）。
