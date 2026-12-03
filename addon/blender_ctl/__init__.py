# blender_ctl — 给 AI agent 用的结构化 Blender 控制桥
# 协议: NDJSON over TCP (127.0.0.1:9877)，一行一个 JSON 请求，一行一个 JSON 响应
# 设计要点:
#   1) 网络线程绝不碰 bpy，只往队列里塞请求；主线程的 tick 定时器统一执行
#   2) 响应是结构化的 {"ok":bool,"data":...} / {"ok":false,"error":{...}}
#   3) 每次写操作前自动 undo 打点，出错返回行号与源码行
#   4) idem_key 幂等缓存：超时重试不会重复执行

import bpy
import bmesh
import io
import os
import re
import sys
import json
import math
import time
import queue
import base64
import socket
import tempfile
import traceback
import threading
import contextlib
import mathutils
from contextlib import contextmanager, redirect_stdout

bl_info = {
    "name": "Blender Control Bridge",
    "author": "ray",
    "version": (1, 1, 0),
    "blender": (4, 0, 0),
    "location": "3D视图 > 侧边栏 > BlenderCtl",
    "description": "AI agent 的结构化 Blender 控制通道（NDJSON / TCP 9877）",
    "category": "System",
}

PROTOCOL = 1
DEFAULT_PORT = 9877
PY_FILENAME = "<blender-ctl>"
MAX_IMAGE_BYTES = 12 * 1024 * 1024
IDEM_TTL = 900.0


# ---------------------------------------------------------------- utils

def _err(kind, message, **extra):
    d = {"type": kind, "message": str(message)}
    d.update(extra)
    return d


def _jsonable(o, _depth=0):
    """把任意 Python / Blender 值转成可 JSON 序列化的形式。"""
    if _depth > 8:
        return repr(o)
    if o is None or isinstance(o, (bool, int)):
        return o
    if isinstance(o, float):
        if math.isnan(o) or math.isinf(o):
            return str(o)
        return o
    if isinstance(o, str):
        return o
    if isinstance(o, (bytes, bytearray)):
        return f"<bytes {len(o)}>"
    if isinstance(o, (list, tuple)):
        return [_jsonable(x, _depth + 1) for x in o]
    if isinstance(o, (set, frozenset)):
        try:
            return sorted(_jsonable(x, _depth + 1) for x in o)
        except Exception:
            return [repr(x) for x in o]
    if isinstance(o, dict):
        return {str(k): _jsonable(v, _depth + 1) for k, v in o.items()}
    # mathutils 类型
    if hasattr(o, "to_list"):
        try:
            return o.to_list()
        except Exception:
            pass
    if hasattr(o, "to_quaternion"):
        try:
            return o.to_quaternion().to_list()
        except Exception:
            pass
    # bpy 结构体 / ID
    if hasattr(o, "bl_rna"):
        name = getattr(o, "name", None)
        return {"_type": type(o).__name__, "name": name} if name else {"_type": type(o).__name__}
    if hasattr(o, "name") and type(o).__module__.startswith("bpy"):
        return {"_type": type(o).__name__, "name": o.name}
    try:
        return repr(o)
    except Exception:
        return "<unserializable>"


def _r(v, nd=4):
    try:
        return round(float(v), nd)
    except Exception:
        return v


def _find_area(area_type, index=0):
    """返回 (window, screen, area, region)；找不到返回 (…, None, None)。"""
    hits = []
    for win in bpy.context.window_manager.windows:
        scr = win.screen
        if not scr:
            continue
        for a in scr.areas:
            if a.type == area_type:
                region = None
                for reg in a.regions:
                    if reg.type == "WINDOW":
                        region = reg
                        break
                hits.append((win, scr, a, region))
    if not hits:
        return None, None, None, None
    if index >= len(hits):
        index = 0
    return hits[index]


@contextmanager
def _override(area_type=None, index=0):
    """在 timer 里 area/region 为 None，做区域相关操作必须显式 override。"""
    if not area_type:
        yield
        return
    win, scr, area, region = _find_area(area_type, index)
    if not area:
        raise RuntimeError(f"找不到 {area_type} 区域")
    kw = {"window": win, "screen": scr, "area": area}
    if region:
        kw["region"] = region
    with bpy.context.temp_override(**kw):
        yield


def _region_of(area, rtype):
    """从 area 里按类型取 region（UI 就是 N 面板那一条）。"""
    for reg in area.regions:
        if reg.type == rtype:
            return reg
    return None


def _panel_categories(area_type="VIEW_3D"):
    """枚举某编辑器 N 面板里有哪些分类（tab）。

    bl_category 有时带尾随空格（插件拿它控制排序），这里原样保留、不 strip，
    调用方拿它做精确比较，写回去的也必须是这里的原名。
    """
    cats = {}
    for name in dir(bpy.types):
        cls = getattr(bpy.types, name, None)
        try:
            if not (isinstance(cls, type) and issubclass(cls, bpy.types.Panel)):
                continue
        except TypeError:
            continue
        if getattr(cls, "bl_space_type", None) != area_type:
            continue
        if getattr(cls, "bl_region_type", None) != "UI":
            continue
        cat = getattr(cls, "bl_category", None)
        if cat:
            cats[cat] = cats.get(cat, 0) + 1
    return sorted(cats, key=lambda c: c.lower())


def _undo_push(label):
    try:
        bpy.ops.ed.undo_push(message=("MCP: " + str(label))[:60])
        return True
    except Exception:
        return False


def _mod_props(mod):
    """按修改器类型挑出有意义的参数，避免把所有属性倒出来。"""
    keys = {
        "SUBSURF": ("levels", "render_levels", "quality", "subdivision_type"),
        "MULTIRES": ("levels", "sculpt_levels"),
        "BOOLEAN": ("operation", "object", "solver", "double_threshold"),
        "BEVEL": ("width", "segments", "limit_method", "angle_limit"),
        "SOLIDIFY": ("thickness", "offset", "use_rim"),
        "MIRROR": ("use_axis", "mirror_object", "use_bisect_axis"),
        "ARRAY": ("count", "use_relative_offset", "relative_offset_displace"),
        "DISPLACE": ("strength", "mid_level", "texture"),
        "DECIMATE": ("ratio", "decimate_type"),
        "SHRINKWRAP": ("target", "wrap_method", "offset"),
        "SIMPLE_DEFORM": ("deform_method", "angle", "factor"),
        "WEIGHTED_NORMAL": ("keep_sharp", "weight"),
        "CURVE": ("deform_axis",),
        "LATTICE": ("object",),
        "ARMATURE": ("object", "use_vertex_groups"),
        "TRIANGULATE": ("quad_method", "ngon_method"),
        "REMESH": ("mode", "voxel_size", "octree_depth"),
        "SCREW": ("angle", "steps", "screw_offset"),
        "CAST": ("cast_type", "factor"),
        "WAVE": ("wave_type", "height", "width"),
    }.get(mod.type)
    out = {"name": mod.name, "type": mod.type,
           "show_viewport": mod.show_viewport, "show_render": mod.show_render}
    if keys:
        for k in keys:
            if hasattr(mod, k):
                try:
                    out[k] = _jsonable(getattr(mod, k))
                except Exception:
                    pass
    return out


