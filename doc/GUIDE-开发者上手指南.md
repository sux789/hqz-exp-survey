# 开发者上手指南（人读版）

> 面向接手本项目的开发者。AI 代理看 `AGENTS.md` 起步，用户看 `README.md`，**你先看这一篇**。
> 读完应能：本地跑起来 → 说清一个请求从哪到哪 → 改完按规矩验证 → 独立发布网页与 APK。
> 本文不进 `NNN-` 迭代序列，改它不影响索引门；数字口径以源码与 `CONSTRAINTS.md` 为准。

---

## 1. 一句话定位与三处入口

Excel 驱动的中幼林样地调查系统：管理员上传调查设计总表，调查员手机端按小班/样地录数据、算材积、拍照存相册、记轨迹，再导出 xlsx。

| 入口 | 地址 / 方式 | 说明 |
|---|---|---|
| 线上网页 | `https://forest.bibook.top/exp-survey/` | gateway 挂载，匿名访问 302 到森林门户登录 |
| 本地网页 | `/usr/bin/python3 main.py` → `127.0.0.1:5000` | 设 `EXP_LOCAL_USER=张三` 可免登录（等同管理员） |
| Android App | `top.bibook.expsurvey`「抚育调查」 | Capacitor 远程 URL 壳，指向线上网页；**网页更新无需重装**，只有原生相机插件改了才需重出包 |

技术栈：后端 Flask + SQLite（标准库 `sqlite3`）+ openpyxl；前端原生 JS + Leaflet（轨迹）；App 壳 Capacitor 6 + 原生 Java 插件；CI 为 GitHub Actions；网关为同族 `gateway` 的 appspec 挂载模型。

---

## 2. 代码地图（请求从哪到哪）

一次典型调查的数据流：

```
管理员传 xlsx
  → POST /admin/api/projects → B8 解析程序参数 + B1 解析基础表/样地表
  → 写入 projects / subcompartments（每小班自动建「样地 1」）
调查员打开 App
  → GET /api/projects/<id> → B7 校验门户登录态 → 返回小班列表
  → GET /api/subcompartments/<id> → 详情 + 树种列（B1 survey_species）+ 样地列表
  → PUT .../plots/<pid>/survey → 存调查 JSON → B2 算材积汇总返回
  → 拍照：AppPermissions.takePhoto → 压缩+水印(B12) → savePhoto 存相册（不上传）
  → PUT .../plots/<pid>/track → 存 WGS-84 轨迹
导出
  → GET /api/projects/<id>/export.xlsx → B11 组装 xlsx（每小班每样地一张 sheet）
```

| 文件 | 行量级 | 职责（改这里之前先想清楚） |
|---|---|---|
| `app.py` | 1044 | 全部路由 + SQLite 持久化 + 上传/导出/样地接口。核心是 `create_app(prefix)` 里的 `bp` 蓝图，路由都挂在 `/exp-survey` 前缀下 |
| `auth.py` | 203 | 只读 forest-data 的 session 与 `forest_web.db.users` 判登录/管理员，**本应用不自建账号** |
| `workbook.py` | 303 | `parse_workbook` 解析基础表与样地表；`survey_species` 决定调查页树种列；坏数据抛 `WorkbookError`（带行号） |
| `param_parser.py` | 351 | 程序参数 11 个 key 的解析/校验；`parse_program_params`、`default_params`、`public_params` |
| `calculations.py` | 76 | 材积/汇总/轨迹距离；`unit_volume`、`calculate_summary`、`haversine_distance`。导出与接口共用这套口径 |
| `export_xlsx.py` | 222 | `build_project_workbook` 生成全量导出；`natural()` 自然序、`_sheet_name` 生成 `小班-样地` sheet 名 |
| `main.py` | — | 启动入口：无参起 Flask，带 `--data/--out` 批量校验工作簿 |
| `static/app.js` | 1282 | 前端全部交互：项目列表、样地 chip 切换、调查网格、拍照压缩/水印/EXIF、轨迹 |
| `static/photo_tpl.js` | — | 相册目录/文件名/水印行的模板渲染（浏览器与 node 通用，可单测） |
| `static/photo_exif.js` + `vendor/piexif.js` | — | 读/回写 EXIF（时间、GPS、方向、尺寸、MakerNote 处理） |
| `templates/index.html` + `static/style.css` | — | 页面骨架与移动优先样式 |
| `templates/admin.html` + `static/admin.js` | — | `/admin/` 上传与覆盖后台 |
| `android/.../AppPermissionsPlugin.java` | ~320 | 原生相机 `takePhoto` / 读片 `readPhoto` / 存相册 `savePhoto` / 相机返回补存 `getLastPhoto` |
| `deploy/`、`deploy.sh`、`.github/workflows/` | — | 网关部署 + APK 构建发布 |

