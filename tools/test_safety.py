"""验证两件安全网：自动 undo 打点、idem_key 幂等（防重复执行）。

注意：会往场景里加一个立方体再撤销，请在空白场景/测试文件上跑。
用法（在仓库根目录）：.venv\\Scripts\\python.exe tools\\test_safety.py --port 9877
"""
import argparse
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import server as S

ap = argparse.ArgumentParser()
ap.add_argument("--port", default="9877", help="目标实例端口（默认 9877）")
args = ap.parse_args()

inst = S.resolve(args.port)


def n():
    return inst.call("run", {"code": "result = len(bpy.data.objects)", "undo": False})["value"]


print("起始对象数:", n())

r = inst.call("run", {
    "code": "bpy.ops.mesh.primitive_cube_add(size=2, location=(0,0,3))\nresult = 'cube added'",
    "undo": True, "idem_key": "safety-test-cube-1"})
print(f"加立方体: ok={r['ok']} undo_pushed={r.get('undo_pushed')} value={r.get('value')}")
after = n()
print("加入后对象数:", after)

r2 = inst.call("run", {
    "code": "bpy.ops.mesh.primitive_cube_add(size=2, location=(0,0,3))\nresult = 'cube added'",
    "undo": True, "idem_key": "safety-test-cube-1"})
print(f"同 idem_key 重放: replay={r2.get('replay')} 是否又执行了={not r2.get('replay')}")
after2 = n()
print("重放后对象数:", after2, "→", "✓ 没有重复添加" if after2 == after else "✗ 重复添加了！")

r3 = inst.call("undo", {"action": "undo", "steps": 1})
print("撤销一步:", r3)
final = n()
print("撤销后对象数:", final, "→", "✓ 回到原状" if final < after2 else "? 请人工确认")

print(json.dumps({"added": after, "after_replay": after2, "after_undo": final},
                 ensure_ascii=False))