def _principled_summary(mat):
    """取材质里 Principled BSDF 的关键值，用于快速判断外观。"""
    if not mat or not mat.use_nodes or not mat.node_tree:
        return None
    for n in mat.node_tree.nodes:
        if n.type == "BSDF_PRINCIPLED":
            d = {"node": n.name}
            for sock, key in (("Base Color", "base_color"), ("Metallic", "metallic"),
                              ("Roughness", "roughness"), ("Alpha", "alpha"),
                              ("Emission Strength", "emission_strength"),
                              ("Emission Color", "emission_color"),
                              ("Transmission Weight", "transmission"),
                              ("Coat Weight", "coat"), ("IOR", "ior")):
                s = n.inputs.get(sock)
                if s is not None:
                    d[key] = _jsonable(s.default_value) if not s.is_linked else "<linked>"
            return d
    return None


def _set_input(node, name, value, alt=None):
    """按名字设置输入，兼容不同版本改名的插槽。"""
    s = node.inputs.get(name)
    if s is None and alt:
        for a in alt:
            s = node.inputs.get(a)
            if s is not None:
                break
    if s is None:
        return False
    try:
        if s.type == "RGBA":
            if isinstance(value, (int, float)):
                value = (value, value, value, 1.0)
            elif len(value) == 3:
                value = (*value, 1.0)
        s.default_value = value
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- handlers

