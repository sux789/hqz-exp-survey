# STATE — 状态快照

- **版本**：v1.9.1 ｜ **更新**：2026-12-16
- **能跑**：`python3 main.py`；免登录 `EXP_LOCAL_USER=姓名`。离线 APK 前端由 `tools/build_www.py` 生成 `www/`。
- **账号**：只读 forest-data 门户（`is_admin=1` 管理员）；离线 14 天内用缓存身份（不存密码、不写 session）。
- **离线（v1.9）**：`Repo`（IndexedDB `expsurvey-offline`: projects/subs/outbox/meta）本地优先；Outbox 单飞回放；mutationId 幂等（`client_mutations`）；`X-Base-Revision` 409 由人二选一不静默覆盖；在线开项目自动下 `/api/projects/<id>/snapshot`，「下载离线数据」可批量预取；不强制。浏览器另有 Service Worker 外壳（doc/034）。
- **操作日志**：`audit.py` + `audit_log`，actor 只认登录态；记在线/离线回放（`client_at`/`device_id`/`mutation_id`）；后台可查（仅管理员）。
- **样地/照片/轨迹/导出**：C19–C28 口径不变；拍照只存相册；GPX 前端生成、底图降级；导出离线锁定；轨迹默认关。
- **已验证**：Python 91 + node 34/20/30/18/16；七门见 `doc/health/last_gates.json`。
- **部署**：`bash deploy.sh`（自动迁移 + C34 校验，含 `/sw.js` 200）；APK：`build_www.py` → `npx cap sync android` → Actions tag。
- **待真机验证（P0）**：见 doc/032 §7（离线内置页 / `from_app=1` 回跳 / Cookie 桥 / 原生相机）。
- **下一步**：1. 蒲公英换 v1.9.x 签名包 2. 真机探针 3. 现场飞行模式全流程 4. 导出改后台。
- **最近文档**：`doc/034-v1.9.1_浏览器离线外壳与安装包分发收口.md` ｜ **活跃约束**：C01–C35

## 资产活跃度

| 资产 | 作用 |
|---|---|
| workbook.py / param_parser.py / auth.py / calculations.py / export_xlsx.py | 解析、参数、计算、导出 |
| app.py + audit.py + static/* | API 与日志、界面与离线（Repo / 外壳） |
| tools/ + tests/ + tpl/ + android/ + deploy.sh | 构建、测试、打包与部署 |
