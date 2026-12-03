# CHANGELOG

## 1.1.0 (2026-12-03)

打包版。相对仓库里的 1.0.0，代码取的是本地较新的工作副本：

- **新增 `npanel` 工具**：把 3D 视图侧边栏切到指定 tab（`Item` / `Tool` / `View` /
  `Animation` 或插件自己注册的分类），需要时顺手打开侧边栏；不传 `category` 只查询。
  工具总数 17 → 18。
- `server.py`：新增 `npanel()` 工具入口。
- `addon/blender_ctl/__init__.py`：新增 `cmd_npanel` 与 `_panel_categories` /
  `_region_of` 辅助（含"侧边栏刚展开时 category 只读"的强制重绘处理）。
- 新增 `requirements.txt`（钉 `mcp==1.27.2`）、`INSTALL.md`、`examples/`。
- `tools/test_*.py` 去掉硬编码路径，改为相对定位 + `--port` 参数。

## 1.0.0

首个版本：

- MCP server（stdio）+ Blender 插件（NDJSON over TCP，端口独占）。
- 17 个工具、多实例路由、`idem_key` 幂等、自动 undo、出错带行号。
- 结构化返回、截图/渲染回图、场景体检、批量命令。
- 零遥测。