class Bridge:
    def __init__(self, host="127.0.0.1", port=DEFAULT_PORT):
        self.host = host
        self.port = port
        self.running = False
        self.sock = None
        self.accept_thread = None
        self.queue = queue.Queue()
        self.clients = 0
        self._clients_lock = threading.Lock()
        self._idem = {}
        self._depth = 0
        self._pump_fn = None
        self.instance_id = f"pid{os.getpid()}-{int(time.time()) % 100000}"
        self.stats = {"served": 0, "errors": 0, "started": None}

    # ---------------- lifecycle

    def start(self):
        if self.running:
            return False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # Windows 上 SO_REUSEADDR 允许第二个进程绑同一端口且不报错（端口被"共享"，
        # 连接落到谁身上未定义），会造成"以为连上了新 Blender、实际在操作旧场景"。
        # 这里用 SO_EXCLUSIVEADDRUSE 让第二个实例硬失败，宁可报错也不串台。
        if os.name == "nt":
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.bind((self.host, self.port))
        except OSError as e:
            self.sock.close()
            self.sock = None
            raise RuntimeError(
                f"端口 {self.port} 已被占用（很可能是另一个 Blender 实例）。"
                f"本实例 pid={os.getpid()}，文件={bpy.data.filepath or '未保存'}。"
                f"请在本面板把端口改成别的（如 {self.port + 1}）再启动。原错误: {e}"
            ) from e
        self.sock.listen(8)
        self.sock.settimeout(0.5)
        self.running = True
        self.stats["started"] = time.time()
        self.accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.accept_thread.start()
        # 只在这里（主线程）注册一次定时器；网络线程只往队列里塞请求，
        # 从不调用 bpy.app.timers.register —— 跨线程注册是不可靠的。
        self._pump_fn = self._pump
        bpy.app.timers.register(self._pump_fn, first_interval=0.02, persistent=True)
        print(f"[blender_ctl] listening on {self.host}:{self.port}")
        return True

    def stop(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        if self._pump_fn is not None:
            try:
                if bpy.app.timers.is_registered(self._pump_fn):
                    bpy.app.timers.unregister(self._pump_fn)
            except Exception:
                pass
            self._pump_fn = None
        print("[blender_ctl] stopped")

    # ---------------- networking (永不触碰 bpy)

    def _accept_loop(self):
        while self.running:
            try:
                conn, addr = self.sock.accept()
            except socket.timeout:
                continue
            except Exception:
                if not self.running:
                    break
                time.sleep(0.2)
                continue
            with self._clients_lock:
                self.clients += 1
            threading.Thread(target=self._client_loop, args=(conn,), daemon=True).start()

    def _client_loop(self, conn):
        try:
            conn.settimeout(None)
            f = conn.makefile("rb")
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    req = json.loads(raw.decode("utf-8"))
                except Exception as e:
                    self._send(conn, {"ok": False, "error": _err("bad_json", e)})
                    continue
                self.queue.put((req, conn))
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
            with self._clients_lock:
                self.clients -= 1

    def _send(self, conn, payload):
        try:
            data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
            conn.sendall(data)
        except Exception:
            pass

    # ---------------- 主线程执行

    def _pump(self):
        try:
            while True:
                try:
                    req, conn = self.queue.get_nowait()
                except queue.Empty:
                    break
                self._handle(req, conn)
        except Exception:
            traceback.print_exc()
        return 0.02

    def _handle(self, req, conn):
        t0 = time.time()
        rid = req.get("id")
        cmd = req.get("cmd") or req.get("type")
        params = req.get("params") or {}
        # 每个响应都带实例身份：agent 一眼能看出自己操作的是不是同一个 Blender，
        # 换场景 / 串台会立刻暴露，而不是静默地改错文件。
        who = {"pid": os.getpid(), "inst": self.instance_id,
               "file": bpy.data.filepath or None, "scene": bpy.context.scene.name}
        try:
            if not isinstance(params, dict):
                raise ValueError("params 必须是对象")
            data = self.dispatch(cmd, params)
            self.stats["served"] += 1
            self._send(conn, {"id": rid, "ok": True, "data": data, "who": who,
                              "ms": int((time.time() - t0) * 1000)})
        except Exception as e:
            self.stats["errors"] += 1
            self._send(conn, {"id": rid, "ok": False, "error": self._exc(e),
                              "who": who, "ms": int((time.time() - t0) * 1000)})

    @staticmethod
    def _exc(e):
        tb = traceback.format_exc()
        return _err(type(e).__name__, e, traceback=tb.strip()[-4000:])

    def dispatch(self, cmd, p):
        table = {
            "hello": self.cmd_hello,
            "ctx": self.cmd_ctx,
            "overview": self.cmd_overview,
            "obj_detail": self.cmd_obj_detail,
            "run": self.cmd_run,
            "op": self.cmd_op,
            "undo": self.cmd_undo,
            "select": self.cmd_select,
            "npanel": self.cmd_npanel,
            "material": self.cmd_material,
            "shot": self.cmd_shot,
            "preview": self.cmd_preview,
            "render": self.cmd_render,
            "rename": self.cmd_rename,
            "check": self.cmd_check,
            "batch": self.cmd_batch,
        }
        fn = table.get(cmd)
        if fn is None:
            raise ValueError(f"未知命令: {cmd!r}（可用: {', '.join(sorted(table))}）")
        if cmd == "batch":
            self._depth += 1
            if self._depth > 1:
                self._depth -= 1
                raise ValueError("batch 不能嵌套")
            try:
                return fn(p)
            finally:
                self._depth -= 1
        return fn(p)

    # ---------------- 信息类

    def cmd_hello(self, p):
        return {
            "protocol": PROTOCOL,
            "addon": "blender_ctl",
            "version": ".".join(str(x) for x in bl_info["version"]),
            "blender": bpy.app.version_string,
            "python": sys.version.split()[0],
            "pid": os.getpid(),
            "instance_id": self.instance_id,
            "host": self.host,
            "port": self.port,
            "clients": self.clients,
            "background": bpy.app.background,
            "file": bpy.data.filepath,
            "scene": bpy.context.scene.name,
            "stats": self.stats,
        }

    def cmd_ctx(self, p):
        c = bpy.context
        sc = c.scene
        d = {
            "file": bpy.data.filepath or None,
            "saved": bpy.data.is_saved,
            "dirty": bpy.data.is_dirty,
            "mode": c.mode,
            "scene": sc.name,
            "scene_count": len(bpy.data.scenes),
            "frame": sc.frame_current,
            "frame_range": [sc.frame_start, sc.frame_end],
            "fps": sc.render.fps,
            "engine": sc.render.engine,
            "resolution": [sc.render.resolution_x, sc.render.resolution_y,
                           sc.render.resolution_percentage],
            "unit_system": sc.unit_settings.system,
            "view_layer": c.view_layer.name,
            "workspace": c.workspace.name if c.workspace else None,
            "areas": [a.type for a in c.screen.areas] if c.screen else [],
            "area_now": c.area.type if c.area else None,
            "camera": sc.camera.name if sc.camera else None,
        }
        try:
            d["tool_settings"] = {
                "mesh_select_mode": list(c.tool_settings.mesh_select_mode),
                "transform_pivot": c.tool_settings.transform_pivot_point,
                "snap": getattr(c.tool_settings, "snap_elements", None) and list(c.tool_settings.snap_elements),
            }
        except Exception:
            pass
        objs = list(sc.objects)
        d["counts"] = {
            "objects": len(objs),
            "meshes": sum(1 for o in objs if o.type == "MESH"),
            "lights": sum(1 for o in objs if o.type == "LIGHT"),
            "cameras": sum(1 for o in objs if o.type == "CAMERA"),
            "collections": len(bpy.data.collections),
            "materials": len(bpy.data.materials),
            "images": len(bpy.data.images),
            "actions": len(bpy.data.actions),
            "libraries": len(bpy.data.libraries),
        }
        d["totals"] = {
            "verts": sum(len(o.data.vertices) for o in objs if o.type == "MESH" and o.data),
            "faces": sum(len(o.data.polygons) for o in objs if o.type == "MESH" and o.data),
        }
        act = c.view_layer.objects.active
        d["active"] = None
        if act:
            d["active"] = {"name": act.name, "type": act.type,
                           "data": act.data.name if getattr(act, "data", None) else None,
                           "mode": act.mode}
        d["selected"] = [o.name for o in c.selected_objects]
        d["selected_count"] = len(c.selected_objects)
        d["collections"] = [{"name": col.name, "objects": len(col.objects),
                             "children": len(col.children)} for col in bpy.data.collections]
        if bpy.data.filepath:
            d["file_size"] = os.path.getsize(bpy.data.filepath) if os.path.exists(bpy.data.filepath) else None
        return d

    def cmd_overview(self, p):
        sc = bpy.context.scene
        types = p.get("types")
        name_filter = p.get("name_filter")
        page = max(int(p.get("page", 1)), 1)
        size = min(max(int(p.get("page_size", 100)), 1), 500)
        include_hidden = bool(p.get("include_hidden", True))
        sort = p.get("sort", "name")
        rx = re.compile(name_filter, re.IGNORECASE) if name_filter else None
        objs = []
        for o in sc.objects:
            if types and o.type not in types:
                continue
            if not include_hidden and not o.visible_get():
                continue
            if rx and not rx.search(o.name):
                continue
            objs.append(o)
        if sort == "type":
            objs.sort(key=lambda o: (o.type, o.name))
        elif sort == "verts":
            objs.sort(key=lambda o: len(o.data.vertices) if o.type == "MESH" and o.data else 0, reverse=True)
        else:
            objs.sort(key=lambda o: o.name)
        total = len(objs)
        start = (page - 1) * size
        rows = []
        for o in objs[start:start + size]:
            row = {
                "name": o.name, "type": o.type,
                "data": o.data.name if getattr(o, "data", None) else None,
                "parent": o.parent.name if o.parent else None,
                "children": len(o.children),
                "collection": o.users_collection[0].name if o.users_collection else None,
                "hide_vp": o.hide_viewport or o.hide_get(),
                "hide_render": o.hide_render,
                "mods": len(o.modifiers),
                "mats": len([s for s in o.material_slots if s.material]),
                "loc": [_r(v, 3) for v in o.location],
                "dims": [_r(v, 3) for v in o.dimensions],
            }
            if o.type == "MESH" and o.data:
                row["verts"] = len(o.data.vertices)
                row["faces"] = len(o.data.polygons)
            rows.append(row)
        counts = {}
        for o in sc.objects:
            counts[o.type] = counts.get(o.type, 0) + 1
        return {"total": total, "page": page, "page_size": size,
                "pages": (total + size - 1) // size,
                "counts_by_type": counts, "objects": rows}

    def cmd_obj_detail(self, p):
        name = p.get("name")
        o = bpy.data.objects.get(name) if name else bpy.context.view_layer.objects.active
        if not o:
            raise ValueError(f"对象不存在: {name!r}")
        mw = o.matrix_world
        d = {
            "name": o.name, "type": o.type,
            "data": o.data.name if getattr(o, "data", None) else None,
            "users": o.users, "library": o.library.filepath if o.library else None,
            "parent": o.parent.name if o.parent else None,
            "parent_bone": o.parent_bone or None,
            "children": [c.name for c in o.children],
            "collections": [c.name for c in o.users_collection],
            "hide_viewport": o.hide_viewport, "hide_render": o.hide_render,
            "visible": o.visible_get(),
            "display_type": getattr(o, "display_type", None),
            "color": _jsonable(getattr(o, "color", None)),
            "transform": {
                "location": [_r(v) for v in o.location],
                "rotation_euler": [_r(v, 5) for v in o.rotation_euler],
                "rotation_mode": o.rotation_mode,
                "scale": [_r(v) for v in o.scale],
                "dimensions": [_r(v) for v in o.dimensions],
                "matrix_world": [_r(v, 5) for row in mw for v in row],
            },
            "modifiers": [_mod_props(m) for m in o.modifiers],
            "constraints": [{"name": c.name, "type": c.type, "influence": _r(c.influence),
                             "target": getattr(getattr(c, "target", None), "name", None),
                             "mute": c.mute} for c in o.constraints],
            "materials": [],
        }
        for i, slot in enumerate(o.material_slots):
            m = slot.material
            if m:
                d["materials"].append({
                    "slot": i, "name": m.name, "users": m.users,
                    "nodes": len(m.node_tree.nodes) if m.use_nodes and m.node_tree else 0,
                    "principled": _principled_summary(m),
                })
            else:
                d["materials"].append({"slot": i, "name": None})
        if o.type == "MESH" and o.data:
            me = o.data
            d["mesh"] = {
                "verts": len(me.vertices), "edges": len(me.edges),
                "faces": len(me.polygons),
                "ngons": sum(1 for f in me.polygons if len(f.vertices) > 4),
                "triangles": _tri_count(me),
                "uv_layers": [u.name for u in me.uv_layers],
                "color_attributes": [a.name for a in me.color_attributes],
                "shape_keys": [k.name for k in me.shape_keys.key_blocks] if me.shape_keys else [],
                "vertex_groups": len(o.vertex_groups),
                "material_index_histogram": _mat_index_hist(me),
            }
        if o.type == "ARMATURE" and o.data:
            d["armature"] = {"bones": len(o.data.bones),
                             "pose_bones": len(o.pose.bones),
                             "actions": [a.name for a in bpy.data.actions
                                         if o.animation_data and o.animation_data.action == a]}
        ad = o.animation_data
        if ad:
            d["animation"] = {
                "action": ad.action.name if ad.action else None,
                "nla_tracks": len(ad.nla_tracks),
                "drivers": len(ad.drivers),
                "fcurves": len(ad.action.fcurves) if ad.action else 0,
                "frame_range": list(ad.action.frame_range) if ad.action else None,
            }
        props = {}
        for k in o.keys():
            if k in {"_RNA_UI"}:
                continue
            try:
                props[k] = _jsonable(o[k])
            except Exception:
                pass
        if props:
            d["custom_props"] = props
        return d

    # ---------------- 执行类

    def cmd_run(self, p):
        code = p.get("code")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code 不能为空")
        returns = p.get("returns")
        idem = p.get("idem_key")
        t0 = time.time()
        if idem:
            hit = self._idem.get(idem)
            if hit and (time.time() - hit[0]) < IDEM_TTL:
                out = dict(hit[1])
                out["replay"] = True
                out["idem_age_s"] = round(time.time() - hit[0], 1)
                return out
        want_undo = p.get("undo", True)
        pushed = _undo_push(p.get("label") or "ai run") if want_undo else False
        ns = {
            "__name__": "blender_ctl_run",
            "bpy": bpy, "bmesh": bmesh, "mathutils": mathutils,
            "Vector": mathutils.Vector, "Matrix": mathutils.Matrix,
            "Euler": mathutils.Euler, "Quaternion": mathutils.Quaternion,
            "math": math, "json": json, "os": os, "sys": sys, "re": re,
            "C": bpy.context, "D": bpy.data, "scene": bpy.context.scene,
        }
        buf = io.StringIO()
        try:
            compiled = compile(code, PY_FILENAME, "exec")
            with redirect_stdout(buf):
                exec(compiled, ns)
            value = None
            if returns:
                if isinstance(returns, (list, tuple)):
                    value = {str(r): _jsonable(eval(r, ns)) for r in returns}
                else:
                    value = _jsonable(eval(returns, ns))
            elif "result" in ns:
                value = _jsonable(ns["result"])
            out = {"ok": True, "value": value, "stdout": buf.getvalue()[-20000:],
                   "undo_pushed": pushed, "duration_ms": int((time.time() - t0) * 1000)}
        except Exception as e:
            lineno = None
            source_line = None
            tb = e.__traceback__
            while tb is not None:
                if tb.tb_frame.f_code.co_filename == PY_FILENAME:
                    lineno = tb.tb_lineno
                tb = tb.tb_next
            if lineno:
                lines = code.splitlines()
                if 0 < lineno <= len(lines):
                    source_line = lines[lineno - 1].strip()
            out = {"ok": False, "stdout": buf.getvalue()[-8000:],
                   "undo_pushed": pushed,
                   "duration_ms": int((time.time() - t0) * 1000),
                   "error": _err(type(e).__name__, e, line=lineno,
                                 source_line=source_line,
                                 traceback=traceback.format_exc().strip()[-4000:])}
        if idem:
            self._idem[idem] = (time.time(), out)
            if len(self._idem) > 200:
                for k in sorted(self._idem, key=lambda k: self._idem[k][0])[:80]:
                    self._idem.pop(k, None)
        return out

    def cmd_op(self, p):
        idname = p.get("idname") or p.get("operator")
        if not idname or idname.count(".") != 1:
            raise ValueError("idname 必须形如 'object.modifier_apply'")
        mod, op = idname.split(".")
        if not hasattr(bpy.ops, mod) or not hasattr(getattr(bpy.ops, mod), op):
            raise ValueError(f"操作符不存在: {idname}")
        func = getattr(getattr(bpy.ops, mod), op)
        kwargs = dict(p.get("params") or {})
        area_type = p.get("area_type")
        want_undo = p.get("undo", True)
        notes = []
        try:
            with _override(area_type):
                if p.get("check_poll", True):
                    try:
                        if not func.poll():
                            raise ValueError(
                                f"{idname} 当前上下文不可用（poll 失败）："
                                f"模式={bpy.context.mode} 活动={getattr(bpy.context.view_layer.objects.active,'name',None)} "
                                f"选中={len(bpy.context.selected_objects)}。常见原因：编辑模式不匹配、选中数为 0、活动对象类型不对。")
                    except ValueError:
                        raise
                    except Exception:
                        pass
                pushed = _undo_push(p.get("label") or idname) if want_undo else False
                buf = io.StringIO()
                with redirect_stdout(buf):
                    ret = func(**kwargs)
                out = {"operator": idname, "result": sorted(ret),
                       "stdout": buf.getvalue()[-4000:], "undo_pushed": pushed}
        except TypeError as e:
            props = []
            try:
                props = [pr.identifier for pr in func.get_rna_type().properties
                         if pr.identifier != "rna_type"]
            except Exception:
                pass
            raise ValueError(f"参数不对: {e}；可用参数: {props}")
        if "RUNNING_MODAL" in out["result"]:
            notes.append("操作符进入了 modal 状态，会持续占用主线程直到交互结束；"
                         "后续命令可能排队。")
        if "CANCELLED" in out["result"]:
            notes.append("操作符返回 CANCELLED：通常是参数非法或上下文不满足。")
        if notes:
            out["notes"] = notes
        return out

    def cmd_undo(self, p):
        action = p.get("action", "push")
        if action == "push":
            ok = _undo_push(p.get("label") or "ai checkpoint")
            return {"pushed": ok, "label": p.get("label")}
        if action in ("undo", "redo"):
            n = min(max(int(p.get("steps", 1)), 1), 50)
            done = 0
            for _ in range(n):
                try:
                    with _override(p.get("area_type", "VIEW_3D")):
                        (bpy.ops.ed.undo() if action == "undo" else bpy.ops.ed.redo())
                    done += 1
                except Exception as e:
                    if done == 0:
                        raise
                    return {"steps_done": done, "warning": str(e)}
            return {"steps_done": done, "action": action}
        raise ValueError("action 必须是 push / undo / redo")

    def cmd_select(self, p):
        names = p.get("names") or []
        mode = p.get("mode", "REPLACE")
        vl = bpy.context.view_layer
        objs = []
        for n in names:
            o = bpy.data.objects.get(n)
            if not o:
                raise ValueError(f"对象不存在: {n!r}")
            objs.append(o)
        if mode == "REPLACE":
            for o in bpy.context.scene.objects:
                try:
                    o.select_set(False)
                except Exception:
                    pass
        elif mode == "NONE":
            for o in objs:
                try:
                    o.select_set(False)
                except Exception:
                    pass
        for o in objs:
            if o.name not in vl.objects:
                raise ValueError(f"对象 {o.name} 不在当前视图层，无法选中")
            o.select_set(True if mode != "NONE" else False)
        act = p.get("active")
        target = bpy.data.objects.get(act) if act else (objs[-1] if objs else None)
        if target:
            vl.objects.active = target
        if p.get("mode_set"):
            try:
                bpy.ops.object.mode_set(mode=p["mode_set"])
            except Exception as e:
                return {"selected": [o.name for o in objs],
                        "active": target.name if target else None,
                        "mode_set_error": str(e)}
        return {"selected": [o.name for o in objs if o.select_get()],
                "active": vl.objects.active.name if vl.objects.active else None,
                "mode": bpy.context.mode}

    def cmd_npanel(self, p):
        """打开侧边栏并切到指定分类（tab）。

        两个坑：
        1) 从定时器里执行，bpy.context.area / space_data 都是 None，所以全部走
           area 对象本身，不用 context。
        2) 侧边栏从"收起"变"打开"的那一拍，N 面板还没布局过，region 的
           active_panel_category 只有一个 UNSUPPORTED 且属性是只读的，直接赋值
           会抛 "is read-only"。必须先 wm.redraw_timer 强制布局一次。
        """
        area_type = p.get("area_type", "VIEW_3D")
        win, scr, area, _ = _find_area(area_type, int(p.get("area_index", 0)))
        if not area:
            avail = [a.type for a in bpy.context.screen.areas] if bpy.context.screen else []
            raise ValueError(f"找不到 {area_type} 区域（当前可见: {avail}）")
        space = area.spaces.active
        # 侧边栏开关：默认打开；显式 show=False 时收起
        show = p.get("show", True)
        was_open = None
        if hasattr(space, "show_region_ui"):
            was_open = bool(space.show_region_ui)
            if show and not was_open:
                space.show_region_ui = True
            elif show is False and was_open:
                space.show_region_ui = False
        ui = _region_of(area, "UI")
        # 强制重绘一次：让 N 面板把分类建出来，否则下面那句赋值是只读的
        kw = {"window": win, "screen": scr, "area": area}
        if ui is not None:
            kw["region"] = ui
        with contextlib.suppress(Exception):
            with bpy.context.temp_override(**kw):
                bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        ui = ui or _region_of(area, "UI")
        if ui is None:
            raise ValueError(f"{area_type} 没有 UI（N 面板）区域，切不了分类")
        cats = _panel_categories(area_type)
        before = ui.active_panel_category
        want = p.get("category")
        if not want:
            return {"area_type": area_type, "opened": was_open,
                    "category": before, "categories": cats}
        # 精确匹配优先；失败再做大小写/空格容错，最终写回的是真实分类名
        hit = want if want in cats else None
        if hit is None:
            low = str(want).strip().lower()
            hit = next((c for c in cats if c.strip().lower() == low), None)
        if hit is None:
            raise ValueError(f"{area_type} 没有 {want!r} 这个分类；可用: {cats}")
        try:
            ui.active_panel_category = hit
        except AttributeError as e:
            raise ValueError(
                f"{area_type} 的 N 面板还没布局出来（{e}）。"
                f"先对该区域截一次图、或等一帧让界面重绘后再调用。") from e
        after = ui.active_panel_category
        if p.get("redraw", True):
            with contextlib.suppress(Exception):
                area.tag_redraw()
        out = {"area_type": area_type, "opened": was_open,
               "visible": bool(getattr(space, "show_region_ui", True)),
               "before": before, "category": after,
               "applied": after == hit, "categories": cats}
        if not out["applied"]:
            out["note"] = "Blender 没接受这个分类：该 tab 的 panel 可能没注册到当前编辑器"
        return out

    # ---------------- 材质

    def cmd_material(self, p):
        mode = p.get("mode", "build")
        if mode == "inspect":
            return self._mat_inspect(p)
        if mode == "list":
            return {"materials": [{"name": m.name, "users": m.users,
                                   "principled": _principled_summary(m)}
                                  for m in bpy.data.materials]}
        if mode == "assign":
            return self._mat_assign(p)
        return self._mat_build(p)

    def _mat_inspect(self, p):
        target = p.get("name")
        mat = bpy.data.materials.get(target) if target else None
        if mat is None and target:
            o = bpy.data.objects.get(target)
            if o and o.material_slots and o.material_slots[0].material:
                mat = o.material_slots[0].material
        if mat is None:
            raise ValueError(f"找不到材质: {target!r}")
        d = {"name": mat.name, "users": mat.users, "use_nodes": mat.use_nodes}
        if not (mat.use_nodes and mat.node_tree):
            return d
        nt = mat.node_tree
        d["nodes"] = [{"name": n.name, "type": n.type, "label": n.label,
                       "loc": [_r(v, 1) for v in n.location]}
                      for n in nt.nodes]
        d["links"] = [{"from": f"{l.from_node.name}.{l.from_socket.name}",
                       "to": f"{l.to_node.name}.{l.to_socket.name}"} for l in nt.links]
        tex = []
        for n in nt.nodes:
            if n.type == "TEX_IMAGE" and n.image:
                tex.append({"node": n.name, "image": n.image.name,
                            "filepath": n.image.filepath,
                            "colorspace": n.image.colorspace_settings.name,
                            "packed": bool(n.image.packed_file),
                            "size": list(n.image.size)})
        if tex:
            d["textures"] = tex
        d["principled"] = _principled_summary(mat)
        out = [n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"]
        if out:
            s = out[0].inputs.get("Surface")
            d["surface_linked"] = bool(s and s.is_linked)
        return d

    def _mat_assign(self, p):
        mat = bpy.data.materials.get(p.get("name"))
        if not mat:
            raise ValueError(f"材质不存在: {p.get('name')!r}")
        objs = [bpy.data.objects[n] for n in (p.get("objects") or []) if bpy.data.objects.get(n)]
        if not objs:
            o = bpy.context.view_layer.objects.active
            objs = [o] if o else []
        if not objs:
            raise ValueError("没有目标对象")
        for o in objs:
            if not hasattr(o.data, "materials"):
                continue
            if p.get("replace"):
                o.data.materials.clear()
            o.data.materials.append(mat)
        return {"assigned": [o.name for o in objs if hasattr(o.data, "materials")],
                "material": mat.name}

    def _mat_build(self, p):
        name = p.get("name") or "AI_Material"
        old = bpy.data.materials.get(name)
        if old and p.get("overwrite", True):
            bpy.data.materials.remove(old)
        mat = bpy.data.materials.new(name)
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        out = nt.nodes.new("ShaderNodeOutputMaterial")
        out.location = (600, 0)
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        bsdf.location = (200, 0)
        nt.links.new(bsdf.outputs[0], out.inputs["Surface"])

        set_map = [
            ("base_color", "Base Color", ("Base Color",)),
            ("metallic", "Metallic", None),
            ("roughness", "Roughness", None),
            ("ior", "IOR", None),
            ("alpha", "Alpha", None),
            ("emission_color", "Emission Color", ("Emission Color", "Emission")),
            ("emission_strength", "Emission Strength", ("Emission Strength",)),
            ("transmission", "Transmission Weight", ("Transmission Weight", "Transmission")),
            ("coat", "Coat Weight", ("Coat Weight", "Clearcoat")),
            ("coat_roughness", "Coat Roughness", ("Coat Roughness", "Clearcoat Roughness")),
            ("sheen", "Sheen Weight", ("Sheen Weight", "Sheen")),
            ("specular", "Specular IOR Level", ("Specular IOR Level", "Specular")),
            ("subsurface", "Subsurface Weight", ("Subsurface Weight", "Subsurface")),
        ]
        applied = {}
        for key, sock, alt in set_map:
            if key in p and p[key] is not None:
                if _set_input(bsdf, sock, p[key], alt):
                    applied[key] = p[key]

        # 贴图
        texmap = p.get("textures") or {}
        texcoord = mapping = None
        rows = {"base_color": 300, "normal": 150, "roughness": 0, "metallic": -150,
                "ao": -300, "arm": -450, "displacement": -600}
        used = []
        for key, path in texmap.items():
            if not path or not os.path.exists(path):
                continue
            if texcoord is None:
                texcoord = nt.nodes.new("ShaderNodeTexCoord")
                texcoord.location = (-1000, 0)
                mapping = nt.nodes.new("ShaderNodeMapping")
                mapping.location = (-820, 0)
                mapping.vector_type = "TEXTURE"
                nt.links.new(texcoord.outputs["UV"], mapping.inputs["Vector"])
            tn = nt.nodes.new("ShaderNodeTexImage")
            tn.location = (-600, rows.get(key, 0))
            try:
                tn.image = bpy.data.images.load(path, check_existing=True)
            except Exception as e:
                raise ValueError(f"贴图加载失败 {path}: {e}")
            data_map = key not in ("base_color", "emission_color", "color", "diffuse", "albedo")
            try:
                tn.image.colorspace_settings.name = "Non-Color" if data_map else "sRGB"
            except Exception:
                pass
            nt.links.new(mapping.outputs["Vector"], tn.inputs["Vector"])
            used.append(key)
            if key in ("base_color", "color", "diffuse", "albedo"):
                nt.links.new(tn.outputs["Color"], bsdf.inputs["Base Color"])
            elif key == "roughness":
                nt.links.new(tn.outputs["Color"], bsdf.inputs["Roughness"])
            elif key == "metallic":
                nt.links.new(tn.outputs["Color"], bsdf.inputs["Metallic"])
            elif key in ("normal", "nor"):
                nm = nt.nodes.new("ShaderNodeNormalMap")
                nm.location = (-350, rows.get(key, 0))
                nt.links.new(tn.outputs["Color"], nm.inputs["Color"])
                nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
            elif key in ("arm", "orm"):
                # ARM: R=AO G=Roughness B=Metallic。5.x 里 SeparateRGB 已移除
                sep = nt.nodes.new("ShaderNodeSeparateColor")
                sep.location = (-350, rows.get(key, 0))
                nt.links.new(tn.outputs["Color"], sep.inputs["Color"])
                o = [s for s in sep.outputs]
                if len(o) >= 3:
                    nt.links.new(o[1], bsdf.inputs["Roughness"])
                    nt.links.new(o[2], bsdf.inputs["Metallic"])
                # AO 用 Mix(Multiply) 压到 Base Color 上
                bc = bsdf.inputs["Base Color"]
                if not bc.is_linked and "base_color" in p:
                    mix = nt.nodes.new("ShaderNodeMix")
                    mix.data_type = "RGBA"
                    mix.blend_type = "MULTIPLY"
                    mix.location = (-100, 300)
                    mix.inputs[0].default_value = p.get("ao_strength", 0.8)
                    mix.inputs[6].default_value = (*p["base_color"], 1.0) if isinstance(p.get("base_color"), (list, tuple)) else bc.default_value
                    nt.links.new(o[0], mix.inputs[7])
                    nt.links.new(mix.outputs[2], bc)
            elif key in ("displacement", "disp", "height"):
                dsp = nt.nodes.new("ShaderNodeDisplacement")
                dsp.location = (200, -350)
                dsp.inputs["Scale"].default_value = p.get("displacement_scale", 0.05)
                nt.links.new(tn.outputs["Color"], dsp.inputs["Height"])
                nt.links.new(dsp.outputs["Displacement"], out.inputs["Displacement"])

        result = {"material": mat.name, "applied": applied, "textures": used,
                  "nodes": len(nt.nodes)}
        objs = [bpy.data.objects[n] for n in (p.get("objects") or []) if bpy.data.objects.get(n)]
        if not objs and p.get("object"):
            o = bpy.data.objects.get(p["object"])
            if o:
                objs = [o]
        if objs:
            for o in objs:
                if hasattr(o.data, "materials"):
                    if p.get("replace", True):
                        o.data.materials.clear()
                    o.data.materials.append(mat)
            result["assigned_to"] = [o.name for o in objs]
        return result

    # ---------------- 图像 / 渲染

    def _encode_file(self, path, max_size=None, fmt="PNG"):
        img = bpy.data.images.load(path, check_existing=False)
        try:
            w, h = img.size
            if max_size and max(w, h) > int(max_size):
                sc = int(max_size) / max(w, h)
                w, h = int(w * sc), int(h * sc)
                img.scale(w, h)
                img.file_format = "JPEG" if fmt.upper() in ("JPG", "JPEG") else "PNG"
                img.save()
            with open(path, "rb") as f:
                raw = f.read()
            if len(raw) > MAX_IMAGE_BYTES:
                raise ValueError(f"图像过大: {len(raw)/1048576:.1f}MB")
            return {"image": base64.b64encode(raw).decode("ascii"),
                    "format": "jpeg" if fmt.upper() in ("JPG", "JPEG") else "png",
                    "width": w, "height": h, "bytes": len(raw)}
        finally:
            try:
                bpy.data.images.remove(img)
            except Exception:
                pass

    def cmd_shot(self, p):
        area_type = p.get("area_type", "VIEW_3D")
        max_size = int(p.get("max_size", 1200))
        fmt = p.get("format", "PNG")
        win, scr, area, region = _find_area(area_type, int(p.get("area_index", 0)))
        if not area:
            return {"error": f"找不到 {area_type} 区域",
                    "available": [a.type for a in bpy.context.screen.areas] if bpy.context.screen else []}
        fd, path = tempfile.mkstemp(suffix=".png", prefix="blctl_")
        os.close(fd)
        try:
            kw = {"window": win, "screen": scr, "area": area}
            if region:
                kw["region"] = region
            with bpy.context.temp_override(**kw):
                bpy.ops.screen.screenshot_area(filepath=path)
            if not os.path.exists(path):
                raise RuntimeError("截图失败：文件未生成")
            return self._encode_file(path, max_size, fmt)
        finally:
            with contextlib.suppress(Exception):
                os.unlink(path)

    def _render_to_b64(self, p, preview=True):
        sc = bpy.context.scene
        r = sc.render
        snap = {"engine": r.engine, "pct": r.resolution_percentage,
                "x": r.resolution_x, "y": r.resolution_y,
                "fp": r.filepath, "fmt": r.image_settings.file_format,
                "camera": sc.camera.name if sc.camera else None}
        cyc = getattr(sc, "cycles", None)
        ee = getattr(sc, "eevee", None)
        snap["cyc_samples"] = getattr(cyc, "samples", None)
        snap["ee_taa"] = getattr(ee, "taa_render_samples", None)
        fd, path = tempfile.mkstemp(suffix=".png", prefix="blctl_render_")
        os.close(fd)
        try:
            if p.get("engine"):
                r.engine = p["engine"]
            if p.get("camera"):
                cam = bpy.data.objects.get(p["camera"])
                if cam and cam.type == "CAMERA":
                    sc.camera = cam
            r.resolution_percentage = int(p.get("percentage", 50 if preview else 100))
            if preview:
                r.resolution_x = int(p.get("resolution_x", 960))
                r.resolution_y = int(p.get("resolution_y", 540))
            if p.get("frame") is not None:
                sc.frame_set(int(p["frame"]))
            samples = int(p.get("samples", 16 if preview else 64))
            if cyc is not None and hasattr(cyc, "samples"):
                cyc.samples = samples
            if ee is not None and hasattr(ee, "taa_render_samples"):
                ee.taa_render_samples = samples
            r.image_settings.file_format = "PNG"
            r.filepath = path
            r.use_file_extension = True
            t0 = time.time()
            bpy.ops.render.render(write_still=True)
            elapsed = time.time() - t0
            real = r.filepath
            if not os.path.exists(real):
                cand = path + ".png" if not path.endswith(".png") else path
                real = cand if os.path.exists(cand) else None
            if not real or not os.path.exists(real):
                raise RuntimeError("渲染没有产出文件")
            out = self._encode_file(real, p.get("max_size", 1200), "PNG")
            out["elapsed_s"] = round(elapsed, 2)
            out["engine"] = snap["engine"]
            if p.get("filepath"):
                import shutil as _sh
                _sh.copyfile(real, p["filepath"])
                out["saved_to"] = p["filepath"]
            return out
        finally:
            r.engine = snap["engine"]
            r.resolution_percentage = snap["pct"]
            r.resolution_x, r.resolution_y = snap["x"], snap["y"]
            r.filepath = snap["fp"]
            r.image_settings.file_format = snap["fmt"]
            if cyc is not None and snap["cyc_samples"] is not None:
                cyc.samples = snap["cyc_samples"]
            if ee is not None and snap["ee_taa"] is not None:
                ee.taa_render_samples = snap["ee_taa"]
            with contextlib.suppress(Exception):
                os.unlink(path)

    def cmd_preview(self, p):
        _undo_push("before preview render") if p.get("undo") else None
        return self._render_to_b64(p, preview=True)

    def cmd_render(self, p):
        return self._render_to_b64(p, preview=False)

    # ---------------- 批处理 / 清理

    def cmd_rename(self, p):
        pattern = p.get("pattern")
        if not pattern:
            raise ValueError("pattern 不能为空")
        repl = p.get("replacement", "")
        scope = p.get("scope", "objects")
        dry = bool(p.get("dry_run", True))
        types = p.get("types")
        rx = re.compile(pattern)
        pools = {
            "objects": bpy.data.objects, "materials": bpy.data.materials,
            "images": bpy.data.images, "collections": bpy.data.collections,
            "actions": bpy.data.actions, "meshes": bpy.data.meshes,
            "textures": bpy.data.textures, "node_groups": bpy.data.node_groups,
        }
        names = [scope] if scope != "all" else list(pools)
        plan, done, skipped = [], [], []
        for sc_name in names:
            pool = pools.get(sc_name)
            if pool is None:
                skipped.append({"scope": sc_name, "reason": "未知集合"})
                continue
            for item in list(pool):
                if types and getattr(item, "type", None) not in types:
                    continue
                new = rx.sub(repl, item.name)
                if new == item.name:
                    continue
                plan.append({"scope": sc_name, "old": item.name, "new": new})
                if not dry:
                    old = item.name
                    item.name = new
                    done.append({"scope": sc_name, "old": old, "new": item.name})
        return {"dry_run": dry, "planned": len(plan), "plan": plan[:200],
                "renamed": done[:200]}

    def cmd_check(self, p):
        limit = min(int(p.get("limit", 200)), 2000)
        deep = bool(p.get("deep", True))
        sc = bpy.context.scene
        report = {"counts": {}, "issues": {}}

        def add(cat, obj, msg, **extra):
            d = {"object": obj, "message": msg}
            d.update(extra)
            report["issues"].setdefault(cat, []).append(d)

        meshes = [o for o in sc.objects if o.type == "MESH" and o.data][:limit]
        report["scanned"] = {"objects": len(sc.objects), "meshes": len(meshes),
                             "truncated": len([o for o in sc.objects if o.type == "MESH"]) > limit}
        if deep:
            for o in meshes:
                me = o.data
                try:
                    bm = bmesh.new()
                    bm.from_mesh(me)
                    nm = sum(1 for e in bm.edges if not e.is_manifold)
                    loose = sum(1 for v in bm.verts if not v.link_edges)
                    zero = sum(1 for f in bm.faces if f.calc_area() < 1e-12)
                    bm.free()
                    if nm:
                        add("non_manifold", o.name, f"{nm} 条非流形边")
                    if loose:
                        add("loose_geometry", o.name, f"{loose} 个孤立顶点")
                    if zero:
                        add("degenerate_faces", o.name, f"{zero} 个零面积面")
                except Exception as e:
                    add("mesh_error", o.name, str(e))
                if len(me.vertices) == 0:
                    add("empty_mesh", o.name, "网格没有任何顶点")

        for o in sc.objects:
            s = o.scale
            if abs(s.x * s.y * s.z) > 0 and (s.x < 0 or s.y < 0 or s.z < 0):
                add("negative_scale", o.name, f"scale={[_r(v,3) for v in s]}（法线可能反向）")
            if abs(s.x - 1) > 1e-3 or abs(s.y - 1) > 1e-3 or abs(s.z - 1) > 1e-3:
                add("unapplied_scale", o.name, f"scale={[_r(v,3) for v in s]}")
            if o.hide_render and o.type in ("MESH", "LIGHT", "CAMERA"):
                add("hidden_in_render", o.name, "不会出现在渲染结果里")
            for m in o.modifiers:
                if not m.show_viewport:
                    add("disabled_modifier", o.name, f"修改器 {m.name}({m.type}) 视图层被关闭")
            if not o.users_collection:
                add("orphan_object", o.name, "不属于任何 collection")
            if o.type == "MESH" and not o.material_slots:
                add("no_material", o.name, "没有材质槽")

        for img in bpy.data.images:
            if img.source == "FILE" and not img.packed_file:
                pth = bpy.path.abspath(img.filepath)
                if pth and not os.path.exists(pth):
                    add("missing_texture", None, f"图片 {img.name} 文件丢失",
                        path=pth, users=img.users)
        for mat in bpy.data.materials:
            if mat.users == 0:
                add("unused_data", None, f"材质 {mat.name} 无用户")
        for me in bpy.data.meshes:
            if me.users == 0:
                add("unused_data", None, f"网格 {me.name} 无用户")

        report["counts"] = {k: len(v) for k, v in report["issues"].items()}
        for k in report["issues"]:
            report["issues"][k] = report["issues"][k][:20]
        return report

    def cmd_batch(self, p):
        cmds = p.get("commands") or []
        if not isinstance(cmds, list) or not cmds:
            raise ValueError("commands 必须是非空数组")
        stop = bool(p.get("stop_on_error", False))
        if p.get("undo", True):
            _undo_push("ai batch")
        results = []
        for i, c in enumerate(cmds):
            cmd = c.get("cmd") or c.get("type")
            params = c.get("params") or {}
            t0 = time.time()
            try:
                data = self.dispatch(cmd, params)
                results.append({"index": i, "cmd": cmd, "ok": True, "data": data,
                                "ms": int((time.time() - t0) * 1000)})
            except Exception as e:
                results.append({"index": i, "cmd": cmd, "ok": False,
                                "error": self._exc(e),
                                "ms": int((time.time() - t0) * 1000)})
                if stop:
                    results.append({"stopped_at": i})
                    break
        return {"count": len(results), "results": results}


def _tri_count(me):
    try:
        me.calc_loop_triangles()
        return len(me.loop_triangles)
    except Exception:
        return None


def _mat_index_hist(me):
    h = {}
    for f in me.polygons:
        h[f.material_index] = h.get(f.material_index, 0) + 1
    return h


# ---------------------------------------------------------------- UI

def _prefs():
    """取插件偏好（端口与自启都存这里，不写进每个 .blend）。"""
    try:
        entry = bpy.context.preferences.addons.get(__name__)
        return entry.preferences if entry else None
    except Exception:
        return None


def start_bridge(port=None):
    """启动控制桥。端口优先级：参数 > 偏好设置 > 默认 9877。"""
    srv = getattr(bpy.types, "blenderctl_server", None)
    if srv and srv.running:
        return srv, f"已经在 127.0.0.1:{srv.port} 运行"
    if port is None:
        p = _prefs()
        port = getattr(p, "port", DEFAULT_PORT) if p else DEFAULT_PORT
    srv = Bridge(port=port)
    srv.start()  # 绑定失败会抛 RuntimeError（端口被别的实例占了）
    bpy.types.blenderctl_server = srv
    return srv, f"已在 127.0.0.1:{port} 监听"


class BLENDERCTL_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__

    port: bpy.props.IntProperty(
        name="端口",
        default=DEFAULT_PORT,
        min=1024,
        max=65535,
        description="控制桥监听端口。多开 Blender 时每个实例用不同端口（9877、9878…）",
    )
    autostart: bpy.props.BoolProperty(
        name="启动 Blender 时自启 MCP",
        default=True,
        description="Blender 启动后自动开始监听，不必每次手点「连接 AI」",
    )

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "port")
        col.prop(self, "autostart")
        col.separator()
        box = col.box()
        box.label(text="多开提示：每个 Blender 实例需要一个独立端口。", icon="INFO")
        box.label(text="端口被占用时会直接报错，不会静默串台。", icon="BLANK1")


def _autostart_timer():
    """启动后 1.5 秒自动开一次；只跑一次，不跟随文件切换。"""
    try:
        p = _prefs()
        if p is None or not p.autostart:
            return None
        srv = getattr(bpy.types, "blenderctl_server", None)
        if srv and srv.running:
            return None
        _, msg = start_bridge(getattr(p, "port", DEFAULT_PORT))
        print(f"[blender_ctl] 自启成功：{msg}")
    except Exception as e:
        print(f"[blender_ctl] 自启失败（不影响手动启动）：{e}")
    return None


class BLENDERCTL_OT_Start(bpy.types.Operator):
    bl_idname = "blenderctl.start"
    bl_label = "连接 AI"
    bl_description = "启动控制桥（供 AI agent 连接）"

    def execute(self, context):
        try:
            _, msg = start_bridge()
        except Exception as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class BLENDERCTL_OT_Stop(bpy.types.Operator):
    bl_idname = "blenderctl.stop"
    bl_label = "断开"
    bl_description = "停止控制桥"

    def execute(self, context):
        srv = getattr(bpy.types, "blenderctl_server", None)
        if srv:
            srv.stop()
            bpy.types.blenderctl_server = None
        return {"FINISHED"}


class BLENDERCTL_PT_Panel(bpy.types.Panel):
    bl_label = "BlenderCtl"
    bl_idname = "BLENDERCTL_PT_Panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "BlenderCtl"

    def draw(self, context):
        layout = self.layout
        p = _prefs()
        box = layout.box()
        row = box.row(align=True)
        if p:
            row.prop(p, "port", text="端口")
            box.prop(p, "autostart", text="启动 Blender 时自启 MCP")
        else:
            row.label(text=f"端口 {DEFAULT_PORT}")
        srv = getattr(bpy.types, "blenderctl_server", None)
        running = bool(srv and srv.running)
        box.separator()
        if not running:
            box.operator("blenderctl.start", text="连接 AI", icon="PLAY")
        else:
            box.operator("blenderctl.stop", text="断开", icon="PAUSE")
            col = box.column(align=True)
            col.label(text=f"127.0.0.1:{srv.port}", icon="LINKED")
            col.label(text=f"协议 v{PROTOCOL} · 客户端 {srv.clients}")
            col.label(text=f"已服务 {srv.stats['served']} 次 · 错误 {srv.stats['errors']}")


classes = (BLENDERCTL_AddonPreferences, BLENDERCTL_OT_Start,
           BLENDERCTL_OT_Stop, BLENDERCTL_PT_Panel)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.app.timers.register(_autostart_timer, first_interval=1.5)
    print("[blender_ctl] registered")


def unregister():
    try:
        if bpy.app.timers.is_registered(_autostart_timer):
            bpy.app.timers.unregister(_autostart_timer)
    except Exception:
        pass
    srv = getattr(bpy.types, "blenderctl_server", None)
    if srv:
        srv.stop()
        bpy.types.blenderctl_server = None
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
    print("[blender_ctl] unregistered")


if __name__ == "__main__":
    register()