积木编号（B1–B13）与文件对应关系见 `BLOCKS.md`；AI 改动前会先报编号，人读时把它当"模块索引"即可。

---

## 3. 数据模型（5 张表）

本地库 `instance/survey.sqlite3`（**不入库、不部署覆盖**）。线上同结构。

```
projects ──< subcompartments ──< plots ──< photos
                                  │
                          (调查/轨迹存 plots 的 JSON 列)
users  —— 独立表（历史遗留，本应用实际只读 forest-data 的 users）
```

| 表 | 关键列 | 要点 |
|---|---|---|
| `projects` | `id`(项目名) `filename` `stored_path` `schema_json` `params_json` `uploader` `is_active` | 项目名严格保留原文件名；覆盖按小班号对齐、不改 id；`params_json` 存程序参数 |
| `subcompartments` | `id` `project_id` `source_row` `data_json` `fields_json` `species_json` | 基础数据一行一个小班；`species_json` 原组成，`survey_json`/`track_json` 已被 plots 取代（兼容旧行） |
| `plots` | `id` `subcompartment_id` `plot_no` `survey_json` `track_json` | **一个小班可多块样地**，`UNIQUE(subcompartment_id, plot_no)`；调查/轨迹/照片都挂这里 |
| `photos` | `id` `subcompartment_id` `plot_id` `filename` `original_size` `compressed_size` | v1.5 起新拍照片只存手机相册、不写这张表；表里只剩旧版上传的历史数据（导出照片数恒 0） |
| `users` | `username` `password_hash` `role` `is_owner` | 历史表，当前登录判定走 forest-data，忽略它 |

迁移：表结构变更放 `app.py` 内的幂等 `ensure_*` 逻辑（如 `ensure_plots` 给无样地的小班补建、回填 `photos.plot_id`），启动即执行，不要手写 SQL 改线上库。

---

## 4. 硬约束速查（完整 21 条见 CONSTRAINTS.md）

开发时最容易踩的几条：

| 编号 | 一句话 |
|---|---|
| C14 | 上传/覆盖只在 `/admin/`，全部 `@admin_required`；覆盖必须服务端校验上传人或管理员 + 项目名确认 |
| C15 | 程序参数 sheet 是配置不是数据；第一个 sheet 永远是基础数据，参数表排第一位要报错 |
| C16 | 登录态只读 forest-data：`SECRET_KEY` 取自其 `.secret_key`，`SESSION_COOKIE_PATH="/"`，禁设 `APPLICATION_ROOT` |
| C17 | 轨迹默认关（「功能」默认只有拍照）；是否可用只由「功能」一个开关决定，别加第二个布尔键 |
| C19 | 一个小班多块样地，调查/轨迹/照片挂 plots，导出每样地一张 sheet |
| C20 | 照片只存相册、只许现拍，不上传；模板占位符只认五个，写错带行号报错 |
| C21 | 「调查树种」只管显示不改数据：留空按组成拆分，非空三处口径（列/校验/导出）统一走 `survey_species` |

铁律：**口径变了，模板 / 代码 / 测试断言三处同步**，缺一必返工。

---

## 5. API 速查

