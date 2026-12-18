"""从已完成的公开仓库试次读取补丁、基线归档、目标与回归证据。只处理文本，不执行历史指令。"""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile

HERE = Path(__file__).resolve().parent  # 只存抽样方法、人工可审阅的证据注释和脚本。
ROOT = HERE.parents[1]  # Kazami 项目根目录。
HOME = ROOT/".runtime/pr-review-v1"  # 原始候选和测试证据，不对外发布。
PUBLIC = ROOT/"output/pr-review-v1"  # 汇总与脱敏索引。
ARCHIVES = ("baseline-v1","study-v5","abc-v1","bc-v1")  # 只读已经结束且已公开的批次。
sys.path.insert(0,str(ROOT/"evals/rsi-v1"))
import roster as r
import prepare as prep

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")  # Git 闭合行区间的开始标记。
HEADER = re.compile(r"^diff --git a/([^\s]+) b/\1$",re.M)  # 不解析改名、带引号路径或歧义头。


def candidates():
    """枚举已归档且能以摘要及独立测试双重确认的历史输出，按原文件字节去重，返回本地索引。"""
    seen = set()
    excluded = set(r.registry()["catalog"])
    selected = []
    for name in ARCHIVES:
        for file in sorted((ROOT/".runtime"/name/"trials").glob("*/result.json")):
            row = r.read(file)
            x = row["public"]
            key = x["case"]
            if key in excluded or not r.KEY.fullmatch(key) or not x["valid"] or not x["patch"]:
                continue
            root = file.parent/"r/.evaluations"/x["report"]
            patch = root/"grades"/row["run"]/"candidate.patch"
            official = patch.with_name("official.json")
            source = root/"environments"/key/"source.tar"
            if not patch.is_file() or not official.exists() or not source.exists() or not patch.stat().st_size:
                continue
            fingerprint = r.digest(patch)
            if fingerprint in seen:
                continue
            result = r.read(official)
            if fingerprint != x["patch"] or not result.get("patch_successfully_applied"):
                continue
            r.require(x["resolved"] == result["resolved"] and file.parent.name == row["run"],"评分与归档不一致")
            origin = root/"environments"/key/"record.json"
            record = r.read(origin)
            r.require(record["instance_id"] == key and key not in excluded, "留出集污染")
            if not result.get("tests_status"):
                continue
            tests = result["tests_status"]
            if any(set(tests[group]["success"]+tests[group]["failure"]) != set(json.loads(record[group]))
                   for group in ("FAIL_TO_PASS","PASS_TO_PASS")):
                continue
            seen.add(fingerprint)
            selected.append(dict(key=key,sha=fingerprint,archive=name,run=row["run"],folder=root.relative_to(ROOT).as_posix(),
                                 correct=x["resolved"],bytes=patch.stat().st_size,official=r.digest(official),
                                 record=r.digest(origin)))
    return selected


def parts(text):
    """按文件拆分 text，存在重命名、二进制或不可解析路径时拒绝整份候选。"""
    sections = list(HEADER.finditer(text))
    r.require(sections and len(sections)==text.count("diff --git ") and text.startswith("diff --git "), "文件头不唯一")
    files = {}
    for i,match in enumerate(sections):
        path = match[1]
        r.require(not PurePosixPath(path).is_absolute() and ".." not in PurePosixPath(path).parts
                  and "\\" not in path and path not in files,"文件路径异常或重复")
        end = sections[i+1].start() if i+1<len(sections) else len(text)
        body = text[match.start():end].splitlines(keepends=True)
        r.require(any(HUNK.match(s) for s in body),"缺少文本补丁")
        files[path] = body
    return files


def apply_lines(content, body):
    """在内存中精确核对 body 的上下文、原版 content 和行号，返回候选及改动区间，不使用模糊匹配。"""
    lines = content.splitlines(keepends=True)
    out, changes = [],[]
    at = 0
    i = 0
    while i<len(body):
        header = HUNK.match(body[i])
        i += 1
        if not header:
            continue
        start, old, after, new = (int(v) if v is not None else 1 for v in header.groups())
        first = start-int(old>0)
        r.require(at <= first <= len(lines),"原版区间越界")
        out.extend(lines[at:first])
        at = first
        before = len(out)
        r.require(before==after-int(new>0),"候选行号不一致")
        while i<len(body) and not HUNK.match(body[i]):
            raw = body[i]
            i += 1
            op, value = raw[:1],raw[1:]
            if i<len(body) and body[i].startswith("\\ No newline"):
                value=value.removesuffix("\n")
                i+=1
            r.require(op in (" ","-","+"),"无法解释的补丁行")
            if op in (" ","-"):
                r.require(at<len(lines) and lines[at]==value,"补丁上下文不符")
                at += 1
            if op in (" ","+"):
                out.append(value)
            if op in ("-","+"):
                changes.append((op, len(out) if op=="+" else at, value.strip()))
        r.require(at-first==old and len(out)-before==new,"补丁长度不符")
    return "".join(out+lines[at:]),changes


def rebuild(source, patch):
    """只读 source Git 归档中 patch 涉及的普通文件，返回前后版本和编辑行。禁止提取到文件系统。"""
    source_files, candidate, edits = {},{},{}
    pieces = parts(patch)
    need = {name for name,body in pieces.items() if "--- /dev/null\n" not in body}
    with tarfile.open(source,mode="r:") as stream:
        for item in stream:
            if item.name in need:
                r.require(item.isfile() and item.size <= 3000000,"文件不是普通文本或过大")
                source_files[item.name] = stream.extractfile(item).read().decode("utf8")
                need.remove(item.name)
                if not need:
                    break
    r.require(not need, "基线缺失文件")
    for name,body in pieces.items():
        result,edits[name] = apply_lines(source_files.get(name,""),body)
        if "+++ /dev/null\n" not in body:
            candidate[name] = result
    return dict(source=source_files,candidate=candidate),edits


def original(row):
    """按 row 的原归档路径复核三份原件，返回题面、补丁、原始测试和源码路径。"""
    base = ROOT/row["folder"]
    path = base/"grades"/row["run"]/"candidate.patch"
    official = path.with_name("official.json")
    issue = base/"environments"/row["key"]/"record.json"
    r.require(base.resolve().is_relative_to(ROOT/".runtime") and r.digest(path)==row["sha"]
              and r.digest(official)==row["official"] and r.digest(issue)==row["record"],"原件发生变化")
    return r.read(issue),path.read_bytes().decode("utf-8"),r.read(official),issue.with_name("source.tar")


def inventory():
    """建立可复查的标签工作目录，原始材料不进入可发布索引。"""
    pool = candidates()
    compact,discards = [],[]
    for i,row in enumerate(pool):
        record,patch,official,src = original(row)
        try:
            bundle,changes = rebuild(src,patch)
        except (ValueError,UnicodeError,tarfile.TarError) as error:
            discards.append(dict(sha=row["sha"],reason=str(error)[:100]))
            continue
        stats=official["tests_status"]
        failures = [name for group in ("FAIL_TO_PASS","PASS_TO_PASS") for name in stats[group]["failure"]]
        compact.append(dict(**row,index=i,failures=failures,changes=changes))
    r.put(HOME/"discard.json",discards)
    r.put(HOME/"inventory.json",compact)
    print("可用",len(compact),Counter(x["correct"] for x in compact),"排除",len(discards))


if __name__=="__main__":
    inventory()
