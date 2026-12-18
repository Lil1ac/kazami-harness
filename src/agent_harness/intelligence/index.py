"""按登记仓库及 Git blob 增量解析源码。索引只保存行号与静态符号，不执行项目代码。"""

import hashlib
import json
from pathlib import PurePosixPath
import re
from uuid import uuid4

from agent_harness.composition import resolve
from agent_harness.intelligence.symbols import matches
from agent_harness.projects.integration_files import git
from agent_harness.storage.sessions import payload_digest
from agent_harness.web.file_references import FileReferenceSource
from agent_harness.web.project_catalog import project_config
from agent_harness.work.tasks import TaskError, encode, now

PARSER = "python-ast-v3"  # 解析规则变化时废弃旧索引，禁止混用同一 blob 的不同语义。
MAX_SOURCE = 512 * 1024  # 单个源码文件的索引字节上限。


def sources(source: FileReferenceSource) -> tuple[list, int]:
    """枚举 source 固定树中可读文本，限制总量及文件数，返回可用清单和跳过数。"""
    rows, skipped, size = [], 0, 0
    listing = source._git(["ls-tree", "-rlz", source.commit])
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        info, raw = entry.split(b"\t", 1)
        mode, kind, oid, length = info.split()
        if mode not in {b"100644", b"100755"} or kind != b"blob":
            continue
        try:
            path = raw.decode()
            source._path(path)
        except (TaskError, UnicodeError):
            continue
        if PurePosixPath(path).suffix.lower() not in {".py", ".pyi", ".js", ".ts", ".tsx", ".jsx", ".vue", ".java", ".go", ".rs", ".md", ".txt", ".cs", ".c", ".cpp", ".h", ".json", ".toml", ".sql", ".yml", ".yaml"}:
            continue
        if int(length) > MAX_SOURCE or size + int(length) > 16 * 1024**2 or len(rows) >= 1500:
            skipped += 1
            continue
        size += int(length)
        rows.append((path, oid.decode(), int(length)))
    return rows, skipped


def investigate(manager, question) -> dict:
    """只读调查 question 指定的固定提交，返回可回读命中；manager 提供装配、授权及缓存。"""
    book = manager.issue_book
    preset = book.preset(question.project_id)
    _, commit, _ = manager.projects._inspect_base(preset, question.ref)
    source = FileReferenceSource(manager, preset.path, preset.id, commit)
    provider = resolve(project_config(manager.run_config, preset)).snapshot()["services"]["workspace.search"]
    if provider not in {"search.text", "search.python"}:
        raise TaskError("unsupported_provider", "当前检索器未提供固定版本调查能力。")
    indexer = manager.plan.get("workspace.symbols")
    repo = payload_digest(source.identity[:-1])
    manifest, skipped = sources(source)
    data = git(preset.path, "cat-file", "--batch", data="".join(oid + "\n" for _, oid, _ in manifest).encode())
    tokens = re.findall(r"[A-Za-z_][A-Za-z_0-9.]*|[\u4e00-\u9fff]{2,}", question.query)[:12]
    if not tokens:
        raise TaskError("invalid_query", "请输入函数名、异常名或关键词。")
    target = max(tokens, key=len).split(".")[-1]
    hits, definitions, pending = [], {}, {}
    pos, cached, fallback = 0, 0, 0
    with book.store.transaction() as db:
        cache = {r[0]: r[1] for r in db.execute("SELECT blob,body FROM issue_index WHERE repo=? AND parser=?", (repo, PARSER))}
    for path, oid, length in manifest:
        end = data.index(b"\n", pos)
        if data[pos:end].decode() != f"{oid} blob {length}":
            raise TaskError("source_changed", "源码对象大小或版本发生变化，请重新核对。")
        raw = data[end + 1:end + 1 + length]
        pos = end + 2 + length
        if b"\0" in raw:
            continue
        try:
            content = raw.decode()
        except UnicodeError:
            skipped += 1
            continue
        lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        parsed = {"rows": [], "partial": False}
        python = path.endswith((".py", ".pyi")) and provider == "search.python"
        if python:
            try:
                parsed = json.loads(cache[oid])
                if (not isinstance(parsed.get("rows"), list) or not isinstance(parsed.get("partial"), bool)
                        or any(not isinstance(r, list) or len(r) != 6 or type(r[0]) is not int or not 1 <= r[0] <= len(lines)
                               or not all(isinstance(v, str) for v in r[1:5]) or type(r[5]) is not bool for r in parsed["rows"])):
                    raise ValueError
                cached += 1
            except (KeyError, ValueError, TypeError, AttributeError):
                parsed = indexer(content)
                pending[oid] = encode(parsed)
            fallback += int(parsed["partial"])
        tests = bool(re.search(r"(^|/)(tests?/|test_)|(_test\.py|\.spec\.\w+)$", path))
        candidates = []
        for row in parsed["rows"]:
            number, kind, name, resolved, caller, unsure = row
            if kind == "definition":
                definitions[name] = definitions.get(name, 0) + 1
            if matches(question.mode, target, row, tests):
                candidates.append((number, kind, resolved, caller, unsure))
        if (not python or parsed["partial"] or question.mode in {"search", "tests", "impact"}) and (question.mode != "tests" or tests):
            occupied = {row[0] for row in candidates}
            for number, line in enumerate(lines, 1):
                if number not in occupied and any(word in line for word in tokens):
                    candidates.append((number, "text", "", "", True))
        skipped += max(0, len(candidates) - 80)
        for number, kind, name, caller, uncertain in candidates[:80]:
            if len(hits) >= 500:
                skipped += 1
                break
            hits.append({"path": path, "line": number, "kind": kind, "symbol": name, "caller": caller, "test": tests,
                         "uncertain": uncertain, "digest": hashlib.sha256(raw).hexdigest()})
    if pending:
        with book.store.transaction() as db:
            db.executemany("INSERT OR REPLACE INTO issue_index VALUES (?,?,?,?)",
                           [(repo, oid, PARSER, body) for oid, body in pending.items()])
    hits.sort(key=lambda h: (h["kind"] == "text", h["uncertain"], h["path"], h["line"]))
    for hit in hits:
        if definitions.get(hit["symbol"].split(".")[-1], 0) > 1:
            hit["uncertain"] = True
    return {"id": str(uuid4()), "at": now(), "commit": commit, "repo": repo, "project_id": preset.id,
            "provider": provider, "query": question.query, "mode": question.mode, "hypothesis": question.hypothesis,
            "hits": hits[:100], "limited": skipped > 0 or len(hits) > 100, "cached": cached, "indexed": len(pending),
            "skipped": skipped, "fallback": fallback, "share": question.share}


def read_source(manager, investigation: dict, index: int) -> dict:
    """按 investigation 的第 index 项复核登记目录、权限和版本，返回目标行上下各八行。"""
    preset = manager.issue_book.preset(investigation["project_id"])
    source = FileReferenceSource(manager, preset.path, preset.id, investigation["commit"])
    if payload_digest(source.identity[:-1]) != investigation["repo"] or not 0 <= index < len(investigation["hits"]):
        raise TaskError("reference_stale", "仓库已变化或源码引用无效。")
    hit = investigation["hits"][index]
    source._path(hit["path"])
    raw = source._read(hit["path"])
    if hashlib.sha256(raw).hexdigest() != hit["digest"]:
        raise TaskError("reference_stale", "无法核对历史源码。")
    start = max(1, hit["line"] - 8)
    return {"start": start, "lines": raw.decode().replace("\r\n", "\n").replace("\r", "\n").split("\n")[start - 1:hit["line"] + 8]}
