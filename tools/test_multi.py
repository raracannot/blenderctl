"""多实例能力验证：发现 / 歧义拒绝 / 目标路由 / 跨实例 batch。

前提：至少两个 Blender 实例在监听（如 9877 + 9878）。
用法（在仓库根目录）：.venv\\Scripts\\python.exe tools\\test_multi.py
"""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import server as S


def show(title, value):
    print(f"\n=== {title} ===")
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str)[:1200])


insts = S.scan(force=True)
show("1) 发现到的实例", [
    {"port": i.port, "pid": i.pid, "file": i.file or "(未保存)"} for i in insts])

if len(insts) < 2:
    print("\n不足两个实例，多实例测试无法进行。")
    sys.exit(1)

print("\n=== 2) 未指定 target 时应当拒绝，而不是乱猜 ===")
try:
    S.resolve(None)
    print("!! 失败：居然挑了一个")
except S.AmbiguousTarget as e:
    print(f"✓ 正确拒绝: {str(e)[:400]}")
except Exception as e:
    print(f"?? 意外异常 {type(e).__name__}: {e}")

print("\n=== 3) 按端口精确路由 ===")
for i in insts[:2]:
    inst = S.resolve(str(i.port))
    h = inst.call("hello", timeout=20)
    print(f"✓ 端口 {i.port} -> pid {h['pid']}  version {h['blender']}  file {h['file'] or '(未保存)'}")

print("\n=== 4) 一次 batch 同时操作两个实例 ===")
a, b = insts[0], insts[1]
cmds = [
    {"cmd": "run", "params": {"code": "result = {'where': 'A', 'pid': __import__('os').getpid(),"
                                     " 'objects': len(bpy.data.objects)}", "undo": False},
     "target": str(a.port)},
    {"cmd": "run", "params": {"code": "result = {'where': 'B', 'pid': __import__('os').getpid(),"
                                     " 'objects': len(bpy.data.objects)}", "undo": False},
     "target": str(b.port)},
]
ra = a.call("batch", {"commands": [c for c in cmds if c.get("target") == str(a.port)]})
rb = b.call("batch", {"commands": [c for c in cmds if c.get("target") == str(b.port)]})
for tag, r in (("A", ra), ("B", rb)):
    d = r["results"][0]
    print(f"{tag} 端口结果: ok={d['ok']} value={d.get('data', {}).get('value')}")

print("\n=== 5) 通过 server 的 batch 聚合（一次往返覆盖两台）===")
groups = {}
for c in cmds:
    groups.setdefault(c["target"], []).append(c)
for port, items in groups.items():
    inst = S.resolve(port)
    r = inst.call("batch", {"commands": [{"cmd": i["cmd"], "params": i["params"]} for i in items]})
    print(f"端口 {port} (pid {inst.pid}) -> {r['results'][0]['data']['value']}")
print("\n多实例验证完成。")
