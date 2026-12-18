"""工单题库与实验记录。SQLite 只保存索引和有界 JSON，源文件按内容去重。"""

import json
import hashlib
import zlib
from uuid import uuid4

from agent_harness.work.tasks import TaskError, encode, now
from .engine import fingerprint


def require(ok, message):
    """当业务前提 ok 不成立时抛出可展示的 message。"""
    if not ok:
        raise TaskError("evaluation_conflict", message)


def initialize(store):
    """在 store 初始化评测文档和内容表，不触碰历史批次文件。"""
    with store.transaction() as db:
        db.execute("CREATE TABLE IF NOT EXISTS lab_records(kind TEXT,id TEXT,body TEXT,PRIMARY KEY(kind,id))")
        db.execute("CREATE TABLE IF NOT EXISTS lab_content(hash TEXT PRIMARY KEY, data BLOB)")


def put(db, kind, value):
    """在事务 db 写入 kind 分类下的 value，返回带更新时间的完整文档。"""
    row = dict(value, id=value.get("id") or str(uuid4()), updated=now())
    db.execute(
        "INSERT INTO lab_records VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET body=excluded.body",
        (kind, row["id"], encode(row)),
    )
    return row


def get(db, kind, key, required=True):
    """读取 db 里 kind 下的 key；required 为假时未找到返回 None。"""
    row = db.execute("SELECT body FROM lab_records WHERE kind=? AND id=?", (kind, str(key))).fetchone()
    if row:
        return json.loads(row[0])
    require(not required, "评测记录不存在，或已移除。")


def rows(db, kind):
    """返回 db 中 kind 对应的文档，最近创建的在前。"""
    return [
        json.loads(r[0])
        for r in db.execute("SELECT body FROM lab_records WHERE kind=? ORDER BY rowid DESC", (kind,))
    ]


def save_content(db, value):
    """将 value 的规范 JSON 压缩并存入 db，返回可复核的内容指纹。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    key = hashlib.sha256(raw).hexdigest()
    if not db.execute("SELECT 1 FROM lab_content WHERE hash=?", (key,)).fetchone():
        db.execute("INSERT INTO lab_content VALUES (?,?)", (key, zlib.compress(raw, 3)))
    return key


def content(db, key):
    """读取 db 中 key 指向的私有数据；丢失、损坏或校验失败时停止。"""
    row = db.execute("SELECT data FROM lab_content WHERE hash=?", (key,)).fetchone()
    require(row, "缺少冻结材料。")
    try:
        raw = zlib.decompress(row[0])
        require(hashlib.sha256(raw).hexdigest() == key, "材料指纹不一致。")
        return json.loads(raw)
    except (ValueError, zlib.error):
        raise TaskError("evaluation_corrupt", "冻结材料损坏。") from None


def register(db, draft, bundle, *, previous=None, duplicate=False):
    """核对 draft 的题族分区与旧版 previous，分离保存 bundle；duplicate 时创建同源草稿。"""
    require(draft.family.strip() and draft.title.strip(), "标题与题族不能为空。")
    family = draft.family.strip().casefold()
    data = draft.model_dump(mode="json", exclude={"revision"})
    data["family"] = family
    identity = fingerprint([data["project"], bundle["base"], bundle.get("query") or bundle["hidden"]])
    if previous:
        require(previous["revision"] == draft.revision, "题目已修改，请重新打开。")
        require(previous["family"] == family and previous["split"] == draft.split, "既有题目不得更改题族和划分。")
    for item in rows(db, "case"):
        same = (
            item["family"] == family
            or item["origin"] == identity
            or (data["issue"] and data["issue"] == item["draft"]["issue"])
        )
        require(not same or item["split"] == draft.split, "同源缺陷不能跨开发集与留出集。")
        require(not same or item["family"] == family, "同一来源须使用原题族。")
    artifacts = {k: save_content(db, v) for k, v in bundle.items()}
    lineage = previous["lineage"] if previous and not duplicate else str(uuid4())
    version = previous["version"] + 1 if previous and not duplicate else 1
    if previous and not duplicate:
        put(db, "case", dict(previous, archived=True))
    rev = fingerprint([data, artifacts, lineage, version])
    return put(
        db,
        "case",
        dict(
            draft=data,
            artifacts=artifacts,
            revision=rev,
            origin=identity,
            family=family,
            lineage=lineage,
            version=version,
            title=data["title"],
            split=draft.split,
            project=draft.project,
            category=draft.category,
            difficulty=draft.difficulty,
            archived=False,
            mode="search" if bundle.get("query") else "validation",
            preflight=None,
        ),
    )


def unpack(db, item):
    """从 db 解出 item 的完整私有材料并校验所见题目版本。"""
    require(
        fingerprint([item["draft"], item["artifacts"], item["lineage"], item["version"]]) == item["revision"],
        "题目指纹已变化。",
    )
    return {k: content(db, v) for k, v in item["artifacts"].items()}


def public_case(item):
    """返回题目列表条目，排除私有标注、评分脚本和参考补丁。"""
    return {k: v for k, v in item.items() if k not in {"draft", "artifacts", "origin"}}
