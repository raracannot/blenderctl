"""验证 MCP 协议层：直接以 stdio JSON-RPC 与 server 对话。

用法（在仓库根目录）：
    .venv\\Scripts\\python.exe tools\\test_mcp.py                # 不指定实例
    .venv\\Scripts\\python.exe tools\\test_mcp.py --port 9878    # 指定实例

只在"有 Blender 在监听"时后两步才有结果；前两步（initialize / tools/list）不需要 Blender。
"""
import argparse
import json
import os
import pathlib
import queue
import subprocess
import sys
import threading
import time

# Windows 控制台默认 GBK，中文提示会显示成乱码；只影响这个自测脚本的显示。
if os.name == "nt":
    os.system("chcp 65001 >nul 2>&1")

ROOT = pathlib.Path(__file__).resolve().parent.parent
EXE = sys.executable
SRV = str(ROOT / "server.py")

ap = argparse.ArgumentParser()
ap.add_argument("--port", default="", help="目标实例端口（留空则用服务端默认选择逻辑）")
args = ap.parse_args()

proc = subprocess.Popen(
    [EXE, SRV], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1)
lines = queue.Queue()


def reader():
    for ln in proc.stdout:
        ln = ln.strip()
        if ln:
            lines.put(ln)


threading.Thread(target=reader, daemon=True).start()


def send(obj):
    proc.stdin.write(json.dumps(obj) + "\n")
    proc.stdin.flush()


def wait_id(req_id, timeout=45):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            raw = lines.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            msg = json.loads(raw)
        except Exception:
            continue
        if msg.get("id") == req_id:
            return msg
    return None


def rpc(req_id, method, params=None):
    req = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        req["params"] = params
    send(req)
    return wait_id(req_id)


def show(res, limit=600):
    if res and "result" in res:
        r = res["result"]
        txt = r["content"][0]["text"] if r.get("content") else ""
        flag = "[isError] " if r.get("isError") else ""
        print("\n" + flag + txt[:limit])
    else:
        print(res)


send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2024-11-05", "capabilities": {},
    "clientInfo": {"name": "probe", "version": "0"}}})
init = wait_id(1)
print("initialize:", "OK" if init and "result" in init else init)
send({"jsonrpc": "2.0", "method": "notifications/initialized"})

res = rpc(2, "tools/list")
tools = (res or {}).get("result", {}).get("tools", [])
print(f"\ntools/list: {len(tools)} 个工具")
for t in tools:
    params = list((t.get("inputSchema") or {}).get("properties", {}).keys())
    print(f"  · {t['name']:<14} {params}")

target = {"target": args.port} if args.port else {}

print("\ntools/call targets:", end=" ")
show(rpc(3, "tools/call", {"name": "targets", "arguments": dict(target)}), 800)

print("\ntools/call run:", end=" ")
show(rpc(4, "tools/call", {"name": "run", "arguments": dict(
    target, code="result = {'ok': 1, 'objs': [o.name for o in D.objects]}", undo=False)}))

if not args.port:
    print("\ntools/call ctx（无 --port 时的目标选择行为）:", end=" ")
    show(rpc(5, "tools/call", {"name": "ctx", "arguments": {}}), 500)

proc.terminate()
err = proc.stderr.read()
if err.strip():
    print("\n--- server stderr ---")
    print(err[:1500])
