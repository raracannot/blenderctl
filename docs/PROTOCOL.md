# blenderctl wire protocol

Blender 侧的插件在 `127.0.0.1:9877+` 上开一个 TCP 服务，用 **NDJSON**（一行一个 JSON）通信。
本仓库的 `server.py` 是它的 MCP 适配层；你可以完全绕过它，用任何语言直接说这个协议。

- 编码：UTF-8
- 分帧：`\n` 结尾，**一行一个完整 JSON**（天然没有粘包歧义，不需要长度前缀）
- 一个连接可以连续发多条；响应按请求顺序返回（插件内部是单队列 + 主线程串行执行）
- 请求里的 `id` 原样回传，用于自己配对
- 默认无超时（客户端自己设）

---

## 1. 请求

```json
{"id": 1, "cmd": "ctx", "params": {}}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 否 | 任意 JSON 值，响应原样回传 |
| `cmd` | 是 | 命令名，见下文 |
| `params` | 否 | 对象；缺省视为 `{}` |

`type` 是 `cmd` 的别名（兼容旧写法）。

## 2. 响应

成功：

```json
{
  "id": 1,
  "ok": true,
  "data": { "...": "命令各自的返回结构" },
  "who": {"pid": 7872, "inst": "pid7872-22962", "file": "C:/a.blend", "scene": "Scene"},
  "ms": 3
}
```

失败（传输/参数/命令不存在）：

```json
{
  "id": 1,
  "ok": false,
  "error": {
    "type": "ValueError",
    "message": "对象不存在: 'Foo'",
    "traceback": "Traceback (most recent call last): ..."
  },
  "who": {"pid": 7872, "inst": "pid7872-22962", "file": null, "scene": "Scene"},
  "ms": 2
}
```

`who` **每一个响应都有**，作用是多实例下核对身份：`pid` 变了就说明这个端口换了主人。

> ⚠️ 两个例外：`run` 和 `shot` 把自己的失败放在 `data` 里（见下），信封仍然是 `ok: true`。
> 这样客户端能拿到结构化的 `stdout` / 错误行号，而不是一句字符串。

## 3. 命令

### hello
```json
{"cmd": "hello", "params": {}}
```
→ `protocol, addon, version, blender, python, pid, instance_id, host, port, clients, background, file, scene, stats{served,errors,started}`

最轻的往返。客户端连上后第一件事就该发它，把 `pid` 记下来用于后续身份校验。

### ctx
```json
{"cmd": "ctx", "params": {}}
```
→
```json
{
  "file": "C:/a.blend", "saved": true, "dirty": false,
  "mode": "OBJECT",                  // OBJECT / EDIT_MESH / SCULPT / ...
  "scene": "Scene", "scene_count": 1,
  "frame": 1, "frame_range": [1, 250], "fps": 24,
  "engine": "CYCLES",
  "resolution": [1920, 1080, 100],
  "unit_system": "METRIC",
  "view_layer": "ViewLayer", "workspace": "Layout",
  "areas": ["PROPERTIES", "OUTLINER", "VIEW_3D", "NODE_EDITOR"],
  "area_now": null,                  // 定时器上下文里恒为 null
  "camera": "Camera",
  "tool_settings": {"mesh_select_mode": [true,false,false], "transform_pivot": "MEDIAN_POINT"},
  "counts": {"objects": 4, "meshes": 1, "lights": 2, "cameras": 1, "collections": 1,
             "materials": 1, "images": 0, "actions": 0, "libraries": 0},
  "totals": {"verts": 54, "faces": 47},
  "active": {"name": "Cube", "type": "MESH", "data": "Cube", "mode": "OBJECT"},
  "selected": ["Cube"], "selected_count": 1,
  "collections": [{"name": "Collection", "objects": 4, "children": 0}]
}
```

### overview
```json
{"cmd": "overview", "params": {
  "types": ["MESH", "LIGHT"],       // 可选，对象类型白名单
  "name_filter": "^墙",             // 可选，Python 正则（忽略大小写）
  "page": 1, "page_size": 100,      // page_size 上限 500
  "include_hidden": true,
  "sort": "name"                    // name | type | verts
}}
```
→ `{total, page, page_size, pages, counts_by_type, objects[]}`，
`objects[]` 每项：`name, type, data, parent, children, collection, hide_vp, hide_render, mods, mats, loc, dims`，MESH 额外有 `verts, faces`。

### obj_detail
```json
{"cmd": "obj_detail", "params": {"name": "Cube"}}
```
`name` 缺省 = 当前活动对象。→ 完整档案：

`name, type, data, users, library, parent, parent_bone, children, collections, hide_viewport, hide_render, visible, display_type, color, transform{location,rotation_euler,rotation_mode,scale,dimensions,matrix_world[16]}, modifiers[{name,type,show_viewport,show_render,<按类型的参数>}], constraints[], materials[{slot,name,users,nodes,principled{base_color,metallic,roughness,alpha,emission_strength,transmission,coat,ior}}], mesh{verts,edges,faces,ngons,triangles,uv_layers,color_attributes,shape_keys,vertex_groups,material_index_histogram}, animation{action,nla_tracks,drivers,fcurves,frame_range}, custom_props`

### run
```json
{"cmd": "run", "params": {
  "code": "result = len(bpy.data.objects)",
  "returns": "len(bpy.data.objects)",   // 可选：表达式，或字符串数组
  "undo": true,                          // 执行前打 undo 点
  "idem_key": "import-model-42",         // 可选：15 分钟内幂等
  "label": "ai run"                      // 可选：undo 点标签
}}
```
→
```json
{
  "ok": true, "value": 4,
  "stdout": "任意 print 输出",
  "undo_pushed": true, "duration_ms": 3
}
```
失败（注意仍然是 `data` 里的 `ok: false`）：
```json
{
  "ok": false,
  "error": {
    "type": "NameError", "message": "name 'x' is not defined",
    "line": 2, "source_line": "y = x",
    "traceback": "Traceback (most recent call last):\n  File \"<blender-ctl>\", line 2, in <module>\nNameError: ..."
  },
  "stdout": "", "undo_pushed": false, "duration_ms": 1
}
```
幂等命中时多两个字段：`"replay": true, "idem_age_s": 12.3`，且代码**没有被执行**。

预置命名空间：`bpy, bmesh, mathutils, Vector, Matrix, Euler, Quaternion, math, json, os, sys, re, C(=bpy.context), D(=bpy.data), scene`。

取值优先级：`returns` > 代码里赋的 `result` > `None`。

### op
```json
{"cmd": "op", "params": {
  "idname": "object.modifier_apply",     // 必须形如 "module.operator"
  "params": {"modifier": "Bevel"},
  "area_type": "VIEW_3D",                // 可选：补 temp_override 的区域
  "undo": true, "label": "apply bevel",
  "check_poll": true
}}
```
→ `{operator, result: ["FINISHED"] | ["CANCELLED"] | ["RUNNING_MODAL"], stdout, undo_pushed, notes?}`

- `check_poll: true` 时先跑 `poll()`，失败会返回一条**指名道姓**的错误（模式/选中/活动类型）。
- 参数不合法时错误里会列出该 operator 接受的全部参数名。
- 返回 `RUNNING_MODAL` 说明进入了 modal，主线程会被占住，后续命令排队。

### undo
```json
{"cmd": "undo", "params": {"action": "push" | "undo" | "redo", "steps": 1, "label": "before cleanup"}}
```
→ `{pushed, label}` 或 `{steps_done, action}`（`steps` 上限 50）

### select
```json
{"cmd": "select", "params": {
  "names": ["Cube", "Floor"],
  "active": "Cube",
  "mode": "REPLACE",        // REPLACE | ADD | NONE
  "mode_set": "OBJECT"      // 可选：切交互模式
}}
```
→ `{selected, active, mode}`。不经过 operator，所以不受上下文限制。

### material
`mode` 决定行为：

```json
{"cmd": "material", "params": {"mode": "list"}}
{"cmd": "material", "params": {"mode": "inspect", "name": "Steel"}}       // 也可传对象名
{"cmd": "material", "params": {"mode": "assign", "name": "Steel", "objects": ["Cube"], "replace": true}}
{"cmd": "material", "params": {
  "mode": "build", "name": "Steel",
  "base_color": [0.8, 0.3, 0.2], "metallic": 1.0, "roughness": 0.25,
  "emission_color": [1,0,0], "emission_strength": 2,
  "transmission": 0.0, "coat": 0.0, "alpha": 1.0, "ior": 1.45,
  "textures": {"base_color": "C:/t/albedo.png", "normal": "C:/t/n.png", "arm": "C:/t/arm.png"},
  "objects": ["Cube"], "replace": true
}}
```
→ build: `{material, applied, textures, nodes, assigned_to?}`
→ inspect: `{name, users, use_nodes, nodes[], links[], textures[], principled, surface_linked}`

`arm` 贴图按 R=AO / G=Roughness / B=Metallic 拆分（用 `ShaderNodeSeparateColor`；
**Blender 5.1 已移除 `ShaderNodeSeparateRGB`**，上游老代码会在这里崩）。

### shot
```json
{"cmd": "shot", "params": {"area_type": "VIEW_3D", "max_size": 1200, "format": "PNG", "area_index": 0}}
```
→ `{image: "<base64>", format: "png"|"jpeg", width, height, bytes}`
失败（同样是 `data` 里的错误对象）：
```json
{"error": "找不到 NODE_EDITOR 区域", "available": ["PROPERTIES", "VIEW_3D"]}
```
`area_type` 可取 `VIEW_3D / NODE_EDITOR / IMAGE_EDITOR / OUTLINER / GRAPH_EDITOR / DOPESHEET_EDITOR …`。

### preview / render
```json
{"cmd": "preview", "params": {"percentage": 50, "samples": 16, "engine": "BLENDER_EEVEE",
                              "camera": "Camera", "frame": -1, "max_size": 1200}}
{"cmd": "render",  "params": {"percentage": 100, "samples": 64, "engine": "CYCLES",
                              "camera": "Camera", "frame": -1, "filepath": "D:/out.png",
                              "max_size": 1600}}
