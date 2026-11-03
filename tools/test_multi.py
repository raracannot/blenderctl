"""多实例能力验证：发现 / 歧义拒绝 / 目标路由 / 跨实例 batch。

前置：至少两台 Blender 在监听（默认探测 9877-9886，可用 BLENDERCTL_PORTS 覆盖）。
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server as S  # noqa: E402


def show(title, value):
    print(f"\n=== {title} ===")
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str)[:1200])


insts = S.scan(force=True)
show("1) 发现到的实例", [
    {"port": i.port, "pid": i.pid, "file": i.file or "(未保存)"} for i in insts])

if len(insts) < 2:
    print("\n不足两个实例，多实例测试无法进行（先把第二个 Blender 接到另一个端口）。")
    sys.exit(1)

print("\n=== 2) 未指定 target 时应当拒绝，而不是乱猜 ===")
S._current = None
try:
    S.resolve(None)
    print("!! 失败：居然挑了一个")
except S.AmbiguousTarget as e:
    print(f"✓ 正确拒绝: {str(e)[:400]}")
except Exception as e:  # noqa: BLE001
    print(f"?? 意外异常 {type(e).__name__}: {e}")

print("\n=== 3) 按端口精确路由 ===")
for i in insts[:2]:
    inst = S.resolve(str(i.port))
    h = inst.call("hello", timeout=20)
    print(f"✓ 端口 {i.port} -> pid {h['pid']}  blender {h['blender']}  file {h['file'] or '(未保存)'}")

print("\n=== 4) 跨实例 batch（每项各自 target）===")
a, b = insts[0], insts[1]
for inst in (a, b):
    r = inst.call("batch", {"commands": [{
        "cmd": "run",
        "params": {"code": "result = {'pid': __import__('os').getpid(),"
                           " 'objects': len(bpy.data.objects)}", "undo": False}}]})
    val = r["results"][0]["data"]["value"]
    print(f"端口 {inst.port} -> {val}")

print("\n多实例验证完成。")
