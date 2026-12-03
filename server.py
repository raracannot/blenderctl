#!/usr/bin/env python
"""blenderctl — 面向 AI agent 的多实例 Blender 控制 MCP server。

设计原则
--------
1) 多实例：每个 Blender 实例一个端口（9877 起）。所有工具都接受 target 参数，
   可指定端口 / pid / 实例 id / .blend 文件名；也支持用 use() 设定"当前实例"。
2) 从不猜测：同时有多个实例活着且未指定目标时，直接报错并列出候选，
   绝不静默挑一个去改错文件。
3) 身份校验：每个响应都带 Blender 侧的 pid/instance_id/文件路径。一旦发现
   端口换了主人，立刻报错断开，不返回任何数据。
4) 不阻塞 stdout：MCP 走 stdio，日志一律进 stderr。
"""

import argparse
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import warnings

# mcp 1.27 与新版 pydantic-settings 会打一个无关紧要的 forward-ref 警告，
# 而 MCP 走 stdio，任何 stderr 噪音都会污染日志，这里提前按掉。
warnings.filterwarnings("ignore", message=".*incomplete definition.*")
warnings.filterwarnings("ignore", module=r"pydantic_settings\..*")

from mcp.server.fastmcp import FastMCP, Image

LOG = logging.getLogger("blenderctl")
logging.basicConfig(
    level=os.environ.get("BLENDERCTL_LOG", "WARNING").upper(),
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

HOST = os.environ.get("BLENDERCTL_HOST", "127.0.0.1")
DEFAULT_PORTS = os.environ.get("BLENDERCTL_PORTS", "9877-9886")
DEFAULT_TIMEOUT = float(os.environ.get("BLENDERCTL_TIMEOUT", "120"))
SCAN_TIMEOUT = 0.35


# ---------------------------------------------------------------- errors

class BlenderCtlError(Exception):
    pass


class NoInstance(BlenderCtlError):
    pass


class AmbiguousTarget(BlenderCtlError):
    pass


class TargetLost(BlenderCtlError):
    pass


class IdentityMismatch(BlenderCtlError):
    pass


# ---------------------------------------------------------------- wire

class Instance:
    """到一个 Blender 实例的单条 NDJSON 连接。"""

    def __init__(self, port):
        self.port = port
        self.sock = None
        self.f = None
        self.lock = threading.RLock()
        self._id = 0
        self.info = {}
        self.pid = None
        self.inst_id = None
        self.file = None
        self.scene = None
        self.connected_at = None

    # -------- 连接

    def connect(self, timeout=SCAN_TIMEOUT):
        with self.lock:
            self.close()
            try:
                s = socket.create_connection((HOST, self.port), timeout=timeout)
            except OSError as e:
                raise NoInstance(f"端口 {self.port} 无人监听 ({e})") from e
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock = s
            self.f = s.makefile("rb")
            try:
                info = self._rpc("hello", {}, timeout=max(timeout, 2.0))
            except Exception:
                self.close()
                raise
            self.info = info
            self.pid = info.get("pid")
            self.inst_id = info.get("instance_id")
            self.file = info.get("file")
            self.scene = info.get("scene")
            self.connected_at = time.time()
            return info

    def close(self):
        for obj in (self.f, self.sock):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        self.f = None
        self.sock = None

    # -------- RPC

    def _rpc(self, cmd, params, timeout):
        self._id += 1
        rid = self._id
        payload = json.dumps({"id": rid, "cmd": cmd, "params": params}).encode("utf-8") + b"\n"
        self.sock.settimeout(timeout)
        self.sock.sendall(payload)
        line = self.f.readline()
        if not line:
            raise TargetLost(f"Blender 端口 {self.port} 关闭了连接")
        try:
            resp = json.loads(line.decode("utf-8"))
        except Exception as e:
            raise BlenderCtlError(f"端口 {self.port} 返回了非 JSON 数据: {line[:200]!r}") from e
        who = resp.get("who") or {}
        if self.pid is not None and who.get("pid") != self.pid:
            raise IdentityMismatch(
                f"端口 {self.port} 换主人了：期望 pid={self.pid}，实际 pid={who.get('pid')}"
                f"（文件={who.get('file')}）。已断开，未返回任何数据。"
            )
        if resp.get("id") != rid:
            raise BlenderCtlError(f"响应 id 错位：期望 {rid}，收到 {resp.get('id')}")
        self.file = who.get("file", self.file)
        self.scene = who.get("scene", self.scene)
        if not resp.get("ok"):
            err = resp.get("error") or {}
            raise RemoteError(err, cmd)
        return resp.get("data")

    def call(self, cmd, params=None, timeout=DEFAULT_TIMEOUT):
        with self.lock:
            if self.sock is None:
                self.connect(timeout=min(timeout, 5.0))
            try:
                return self._rpc(cmd, params or {}, timeout)
            except socket.timeout:
                self.close()
                raise BlenderCtlError(
                    f"端口 {self.port} 在 {timeout:.0f}s 内没有响应（可能正在执行长任务）。"
                    f"如果这是导入/渲染这类不可重入的操作，重试可能导致重复执行——"
                    f"先调 ctx 确认状态，或用 run 的 idem_key。"
                )
            except (TargetLost, IdentityMismatch, RemoteError):
                raise
            except (OSError, ValueError) as e:
                self.close()
                raise BlenderCtlError(f"与端口 {self.port} 通信失败: {e}") from e

    # -------- 描述

    def describe(self):
        return {
            "port": self.port,
            "pid": self.pid,
            "instance_id": self.inst_id,
            "file": self.file or None,
            "scene": self.scene,
            "blender": self.info.get("blender"),
            "addon_version": self.info.get("version"),
            "protocol": self.info.get("protocol"),
            "idle_s": round(time.time() - (self.connected_at or time.time()), 1),
        }


class RemoteError(BlenderCtlError):
    """Blender 侧执行失败：带错误类型 / 行号 / traceback。"""

    def __init__(self, err, cmd):
        self.err = err or {}
        self.cmd = cmd
        msg = self.err.get("message", "未知错误")
        line = self.err.get("line")
        extra = f"（第 {line} 行）" if line else ""
        super().__init__(f"[{cmd}] {self.err.get('type', 'Error')}: {msg}{extra}")

    def details(self):
        e = self.err
        out = []
        if e.get("line"):
            out.append(f"出错行: {e['line']}")
        if e.get("source_line"):
            out.append(f"源码: {e['source_line']}")
        if e.get("traceback"):
            out.append("--- traceback ---\n" + e["traceback"])
        return "\n".join(out)


# ---------------------------------------------------------------- registry

_lock = threading.RLock()
_instances = {}          # port -> Instance
_current = None          # port
_last_scan = 0.0
SCAN_TTL = 3.0


def port_spec():
    spec = DEFAULT_PORTS
    ports = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            ports.extend(range(int(a), int(b) + 1))
        else:
            ports.append(int(part))
    return ports


def scan(force=False):
    """探测所有端口，返回活着的实例列表（保持 Instance 对象复用）。"""
    global _last_scan
    with _lock:
        now = time.time()
        if not force and (now - _last_scan) < SCAN_TTL and _instances:
            return list(_instances.values())
        alive = {}
        for port in port_spec():
            inst = _instances.get(port)
            if inst is not None and inst.sock is not None:
                alive[port] = inst
                continue
            inst = Instance(port)
            try:
                inst.connect()
                alive[port] = inst
            except Exception:
                inst.close()
        # 已连上但这一轮没探测的端口（不在 port_spec 里）也保留
        for port, inst in _instances.items():
            if port not in alive and inst.sock is not None and port not in port_spec():
                alive[port] = inst
        _instances.clear()
        _instances.update(alive)
        _last_scan = now
        return list(alive.values())


def _match(target, insts):
    t = str(target).strip()
    if not t:
        return None
    hits = []
    for i in insts:
        cands = {str(i.port), str(i.pid), str(i.inst_id)}
        if t in cands:
            hits.append(i)
            continue
        if i.file and (t.lower() in i.file.lower() or
                       t.lower() == os.path.basename(i.file).lower()):
            hits.append(i)
            continue
        if i.scene and t.lower() == str(i.scene).lower():
            hits.append(i)
    uniq = {i.port: i for i in hits}
    if not uniq:
        raise NoInstance(
            f"没有匹配 {t!r} 的实例。活着的有: "
            + ", ".join(f"{i.port}(pid {i.pid}, {os.path.basename(i.file or '未保存')})"
                        for i in insts))
    if len(uniq) > 1:
        raise AmbiguousTarget(
            f"{t!r} 匹配到多个实例: "
            + ", ".join(f"{i.port}(pid {i.pid})" for i in uniq.values())
            + "。请用端口号精确指定。")
    return list(uniq.values())[0]


def resolve(target=None):
    """把 target 解析成一个 Instance；None 表示用当前实例。从不静默猜测。

    注意：显式传 target 不会改变"当前实例"——只有 use() 会。这样一次带目标的
    调用不会悄悄把后续无目标调用的落点搬走。
    """
    global _current
    with _lock:
        insts = scan()
        if not insts:
            raise NoInstance(
                f"没有发现运行中的 Blender（已探测端口 {DEFAULT_PORTS}）。"
                "请在 Blender 的 3D 视图 > 侧边栏 > BlenderCtl 面板里点「连接 AI」，"
                "或把面板端口改到未被占用的端口后再启动。")
        if target:
            return _match(target, insts)
        if _current is not None and _current in _instances:
            return _instances[_current]
        if len(insts) == 1:
            _current = insts[0].port
            return insts[0]
        raise AmbiguousTarget(
            "有多个 Blender 实例在跑，请先用 use() 指定，或在调用时传 target：\n"
            + "\n".join(f"  · 端口 {i.port}  pid {i.pid}  {i.file or '未保存'}  scene={i.scene}"
                        for i in insts))


def call(cmd, params=None, target=None, timeout=DEFAULT_TIMEOUT):
    inst = resolve(target)
    return inst, inst.call(cmd, params or {}, timeout=timeout)


# ---------------------------------------------------------------- 输出格式

def _fmt(data, title=None):
    body = json.dumps(data, indent=2, ensure_ascii=False, default=str)
    return f"{title}\n{body}" if title else body


def _run_report(inst, data):
    head = f"[{inst.port}] {'✓' if data.get('ok') else '✗'} " \
           f"{data.get('duration_ms', '?')}ms" \
           f"{' · undo✓' if data.get('undo_pushed') else ''}" \
           f"{' · 重放(未执行)' if data.get('replay') else ''}"
    parts = [head]
    if data.get("replay"):
        parts.append(f"（{data.get('idem_age_s')}s 前同一 idem_key 的结果，本次未执行代码）")
    if data.get("ok"):
        if data.get("value") is not None:
            parts.append("VALUE:\n" + json.dumps(data["value"], indent=2, ensure_ascii=False, default=str))
    else:
        e = data.get("error") or {}
        parts.append(f"{e.get('type')}: {e.get('message')}")
        if e.get("line"):
            parts.append(f"出错行 {e['line']}: {e.get('source_line')}")
        if e.get("traceback"):
            parts.append("--- traceback ---\n" + e["traceback"])
    if data.get("stdout"):
        parts.append("--- stdout ---\n" + data["stdout"].rstrip())
    return "\n".join(parts)


# ---------------------------------------------------------------- MCP

mcp = FastMCP("blenderctl")

TARGET_DOC = ("目标实例：端口号(9878) / pid(7872) / 实例id / .blend 文件名片段。"
              "留空=当前实例；只有一个实例时自动选它；多个实例且未指定会报错而不是乱猜。")

_INSTALL_HINT = ("前提：Blender 里 3D视图 > 侧边栏 > BlenderCtl > 点「连接 AI」，"
                 "默认端口 9877。没有实例时先调 targets() 看看到底有没有活着。")


@mcp.tool()
def targets(force: bool = True) -> str:
    """列出所有正在运行的 Blender 实例（端口 / pid / 打开的 .blend / 场景 / 版本）。

    什么时候用：不确定有几个 Blender 在跑、要确认当前目标是哪一个、
    或者调用工具报"多个实例"时。多开时我会先看这里的端口和文件，再决定改哪个。
    """
    insts = scan(force=force)
    if not insts:
        return f"没有发现运行中的 Blender。\n{_INSTALL_HINT}"
    rows = []
    for i in insts:
        rows.append({
            "current": i.port == _current,
            "port": i.port,
            "pid": i.pid,
            "file": i.file or "(未保存)",
            "scene": i.scene,
            "blender": i.info.get("blender"),
        })
    return _fmt(rows, f"发现 {len(rows)} 个实例（current 表示不传 target 时默认打到哪个）：")


@mcp.tool()
def use(target: str) -> str:
    """设定"当前 Blender 实例"，之后不传 target 的工具调用都打到它。

    target 可以是端口(9878)、pid、实例id，或 .blend 文件名片段。
    """
    inst = resolve(target)
    d = inst.describe()
    others = [i.describe() for i in scan() if i.port != inst.port]
    return _fmt({"now": d, "others": others}, f"当前实例已切到端口 {inst.port}")


@mcp.tool()
def hello(target: str = "") -> str:
    """握手：确认目标实例的协议版本、Blender 版本、pid、文件、服务统计。

    这是最轻的一次往返，用来验证"我连的到底是不是我以为的那个 Blender"。
    """
    inst, data = call("hello", target=target, timeout=20)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def ctx(target: str = "") -> str:
    """获取当前上下文快照：文件是否未保存、对象/编辑模式、活动对象、选中集、
    各编辑器区域、帧、渲染引擎与分辨率、场景统计、collection 列表。

    什么时候用：任何一次操作**之前**。90% 的 bpy.ops 失败是因为模式不对、
    没选中东西、活动对象类型不对——先看这里能省掉一轮试错。
    """
    inst, data = call("ctx", target=target)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def overview(types: str = "", name_filter: str = "", page: int = 1,
             page_size: int = 100, include_hidden: bool = True,
             sort: str = "name", target: str = "") -> str:
    """场景对象总表（不再只给前 10 个）：名字/类型/所属 collection/父子/
    修改器数/材质数/位置/尺寸/顶点数，支持按类型和正则过滤、分页、排序。

    types: 逗号分隔，如 "MESH,LIGHT"。sort: name | type | verts。
    什么时候用：清点场景、找对象、批量操作前先列出目标。
    """
    params = {
        "types": [t.strip().upper() for t in types.split(",") if t.strip()] or None,
        "name_filter": name_filter or None,
        "page": page, "page_size": page_size,
        "include_hidden": include_hidden, "sort": sort,
    }
    inst, data = call("overview", params, target=target)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def object_detail(name: str = "", target: str = "") -> str:
    """单个对象的完整档案：世界矩阵、尺寸、包围盒、网格统计（含三角形数/ngon数）、
    修改器及关键参数、材质槽与 Principled 关键值、约束、父子、顶点组、
    shape keys、动画数据、自定义属性。

    name 留空 = 当前活动对象。
    什么时候用：改材质/加修改器/复制之前，先看清它的现状，别凭猜。
    """
    inst, data = call("obj_detail", {"name": name or None}, target=target)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def run(code: str, returns: str = "", undo: bool = True, idem_key: str = "",
        target: str = "") -> str:
    """在 Blender 里执行 Python，返回**结构化结果**（不是只有 stdout）。

    code: 要执行的代码，已预置 bpy / bmesh / bpy.data(D) / 当前场景(scene) /
          mathutils / Vector / Matrix / math / json / re / os。
    returns: 一个表达式，执行后求值返回结构化 JSON，比如
             "len(bpy.data.objects)" 或 "[o.name for o in D.objects]"。
             也可以不写 returns，改为在代码里给变量 result 赋值。
    undo: 执行前是否自动打 undo 点（默认 True，你可以在 Blender 里 Ctrl+Z 撤销我）。
    idem_key: 幂等键。相同 key 在 15 分钟内重放上次结果而不重复执行——
              用来防"超时重试导致模型被导入两遍"。长操作请务必带上。

    出错时会返回出错行号和该行源码 + traceback，方便自我修正。
    这是万能逃生口；能用一个明确工具做的事就别写代码。
    """
    params = {"code": code, "returns": returns or None,
              "undo": undo, "idem_key": idem_key or None}
    inst, data = call("run", params, target=target, timeout=DEFAULT_TIMEOUT)
    return _run_report(inst, data) if isinstance(data, dict) and "ok" in data else _fmt(data)


@mcp.tool()
def op(idname: str, params_json: str = "{}", area_type: str = "", undo: bool = True,
       target: str = "") -> str:
    """安全地调用一个 bpy.ops 操作符（比手写代码更可控）。

    idname: 形如 "object.modifier_apply" / "mesh.subdivide" / "wm.open_mainfile"。
    params_json: 操作符参数，JSON 字符串，如 '{"modifier": "Bevel"}'。
    area_type: 需要特定编辑器上下文时给，如 "VIEW_3D" / "NODE_EDITOR"。
               Blender 的定时器上下文里 area 为空，需要区域的操作符会因此失败，
               这个参数会显式补上 temp_override。

    会先检查 poll()：不满足上下文时直接告诉你是"模式不对/没选中/活动对象类型不对"，
    而不是抛一个模糊的 RuntimeError。返回操作符的 result 集合（FINISHED/CANCELLED）。
    """
    try:
        kwargs = json.loads(params_json) if params_json.strip() else {}
    except Exception as e:
        raise ValueError(f"params_json 不是合法 JSON: {e}")
    params = {"idname": idname, "params": kwargs,
              "area_type": area_type or None, "undo": undo}
    inst, data = call("op", params, target=target)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def undo(action: str = "push", steps: int = 1, label: str = "", target: str = "") -> str:
    """撤销栈操作。action: push（打点）/ undo（回退 steps 步）/ redo（重做）。

    什么时候用：我改坏了、你想回到我动手之前、或者连续操作后要一次性退几步。
    """
    inst, data = call("undo", {"action": action, "steps": steps, "label": label or None},
                      target=target)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def select(names: str, active: str = "", mode: str = "REPLACE",
           mode_set: str = "", target: str = "") -> str:
    """选中对象并设置活动对象，可选切换交互模式。names: 逗号分隔名字。

    mode: REPLACE（先全清）/ ADD / NONE（只取消）。mode_set: "OBJECT"/"EDIT" 等。
    什么时候用：绝大多数 object.* 操作符要求"正确选中 + 正确活动对象 + 正确模式"，
    这是把上下文摆正的标准动作。
    """
    params = {"names": [n.strip() for n in names.split(",") if n.strip()],
              "active": active or None, "mode": mode, "mode_set": mode_set or None}
    inst, data = call("select", params, target=target)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def npanel(category: str = "", area_type: str = "VIEW_3D", area_index: int = 0,
           show: bool = True, target: str = "") -> str:
    """把侧边栏（N 面板）切到指定分类（tab），需要时顺手把它打开。

    category: 分类名。3D 视图内置的是 Item / Tool / View / Animation，插件还会
              注册自己的（比如 BlenderCtl）；留空 = 只查询当前分类和可用列表，不动界面。
    area_type: 哪个编辑器，VIEW_3D / NODE_EDITOR / IMAGE_EDITOR / DOPESHEET_EDITOR …
    show: 默认 True 顺便打开侧边栏；False 则收起。
    什么时候用：刚改完东西，要让用户一眼看见"改在哪"——加完修改器切 Item、
    调完渲染参数切 View、改完节点切 Node。也可以先不带 category 问一下有哪些分类。
    """
    params = {"category": category or None, "area_type": area_type,
              "area_index": area_index, "show": show}
    inst, data = call("npanel", params, target=target, timeout=30)
    cat = data.get("category")
    bits = [f"[{inst.port}] N面板: {cat}"]
    if data.get("applied"):
        bits.append("已切换")
    if data.get("visible") is False:
        bits.append("侧边栏是收起的")
    return _fmt(data, " · ".join(bits))


@mcp.tool()
def material(mode: str = "build", name: str = "AI_Material", object: str = "",
             objects: str = "", base_color: str = "", metallic: float = None,
             roughness: float = None, emission_color: str = "",
             emission_strength: float = None, transmission: float = None,
             coat: float = None, alpha: float = None,
             textures_json: str = "{}", replace: bool = True, target: str = "") -> str:
    """材质：一条命令建好 PBR（含贴图接线），或检查现有材质节点。

    mode: build（新建）/ inspect（看节点与连线）/ list（所有材质）/ assign（套用）。
    base_color: JSON 数组，如 "[0.8,0.2,0.1]"；也接受 0.8 这种灰度。
    textures_json: {"base_color": "C:/tex/albedo.png", "normal": "...",
                    "roughness": "...", "arm": "..."}。
    ARM 贴图会按 R=AO / G=Roughness / B=Metallic 正确拆分（用 5.x 的 SeparateColor，
    上游插件用的 SeparateRGB 在 5.1 已被移除）。
    inspect 时 name 可以是材质名，也可以是对象名（取第一个材质槽）。
    """
    def _num(v):
        return None if v is None else v

    def _color(s):
        if not s:
            return None
        try:
            v = json.loads(s)
            return v
        except Exception:
            return float(s)

    params = {"mode": mode, "name": name, "object": object or None,
              "objects": [o.strip() for o in objects.split(",") if o.strip()] or None,
              "base_color": _color(base_color), "metallic": _num(metallic),
              "roughness": _num(roughness),
              "emission_color": _color(emission_color),
              "emission_strength": _num(emission_strength),
              "transmission": _num(transmission), "coat": _num(coat),
              "alpha": _num(alpha), "replace": replace,
              "textures": json.loads(textures_json) if textures_json.strip() else {}}
    inst, data = call("material", params, target=target)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def shot(area_type: str = "VIEW_3D", max_size: int = 1200, format: str = "PNG",
         target: str = "") -> Image:
    """截取某个编辑器区域的画面，直接返回图片。

    area_type: VIEW_3D / NODE_EDITOR / IMAGE_EDITOR / OUTLINER / GRAPH_EDITOR ……
    什么时候用：需要"看一眼"结果时——模型对不对、材质像不像、节点接得对不对。
    比渲染快得多（纯截屏，不重算）。要的话先切到那个编辑器。
    """
    inst, data = call("shot", {"area_type": area_type, "max_size": max_size,
                               "format": format}, target=target, timeout=60)
    if isinstance(data, dict) and data.get("error"):
        raise BlenderCtlError(f"{data['error']}（可用区域: {data.get('available')}）")
    return Image(data=__import__("base64").b64decode(data["image"]), format=data.get("format", "png"))


@mcp.tool()
def preview(percentage: int = 50, samples: int = 16, engine: str = "",
            camera: str = "", frame: int = -1, max_size: int = 1200,
            target: str = "") -> Image:
    """快速低采样渲染一张预览图（不糟蹋你原来的渲染设置，完事会还原）。

    percentage: 分辨率百分比；samples: 采样数（16 够看效果）。
    engine: 可选 BLENDER_EEVEE / CYCLES / BLENDER_WORKBENCH，留空用当前引擎。
    注意：渲染期间 Blender 主线程会被占住（通常几秒到几十秒），别在这期间手动操作。
    """
    params = {"percentage": percentage, "samples": samples,
              "engine": engine or None, "camera": camera or None,
              "frame": None if frame is None or frame < 0 else frame,
              "max_size": max_size}
    inst, data = call("preview", params, target=target, timeout=600)
    return Image(data=__import__("base64").b64decode(data["image"]), format="png")


@mcp.tool()
def render(percentage: int = 100, samples: int = 64, engine: str = "",
           camera: str = "", frame: int = -1, filepath: str = "",
           max_size: int = 1600, target: str = "") -> Image:
    """正式渲染并返回成图（可同时存到你指定的路径）。

    这是**长任务**：几秒到几分钟。期间 Blender 会卡住，我也在等。
    filepath: 想留存就给绝对路径，否则只回传图片。
    """
    params = {"percentage": percentage, "samples": samples,
              "engine": engine or None, "camera": camera or None,
              "frame": None if frame is None or frame < 0 else frame,
              "filepath": filepath or None, "max_size": max_size}
    inst, data = call("render", params, target=target, timeout=1800)
    return Image(data=__import__("base64").b64decode(data["image"]), format="png")


@mcp.tool()
def rename(pattern: str, replacement: str = "", scope: str = "objects",
           dry_run: bool = True, target: str = "") -> str:
    """按正则批量改名。scope: objects / materials / images / collections /
    actions / meshes / textures / node_groups / all。

    dry_run=True 先只看会改成什么（默认就是真的，不会动手）。
    什么时候用：清场、统一命名、去掉 ".001" 后缀（pattern 用 "\\\\.\\\\d{3}$"）。
    """
    params = {"pattern": pattern, "replacement": replacement, "scope": scope,
              "dry_run": dry_run}
    inst, data = call("rename", params, target=target)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def check(deep: bool = True, limit: int = 200, target: str = "") -> str:
    """场景体检：非流形边、孤立顶点、零面积面、负缩放、未应用缩放、渲染中被隐藏、
    关闭的修改器、丢失的贴图文件、无用户的孤立数据、没有材质的对象。

    deep=False 只做便宜的检查（大场景用）。
    什么时候用：清理前、导出前、渲染结果不对劲时先体检。
    """
    inst, data = call("check", {"deep": deep, "limit": limit}, target=target, timeout=300)
    return _fmt(data, f"[{inst.port}]")


@mcp.tool()
def batch(commands_json: str, stop_on_error: bool = False, undo: bool = True,
          target: str = "") -> str:
    """**一次往返执行多条命令**，省掉多轮对话的开销。整体只占一个 undo 点。

    commands_json: JSON 数组，每项 {"cmd": "...", "params": {...}, "target": ""}，
    cmd 是底层命令名：hello / ctx / overview / obj_detail / run / op / undo /
    select / material / shot / preview / render / rename / check。
    每项可选 target，可以在**同一个 batch 里同时操作多台 Blender**。

    什么时候用：连续做 3 件事以上时（比如"选中→加修改器→改材质"），
    或者要在多实例之间做一致性操作。
    """
    try:
        items = json.loads(commands_json)
    except Exception as e:
        raise ValueError(f"commands_json 不是合法 JSON: {e}")
    if not isinstance(items, list) or not items:
        raise ValueError("commands_json 必须是非空数组")

    # 按目标实例分组：同一实例内保持原始顺序，不同实例互不影响
    groups = {}
    order = []
    for idx, it in enumerate(items):
        tgt = it.get("target") or target or None
        inst = resolve(tgt)
        if inst.port not in groups:
            groups[inst.port] = []
            order.append(inst.port)
        groups[inst.port].append((idx, it, inst))

    results = [None] * len(items)
    for port, group in groups.items():
        cmds = [{"cmd": it.get("cmd"), "params": it.get("params") or {}} for _, it, _ in group]
        inst = group[0][2]
        try:
            data = inst.call("batch", {"commands": cmds, "stop_on_error": stop_on_error,
                                       "undo": undo}, timeout=max(DEFAULT_TIMEOUT, 60 * len(cmds)))
            for (idx, it, _), r in zip(group, data.get("results", [])):
                results[idx] = r
        except Exception as e:
            for idx, it, _ in group:
                results[idx] = {"ok": False, "error": {"type": type(e).__name__,
                                                       "message": str(e)}}
    return _fmt(results, f"batch: {len(items)} 条命令，分布在 {len(groups)} 个实例上")


# ---------------------------------------------------------------- selftest

def selftest(port=None):
    """不经过 MCP，直接验证整条链路。每一步失败都不中断，方便一次看全。"""
    def show(t, v):
        print(f"\n=== {t} ===")
        print(json.dumps(v, indent=2, ensure_ascii=False, default=str)[:1800])

    def step(name, fn):
        try:
            show(name, fn())
        except Exception as e:
            print(f"\n=== {name} ===\n!! FAILED: {type(e).__name__}: {e}")

    insts = scan(force=True)
    show("targets", [i.describe() for i in insts])
    if not insts:
        print("\n没有发现实例。请先在 Blender 面板里点「连接 AI」。")
        return 1
    if len(insts) > 1 and not port:
        print("\n!! 检测到多个实例 —— 这正是「从不猜测」要生效的地方：")
        try:
            resolve(None)
        except Exception as e:
            print(f"   resolve() 正确拒绝了模糊目标: {type(e).__name__}: {str(e)[:300]}")
        port = insts[0].port
        print(f"   自测自动选定端口 {port} 继续。")
    inst = _match(str(port), insts) if port else insts[0]

    step("hello", lambda: inst.call("hello"))
    step("ctx", lambda: inst.call("ctx"))
    step("overview", lambda: inst.call("overview", {"page_size": 3}))
    step("run(structured)", lambda: inst.call("run", {
        "code": "result = {'n': len(bpy.data.objects), 'v': bpy.app.version_string}",
        "undo": False}))
    step("run(error line)", lambda: inst.call("run", {
        "code": "x = 1\ny = undefined_name_here\n", "undo": False}))
    step("op(poll 拦截)", lambda: inst.call("op", {
        "idname": "object.select_all", "params": {"action": "DESELECT"}}))
    step("rename(dry)", lambda: inst.call("rename", {
        "pattern": r"__nomatch__", "replacement": "x", "dry_run": True}))
    step("check", lambda: inst.call("check", {"deep": False, "limit": 3}))
    step("material(build)", lambda: inst.call("material", {
        "mode": "build", "name": "__selftest_mat__", "base_color": [0.8, 0.3, 0.2],
        "metallic": 0.2, "roughness": 0.4}))
    step("shot", lambda: {k: v for k, v in inst.call(
        "shot", {"area_type": "VIEW_3D", "max_size": 400}).items() if k != "image"})
    step("batch", lambda: {"count": inst.call("batch", {"commands": [
        {"cmd": "ctx"}, {"cmd": "hello"}]})["count"]})
    print("\n自测结束。")
    return 0


def run_code_cli(port, code):
    """命令行直接在某实例上跑代码（调试用）。"""
    insts = scan(force=True)
    inst = _match(str(port), insts)
    data = inst.call("run", {"code": code, "undo": False}, timeout=120)
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    return 0 if data.get("ok") else 1


def main():
    ap = argparse.ArgumentParser(description="blenderctl MCP server")
    ap.add_argument("--selftest", action="store_true", help="直接验证链路，不启动 MCP")
    ap.add_argument("--port", type=int, default=None, help="selftest/exec 指定端口")
    ap.add_argument("--targets", action="store_true", help="只列出实例")
    ap.add_argument("--exec", dest="exec_code", default=None, help="在指定实例上执行代码")
    ap.add_argument("--exec-file", dest="exec_file", default=None,
                    help="执行一个 .py 文件（多行代码用这个，避免命令行转义）")
    args = ap.parse_args()
    if args.targets:
        for i in scan(force=True):
            print(json.dumps(i.describe(), ensure_ascii=False))
        return 0
    if args.exec_file:
        code = open(args.exec_file, encoding="utf-8").read()
        args.exec_code = code
    if args.exec_code:
        insts = scan(force=True)
        if not insts:
            print("没有发现运行中的 Blender。")
            return 1
        port = args.port or insts[0].port
        return run_code_cli(port, args.exec_code)
    if args.selftest:
        return selftest(args.port)
    mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