```
→ `{image, format, width, height, bytes, elapsed_s, engine, saved_to?}`

两者都会**临时改渲染设置再还原**（引擎、分辨率、采样、输出路径）。`preview` 额外把分辨率压到
960×540 级别以求快。渲染在主线程同步执行，期间 Blender 卡住。
`engine` 传了非法值会被 Blender 拒绝（5.1 可用：`BLENDER_EEVEE`、`CYCLES`、`BLENDER_WORKBENCH`）。

### rename
```json
{"cmd": "rename", "params": {"pattern": "\\.\\d{3}$", "replacement": "", "scope": "objects", "dry_run": true}}
```
`scope`: `objects / materials / images / collections / actions / meshes / textures / node_groups / all`
→ `{dry_run, planned, plan[{scope,old,new}], renamed[]}`

`dry_run` 默认 **true**（脚枪默认关）。改名后 Blender 会自动加 `.001` 后缀时，`renamed` 里是实际结果。

### check
```json
{"cmd": "check", "params": {"deep": true, "limit": 200}}
```
→ `{scanned{objects,meshes,truncated}, counts{类别:数量}, issues{类别:[{object,message,...}]}}`
类别：`non_manifold, loose_geometry, degenerate_faces, empty_mesh, negative_scale, unapplied_scale,
hidden_in_render, disabled_modifier, orphan_object, no_material, missing_texture, unused_data, mesh_error`
每类最多返回 20 条明细（`counts` 里是完整数量）。

### batch
```json
{"cmd": "batch", "params": {
  "commands": [{"cmd": "ctx"}, {"cmd": "run", "params": {"code": "..."}}],
  "stop_on_error": false,
  "undo": true
}}
```
→ `{count, results[{index,cmd,ok,data|error,ms}]}`

同一批次共享一个 undo 点，**一次往返执行完**。不能嵌套 `batch`。

---

## 4. 写一个客户端（约 20 行）

```python
import json, socket