路由均在 `/exp-survey` 前缀下。登录态从 forest-data session 读，未登录的接口按 `@login_required` 拦截。

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/` / `/admin/` | 调查页 / 管理页 |
| GET | `/api/me` · POST `/api/login`、`/api/logout` | 登录态（登录实际在 forest-data，这里只读） |
| GET/POST | `/api/projects` | 项目列表 / （App 端上传已下线，403） |
| GET | `/api/projects/<id>` | 项目详情（小班 + 样地列表） |
| GET | `/api/projects/<id>/export.xlsx` | 全量导出 |
| GET | `/api/subcompartments/<id>` | 小班详情（树种列、样地、当前样地数据） |
| POST/PATCH/DELETE | `.../plots`、`.../plots/<pid>` | 新增 / 改号 / 删除样地（至少留一块） |
| PUT | `.../plots/<pid>/survey` | 存调查数据（自动算材积） |
| POST | `.../plots/<pid>/photos` | 旧版上传接口，只为未升级 APK 保留（v1.5 起新包不用） |
| PUT / GET | `.../plots/<pid>/track`、`.../track.gpx` | 存轨迹 / 导出 GPX |
| PUT/POST/GET | 不带 plots 段的 `/survey`、`/photos`、`/track`、`/track.gpx` | 旧接口，落到第一块样地（兼容 v1.3 缓存页面） |
| GET | `/admin/api/projects`、`/admin/api/projects/<id>/source` | 后台项目列表 / 下载原始工作簿 |
| POST | `/admin/api/projects`、`/admin/api/projects/<id>/update` | 上传 / 覆盖（项目名确认） |

---

## 6. 日常开发流程

```bash
# 1. 本地起服务（免登录调试）
EXP_LOCAL_USER=张三 /usr/bin/python3 main.py     # → 127.0.0.1:5000

# 2. 改代码 → 立刻测（不要攒到交付）
/usr/bin/python3 -m unittest discover -s tests -v   # Python 单元 + API + 导出
node tests/test_exif.js                              # EXIF 纯逻辑（20 条）
node tests/test_photo_tpl.js                         # 相册目录/文件名/水印（26 条）

# 3. 提交前一条命令全绿
bash tools/run.sh --out out/ --data data/中幼林抚育林木采伐调查设计总表.xlsx --json
# 七门：输入校验→业务勾稽→双跑对比→索引一致→占位符→密钥→上下文预算
# 结果写 doc/health/last_gates.json，overall=PASS 才算可提交

# 4. 评审单（改动风险/命中约束/必跑验证/待拍板）
bash tools/ai.sh explain        # → doc/review.md
```

提交规范：`feat(vX.Y): 主题` / `fix(…): …`，正文末尾带 `Refs: doc/NNN`（commit-msg 钩子强制）。新增行为写 `doc/NNN-版本_主题.md`（模板 `doc/001`），并同步 `STATE.md` 与 `CONSTRAINTS.md`。

调试前端时注意两个缓存坑：① 改 `app.js` 后必须升 `app.py` 的 `ASSET_VERSION` 或重启 Flask（Jinja 缓存 `?v=`）；② 浏览器/CDP 调试要禁缓存 + URL 带 `?r=` 随机数，只改 hash 不会重新拉 HTML。

---

## 7. 发布 runbook（网页与 APK 两条线）

**关键顺序原则**：谁引入了旧包没有的能力，就先出 APK 再发网页。
- v1.5 引入原生拍照插件：旧包点了会提示升级 → 当时先出 APK 后发网页。
- v1.6 的相机补存是"锦上添花"，旧包仍能拍照 → 先发网页后出包也可（本次即如此）。

### 7.1 发网页

```bash
bash deploy.sh                       # 日常；首次加 INSTALL=1 装依赖
```
脚本 5 步：预检 forest-data 凭证 → rsync 代码/static → 同步 appspec → apps 表幂等登记 → `kill -HUP` 重载 gateway（**不用 restart，会中断同网关所有 app**）。
验收：`curl -s -o /dev/null -w '%{http_code} %{redirect_url}' https://forest.bibook.top/exp-survey/` 应为 `302 …/forest/login?next=/exp-survey/`；版本化静态资源 `?v=ASSET_VERSION` 返回 200；`/survey/`、`/cam/`、`/supervision/` 仍健康。

### 7.2 出 APK

出包触发方式：推 `v*` tag → `.github/workflows/release.yml` 构建**签名** APK 并发布 Releases；推 `android/**` 只出 debug 工件（30 天过期）。tag 名与 `build.gradle` 的 `versionName` 对齐（当前 `v1.2` / `versionCode 3`）。

