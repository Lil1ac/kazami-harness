"""在现有 WorkStore 事务中维护外部对象、作业回执和版本。"""

import hashlib
import json
from uuid import uuid4

from agent_harness.work.tasks import TaskError, encode, now


TABLES = ("forge_connections", "repository_bindings", "tapd_bindings", "external_issues", "external_revisions",
          "external_events", "sync_cursors", "publications", "publication_steps", "pull_requests",
          "ci_checks", "ci_evidence", "handoffs", "forge_notices", "forge_rules", "forge_actions",
          "tapd_rules", "intake_orders")
# 表名来自模块常量。外部 ID 一律作为绑定值，绝不拼入 SQL。


def initialize(store):
    """首次挂载 store 时建立查询索引，后续只保存本地关联和有界投影。"""
    with store.transaction() as db:
        for table in TABLES:
            db.execute(f"CREATE TABLE IF NOT EXISTS {table}(id TEXT PRIMARY KEY, project TEXT, issue TEXT, body TEXT NOT NULL)")
            db.execute(f"CREATE INDEX IF NOT EXISTS ix_{table} ON {table}(project,issue)")


def digest(*parts):
    """按稳定 JSON 为 parts 生成版本或业务动作指纹，不纳入凭据。"""
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def get(db, table, key, required=False):
    """从 db 的 table 获取 key 的独立副本，required 时缺失会拒绝后续操作。"""
    row = db.execute(f"SELECT body FROM {table} WHERE id=?", (str(key),)).fetchone()
    if not row and required:
        raise TaskError("forge_missing", "远端关联或记录已不存在，请刷新。")
    return json.loads(row[0]) if row else None


def put(db, table, key, data, *, insert=False):
    """保存 data 到 db，insert 为真时重复 key 不覆盖且返回 False。"""
    value = {**data, "id": str(key), "at": now()}
    tail = "DO NOTHING" if insert else "DO UPDATE SET project=excluded.project,issue=excluded.issue,body=excluded.body"
    result = db.execute(f"INSERT INTO {table} VALUES(?,?,?,?) ON CONFLICT(id) {tail}",
                        (str(key), value.get("project"), value.get("issue"), encode(value)))
    return value if result.rowcount else False


def rows(db, table, project=None, issue=None, limit=100):
    """按插入倒序取 table 的有界历史，None 不限制对应归属，limit 为最大条数。"""
    filters, params = [], []
    for field, value in (("project", project), ("issue", issue)):
        if value is not None:
            filters.append(field + "=?")
            params.append(str(value))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    return [json.loads(r[0]) for r in db.execute(f"SELECT body FROM {table}{where} ORDER BY rowid DESC LIMIT ?",
                                                (*params, limit))]


def notice(db, issue, reason, title, detail, run=None):
    """给 issue 写入按版本和原因 reason 去重的通知，run 仅供点击后定位候选。"""
    return put(db, "forge_notices", digest(issue, reason), dict(issue=issue, title=title, detail=detail[:450],
               run=run, read=False, shown=False, native_id=str(uuid4())), insert=True)
