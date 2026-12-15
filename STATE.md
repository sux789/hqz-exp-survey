# STATE — 状态快照

- **版本**：v1.9.0 ｜ **更新**：2026-12-16
- **能跑**：`python3 main.py`；免登录 `EXP_LOCAL_USER=姓名`。离线 APK 前端由 `tools/build_www.py` 生成 `www/`。
- **账号**：只读 forest-data 门户（`is_admin=1` 管理员）；离线 14 天内用缓存身份（不存密码、不写 session）。
- **离线（v1.9）**：`Repo`（IndexedDB `expsurvey-offline`: projects/subs/outbox/meta）本地优先；Outbox 单飞回放；mutationId 幂等（`client_mutations`）；`X-Base-Revision` 409 由人二选一不静默覆盖；在线开项目自动下 `/api/projects/<id>/snapshot`，「下载离线数据」可批量预取；不强制。
- **操作日志**：`audit.py` + `audit_log`，actor 只认登录态；记在线/离线回放（`client_at`/`device_id`/`mutation_id`）；后台可查（仅管理员）。
- **样地/照片/轨迹/导出**：C19–C28 口径不变；拍照只存相册；GPX 前端生成、底图降级；导出离线锁定；轨迹默认关。
- **已验证**：Python 90 + node 34/20/30/18；七门全 PASS（`doc/health/last_gates.json`）。
- **部署**：`bash deploy.sh`（自动迁移 + C34 校验）；APK：`build_www.py` → `npx cap sync android` → Actions tag。
- **待真机验证（P0）**：见 doc/032 §7（离线内置页 / `from_app=1` 回跳 / Cookie 桥 / 原生相机）。
- **下一步**：1. 真机探针+APK 验证 2. 现场飞行模式全流程 3. 导出改后台。
- **最近文档**：`doc/033-v1.9.0_离线健壮性加固与上线前校验.md` ｜ **活跃约束**：C01–C34

## 资产活跃度

| 资产 | 版本 | 作用 |
|---|---|---|
| workbook.py / param_parser.py / auth.py | v1.3 / v1.11 / v1.2 | 工作簿解析、参数校验；只读门户登录态 |
| app.py + audit.py | v1.10 | API/鉴权/样地/槽位/幂等/409/snapshot/日志 |
| static/repo.js + offline_store.js + offline_core.js | v1.1 | IndexedDB 仓库、Outbox 同步、离线校验/GPX |
| static/app.js + style.css + admin.* | v1.11 / v1.4 | 界面/离线状态/导出闸门/登录页下载提示；后台 |
| export_xlsx.py / calculations.py / photo_* + AppPermissionsPlugin | v1.7 / v1.8 / v1.7+v1.5 | 导出与汇总；命名/水印/EXIF/原生相机 |
| tools/build_www.py + tests/* + 参数模板 | v1.0 / v1.8 | 离线前端构建；Python 90 + node 34/20/30/18 |