```bash
# 前提：仓库已配 4 个 Secrets（KEYSTORE_BASE64 / KEY_ALIAS / KEYSTORE_PASSWORD / KEY_PASSWORD）
# 签名配置在 android/app/build.gradle 的 signingConfigs.release + buildTypes.release.signingConfig
git tag -a v1.2 -m '…' && git push origin v1.2
gh run watch <run-id> --repo sux789/hqz-exp-survey --exit-status
gh release view v1.2 --repo sux789/hqz-exp-survey --json assets,url
```

下载与验签：

```bash
curl -sL https://github.com/sux789/hqz-exp-survey/releases/download/v1.2/app-release.apk -o apk/<时间戳>_抚育调查_v1.2_release.apk
shasum -a 256 apk/<…>.apk                       # 与 Release assets.digest 对账
unzip -l <apk> | grep META-INF                  # 应有 CERT.RSA / CERT.SF / MANIFEST.MF
unzip -p <apk> META-INF/CERT.RSA > /tmp/c.rsa && keytool -printcert -file /tmp/c.rsa
```
发布产物只能是 `app-release.apk`（签名包）。Release workflow 的 `files:` 已限定该文件，就是为了挡住 `app-release-unsigned.apk` 混入。

---

## 8. 排障速查

| 症状 | 优先怀疑 | 处理 |
|---|---|---|
| 线上改了没生效 | WebView 缓存旧 JS | 升 `ASSET_VERSION`；确认静态资源 `?v=` 已更新 |
| 登录跳不回、全员登录失效 | forest-data 的 `.secret_key` 或 `forest_web.db` 权限 | 部署脚本第 0 步预检；`SESSION_COOKIE_PATH` 必须为 `/` |
| 上传整份工作簿被拒、一条小班都进不来 | 参数表某项越界（如轨迹关闭时采样间隔填 0）被误校验 | 看门/报错行号；开轨迹才校验 1–60（C17） |
| 导出 sheet 顺序乱 | 自然序失效 | `export_xlsx.natural()`，XP-2 应排 XP-10 前 |
| 拍照后相册没图、状态空白（鸿蒙/EMUI） | 相机把 WebView 顶掉，回调丢失 | v1.2+ 用 `getLastPhoto` 补存；确认 APK ≥ v1.2 |
| Releases 里出现 unsigned 包 | `build.gradle` 缺 signingConfig | 对照 `signingConfigs.release`，`files:` 限定 `app-release.apk` |
| 部署后兄弟 app 挂了 | 用了 restart 而非 HUP | 改回 `kill -HUP` 优雅重载 |

排障手法：改坏没改坏先跑双跑对比门（门3，89 单元 0 差异）；前端异常被 toast 吞掉时，在 CDP 里 `try{renderDetail()}catch(e){e.stack}` 直接看栈。

---

## 9. 其他文档分别看什么

| 文档 | 给谁 | 什么时候看 |
|---|---|---|
| `AGENTS.md` / `AI_INSTRUCTIONS.md` | AI 代理 | 会话起步、协作协议与完成定义 |
| `CONSTRAINTS.md` | 所有人 | 改代码前扫硬约束；违反=返工 |
| `BLOCKS.md` / `GLOSSARY.md` | 人 + AI | 找模块编号 / 澄清术语歧义 |
| `STATE.md` + `doc/brief.md` | 人 + AI | 当前状态、已知问题、下一步（brief 为机器生成视图） |
| `README.md` | 用户/运维 | Excel 字段约定、账号权限、使用说明 |
| `doc/000`~`003` | 想理解方法论的人 | 为什么这么组织协作流程（失效信号诊断表在 000 第 6 章） |
| `doc/004`~`012` | 维护者 | 每个版本改了什么、反转了什么（含口径依据） |
| `doc/health/last_gates.json` / `doc/review.md` | 提交前 | 门禁结果与改动评审单 |

> 本文由开发者上手需要整理，属辅助文档；与实际代码冲突时以源码、`CONSTRAINTS.md` 和真实用例为准，并请回头修正本文。
