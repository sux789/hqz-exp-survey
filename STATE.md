# STATE — 状态快照

- **版本**：v1.8.3 ｜ **更新**：2026-12-11
- **能跑**：`python3 main.py`；免登录 `EXP_LOCAL_USER=姓名`（等同管理员）。
- **账号**：只读 forest-data 门户（`is_admin=1` 即管理员），不自建账号，停用即失效。
- **样地**：一个小班可多块（`plots` 唯一键 `subcompartment_id+plot_no`，上传自带「样地 1」）；chip 切换/新增/改号/删除（至少一块）。
- **拍照**：**只存相册、不上传**（C20）。原生相机 → 压缩 + 水印（可逐项关）→ `Pictures/{目录}/{文件名}.jpg`，相机被顶掉自动补存；细节 doc/010。
- **轨迹**：默认关闭（「功能」默认只有「拍照」），需要就加「轨迹」；不开轨迹时「轨迹采样间隔」不生效、不校验。
- **导出**：一个 xlsx、每块样地一张 sheet（`小班号-样地号`，自然序）；照片恒 0。
- **树种**：槽位从「调查树种」下拉选、可空，首次固化时按已填树种数扩列（C21/C23）；无公式树种走「树种公式代用」（doc/021）。
- **已验证**：Python 64 + node 26 + EXIF 20；七门 PASS。
- **权限**：上传/覆盖只在 `/admin/`（admin+本人或管理员+项目名确认）。
- **缓存**：静态资源带 `?v=ASSET_VERSION`（v1.8.3，本轮改 css/js/模板）。
- **部署**：`bash deploy.sh`（预检→**备份+校验**→同步→appspec→HUP）；APK 由 Actions 出（`top.bibook.expsurvey`）。
- **已知限制**：浏览器轨迹需页面常开；WebView 下载未实测；APK<v1.2 无补存。
- **下一步**：1. APK 真机验相册/补存 2. 现场全流程 3. 大项目导出改后台。
- **最近文档**：doc/022-v1.8.3_调查页去掉树种chip条.md｜ **活跃约束**：C01–C24

## 资产活跃度

| 资产 | 版本 | 作用 | 处置 |
|---|---|---|---|
| workbook.py | v1.2 | 解析基础表/样地表、参数与固定树种 | 保留 |
| param_parser.py | v1.8 | 参数校验与默认值（含模板、树种与代用） | 保留 |
| auth.py | v1.2 | 只读 forest-data 登录态、管理员判定 | 保留 |
| app.py | v1.7 | API、鉴权、样地、槽位与口径 | 保留 |
| static/app.js | v1.7 | 界面、样地切换、拍照→相册、固定树种列、统计区分摊凑十 | 保留 |
| export_xlsx.py | v1.5 | 全量导出：每样地一 sheet、自然序、五项指标 | 保留 |
| photo_exif.js + piexif.js + photo_tpl.js | v1.5 | EXIF 读回写；命名/目录/水印纯逻辑 | 保留 |
| AppPermissionsPlugin.java | v1.5 | 原生相机+相册写入（需 v1.1 APK） | 保留 |
| admin.html / admin.js | v1.2 | 管理员上传/覆盖（用户管理在门户） | 保留 |
| calculations.py | v1.4 | 材积、汇总、分摊凑十、槽位、轨迹与投影 | 保留 |
| tests/*（app/exif/photo_tpl） | v1.5 | 工作簿/API/样地/导出/EXIF/命名回归 | 保留 |
| data/程序参数模板.xlsx | v1.6 | 12 个 key 参数模板（含代用） | 保留 |
| tools/ui_smoke.mjs | v1.0 | 旧版浏览器全流程（已变） | 待更新 |
| tools/run.sh | v1.0 | 七门体检与结构化结果 | 保留 |
