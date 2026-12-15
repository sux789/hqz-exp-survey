# -*- coding: utf-8 -*-
"""操作日志（v1.9 离线版）。

每条写操作落一条 `audit_log`：
- actor 来自登录态（auth.current_user() 的 username），不信客户端自报；
- 在线操作 `at` 是服务器收到的时间；离线回放额外带 `client_at`（实际发生时刻）与
  `client_mutation_id`（幂等键），同一 mutation 重试不会记成两条；
- `detail_json` 只存摘要（株数、槽位、改动点），不整份抄调查数据/轨迹，避免日志库膨胀；
- 写日志失败绝不能影响业务写入：`log_event` 自己吞掉 sqlite3.Error 并返回 False，
  由调用方决定是否记应用日志。
"""

from datetime import datetime, timezone
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    sub_id INTEGER,
    plot_id INTEGER,
    target TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    client_mutation_id TEXT NOT NULL DEFAULT '',
    client_at TEXT NOT NULL DEFAULT '',
    device_id TEXT NOT NULL DEFAULT '',
    client_version TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'online',
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    ok INTEGER NOT NULL DEFAULT 1,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_log(actor, at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_project ON audit_log(project_id, at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_audit_mutation
    ON audit_log(client_mutation_id) WHERE client_mutation_id <> '';
"""

COLUMNS = (
    "at", "actor", "role", "action", "project_id", "sub_id", "plot_id",
    "target", "detail_json", "client_mutation_id", "client_at", "device_id",
    "client_version", "source", "ip", "user_agent", "ok", "error",
)


def _now():
    return datetime.now(timezone.utc).isoformat()


def log_event(db, *, actor, action, role="", project_id="", sub_id=None,
              plot_id=None, target="", detail=None, client_mutation_id="",
              client_at="", device_id="", client_version="", source="online",
              ip="", user_agent="", ok=True, error=""):
    """尽力写一条日志；失败返回 False，不抛异常（不影响业务数据）。"""
    try:
        detail_text = json.dumps(detail or {}, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        detail_text = "{}"
    row = (
        _now(), str(actor or ""), str(role or ""), str(action or ""),
        str(project_id or ""), sub_id if isinstance(sub_id, int) else None,
        plot_id if isinstance(plot_id, int) else None, str(target or "")[:200],
        detail_text[:8000], str(client_mutation_id or "")[:80],
        str(client_at or "")[:40], str(device_id or "")[:64],
        str(client_version or "")[:40], str(source or "online"),
        str(ip or "")[:64], str(user_agent or "")[:240],
        1 if ok else 0, str(error or "")[:500],
    )
    try:
        with db:
            db.execute(
                f"INSERT OR IGNORE INTO audit_log ({', '.join(COLUMNS)})"
                f" VALUES ({', '.join('?' for _ in COLUMNS)})",
                row,
            )
        return True
    except sqlite3.Error:
        return False


def query_logs(db, limit=100, actor="", project_id="", action="", before_id=None):
    sql = "SELECT * FROM audit_log WHERE 1=1"
    params = []
    if actor:
        sql += " AND actor = ?"
        params.append(actor)
    if project_id:
        sql += " AND project_id = ?"
        params.append(project_id)
    if action:
        sql += " AND action = ?"
        params.append(action)
    if before_id:
        sql += " AND id < ?"
        params.append(int(before_id))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(500, int(limit))))
    rows = db.execute(sql, params).fetchall()
    logs = []
    for row in rows:
        item = {key: row[key] for key in row.keys()}
        try:
            item["detail"] = json.loads(item.pop("detail_json") or "{}")
        except (TypeError, ValueError):
            item["detail"] = {}
        item["ok"] = bool(item.get("ok"))
        logs.append(item)
    return logs
