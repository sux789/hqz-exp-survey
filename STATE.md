# STATE — 状态快照

- **版本**：v1.9.2 ｜ **更新**：2026-12-16
- **能跑**：`python3 main.py`；免登录 `EXP_LOCAL_USER=姓名`。离线 APK 前端由 `tools/build_www.py` 生成 `www/`。
- **账号**：只读 forest-data 门户（`is_admin=1` 管理员）；离线 14 天内用缓存身份（不存密码、不写 session）。
- **离线（v1.9）**：`Repo`（IDB `expsurvey-offline`）本地优先；Outbox 单飞回放；mutationId 幂等；`X-Base-Revision` 409 由人二选一不静默覆盖；在线开项目自动下 `/api/projects/<id>/snapshot`，「下载离线数据」可批量预取。浏览器另有 Service Worker 外壳（doc/034）；id 进仓库层统一成数字、路由接受负数临时样地号（doc/035）。
- **操作日志**：`audit.py` + `audit_log`，actor 只认登录态；记在线/离线回放；后台可查（仅管理员）。
- **样地/照片/轨迹/导出**：拍照只存相册；GPX 前端生成、底图降级；导出离线锁定；轨迹默认关。
- **已验证**：Python 91 + node 34/24/30/20/16；七门见 `doc/health/last_gates.json`。
- **部署**：`bash deploy.sh`（自动迁移 + C34 校验）；APK：`build_www.py` → `npx cap sync android` → Actions tag。
- **待真机验证（P0）**：见 doc/032 §7（离线内置页 / `from_app=1` 回跳 / Cookie 桥 / 原生相机）。
- **下一步**：1. 蒲公英换 v1.9.2 签名包 2. 真机探针 3. 现场飞行模式全流程 4. 导出改后台。
- **最近文档**：`doc/035-v1.9.2_离线进入小班与新增样地.md` ｜ **活跃约束**：C01–C36

## 资产活跃度

workbook/param_parser/auth/calculations/export_xlsx = 解析与计算导出；app.py + audit.py + static/* = API、日志、界面与离线；tools/tests/tpl/android/deploy.sh = 构建测试打包部署。