def call(cmd, params=None, port=9877, timeout=120):
    s = socket.create_connection(("127.0.0.1", port), timeout=3)
    s.settimeout(timeout)
    f = s.makefile("rb")
    s.sendall(json.dumps({"id": 1, "cmd": cmd, "params": params or {}}).encode() + b"\n")
    resp = json.loads(f.readline())
    s.close()
    if not resp["ok"]:
        raise RuntimeError(resp["error"]["message"])
    return resp["data"]

print(call("hello"))
print(call("run", {"code": "result = len(bpy.data.objects)"})["value"])
print(call("shot", {"area_type": "VIEW_3D", "max_size": 400})["bytes"])
```

长连接复用同一个 socket 更省事（每次新建连接会多一次 Blender 主线程 tick）。

## 5. 扩一条命令

改动两处，纯 Python：

1. `addon/blender_ctl/__init__.py` 的 `Bridge.dispatch()` 里注册：
   ```python
   "my_cmd": self.cmd_my_cmd,
   ```
2. 实现方法，入参 `params` dict，返回任意可 JSON 化的 dict：
   ```python
   def cmd_my_cmd(self, p):
       return {"hello": len(bpy.data.objects)}
   ```
3. （可选）在 `server.py` 里加一个 `@mcp.tool()` 包一层，让 MCP 客户端直接看到。

不需要重启 Blender：在插件偏好里重新勾选一次，或在控制台执行
`bpy.ops.preferences.addon_disable(module="blender_ctl"); bpy.ops.preferences.addon_enable(module="blender_ctl")`。
注意 disable 会关掉监听，重新 enable 后要再点「连接 AI」（或让它自启）。
