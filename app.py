import io
import json
import math
import os
import re
import sqlite3
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement, tostring

from flask import (
    Blueprint, Flask, Response, g, jsonify, render_template, request,
    send_file,
)
from werkzeug.exceptions import RequestEntityTooLarge

# ── gateway 共存：依赖模块命名空间隔离 ──────────────────────
# gateway 用 importlib 按绝对路径加载各 app，纯裸 `import auth` 会注册到公共
# sys.modules["auth"]，与 forest-data 的同名模块冲突（它要 init_auth 等接口）。
# 这里把本 app 的 4 个本地依赖以唯一前缀注册，避免污染公共命名空间。
import sys as _sys
import importlib.util as _ilu
_LOCAL_DIR = Path(__file__).resolve().parent
_PREFIX = "expsurvey_"

def _local_module(_name):
    _full = _PREFIX + _name
    if _full not in _sys.modules:
        _spec = _ilu.spec_from_file_location(_full, str(_LOCAL_DIR / f"{_name}.py"))
        _mod = _ilu.module_from_spec(_spec)
        _sys.modules[_full] = _mod
        _spec.loader.exec_module(_mod)
    return _sys.modules[_full]

auth = _local_module("auth")
audit = _local_module("audit")
_calc = _local_module("calculations")
_pp = _local_module("param_parser")
_workbook = _local_module("workbook")
_export = _local_module("export_xlsx")
calculate_summary = _calc.calculate_summary
survey_view = _calc.survey_view
order_species_by_after = _calc.order_species_by_after
normalize_slots = _calc.normalize_slots
SLOT_COUNT = _calc.SLOT_COUNT
haversine_distance = _calc.haversine_distance
default_params = _pp.default_params
public_params = _pp.public_params
WorkbookError = _workbook.WorkbookError
parse_workbook = _workbook.parse_workbook
survey_species = _workbook.survey_species
uid_text = _workbook.uid_text
build_project_workbook = _export.build_project_workbook

# gateway 约定：create_app(prefix='/exp-survey')，DispatcherMiddleware 已剥前缀并设 SCRIPT_NAME，
# 所以路由**不挂** url_prefix（否则双重前缀 404）；prefix 只用于页面 base 与 cookie 限定。

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    schema_json TEXT NOT NULL,
    uploaded_at TEXT NOT NULL,
    uploader TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL DEFAULT '{}',
    is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS subcompartments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    source_row INTEGER NOT NULL,
    data_json TEXT NOT NULL,
    fields_json TEXT NOT NULL,
    species_json TEXT NOT NULL,
    survey_json TEXT NOT NULL DEFAULT '{}',
    track_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE(project_id, source_row)
);
-- 样地（一个小班里可以有多块样地，v1.4）：调查数据/轨迹/照片都挂在样地上，
-- 小班行只留基础数据。老库由 ensure_plots() 把原 survey/track/照片迁到样地 1。
CREATE TABLE IF NOT EXISTS plots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subcompartment_id INTEGER NOT NULL REFERENCES subcompartments(id) ON DELETE CASCADE,
    plot_no TEXT NOT NULL,
    survey_json TEXT NOT NULL DEFAULT '{}',
    track_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    client_uuid TEXT NOT NULL DEFAULT '',
    UNIQUE(subcompartment_id, plot_no)
);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subcompartment_id INTEGER NOT NULL REFERENCES subcompartments(id) ON DELETE CASCADE,
    plot_id INTEGER REFERENCES plots(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    original_size INTEGER NOT NULL,
    compressed_size INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
-- 离线回放幂等记录（v1.9）：同一条 client_mutation_id 重试时直接回原响应，
-- 不再执行写库/冲突判定/审计（响应丢失后的重试不会变成 409 或重复样地）。
CREATE TABLE IF NOT EXISTS client_mutations (
    mutation_id TEXT PRIMARY KEY,
    actor TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    status INTEGER NOT NULL DEFAULT 200,
    response_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
"""

MIGRATIONS = (
    ("projects", "uploader", "TEXT NOT NULL DEFAULT ''"),
    ("projects", "params_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("projects", "is_active", "INTEGER NOT NULL DEFAULT 1"),
    ("projects", "revision", "INTEGER NOT NULL DEFAULT 1"),
    ("photos", "plot_id", "INTEGER"),
    # v1.7 树种槽位：固定 3 个槽，空槽用 null（用户可只用 2 个树种）
    ("subcompartments", "slots_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("subcompartments", "revision", "INTEGER NOT NULL DEFAULT 1"),
    ("plots", "revision", "INTEGER NOT NULL DEFAULT 1"),
    # v1.9 离线新增样地：客户端生成的稳定键，重放/多设备重试不会建出两块样地
    ("plots", "client_uuid", "TEXT NOT NULL DEFAULT ''"),
)

# 静态资源版本：每次发版递增，模板把它拼到 ?v= 上。
# 原因：Capacitor WebView 会把 app.js 缓存到本地，HTML 改了但 JS 还是旧的 →
# 旧页面继续 POST 已删除的 /api/login，拿到 404 HTML 就报 "is not valid JSON"。
ASSET_VERSION = "v1.9.3"


def parse_blob(filename, blob):
    """内存解析：dry 预览不落盘、不产生垃圾文件。"""
    suffix = Path(filename).suffix.lower()
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    try:
        handle.write(blob)
        handle.close()
        return parse_workbook(Path(handle.name))
    finally:
        try:
            os.unlink(handle.name)
        except OSError:
            pass


def discard_on_error(path, action):
    """执行 action；抛异常时删掉 path，再原样抛出（v1.8）。

    照片/源文件都是「先落盘、再写库」。写库失败时库里没有指向它的记录，
    删样地也清不到，文件就成了永远占空间的孤儿。所有这类写入共用这一条清理路径，
    避免三处各写一遍 try/except 后有一处漏掉。
    """
    try:
        return action()
    except Exception:
        # 刻意宽捕获并原样抛出：任何失败（sqlite3.Error / OSError / 未来新增类型）都必须
        # 先删文件再抛，只挑已知异常会让新型失败重新留下孤儿文件。评审单对此行的提示已回应。
        Path(path).unlink(missing_ok=True)
        raise


class _EmptyPathFix:
    """网关剥前缀后 PATH_INFO 可能为空串（GET /exp-survey），werkzeug 会 308 补斜杠，
    Location 用 environ 的明文 scheme 拼成 http://… → Android WebView ERR_CLEARTEXT_NOT_PERMITTED。
    空路径归一为 /，直接命中首页（supervision 同款修复）。"""

    def __init__(self, app):
        self.app = app

    def __getattr__(self, name):
        return getattr(self.app, name)

    def __call__(self, environ, start_response):
        if environ.get("PATH_INFO", "") == "":
            environ["PATH_INFO"] = "/"
        return self.app(environ, start_response)


def create_app(prefix="", test_config=None):
    """Flask 工厂。gateway 调 create_app(prefix=apps spec['prefix'])；本地 prefix=''。"""
    app = Flask(__name__)
    bp = Blueprint("exp", __name__)
    instance = Path(app.instance_path)
    # 统一账号：secret_key 与 forest_web.db 都复用 forest-data，同域共享 session cookie
    forest_secret, forest_db = auth.forest_settings(instance)
    app.config.from_mapping(
        DATABASE=str(instance / "survey.sqlite3"),
        UPLOAD_DIR=str(instance / "uploads"),
        PHOTO_DIR=str(instance / "photos"),
        BACKUP_DIR=str(instance / "backups"),
        MAX_CONTENT_LENGTH=36 * 1024 * 1024,
        SECRET_KEY=forest_secret,
        FOREST_DB=forest_db,
        LOCAL_DEV_USER=os.environ.get("EXP_LOCAL_USER", ""),
        # 只读 forest-data 的登录态：cookie 必须落在根路径，并且不允许本应用续期/改写
        # session（否则会写出 Path=/exp-survey 的同名 cookie，遮蔽 forest-data 那条）
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_PATH="/",
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=30 * 24 * 3600,
    )
    if test_config:
        app.config.update(test_config)
    if prefix:
        # 只限定 https；刻意不设 APPLICATION_ROOT —— 它会让 Flask 把 session cookie
        # 写到 Path=/exp-survey，与 forest-data 的 Path=/ 同名遮蔽（hqz-survey H9）
        app.config["SESSION_COOKIE_SECURE"] = True
        app.config["PREFERRED_URL_SCHEME"] = "https"
    if not forest_db:
        app.logger.warning(
            "未找到 forest-data 的 forest_web.db；登录态无法校验（本地可用 EXP_LOCAL_USER 免登录）"
        )
    for key in ("UPLOAD_DIR", "PHOTO_DIR", "BACKUP_DIR"):
        Path(app.config[key]).mkdir(parents=True, exist_ok=True)
    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)

    def get_db():
        if "db" not in g:
            # 并发写加固（v1.8）：多人同时保存调查/照片/轨迹时，SQLite 写锁会互斥。
            # 原来用默认 5 秒等待，现场高峰会直接抛 "database is locked" → 500，
            # 看起来像「没存上」。这里放宽到 15 秒并在连接上设 busy_timeout，
            # 让后到的请求排队等锁，而不是立刻失败。
            g.db = sqlite3.connect(app.config["DATABASE"], timeout=15.0)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
            g.db.execute("PRAGMA busy_timeout = 15000")
        return g.db

    @app.teardown_appcontext
    def close_db(_error=None):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def _retry_locked(fn, what):
        """启动期建表/加列：多个 gunicorn worker 同时启动会抢 SQLite 写锁，
        后到的直接抛 "database is locked" → 整个网关起不来。这里重试几次。"""
        for attempt in range(5):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                if attempt == 4 or "locked" not in str(exc).lower():
                    raise
                wait = 0.5 * (attempt + 1)
                app.logger.warning("%s 遇到写锁，%.1f 秒后重试：%s", what, wait, exc)
                time.sleep(wait)

    def init_db():
        db = get_db()

        def create_schema():
            db.executescript(SCHEMA)
            for table, column, ddl in MIGRATIONS:
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                if column not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            db.commit()

        _retry_locked(create_schema, "初始化数据库结构")
        # 操作日志是尽力而为：建表失败只告警，应用照常启动（log_event 自己吞 sqlite3.Error）
        try:
            db.executescript(audit.SCHEMA)
        except sqlite3.DatabaseError as exc:
            app.logger.warning("创建 audit_log 失败，本次启动不记操作日志：%s", exc)
        # 同一 client_uuid 只能对应一块样地（空串是老数据/旧客户端，不参与唯一约束）
        try:
            _retry_locked(lambda: db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_plots_client_uuid"
                " ON plots(client_uuid) WHERE client_uuid <> ''"
            ), "创建 plots.client_uuid 唯一索引")
            db.commit()
        except sqlite3.DatabaseError as exc:
            app.logger.warning("创建 plots.client_uuid 唯一索引失败：%s", exc)
        # 幂等记录只用于「响应丢了重试」，离线端最长离线 14 天（OFFLINE_TTL_MS），
        # 超过的不会再被重放，留着只会让库无限长大。每次启动限量清一批，避免大表卡启动。
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
            with db:
                db.execute(
                    "DELETE FROM client_mutations WHERE rowid IN ("
                    " SELECT rowid FROM client_mutations WHERE created_at < ? LIMIT 5000)",
                    (cutoff,),
                )
        except sqlite3.DatabaseError as exc:
            app.logger.warning("清理 client_mutations 失败：%s", exc)
        # v1.8 并发写加固：WAL 下读不阻塞写，配合 busy_timeout 才能撑住多人同时保存。
        # journal_mode 是库级持久属性，设一次后一直生效；失败（只读盘/网络盘）只告警，
        # 不能因为这一步让应用起不来。注意 WAL 会产生 survey.sqlite3-wal/-shm，
        # 备份必须用 sqlite3 .backup（会合并 WAL），直接 cp 主文件会漏掉未落盘数据。
        try:
            mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                app.logger.warning("SQLite journal_mode 仍为 %s（可能磁盘不支持 WAL）", mode)
        except sqlite3.DatabaseError as exc:
            app.logger.warning("启用 WAL 失败，继续用默认日志模式：%s", exc)

    def ensure_plots(db):
        """v1.4 迁移：每个小班至少有一个样地。

        老库把调查数据/轨迹存在小班行上，这里原样搬进「样地 1」（若原来填过样地号就用它），
        并把没有归属的老照片指到该样地。幂等：已有样地的小班不会被重复处理。
        """
        rows = db.execute(
            "SELECT s.id, s.survey_json, s.track_json FROM subcompartments s"
            " WHERE NOT EXISTS (SELECT 1 FROM plots p WHERE p.subcompartment_id = s.id)"
        ).fetchall()
        if not rows:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        with db:
            for row in rows:
                try:
                    survey = json.loads(row["survey_json"] or "{}")
                except (TypeError, ValueError):
                    survey = {}
                number = str(survey.get("plot_no") or "").strip()[:20] or "1"
                db.execute(
                    "INSERT INTO plots (subcompartment_id, plot_no, survey_json, track_json, created_at)"
                    " VALUES (?,?,?,?,?)",
                    (row["id"], number, row["survey_json"] or "{}", row["track_json"] or "[]", now),
                )
            db.execute("""
                UPDATE photos SET plot_id = (
                    SELECT p.id FROM plots p WHERE p.subcompartment_id = photos.subcompartment_id
                    ORDER BY p.id LIMIT 1)
                WHERE plot_id IS NULL
            """)
        return len(rows)

    with app.app_context():
        init_db()
        ensure_plots(get_db())

    # ── 离线同步 & 操作日志（v1.9）──────────────────────────────
    MUTATION_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")

    def rev_of(row):
        try:
            return int(row["revision"] or 1) if "revision" in row.keys() else 1
        except (TypeError, ValueError, IndexError):
            return 1

    def client_meta():
        """请求头里的离线同步元数据；老客户端不传就是全空，行为与 v1.8 一致。"""
        cached = getattr(g, "_client_meta", None)
        if cached is not None:
            return cached
        headers = request.headers

        def clean(name, limit):
            return (headers.get(name) or "").strip()[:limit]

        mutation_id = clean("X-Client-Mutation-Id", 80)
        if mutation_id and not MUTATION_RE.match(mutation_id):
            raise WorkbookError("X-Client-Mutation-Id 格式不正确（仅允许字母数字和 _ . : -，最长 80）")
        meta = {
            "mutation_id": mutation_id,
            "client_at": clean("X-Client-At", 40),
            "device_id": clean("X-Device-Id", 64),
            "client_version": clean("X-Client-Version", 40),
            "offline": clean("X-Client-Offline", 8).lower() in ("1", "true", "yes"),
        }
        g._client_meta = meta
        return meta

    def base_revision():
        """可选乐观锁：客户端带 X-Base-Revision 才检查；不带维持旧的最后写入胜。"""
        raw = (request.headers.get("X-Base-Revision") or "").strip()
        if not raw:
            return None
        try:
            value = int(raw)
        except ValueError as exc:
            raise WorkbookError("X-Base-Revision 必须是正整数") from exc
        if value < 1:
            raise WorkbookError("X-Base-Revision 必须是正整数")
        return value

    def conflict_response(action, server, revision, message, extra=None):
        payload = {
            "error": message, "conflict": True, "action": action,
            "server": server, "revision": revision,
        }
        if extra:
            payload.update(extra)
        return jsonify(payload), 409

    def stale_response(action, current_revision, server_builder, label, sub_id=None):
        expected = base_revision()
        if expected is None:
            return None
        current = int(current_revision or 1)
        if expected == current:
            return None
        # 先取服务端实体再取版本：server_builder 里的 sub_detail 首次固化槽位会再 +1，
        # 先算版本会把「以本机为准」用的 forceBaseRevision 落在旧值上，重提必然二次 409
        server = server_builder()
        conflict_revision = current
        if isinstance(server, dict) and server.get("revision") is not None:
            conflict_revision = int(server["revision"])
        extra = revision_info(get_db(), sub_id) if sub_id is not None else {}
        return conflict_response(
            action, server, conflict_revision,
            f"{label}已在服务器上更新（本机 {expected} / 服务器 {conflict_revision}），"
            "请选择以本机为准或采用服务器版本",
            extra,
        )

    def replayed_response(user, action):
        """同一 mutation_id 重试：直接回上一次成功响应（在冲突判定之前）。

        必须带 action：同一个 mutation_id 跨接口复用时（客户端 bug 或恶意复用），
        不校验 action 会把上一次的响应当成这一次的结果返回，本次操作静默不执行。
        """
        meta = client_meta()
        if not meta["mutation_id"] or not user:
            return None
        row = get_db().execute(
            "SELECT * FROM client_mutations WHERE mutation_id = ? AND actor = ? AND action = ?",
            (meta["mutation_id"], user["username"], action),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["response_json"])
        except (TypeError, ValueError):
            payload = {"error": "幂等缓存的响应已损坏，请联系管理员"}
        return jsonify(payload), int(row["status"] or 200)

    # 幂等缓存只留「重放必需」的部分：轨迹响应可达 20000 点（≈1MB），按每 5 个点
    # 一条 mutation 算，一小时就是几百 MB。客户端回放成功响应时对内容字段做空值保护，
    # 所以这里丢大字段不影响正确性，只影响「重放时把内容再写回本地」这一便利。
    MUTATION_KEEP_KEYS = ("plot", "slots", "species", "slot_candidates", "slot_species",
                          "plots", "idempotent", "ok", "removed")
    MUTATION_MAX_FIELD = 4000

    def slim_mutation_payload(payload):
        if not isinstance(payload, dict):
            return payload
        kept = {}
        for key, value in payload.items():
            if key in MUTATION_KEEP_KEYS:
                kept[key] = value
                continue
            if value is None or isinstance(value, (int, float, bool, str)):
                kept[key] = value
                continue
            try:
                size = len(json.dumps(value, ensure_ascii=False))
            except (TypeError, ValueError):
                size = MUTATION_MAX_FIELD + 1
            if size <= MUTATION_MAX_FIELD:
                kept[key] = value
        if len(kept) != len(payload):
            kept["truncated"] = True
        return kept

    def remember_mutation(db, user, action, payload, status=200):
        meta = client_meta()
        if not meta["mutation_id"] or not user:
            return
        db.execute(
            "INSERT OR IGNORE INTO client_mutations"
            " (mutation_id, actor, action, status, response_json, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (meta["mutation_id"], user["username"], action, int(status),
             json.dumps(slim_mutation_payload(payload), ensure_ascii=False),
             datetime.now(timezone.utc).isoformat()),
        )

    def log_audit(action, *, user=None, project_id="", sub_id=None, plot_id=None,
                  target="", detail=None, ok=True, error=""):
        """操作日志：actor 只认登录态；日志失败只告警，不影响业务写入。"""
        try:
            meta = client_meta()
        except Exception:
            meta = {}
        if user is None:
            try:
                user = auth.current_user()
            except Exception:
                user = None
        actor = user if isinstance(user, dict) else {}
        # XFF 第一跳是客户端可以随手伪造的（网关会在后面追加它看到的来源），
        # 取最后一跳才是网关记录的真实来源，否则日志里的 ip 没有追溯价值
        hops = [item.strip() for item in (request.headers.get("X-Forwarded-For") or "").split(",")
                if item.strip()]
        forwarded = hops[-1] if hops else ""
        saved = audit.log_event(
            get_db(),
            actor=actor.get("username", ""),
            role=actor.get("role", ""),
            action=action,
            project_id=project_id or "",
            sub_id=sub_id,
            plot_id=plot_id,
            target=target or "",
            detail=detail or {},
            client_mutation_id=meta.get("mutation_id", ""),
            client_at=meta.get("client_at", ""),
            device_id=meta.get("device_id", ""),
            client_version=meta.get("client_version", ""),
            source="offline-replay" if meta.get("offline") else "online",
            ip=forwarded or request.remote_addr or "",
            user_agent=request.headers.get("User-Agent", ""),
            ok=ok,
            error=error,
        )
        if not saved:
            app.logger.warning("写操作日志失败：%s（不影响本次业务写入）", action)

    def project_id_of_sub(db, sub_id):
        row = db.execute(
            "SELECT project_id FROM subcompartments WHERE id = ?", (sub_id,)
        ).fetchone()
        return row["project_id"] if row else ""

    def bump_plot(db, plot_id, sub_id):
        db.execute(
            "UPDATE plots SET revision = COALESCE(revision, 1) + 1 WHERE id = ?", (plot_id,))
        bump_sub(db, sub_id)

    def bump_sub(db, sub_id):
        """只加小班版本；**不加项目版本**。

        项目版本是「结构版本」（管理员上传/覆盖/隐藏/恢复才 +1），客户端只在它变化时
        整包重下快照。v1.9.0 初版让每次保存都 +1，结果是任何人的一次保存都会让所有
        设备在下次打开项目时重下整包（1172 小班 ≈ 19MB），并触发上千次写事务。
        内容级改动由 sub/plot 版本 + 409 冲突检测负责。
        """
        db.execute(
            "UPDATE subcompartments SET revision = COALESCE(revision, 1) + 1 WHERE id = ?",
            (sub_id,),
        )

    def revision_info(db, sub_id):
        """写成功响应带回最新 sub/project revision：客户端据此更新本地版本，
        后续离线操作（尤其 slots 的 base_revision 是 sub 级）不会与自己刚同步的写入冲突。"""
        sub = db.execute("SELECT revision FROM subcompartments WHERE id = ?", (sub_id,)).fetchone()
        proj = db.execute(
            "SELECT p.revision FROM projects p JOIN subcompartments s ON s.project_id = p.id"
            " WHERE s.id = ?", (sub_id,),
        ).fetchone()
        return {
            "sub_revision": sub["revision"] if sub else None,
            "project_revision": proj["revision"] if proj else None,
        }

    # ── 序列化 ────────────────────────────────────────────────
    def load_json(text, label, default=None):
        """库内 JSON 容错解析（v1.8）。

        坏 JSON 在库里是可能出现的（写入中断、手工改库、磁盘错误）。原来直接
        json.loads 会让 ValueError 逃到用户面前变成 500 白屏，且看不出是哪条记录。
        这里统一转成带定位的 WorkbookError，符合「坏数据入口炸掉带行号」。
        default 传 None 表示「这条不允许为空」，空值也按损坏处理。
        """
        if text is None or not str(text).strip():
            if default is None:
                raise WorkbookError(f"{label}为空，记录不完整")
            return default
        try:
            return json.loads(text)
        except (TypeError, ValueError) as exc:
            raise WorkbookError(
                f"{label}已损坏（JSON 无法解析），请用 instance/backups 里的备份恢复该记录"
            ) from exc

    def params_of(row):
        try:
            stored = json.loads(row["params_json"] or "{}")
        except (TypeError, ValueError):
            # 参数坏了只影响功能开关/模板名，回退默认参数比整页 500 合理；
            # 但必须留痕，否则「配置坏了」会静默表现成「功能突然没了」。
            app.logger.warning("项目 %s 的程序参数损坏，已回退默认参数", row["id"])
            stored = {}
        return public_params({**default_params(), **stored})

    def project_json(row):
        db = get_db()
        count = db.execute(
            "SELECT COUNT(*) FROM subcompartments WHERE project_id = ?", (row["id"],)
        ).fetchone()[0]
        photos = db.execute(
            "SELECT COUNT(*) FROM subcompartments s JOIN photos p"
            " ON p.subcompartment_id = s.id WHERE s.project_id = ?", (row["id"],)
        ).fetchone()[0]
        return {
            "id": row["id"],
            "filename": row["filename"],
            "uploaded_at": row["uploaded_at"],
            "uploader": row["uploader"] or "",
            "subcompartment_count": count,
            "photo_count": photos,
            "params": params_of(row),
            # 软删除（C25）：0 = 已隐藏，源文件与小班数据都还在，后台可恢复
            "is_active": row["is_active"] if "is_active" in row.keys() else 1,
            # 离线同步版本（v1.9）：项目内容/参数/小班集合每次变化 +1
            "revision": rev_of(row),
        }

    def photo_json(photo):
        return {
            "id": photo["id"],
            "url": f"photos/{photo['id']}",
            "original_size": photo["original_size"],
            "compressed_size": photo["compressed_size"],
            "created_at": photo["created_at"],
        }

    def survey_filled(survey):
        return any(
            values.get("count") or values.get("height")
            for species in (survey.get("trees") or {}).values()
            for values in species.values()
        )

    def plots_of(sub_id):
        return get_db().execute(
            "SELECT * FROM plots WHERE subcompartment_id = ? ORDER BY id", (sub_id,)
        ).fetchall()

    def plot_json(row, schema=None, visible=None, keep=None, area=None):
        stored = load_json(row["survey_json"],
                           f"样地 id={row['id']}（{row['plot_no']} 号）的调查数据", {})
        # 读时投影：参数「调查树种」换列后老样地缺新树种的键，前端按新列取数会崩（v1.6.1）
        # keep 与 visible 分开（v1.7）：visible=槽位树种（统计/显示口径），
        # keep=全部候选树种（把挤下槽位的历史数据也带给前端，保存时才不会丢）
        survey = survey_view(stored, schema, keep or visible or []) if schema is not None else stored
        track = load_json(row["track_json"],
                          f"样地 id={row['id']}（{row['plot_no']} 号）的轨迹", [])
        photos = get_db().execute(
            "SELECT * FROM photos WHERE plot_id = ? ORDER BY id DESC", (row["id"],)
        ).fetchall()
        payload = {
            "id": row["id"],
            "subcompartment_id": row["subcompartment_id"],
            "plot_no": row["plot_no"],
            "survey": survey,
            "has_survey": survey_filled(stored),
            "track": track,
            "track_distance": haversine_distance(track),
            "photos": [photo_json(photo) for photo in photos],
            "photo_count": len(photos),
            # 离线同步（v1.9）：服务端每次改写此样地 +1；client_uuid = 离线新增样地的幂等键
            "revision": rev_of(row),
            "client_uuid": (row["client_uuid"] if "client_uuid" in row.keys() else "") or "",
        }
        if schema is not None:
            payload["summary"] = calculate_summary(survey, schema, visible or [], area)
        return payload

    def sub_summary(row, plots=(), id_column="小班号"):
        """列表行。uid = 参数「唯一ID列」的原文取值，列表首列/详情标题都显示它（v1.8.9）。

        uid 只做显示与点入，**不改** fields["number"]：照片目录/文件名占位符 {{小班号}}、
        导出表的小班号列仍按真正的「小班号」走（C27）。
        """
        label = f"小班 id={row['id']}（源表第 {row['source_row']} 行）"
        fields = load_json(row["fields_json"], f"{label}的基础数据")
        uid = ""
        if id_column and id_column != "小班号":
            uid = uid_text(load_json(row["data_json"],
                                     f"{label}的原始行数据", {}).get(id_column))
        return {
            "id": row["id"],
            "source_row": row["source_row"],
            "fields": fields,
            # 老项目（v1.8.8 之前上传）没有 id 列配置，退到小班号，界面与以前一致
            "uid": uid or uid_text(fields.get("number")),
            "species": load_json(row["species_json"], f"{label}的树种组成"),
            "has_survey": any(plot["has_survey"] for plot in plots),
            "plots": [{
                "id": plot["id"], "plot_no": plot["plot_no"], "has_survey": plot["has_survey"],
            } for plot in plots],
        }

    def get_subcompartment(sub_id):
        row = get_db().execute("""
            SELECT s.*, p.filename AS project_filename, p.schema_json, p.params_json
            FROM subcompartments s JOIN projects p ON p.id = s.project_id
            WHERE s.id = ? AND COALESCE(p.is_active, 1) = 1
        """, (sub_id,)).fetchone()
        if row is None:
            raise WorkbookError("小班不存在")
        return row

    def slot_candidates(all_species, schema, stored_names):
        """下拉候选 = 参数「调查树种」+ 旧数据里已存在、且样地表有材积公式的树种。

        后半个条件是 v1.7.1 的兜底：参数换过、组成改过之后，老数据里可能留着
        当前候选集之外的树种；不把它们并进来，读取和保存都会把它悄悄丢掉。
        """
        names = [item["name"] for item in all_species]
        for name in sorted(stored_names):
            if name in schema["species"] and name not in names:
                names.append(name)
        return names

    def sub_detail(row, defer_write=False):
        """小班详情。defer_write=True 时槽位固化不自己提交，由调用方的事务统一提交
        （整包快照要固化上千个小班，逐个提交就是上千次写事务）。"""
        label = f"小班 id={row['id']}（源表第 {row['source_row']} 行）"
        schema = load_json(row["schema_json"], f"{label}的项目结构")
        all_species = survey_species(load_json(row["species_json"], f"{label}的树种组成"),
                                     params_of(row))
        plot_rows = plots_of(row["id"])
        stored_names = set()
        for plot in plot_rows:
            stored_names.update((load_json(
                plot["survey_json"],
                f"样地 id={plot['id']}（{plot['plot_no']} 号）的调查数据", {}
            ).get("trees") or {}).keys())
        candidates = slot_candidates(all_species, schema, stored_names)
        # 先用全集投影一次，才能算出「作业后蓄积」来决定默认槽位顺序
        area = load_json(row["fields_json"], f"{label}的基础数据").get("area")
        plots = [plot_json(plot, schema, candidates, candidates, area) for plot in plot_rows]
        after_volumes = {}
        for plot in plots:
            for name, item in (plot["summary"].get("species_after") or {}).items():
                after_volumes[name] = after_volumes.get(name, 0.0) + float(item.get("volume") or 0.0)
        # 默认槽位顺序：先按本小班「树种组成」/作业后蓄积排（这才是这块林子实际有的树种），
        # 组成里没有、但参数里多出来的候选，按参数顺序补在后面（v1.7）
        record_species = load_json(row["species_json"], f"{label}的树种组成")
        default_order = [item["name"]
                         for item in order_species_by_after(record_species, after_volumes)]
        chosen = set(default_order)
        default_order += [name for name in candidates if name not in chosen]
        stored = (load_json(row["slots_json"], f"{label}的树种槽位", [])
                  if "slots_json" in row.keys() else [])
        # 已填过数据的树种必须留在槽位里：v1.6 时代有样地填了 4 个树种，硬砍成 3 列会让
        # 第 4 个树种的株数/蓄积从汇总里消失（已上报数据变小）——v1.7.1
        filled = set()
        for plot in plots:
            for name, rows in (plot["survey"].get("trees") or {}).items():
                if any((v or {}).get("count") or (v or {}).get("height")
                       for v in (rows or {}).values()):
                    filled.add(name)
        slots = normalize_slots(stored, default_order, candidates, filled, SLOT_COUNT)
        detail_revision = rev_of(row)
        if slots != stored:
            # 首次打开就把 3 个槽位固化：之后列由槽位决定，不随录入变化（C23）
            # 版本用 SQL 原子自增后回读：读-改-写绝对值在并发下会丢掉别人的版本号，
            # 之后的 X-Base-Revision 就漏检冲突（静默覆盖）
            db = get_db()
            db.execute(
                "UPDATE subcompartments SET slots_json = ?, revision = revision + 1 WHERE id = ?",
                (json.dumps(slots, ensure_ascii=False), row["id"]),
            )
            if not defer_write:
                db.commit()
            detail_revision = rev_of(db.execute(
                "SELECT revision FROM subcompartments WHERE id = ?", (row["id"],)
            ).fetchone())
        visible = [name for name in slots if name]
        by_name = {item["name"]: item for item in all_species}
        for name in candidates:      # 旧数据补进来的树种没有组成系数，按普通列显示
            by_name.setdefault(name, {"name": name, "coefficient": None})
        species = [by_name[name] for name in visible]
        if visible != candidates:
            plots = [plot_json(plot, schema, visible, candidates, area) for plot in plot_rows]
        first = plots[0]
        data = load_json(row["data_json"], f"{label}的原始行数据")
        fields = load_json(row["fields_json"], f"{label}的基础数据")
        # 详情页标题用「唯一ID列」原文（v1.8.9）；没配就退回小班号，与列表首列同一口径
        id_column = params_of(row).get("唯一ID列") or "小班号"
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "project_filename": row["project_filename"],
            "source_row": row["source_row"],
            "revision": detail_revision,
            "data": data,
            "fields": fields,
            "uid": uid_text(data.get(id_column)) or uid_text(fields.get("number")),
            "species": species,
            # v1.7 固定 3 个树种槽位（含 null 空槽）+ 下拉候选（= 参数「调查树种」全集）
            "slots": slots,
            "slot_candidates": candidates,
            # 槽位候选的系数元数据：离线改槽位时前端据此重排 species（v1.9）
            "slot_species": [by_name[name] for name in candidates if name in by_name],
            "schema": schema,
            "params": params_of(row),
            "plots": plots,
            # 兼容旧页面：不指定样地时就是第一个样地
            "plot": first,
            "survey": first["survey"],
            "summary": first["summary"],
            "track": first["track"],
            "track_distance": first["track_distance"],
            "photos": first["photos"],
        }

    # ── 页面 ──────────────────────────────────────────────────
    @bp.get("/")
    @auth.login_required
    def index():
        return render_template("index.html", base=prefix, asset_version=ASSET_VERSION)

    @bp.get("/sw.js")
    def service_worker():
        # 浏览器离线外壳。脚本路径决定作用域（/exp-survey/sw.js → /exp-survey/），
        # 版本号随 ASSET_VERSION 注入：发版后浏览器才会装新 SW、换新缓存。
        # 不挂登录校验：未登录时也要能装上，否则离线打开时连外壳都没有。
        source = (_LOCAL_DIR / "static" / "sw.js").read_text(encoding="utf-8")
        response = Response(source.replace("__ASSET_VERSION__", ASSET_VERSION),
                            mimetype="application/javascript")
        response.headers["Cache-Control"] = "no-store"
        return response

    @bp.get("/admin/")
    @auth.admin_required
    def admin_page():
        user = auth.current_user()
        return render_template("admin.html", base=prefix, user=user["username"],
                               is_admin=auth.is_admin(user), asset_version=ASSET_VERSION)

    # ── 认证（登录/改密都在 forest-data，这里只读登录态）──────
    @bp.get("/api/me")
    def api_me():
        user = auth.current_user()
        if user is None:
            return jsonify(user=None, login_url=auth.login_url())
        return jsonify(user=user["username"], display_name=user["display_name"],
                       role=user["role"], is_admin=bool(user["is_admin"]),
                       login_url=auth.login_url(), logout_url=auth.logout_url())

    @bp.post("/api/logout")
    def api_logout():
        # 不碰 session：清 cookie 由 forest-data 的 /forest/logout 统一做，
        # 本应用只回地址，避免写出 Path=/exp-survey 的同名 cookie
        return jsonify(ok=True, logout_url=auth.logout_url())

    @bp.post("/api/login")
    def api_login_gone():
        """v1.1 的登录接口已下线。

        旧 WebView 缓存里的 app.js 仍会打这里；以前没人接，返回 404 HTML，
        前端 response.json() 抛 "Unexpected token '<' … is not valid JSON"，
        用户只看到一句"不是有效 JSON"。这里给一份可读的 JSON，把跳转地址也带上。
        """
        return jsonify(
            error="登录已统一到森林门户，请重开应用或点「去登录」",
            login_url=auth.login_url(),
        ), 410

    @bp.get("/admin/api/users")
    @bp.post("/admin/api/users")
    def admin_users_gone():
        return jsonify(error="账号已统一到森林门户，请在门户后台管理"), 410

    @bp.post("/admin/api/users/<path:username>/password")
    def admin_reset_password_gone(username):
        return jsonify(error="账号已统一到森林门户，请在门户后台改密"), 410


    # ── App 接口 ──────────────────────────────────────────────
    @bp.get("/api/projects")
    @auth.login_required
    def projects():
        rows = get_db().execute(
            "SELECT * FROM projects WHERE COALESCE(is_active, 1)=1 ORDER BY uploaded_at DESC"
        ).fetchall()
        return jsonify({"projects": [project_json(row) for row in rows]})

    @bp.post("/api/projects")
    @auth.login_required
    def upload_gone():
        return jsonify(error=f"上传已迁移到管理员后台 {prefix}/admin/，请让管理员操作"), 403

    def project_detail_payload(db, project):
        rows = db.execute(
            "SELECT * FROM subcompartments WHERE project_id = ? ORDER BY source_row",
            (project["id"],),
        ).fetchall()
        # 列表页要显示每个小班已填的样地号，一次查全项目再分组，避免 684 次子查询
        grouped = {}
        for plot in db.execute("""
            SELECT p.id, p.subcompartment_id, p.plot_no, p.survey_json
            FROM plots p JOIN subcompartments s ON s.id = p.subcompartment_id
            WHERE s.project_id = ? ORDER BY p.subcompartment_id, p.id
        """, (project["id"],)).fetchall():
            grouped.setdefault(plot["subcompartment_id"], []).append({
                "id": plot["id"],
                "plot_no": plot["plot_no"],
                "has_survey": survey_filled(load_json(
                    plot["survey_json"],
                    f"样地 id={plot['id']}（{plot['plot_no']} 号）的调查数据", {})),
            })
        result = project_json(project)
        id_column = params_of(project).get("唯一ID列") or "小班号"
        result["subcompartments"] = [
            sub_summary(row, grouped.get(row["id"], []), id_column) for row in rows
        ]
        return result, rows

    @bp.get("/api/projects/<project_id>")
    @auth.login_required
    def project_detail(project_id):
        db = get_db()
        # 已隐藏项目等同不存在（C25）：列表、详情、导出、小班页一起挡住，
        # 否则 App 侧缓存的项目 id 仍能打开「已隐藏」的数据
        project = db.execute(
            "SELECT * FROM projects WHERE id = ? AND COALESCE(is_active, 1) = 1", (project_id,)
        ).fetchone()
        if project is None:
            raise WorkbookError("项目不存在")
        result, _rows = project_detail_payload(db, project)
        return jsonify(result)

    @bp.get("/api/sync/manifest")
    @auth.login_required
    def sync_manifest():
        """离线客户端轻量对账：只回项目 id/filename/revision，不拉正文。"""
        rows = get_db().execute(
            "SELECT * FROM projects WHERE COALESCE(is_active, 1)=1 ORDER BY uploaded_at DESC"
        ).fetchall()
        return jsonify(
            server_version=ASSET_VERSION,
            projects=[{
                "id": row["id"],
                "filename": row["filename"],
                "uploaded_at": row["uploaded_at"],
                "revision": rev_of(row),
            } for row in rows],
        )

    @bp.get("/api/projects/<project_id>/snapshot")
    @auth.login_required
    def project_snapshot(project_id):
        """整项目离线快照（v1.9）：一次取项目 + schema + 全部小班详情。

        详情里的 schema/params 提到顶层一份，避免 1172 个小班重复携带；
        客户端按项目存一份并给每个小班补回 schema/params 后与 GET 详情等价。
        已隐藏项目按不存在处理（C25）。
        """
        db = get_db()
        project = db.execute(
            "SELECT * FROM projects WHERE id = ? AND COALESCE(is_active, 1) = 1", (project_id,)
        ).fetchone()
        if project is None:
            raise WorkbookError("项目不存在")
        payload, rows = project_detail_payload(db, project)
        schema = load_json(project["schema_json"], f"项目「{project['filename']}」的结构")
        params = params_of(project)
        # 旧页面兼容字段（plot/survey/summary/track/photos）与 plots[0] 完全重复，
        # 离线端和 App 都不读它们，却让整包体积翻倍（实测 19MB → 7MB）
        legacy_keys = ("plot", "survey", "summary", "track", "track_distance", "photos")
        details = []
        # 首次固化槽位是写操作：1172 个小班逐个提交就是 1172 次写事务，
        # 合成一个事务由 with db 统一提交（已固化的项目这段只有读，不占写锁）
        with db:
            for row in rows:
                detail = sub_detail(get_subcompartment(row["id"]), defer_write=True)
                for key in legacy_keys:
                    detail.pop(key, None)
                detail.pop("schema", None)
                detail.pop("params", None)
                details.append(detail)
        user = auth.current_user()
        log_audit(
            "project.snapshot", user=user, project_id=project_id,
            target=project["filename"],
            detail={"subcompartments": len(details), "revision": rev_of(project)},
        )
        return jsonify({
            "project": payload,
            "schema": schema,
            "params": params,
            "details": details,
            "revision": rev_of(project),
            "server_version": ASSET_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        })

    @bp.get("/api/projects/<project_id>/export.xlsx")
    @auth.login_required
    def project_export(project_id):
        """全部小班 → 一个 xlsx，每个小班一张 sheet（C18）。"""
        db = get_db()
        project = db.execute(
            "SELECT * FROM projects WHERE id = ? AND COALESCE(is_active, 1) = 1", (project_id,)
        ).fetchone()
        if project is None:
            raise WorkbookError("项目不存在")
        rows = db.execute(
            "SELECT * FROM subcompartments WHERE project_id = ? ORDER BY source_row", (project_id,)
        ).fetchall()
        counts = dict(db.execute("""
            SELECT p.id, COUNT(ph.id) FROM plots p
            JOIN subcompartments s ON s.id = p.subcompartment_id
            LEFT JOIN photos ph ON ph.plot_id = p.id
            WHERE s.project_id = ? GROUP BY p.id
        """, (project_id,)).fetchall())
        by_sub = {}
        for plot in db.execute("""
            SELECT p.* FROM plots p JOIN subcompartments s ON s.id = p.subcompartment_id
            WHERE s.project_id = ? ORDER BY p.subcompartment_id, p.id
        """, (project_id,)).fetchall():
            by_sub.setdefault(plot["subcompartment_id"], []).append(plot)
        sheets = []
        project_params = params_of(project)
        project_label = f"项目「{project['filename']}」"
        for row in rows:
            label = f"小班 id={row['id']}（源表第 {row['source_row']} 行）"
            fields = load_json(row["fields_json"], f"{label}的基础数据")
            species = survey_species(load_json(row["species_json"], f"{label}的树种组成"),
                                     project_params)
            stored = (load_json(row["slots_json"], f"{label}的树种槽位", [])
                      if "slots_json" in row.keys() else [])
            if isinstance(stored, list) and len(stored) == SLOT_COUNT:
                by_name = {item["name"]: item for item in species}
                species = [by_name[name] for name in stored if name in by_name]
            for plot in by_sub.get(row["id"], []):
                plot_label = f"样地 id={plot['id']}（{plot['plot_no']} 号）"
                sheets.append({
                    "source_row": row["source_row"],
                    "fields": fields,
                    "species": species,
                    "plot_no": plot["plot_no"],
                    "survey": load_json(plot["survey_json"], f"{plot_label}的调查数据", {}),
                    "track": load_json(plot["track_json"], f"{plot_label}的轨迹", []),
                    "photo_count": counts.get(plot["id"], 0),
                })
        buffer, sheet_count = build_project_workbook(
            project["filename"],
            load_json(project["schema_json"], f"{project_label}的结构"), sheets)
        stem = Path(project["filename"]).stem or "样地"
        name = f"{stem}_样地明细_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
        app.logger.info("导出项目 %s：%s 张 sheet", project_id, sheet_count)
        log_audit(
            "project.export", user=auth.current_user(), project_id=project_id,
            target=project["filename"], detail={"sheets": sheet_count},
        )
        return send_file(
            buffer, as_attachment=True, download_name=name,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @bp.get("/api/subcompartments/<int:sub_id>")
    @auth.login_required
    def subcompartment_detail(sub_id):
        return jsonify(sub_detail(get_subcompartment(sub_id)))

    def numeric(value, label, integer=False, decimals=None):
        if value is None or value == "":
            return 0 if integer else None
        if isinstance(value, bool):
            raise WorkbookError(f"{label}必须是数字")
        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise WorkbookError(f"{label}必须是数字") from exc
        if not math.isfinite(result) or result < 0 or result > 1000000:
            raise WorkbookError(f"{label}必须在 0 到 1000000 之间")
        if integer:
            if not result.is_integer():
                raise WorkbookError(f"{label}必须是整数")
            return int(result)
        if decimals is not None:
            # v1.9.3：树高最多 1 位小数。不静默四舍五入——前端已按同一规则 round，
            # 服务端仍拒收超精度值，避免绕过页面写进 3.55 这类「看着是 3.6、算材积用 3.55」的数据
            scale = 10 ** decimals
            if abs(result * scale - round(result * scale)) > 1e-9:
                raise WorkbookError(f"{label}最多保留 {decimals} 位小数")
        return result

    # ── 样地：一个小班可以有多块样地（v1.4）──────────────────
    def get_plot(sub_id, plot_id):
        plot = get_db().execute(
            "SELECT * FROM plots WHERE id = ? AND subcompartment_id = ?", (plot_id, sub_id)
        ).fetchone()
        if plot is None:
            raise WorkbookError("样地不存在")
        return plot

    def first_plot(sub_id):
        plot = get_db().execute(
            "SELECT * FROM plots WHERE subcompartment_id = ? ORDER BY id LIMIT 1", (sub_id,)
        ).fetchone()
        if plot is None:
            raise WorkbookError("该小班还没有样地，请先新增样地")
        return plot

    def clean_plot_no(value):
        text = str(value if value is not None else "").strip()
        if not text:
            raise WorkbookError("样地号不能为空")
        if len(text) > 20:
            raise WorkbookError("样地号最多 20 个字符")
        if any(ord(char) < 32 for char in text):
            raise WorkbookError("样地号不能包含换行等控制字符")
        return text

    def next_plot_no(sub_id):
        """默认新样地号：已有纯数字号的最大值 +1，没有就按个数 +1。"""
        numbers = [plot["plot_no"] for plot in plots_of(sub_id)]
        numeric = [int(text) for text in numbers if text.isdigit()]
        candidate = (max(numeric) + 1) if numeric else (len(numbers) + 1)
        while str(candidate) in numbers:
            candidate += 1
        return str(candidate)

    def plot_payload(row, plot_row):
        label = f"小班 id={row['id']}（源表第 {row['source_row']} 行）"
        schema = load_json(row["schema_json"], f"{label}的项目结构")
        all_names = [item["name"]
                     for item in survey_species(
                         load_json(row["species_json"], f"{label}的树种组成"), params_of(row))]
        stored = (load_json(row["slots_json"], f"{label}的树种槽位", [])
                  if "slots_json" in row.keys() else [])
        visible = ([name for name in stored if name]
                   if isinstance(stored, list) and len(stored) == SLOT_COUNT else all_names)
        area = load_json(row["fields_json"], f"{label}的基础数据").get("area")
        return plot_json(plot_row, schema, visible, all_names, area)

    def clean_survey(payload, row):
        if not isinstance(payload, dict):
            raise WorkbookError("调查数据格式不正确")
        label = f"小班 id={row['id']}（源表第 {row['source_row']} 行）"
        schema = load_json(row["schema_json"], f"{label}的项目结构")
        # 白名单 = 样地表全部树种（有材积公式即可存），不只参数里的几种：
        # 参数换过之后老数据里的树种也要能原样回写，不能因为「不在当前候选」就被裁掉
        all_names = list(schema["species"])
        # 槽位树种 = 统计/导出/显示口径；换下槽位的树种数据仍保留在库里，只是不算进汇总（C21/C23）
        stored = (load_json(row["slots_json"], f"{label}的树种槽位", [])
                  if "slots_json" in row.keys() else [])
        visible = ([name for name in stored if name]
                   if isinstance(stored, list) and len(stored) == SLOT_COUNT else all_names)
        raw_trees = payload.get("trees", {})
        raw_cut = payload.get("cut", {})
        if not isinstance(raw_trees, dict) or not isinstance(raw_cut, dict):
            raise WorkbookError("调查数据格式不正确")
        if set(raw_trees) - set(all_names):
            raise WorkbookError("调查数据包含样地表里没有材积公式的树种")
        diameters = {str(value) for value in schema["diameters"]}
        trees = {}
        # 槽位树种必留完整骨架（页面按槽位渲染）；被挤下槽位的候选树种只要有数据就原样保留，
        # 不清空——「换出槽位」只改显示，不等于删数据（C21/C23）
        for name in all_names:
            if name not in visible and name not in raw_trees:
                continue
            source = raw_trees.get(name) or {}
            if not isinstance(source, dict) or set(source) - diameters:
                raise WorkbookError(f"{name} 的胸径项不在固定范围内")
            trees[name] = {}
            for dbh in diameters:
                values = source.get(dbh, {})
                if not isinstance(values, dict):
                    raise WorkbookError(f"{name} {dbh}cm 数据格式不正确")
                trees[name][dbh] = {
                    "height": numeric(values.get("height"), f"{name} {dbh}cm 树高", decimals=1),
                    "count": numeric(values.get("count"), f"{name} {dbh}cm 株数", integer=True),
                }
        if set(raw_cut) - diameters:
            raise WorkbookError("采伐株数包含固定范围外的胸径项")
        cut = {dbh: numeric(raw_cut.get(dbh), f"采伐 {dbh}cm 株数", integer=True) for dbh in diameters}
        survey = {"trees": trees, "cut": cut}
        area = load_json(row["fields_json"], f"{label}的基础数据").get("area")
        return survey, calculate_summary(survey, schema, visible, area)

    def store_plot_survey(sub_id, plot_id):
        user = auth.current_user()
        row = get_subcompartment(sub_id)
        plot = get_plot(sub_id, plot_id)
        # 幂等重放放在存在性校验之后：否则同一个 mutation_id 换个样地重放，
        # 会把上一个样地的响应当成本次结果返回，这次保存静默不落库
        replayed = replayed_response(user, "survey.save")
        if replayed is not None:
            return replayed
        stale = stale_response(
            "survey.save", rev_of(plot),
            lambda: plot_payload(row, get_plot(sub_id, plot_id)),
            f"样地「{plot['plot_no']}」",
            sub_id=sub_id,
        )
        if stale is not None:
            return stale
        survey, summary = clean_survey(request.get_json(silent=True), row)
        db = get_db()
        with db:
            # 版本用 SQL 原子自增后回读：读-改-写绝对值在并发下会让两个写入都落到同一个
            # 版本号上，之后的 X-Base-Revision 就漏检冲突（静默覆盖别人的数据）
            db.execute(
                "UPDATE plots SET survey_json = ?, revision = revision + 1 WHERE id = ?",
                (json.dumps(survey, ensure_ascii=False), plot_id),
            )
            new_revision = rev_of(get_plot(sub_id, plot_id))
            bump_sub(db, sub_id)
            result = {"plot_id": plot_id, "survey": survey, "summary": summary,
                      "has_survey": survey_filled(survey), "revision": new_revision}
            result.update(revision_info(db, sub_id))
            remember_mutation(db, user, "survey.save", result)
        fields = load_json(row["fields_json"], f"小班 id={row['id']} 的基础数据", {})
        log_audit(
            "survey.save", user=user, project_id=row["project_id"], sub_id=sub_id,
            plot_id=plot_id, target=f"{fields.get('number') or row['id']} / 样地 {plot['plot_no']}",
            detail={"has_survey": result["has_survey"],
                    "plot_count": summary.get("plot_count"),
                    "cut_count": summary.get("cut_count"),
                    "total_volume": summary.get("total_volume")},
        )
        return jsonify(result)

    def store_plot_photo(sub_id, plot_id):
        get_subcompartment(sub_id)
        get_plot(sub_id, plot_id)
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            raise WorkbookError("请选择照片")
        content = upload.read()
        if not content.startswith(b"\xff\xd8\xff"):
            raise WorkbookError("请上传压缩后的 JPEG 照片")
        if len(content) > 12 * 1024 * 1024:
            raise WorkbookError("压缩后照片不能超过 12MB")
        try:
            original_size = max(0, int(request.form.get("original_size", len(content))))
        except ValueError as exc:
            raise WorkbookError("原始照片大小不正确") from exc
        filename = f"{uuid.uuid4().hex}.jpg"
        path = Path(app.config["PHOTO_DIR"]) / filename
        path.write_bytes(content)
        created_at = datetime.now(timezone.utc).isoformat()
        db = get_db()

        def insert_photo():
            with db:
                cursor = db.execute(
                    "INSERT INTO photos (subcompartment_id, plot_id, filename, original_size,"
                    " compressed_size, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (sub_id, plot_id, filename, original_size, len(content), created_at),
                )
                # 照片挂在样地下：不同步版本的话，别的设备本地缓存的详情永远刷不出新照片
                bump_plot(db, plot_id, sub_id)
                return cursor

        # 写库失败要撤掉刚落盘的文件：库里没这条记录，删样地时也清不到它（v1.8）
        cursor = discard_on_error(path, insert_photo)
        log_audit(
            "photo.upload", user=auth.current_user(),
            project_id=project_id_of_sub(db, sub_id), sub_id=sub_id, plot_id=plot_id,
            target=f"样地 id={plot_id}", detail={"size": len(content), "photo_id": cursor.lastrowid},
        )
        return jsonify({"photo": {
            "id": cursor.lastrowid,
            "url": f"photos/{cursor.lastrowid}",
            "original_size": original_size,
            "compressed_size": len(content),
            "created_at": created_at,
        }}), 201

    def clean_track_points(payload):
        points = payload.get("points") if isinstance(payload, dict) else None
        if not isinstance(points, list) or len(points) > 20000:
            raise WorkbookError("轨迹点格式不正确或超过 20000 点")
        cleaned = []
        for index, point in enumerate(points, start=1):
            if not isinstance(point, dict):
                raise WorkbookError(f"第 {index} 个轨迹点格式不正确")
            try:
                lat, lng = float(point["lat"]), float(point["lng"])
                timestamp = float(point["timestamp"])
            except (KeyError, TypeError, ValueError) as exc:
                raise WorkbookError(f"第 {index} 个轨迹点缺少有效坐标或时间") from exc
            if not (-90 <= lat <= 90 and -180 <= lng <= 180) or not math.isfinite(timestamp):
                raise WorkbookError(f"第 {index} 个轨迹点坐标或时间超出范围")
            cleaned.append({
                "lat": lat,
                "lng": lng,
                "timestamp": timestamp,
                "accuracy": numeric(point.get("accuracy"), f"第 {index} 个轨迹点精度"),
            })
        return cleaned

    def store_plot_track(sub_id, plot_id):
        user = auth.current_user()
        row = get_subcompartment(sub_id)
        plot = get_plot(sub_id, plot_id)
        replayed = replayed_response(user, "track.save")
        if replayed is not None:
            return replayed
        if not params_of(row)["has_track"]:
            raise WorkbookError("该项目已在「程序参数」中关闭轨迹功能")
        stale = stale_response(
            "track.save", rev_of(plot),
            lambda: plot_payload(row, get_plot(sub_id, plot_id)),
            f"样地「{plot['plot_no']}」",
            sub_id=sub_id,
        )
        if stale is not None:
            return stale
        cleaned = clean_track_points(request.get_json(silent=True))
        distance = haversine_distance(cleaned)
        db = get_db()
        with db:
            db.execute(
                "UPDATE plots SET track_json = ?, revision = revision + 1 WHERE id = ?",
                (json.dumps(cleaned), plot_id),
            )
            new_revision = rev_of(get_plot(sub_id, plot_id))
            bump_sub(db, sub_id)
            result = {"plot_id": plot_id, "points": cleaned,
                      "distance": distance, "revision": new_revision}
            result.update(revision_info(db, sub_id))
            remember_mutation(db, user, "track.save", result)
        fields = load_json(row["fields_json"], f"小班 id={row['id']} 的基础数据", {})
        log_audit(
            "track.save", user=user, project_id=row["project_id"], sub_id=sub_id,
            plot_id=plot_id, target=f"{fields.get('number') or row['id']} / 样地 {plot['plot_no']}",
            detail={"points": len(cleaned), "distance": round(distance, 2)},
        )
        return jsonify(result)

    def plot_gpx(sub_id, plot_id):
        row = get_subcompartment(sub_id)
        plot = get_plot(sub_id, plot_id)
        points = load_json(plot["track_json"],
                           f"样地 id={plot['id']}（{plot['plot_no']} 号）的轨迹", [])
        if not points:
            raise WorkbookError("暂无轨迹可导出")
        gpx = Element("gpx", {
            "version": "1.1", "creator": "中幼林抚育调查",
            "xmlns": "http://www.topografix.com/GPX/1/1",
        })
        trk = SubElement(gpx, "trk")
        number = load_json(
            row["fields_json"],
            f"小班 id={row['id']}（源表第 {row['source_row']} 行）的基础数据"
        ).get("number", str(sub_id))
        SubElement(trk, "name").text = f"轨迹_{number}-{plot['plot_no']}"
        segment = SubElement(trk, "trkseg")
        for point in points:
            node = SubElement(segment, "trkpt", {"lat": str(point["lat"]), "lon": str(point["lng"])})
            taken = datetime.fromtimestamp(point["timestamp"] / 1000, timezone.utc)
            SubElement(node, "time").text = taken.isoformat().replace("+00:00", "Z")
        xml = tostring(gpx, encoding="utf-8", xml_declaration=True)
        return Response(xml, mimetype="application/gpx+xml", headers={
            "Content-Disposition": f"attachment; filename=track_{sub_id}_{plot_id}.gpx"
        })

    @bp.post("/api/subcompartments/<int:sub_id>/plots")
    @auth.login_required
    def add_plot(sub_id):
        user = auth.current_user()
        row = get_subcompartment(sub_id)
        replayed = replayed_response(user, "plot.add")
        if replayed is not None:
            return replayed
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            payload = {}
        raw_uuid = payload.get("client_uuid")
        if raw_uuid in (None, ""):
            client_uuid = ""
        else:
            client_uuid = str(raw_uuid).strip()
            if not MUTATION_RE.match(client_uuid):
                raise WorkbookError("client_uuid 格式不正确（仅允许字母数字和 _ . : -，最长 80）")
        db = get_db()
        if client_uuid:
            existing = db.execute(
                "SELECT * FROM plots WHERE client_uuid = ?", (client_uuid,)
            ).fetchone()
            if existing is not None:
                if existing["subcompartment_id"] != sub_id:
                    raise WorkbookError("client_uuid 已被其他小班的样地占用")
                # 幂等：同一条新增重放（或响应丢失后重试）返回同一块样地
                return jsonify({"plot": plot_payload(row, existing), "idempotent": True})
        plot_no = clean_plot_no(payload.get("plot_no") or next_plot_no(sub_id))
        try:
            with db:
                cursor = db.execute(
                    "INSERT INTO plots (subcompartment_id, plot_no, created_at, revision, client_uuid)"
                    " VALUES (?,?,?,1,?)",
                    (sub_id, plot_no, datetime.now(timezone.utc).isoformat(), client_uuid),
                )
                new_plot_id = cursor.lastrowid
                bump_sub(db, sub_id)
                result = {"plot": plot_payload(row, get_plot(sub_id, new_plot_id))}
                result.update(revision_info(db, sub_id))
                remember_mutation(db, user, "plot.add", result, 201)
        except sqlite3.IntegrityError as exc:
            if client_uuid:
                existing = db.execute(
                    "SELECT * FROM plots WHERE client_uuid = ?", (client_uuid,)
                ).fetchone()
                if existing is not None and existing["subcompartment_id"] == sub_id:
                    return jsonify({"plot": plot_payload(row, existing), "idempotent": True})
            raise WorkbookError(f"该小班已有样地号「{plot_no}」，请换一个号") from exc
        fields = load_json(row["fields_json"], f"小班 id={row['id']} 的基础数据", {})
        log_audit(
            "plot.add", user=user, project_id=row["project_id"], sub_id=sub_id,
            plot_id=result["plot"]["id"],
            target=f"{fields.get('number') or row['id']} / 样地 {plot_no}",
            detail={"plot_no": plot_no, "client_uuid": client_uuid},
        )
        return jsonify(result), 201

    @bp.patch("/api/subcompartments/<int:sub_id>/plots/<int:plot_id>")
    @auth.login_required
    def rename_plot(sub_id, plot_id):
        user = auth.current_user()
        row = get_subcompartment(sub_id)
        plot = get_plot(sub_id, plot_id)
        replayed = replayed_response(user, "plot.rename")
        if replayed is not None:
            return replayed
        stale = stale_response(
            "plot.rename", rev_of(plot),
            lambda: plot_payload(row, get_plot(sub_id, plot_id)),
            f"样地「{plot['plot_no']}」",
            sub_id=sub_id,
        )
        if stale is not None:
            return stale
        payload = request.get_json(silent=True) or {}
        plot_no = clean_plot_no(payload.get("plot_no") if isinstance(payload, dict) else None)
        old_no = plot["plot_no"]
        db = get_db()
        try:
            with db:
                db.execute(
                    "UPDATE plots SET plot_no = ?, revision = revision + 1 WHERE id = ?",
                    (plot_no, plot_id),
                )
                bump_sub(db, sub_id)
                result = {"plot": plot_payload(row, get_plot(sub_id, plot_id))}
                result.update(revision_info(db, sub_id))
                remember_mutation(db, user, "plot.rename", result)
        except sqlite3.IntegrityError as exc:
            raise WorkbookError(f"该小班已有样地号「{plot_no}」，请换一个号") from exc
        fields = load_json(row["fields_json"], f"小班 id={row['id']} 的基础数据", {})
        log_audit(
            "plot.rename", user=user, project_id=row["project_id"], sub_id=sub_id,
            plot_id=plot_id, target=f"{fields.get('number') or row['id']} / 样地 {plot_no}",
            detail={"from": old_no, "to": plot_no},
        )
        return jsonify(result)

    @bp.delete("/api/subcompartments/<int:sub_id>/plots/<int:plot_id>")
    @auth.login_required
    def delete_plot(sub_id, plot_id):
        user = auth.current_user()
        row = get_subcompartment(sub_id)
        # 删除后样地已不存在，重放必须排在 get_plot 之前；但仍要小班存在，
        # 否则同一个 mutation_id 换个小班重放会返回上一次的结果
        replayed = replayed_response(user, "plot.delete")
        if replayed is not None:
            return replayed
        plot = get_plot(sub_id, plot_id)
        stale = stale_response(
            "plot.delete", rev_of(plot),
            lambda: plot_payload(row, plot),
            f"样地「{plot['plot_no']}」",
            sub_id=sub_id,
        )
        if stale is not None:
            return stale
        if len(plots_of(sub_id)) <= 1:
            raise WorkbookError("每个小班至少要保留一个样地")
        db = get_db()
        photos = db.execute("SELECT filename FROM photos WHERE plot_id = ?", (plot_id,)).fetchall()
        with db:
            db.execute("DELETE FROM photos WHERE plot_id = ?", (plot_id,))
            db.execute("DELETE FROM plots WHERE id = ?", (plot_id,))
            bump_sub(db, sub_id)
            remaining = plots_of(sub_id)
            result = {"ok": True, "removed": plot["plot_no"],
                      "plots": [{"id": item["id"], "plot_no": item["plot_no"]}
                                for item in remaining]}
            result.update(revision_info(db, sub_id))
            remember_mutation(db, user, "plot.delete", result)
        for photo in photos:
            (Path(app.config["PHOTO_DIR"]) / photo["filename"]).unlink(missing_ok=True)
        fields = load_json(row["fields_json"], f"小班 id={row['id']} 的基础数据", {})
        log_audit(
            "plot.delete", user=user, project_id=row["project_id"], sub_id=sub_id,
            plot_id=plot_id, target=f"{fields.get('number') or row['id']} / 样地 {plot['plot_no']}",
            detail={"removed": plot["plot_no"], "remaining": len(remaining)},
        )
        return jsonify(result)

    @bp.put("/api/subcompartments/<int:sub_id>/slots")
    @auth.login_required
    def save_slots(sub_id):
        """v1.7：改调查页的树种槽位（列头下拉）。空槽（null）合法，换出槽位不删数据。"""
        user = auth.current_user()
        row = get_subcompartment(sub_id)
        replayed = replayed_response(user, "slots.save")
        if replayed is not None:
            return replayed
        stale = stale_response(
            "slots.save", rev_of(row),
            lambda: sub_detail(get_subcompartment(sub_id)),
            f"小班「{row['id']}」",
            sub_id=sub_id,
        )
        if stale is not None:
            return stale
        payload = request.get_json(silent=True) or {}
        raw = payload.get("slots")
        label = f"小班 id={row['id']}（源表第 {row['source_row']} 行）"
        all_species = survey_species(load_json(row["species_json"], f"{label}的树种组成"),
                                     params_of(row))
        stored_names = set()
        for plot in plots_of(sub_id):
            stored_names.update((load_json(
                plot["survey_json"],
                f"样地 id={plot['id']}（{plot['plot_no']} 号）的调查数据", {}
            ).get("trees") or {}).keys())
        candidates = slot_candidates(
            all_species, load_json(row["schema_json"], f"{label}的项目结构"), stored_names)
        if not isinstance(raw, list) or len(raw) < SLOT_COUNT:
            raise WorkbookError(f"槽位至少 {SLOT_COUNT} 项")
        # 槽位数上限 = max(3, 候选数)：候选只有 2 个时也允许 3 项（含空槽）
        if len(raw) > max(SLOT_COUNT, len(candidates)):
            raise WorkbookError("槽位数量超过了本小班的调查树种上限")
        slots = []
        seen = set()
        for name in raw:
            if name in (None, ""):
                slots.append(None)
                continue
            if not isinstance(name, str) or name not in candidates:
                raise WorkbookError(f"树种「{name}」不在本小班的调查树种里")
            if name in seen:
                raise WorkbookError(f"树种「{name}」不能占两个槽位")
            seen.add(name)
            slots.append(name)
        db = get_db()
        with db:
            db.execute(
                "UPDATE subcompartments SET slots_json = ?, revision = revision + 1 WHERE id = ?",
                (json.dumps(slots, ensure_ascii=False), row["id"]),
            )
            result = sub_detail(get_subcompartment(sub_id), defer_write=True)
            result.update(revision_info(db, sub_id))
            remember_mutation(db, user, "slots.save", result)
        fields = load_json(row["fields_json"], f"{label}的基础数据", {})
        log_audit(
            "slots.save", user=user, project_id=row["project_id"], sub_id=sub_id,
            target=fields.get("number") or f"小班 {sub_id}",
            detail={"slots": slots},
        )
        # 只改显示槽位，不动数据：被换下槽位的树种数据原样留在库里，
        # 统计/导出按槽位过滤；槽位换回来数据还在（换走 ≠ 删除）
        return jsonify(result)

    @bp.put("/api/subcompartments/<int:sub_id>/plots/<int:plot_id>/survey")
    @auth.login_required
    def save_plot_survey(sub_id, plot_id):
        return store_plot_survey(sub_id, plot_id)

    @bp.post("/api/subcompartments/<int:sub_id>/plots/<int:plot_id>/photos")
    @auth.login_required
    def upload_plot_photo(sub_id, plot_id):
        return store_plot_photo(sub_id, plot_id)

    @bp.put("/api/subcompartments/<int:sub_id>/plots/<int:plot_id>/track")
    @auth.login_required
    def save_plot_track(sub_id, plot_id):
        return store_plot_track(sub_id, plot_id)

    @bp.get("/api/subcompartments/<int:sub_id>/plots/<int:plot_id>/track.gpx")
    @auth.login_required
    def export_plot_track(sub_id, plot_id):
        return plot_gpx(sub_id, plot_id)

    # 旧接口（v1.3 及以前的缓存页面）一律落在第一个样地上，不返回 404
    @bp.put("/api/subcompartments/<int:sub_id>/survey")
    @auth.login_required
    def save_survey(sub_id):
        return store_plot_survey(sub_id, first_plot(sub_id)["id"])

    @bp.post("/api/subcompartments/<int:sub_id>/photos")
    @auth.login_required
    def upload_photo(sub_id):
        return store_plot_photo(sub_id, first_plot(sub_id)["id"])

    @bp.put("/api/subcompartments/<int:sub_id>/track")
    @auth.login_required
    def save_track(sub_id):
        return store_plot_track(sub_id, first_plot(sub_id)["id"])

    @bp.get("/api/subcompartments/<int:sub_id>/track.gpx")
    @auth.login_required
    def export_track(sub_id):
        return plot_gpx(sub_id, first_plot(sub_id)["id"])

    @bp.get("/photos/<int:photo_id>")
    @auth.login_required
    def photo_file(photo_id):
        # C25：隐藏项目按「不存在」处理，照片也不能再直链访问
        photo = get_db().execute("""
            SELECT ph.* FROM photos ph
            JOIN subcompartments s ON s.id = ph.subcompartment_id
            JOIN projects pr ON pr.id = s.project_id
            WHERE ph.id = ? AND COALESCE(pr.is_active, 1) = 1
        """, (photo_id,)).fetchone()
        if photo is None:
            raise WorkbookError("照片不存在")
        return send_file(Path(app.config["PHOTO_DIR"]) / photo["filename"], mimetype="image/jpeg")

    # ── 管理员后台 ────────────────────────────────────────────
    def parse_upload(upload):
        if upload is None or not upload.filename:
            raise WorkbookError("请选择要上传的 Excel 文件")
        filename = Path(upload.filename).name
        if Path(filename).suffix.lower() not in (".xlsx", ".xlsm"):
            raise WorkbookError("仅支持 .xlsx 或 .xlsm 文件")
        blob = upload.read()
        if not blob:
            raise WorkbookError("文件为空")
        return filename, blob

    def store_blob(filename, blob):
        ext = Path(filename).suffix.lower()
        stored_name = f"{uuid.uuid4().hex}{ext}"
        path = Path(app.config["UPLOAD_DIR"]) / stored_name
        path.write_bytes(blob)
        return stored_name, path

    def insert_project(filename, stored_name, parsed, uploader):
        project_id = uuid.uuid4().hex
        db = get_db()
        with db:
            db.execute(
                "INSERT INTO projects (id, filename, stored_path, schema_json, uploaded_at,"
                " uploader, params_json, is_active) VALUES (?,?,?,?,?,?,?,1)",
                (project_id, filename, stored_name,
                 json.dumps(parsed["schema"], ensure_ascii=False),
                 datetime.now(timezone.utc).isoformat(), uploader,
                 json.dumps(parsed["params"], ensure_ascii=False)),
            )
            for record in parsed["records"]:
                cursor = db.execute("""
                    INSERT INTO subcompartments
                    (project_id, source_row, data_json, fields_json, species_json)
                    VALUES (?, ?, ?, ?, ?)
                """, (
                    project_id, record["source_row"],
                    json.dumps(record["data"], ensure_ascii=False),
                    json.dumps(record["fields"], ensure_ascii=False),
                    json.dumps(record["species"], ensure_ascii=False),
                ))
                # 默认给每个小班建一块「样地 1」，业务员进来就能填，不用先点新增
                db.execute(
                    "INSERT INTO plots (subcompartment_id, plot_no, created_at) VALUES (?,?,?)",
                    (cursor.lastrowid, "1", datetime.now(timezone.utc).isoformat()),
                )
        return project_id

    @bp.get("/admin/api/projects")
    @auth.admin_required
    def admin_projects():
        user = auth.current_user()
        # 后台必须看见已隐藏的项目，否则隐藏后就没有恢复入口（C25）
        rows = get_db().execute(
            "SELECT * FROM projects ORDER BY COALESCE(is_active, 1) DESC, uploaded_at DESC"
        ).fetchall()
        return jsonify(projects=[{
            **project_json(row),
            "can_overwrite": auth.can_overwrite(user, row["uploader"]),
        } for row in rows])

    @bp.post("/admin/api/projects")
    @auth.admin_required
    def admin_upload():
        filename, blob = parse_upload(request.files.get("file"))
        parsed = parse_blob(filename, blob)
        stored_name, stored_path = store_blob(filename, blob)
        user = auth.current_user()
        # 入库失败就删掉刚落盘的源文件，否则 uploads/ 会积下没有项目引用的 xlsx（v1.8）
        project_id = discard_on_error(
            stored_path,
            lambda: insert_project(filename, stored_name, parsed, user["username"]))
        row = get_db().execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        log_audit(
            "project.upload", user=user, project_id=project_id, target=filename,
            detail={"subcompartments": len(parsed["records"]),
                    "uploader": user["username"]},
        )
        return jsonify(ok=True, project=project_json(row)), 201

    @bp.post("/admin/api/projects/<project_id>/archive")
    @auth.admin_required
    def admin_archive(project_id):
        """软删除（C25）：只置 is_active=0。

        源文件、小班、样地、调查数据、照片、轨迹全部保留；App 列表/详情/导出/小班页
        统一按「不存在」处理，后台「已隐藏」区仍可下载与恢复。物理删除不做，
        因为上传错的文件往往只是选错版本，数据本身仍要能用。
        """
        db = get_db()
        project = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if project is None:
            raise WorkbookError("项目不存在")
        confirm = (request.form.get("confirm") or "").strip()
        if confirm != project["filename"]:
            return jsonify(error="确认名称不一致：请照原样输入要隐藏的项目文件名"), 400
        with db:
            db.execute(
                "UPDATE projects SET is_active=0, revision = COALESCE(revision, 1) + 1"
                " WHERE id=?", (project_id,),
            )
        row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        log_audit(
            "project.archive", user=auth.current_user(), project_id=project_id,
            target=project["filename"], detail={"is_active": 0},
        )
        return jsonify(ok=True, project=project_json(row))

    @bp.post("/admin/api/projects/<project_id>/restore")
    @auth.admin_required
    def admin_restore(project_id):
        """恢复软删除：幂等，已是启用状态也返回成功。"""
        db = get_db()
        project = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if project is None:
            raise WorkbookError("项目不存在")
        with db:
            db.execute(
                "UPDATE projects SET is_active=1, revision = COALESCE(revision, 1) + 1"
                " WHERE id=?", (project_id,),
            )
        row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        log_audit(
            "project.restore", user=auth.current_user(), project_id=project_id,
            target=project["filename"], detail={"is_active": 1},
        )
        return jsonify(ok=True, project=project_json(row))

    # ── 唯一ID列（v1.8.8）：覆盖更新的主键 ───────────────────
    def id_column_of(params):
        """参数「唯一ID列」→ 表头写法（去空白），默认小班号。"""
        value = str((params or {}).get("唯一ID列") or "").strip()
        return value.replace(" ", "") or "小班号"

    def uid_of_record(record, column):
        """一条新记录的覆盖主键：先取配置列，取不到退回小班号（老表没有那列也不至于全算新增）。"""
        return (uid_text((record.get("data") or {}).get(column))
                or uid_text((record.get("fields") or {}).get("number")))

    def old_uid_index(project, columns):
        """库里已有行按唯一ID建索引：{uid: row}。

        列按「本次上传的配置 → 库里存的旧配置 → 小班号」依次尝试：改过参数表但还没覆盖过
        的项目，旧行里没有新列的值，退到旧列才认得出是同一个小班。
        """
        wanted = []
        for column in list(columns) + [id_column_of(params_of(project))]:
            if column and column not in wanted:
                wanted.append(column)
        rows = get_db().execute(
            "SELECT * FROM subcompartments WHERE project_id=? ORDER BY source_row",
            (project["id"],)
        ).fetchall()
        index = {}
        for row in rows:
            label = f"小班 id={row['id']}（源表第 {row['source_row']} 行）"
            data = load_json(row["data_json"], f"{label}的原始行数据")
            fields = load_json(row["fields_json"], f"{label}的基础数据")
            uid = ""
            for column in wanted:
                uid = uid_text(data.get(column))
                if uid:
                    break
            uid = uid or uid_text(fields.get("number"))
            if uid:
                index.setdefault(uid, row)
        return rows, index

    def merge_preview(project, parsed):
        """按「唯一ID列」对齐：匹配上的更新基础数据、保留调查/轨迹/照片；新行追加；旧行不删。"""
        column = id_column_of(parsed["params"])
        uids = [uid_of_record(record, column) for record in parsed["records"]]
        empty = [index + 1 for index, uid in enumerate(uids) if not uid]
        if empty:
            raise WorkbookError(f"新 Excel 第 {empty[0]} 条记录「{column}」为空")
        seen = set()
        duplicates = []
        for uid in uids:
            if uid in seen and uid not in duplicates:
                duplicates.append(uid)
            seen.add(uid)
        if duplicates:
            raise WorkbookError(f"新 Excel「{column}」重复：{'、'.join(duplicates[:5])}")

        old_rows, old_index = old_uid_index(project, [column])
        new_set = set(uids)
        matched = [uid for uid in uids if uid in old_index]
        added = [uid for uid in uids if uid not in old_index]
        kept = [uid for uid in old_index if uid not in new_set]
        return {
            # 前端口径文案用它：「按 XX 匹配」，参数换过列时要让人看得见（v1.8.8）
            "id_column": column,
            "matched": len(matched),
            "added": len(added),
            "kept_old": len(kept),
            "old_total": len(old_rows),
            "new_total": len(uids),
            "added_numbers": added[:10],
            "kept_numbers": sorted(kept)[:10],
        }

    def apply_merge(project, parsed, filename, stored_name):
        db = get_db()
        column = id_column_of(parsed["params"])
        old_rows, old_index = old_uid_index(project, [column])
        next_row = max([row["source_row"] for row in old_rows], default=0)
        with db:
            for record in parsed["records"]:
                uid = uid_of_record(record, column)
                payload = (
                    json.dumps(record["data"], ensure_ascii=False),
                    json.dumps(record["fields"], ensure_ascii=False),
                    json.dumps(record["species"], ensure_ascii=False),
                )
                old = old_index.get(uid)
                if old is not None:
                    # 就地更新：id 不变 → 照片外键、调查数据、轨迹全部保住
                    db.execute(
                        "UPDATE subcompartments SET data_json=?, fields_json=?, species_json=?"
                        " WHERE id=?", (*payload, old["id"]),
                    )
                else:
                    next_row += 1
                    db.execute(
                        "INSERT INTO subcompartments (project_id, source_row, data_json,"
                        " fields_json, species_json) VALUES (?,?,?,?,?)",
                        (project["id"], next_row, *payload),
                    )
            db.execute(
                "UPDATE projects SET filename=?, stored_path=?, schema_json=?, uploaded_at=?,"
                " params_json=?, revision = COALESCE(revision, 1) + 1 WHERE id=?",
                (filename, stored_name,
                 json.dumps(parsed["schema"], ensure_ascii=False),
                 datetime.now(timezone.utc).isoformat(),
                 json.dumps(parsed["params"], ensure_ascii=False), project["id"]),
            )

    def backup_project(project, rows):
        """写库前留一份快照；不提供自动回滚，文件名回给管理员便于人工核对。"""
        name = f"{project['id']}_{datetime.now().strftime('%Y%m%d%H%M%S')}.json"
        Path(app.config["BACKUP_DIR"], name).write_text(json.dumps({
            "project": {key: project[key] for key in project.keys()},
            "subcompartments": [{key: row[key] for key in row.keys()} for row in rows],
        }, ensure_ascii=False), encoding="utf-8")
        return name

    @bp.post("/admin/api/projects/<project_id>/update")
    @auth.admin_required
    def admin_update(project_id):
        db = get_db()
        project = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if project is None:
            raise WorkbookError("项目不存在")
        user = auth.current_user()
        if not auth.can_overwrite(user, project["uploader"]):
            return jsonify(error=(
                f"该项目由「{project['uploader'] or '未知'}」上传，"
                "只有上传人本人或管理员可以覆盖"
            )), 403
        # 已隐藏项目先恢复再覆盖：否则覆盖成功却仍不在 App 列表里，看起来像没生效（C25）
        if "is_active" in project.keys() and not project["is_active"]:
            return jsonify(error="该项目已隐藏，请先在列表里恢复，再覆盖更新"), 400

        filename, blob = parse_upload(request.files.get("file"))
        parsed = parse_blob(filename, blob)
        preview = merge_preview(project, parsed)
        if request.args.get("dry") == "1":
            return jsonify(ok=True, preview=preview)

        confirm = (request.form.get("confirm") or "").strip()
        if confirm != project["filename"]:
            return jsonify(error="确认名称不一致：请照原样输入当前项目文件名"), 400

        stored_name, stored_path = store_blob(filename, blob)
        old_rows = db.execute(
            "SELECT * FROM subcompartments WHERE project_id=?", (project_id,)
        ).fetchall()

        def merge():
            name = backup_project(project, old_rows)
            apply_merge(project, parsed, filename, stored_name)
            return name

        # 覆盖失败：删掉本次落盘的新文件；库里仍指向旧 stored_path，旧文件不能动。
        # 备份快照保留（只读 json，正是人工核对的依据）（v1.8）
        backup = discard_on_error(stored_path, merge)

        old_path = Path(app.config["UPLOAD_DIR"]) / (project["stored_path"] or "")
        if old_path.is_file() and old_path.name != stored_name:
            old_path.unlink(missing_ok=True)

        row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        log_audit(
            "project.update", user=user, project_id=project_id, target=filename,
            detail={"backup": backup, "matched": preview["matched"],
                    "added": preview["added"], "kept_old": preview["kept_old"],
                    "id_column": preview["id_column"]},
        )
        return jsonify(ok=True, preview=preview, project=project_json(row), backup=backup)

    @bp.get("/admin/api/projects/<project_id>/source")
    @auth.admin_required
    def admin_source(project_id):
        db = get_db()
        project = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if project is None:
            raise WorkbookError("项目不存在")
        path = Path(app.config["UPLOAD_DIR"]) / (project["stored_path"] or "")
        if not path.is_file():
            raise WorkbookError("源文件已丢失")
        log_audit(
            "project.source", user=auth.current_user(), project_id=project_id,
            target=project["filename"], detail={"size": path.stat().st_size},
        )
        return send_file(path, as_attachment=True, download_name=project["filename"])

    # ── 操作日志查询（v1.9，仅管理员）────────────────────────
    @bp.get("/admin/api/audit-logs")
    @auth.admin_required
    def admin_audit_logs():
        try:
            limit = int(request.args.get("limit", 100))
        except (TypeError, ValueError):
            limit = 100
        before_raw = request.args.get("before_id")
        try:
            before_id = int(before_raw) if before_raw else None
        except (TypeError, ValueError):
            before_id = None
        logs = audit.query_logs(
            get_db(),
            limit=max(1, min(500, limit)),
            actor=(request.args.get("actor") or "").strip(),
            project_id=(request.args.get("project_id") or "").strip(),
            action=(request.args.get("action") or "").strip(),
            before_id=before_id,
        )
        return jsonify(logs=logs, limit=limit)

    # ── 错误处理 ──────────────────────────────────────────────
    @app.errorhandler(WorkbookError)
    def workbook_error(error):
        return jsonify({"error": str(error)}), 400

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_error):
        return jsonify({"error": "上传文件不能超过 36MB"}), 413

    @app.after_request
    def no_cache_html(response):
        # 发版后必须拿新页面；静态资源（带版本查询串）不受影响
        if response.mimetype == "text/html":
            response.headers["Cache-Control"] = "no-cache"
        if (request.path or "").startswith("/static/") and request.args.get("v"):
            # 带 ?v= 的资源内容随版本变，可长缓存：WebView 才不会拿旧 app.js
            response.headers["Cache-Control"] = "public, max-age=604800"
        # 清历史残留：v1.1 及以前把 session cookie 写在 Path=/exp-survey，与 forest-data
        # 的 Path=/ 同名。浏览器"最长路径优先"→ 登出不掉、换账号串号（hqz-survey H9）。
        if prefix:
            response.delete_cookie("session", path=prefix,
                                   secure=True, samesite="Lax")
        return response

    app.register_blueprint(bp)
    return _EmptyPathFix(app)


app = create_app()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
