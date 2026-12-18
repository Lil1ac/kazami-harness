"""从校验完整的补丁构造审阅锚点；任意两版比较都按保存的树，不读取当前文件。"""

import hashlib
from pathlib import Path
import re
from uuid import UUID

from agent_harness.projects import ProjectError
from agent_harness.storage.sessions import payload_digest
from agent_harness.work.tasks import TaskError


def hunks(raw: bytes, paths: list[str], digest: str) -> list:
    """按完整 raw 和 Git 返回的 paths 切分代码块，digest 绑定当前补丁，保留无文本变更。"""
    parts = re.split(rb"(?m)^diff --git ", raw)[1:]
    if len(parts) != len(paths):
        raise TaskError("diff_incomplete", "完整补丁与变更文件数量不一致，无法安全定位。")
    result = []
    for path, block in zip(paths, parts):
        text = block.decode("utf-8", errors="replace")
        chunks = re.split(r"(?m)(?=^@@ -\d+)", text)
        header = chunks[0]
        old = next((s[12:] for s in header.splitlines() if s.startswith("rename from ")), path)
        for part in chunks[1:] or [header]:
            match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", part)
            old_start, old_count, new_start, new_count = [int(x) for x in match.groups("1")] if match else [0] * 4
            binary = "GIT binary patch" in header or "Binary files " in header
            content = "二进制内容请查看完整补丁" if binary else part
            context = payload_digest([path, "\n".join(part.splitlines()[1:])])
            anchor = payload_digest([digest, path, old, old_start, new_start, context])
            label = "二进制变更" if binary else "文件移动" if old != path else (
                "回归测试" if re.search(r"(^|/)(tests?/|test_)|(_test\.py|\.(spec|test)\.)", path) else "未归组")
            result.append(dict(anchor=anchor, path=path, old_path=old, old=old_start, new=new_start,
                               old_count=old_count, new_count=new_count, context=context, group=label,
                               text=content, binary=binary))
    return result


def candidate(manager, value: dict, identifier: UUID):
    """核对 identifier 的工单归属和项目身份，返回运行视图与已验证的候选信息。"""
    if not any(row["run_id"] == str(identifier) for row in value["runs"]):
        raise TaskError("foreign_candidate", "请选择本工单的候选。")
    policy = manager.run_config.permission_policy
    if policy.read != "allow" or "." not in policy.read_roots:
        raise TaskError("permission_denied", "完整审阅需要项目根目录读取权限。")
    view = manager.get_run(identifier)
    if (not view.issue or str(view.issue.id) != value["id"] or not view.project or view.active or
            view.project.snapshot_status != "ready" or view.project.base_commit != value["base_commit"]):
        raise TaskError("candidate_missing", "该轮尚未生成可核对的候选补丁。")
    preset = manager.issue_book.preset(value["project_id"])
    owned = manager.projects._ownership(identifier)
    from agent_harness.projects.integration_files import identity
    if (str(preset.path) != view.project.repository or identity(preset.path) != owned["source_identity"]
            or identity(Path(owned["common_git_dir"])) != owned["common_identity"]):
        raise TaskError("source_stale", "候选与登记仓库身份不一致。")
    return view, owned


def compare(manager, value: dict, identifier: UUID, previous: UUID | None = None) -> dict:
    """比较 value 中 identifier 的候选与 previous；省略 previous 时展示完整原始补丁。"""
    view, owned = candidate(manager, value, identifier)
    try:
        original = manager.projects.patch_path(identifier).read_bytes()
        if hashlib.sha256(original).hexdigest() != owned["patch_sha256"]:
            raise TaskError("patch_changed", "原始补丁校验失败。")
        if previous is None:
            raw = original
            paths = [item.path for item in view.project.files]
        else:
            _, earlier = candidate(manager, value, previous)
            project = Path(view.project.repository)
            args = ["--no-ext-diff", "--no-textconv", "--find-renames", earlier["snapshot_tree"], owned["snapshot_tree"], "--"]
            raw = manager.projects._git(project, ["diff", "--binary", "--full-index", *args],
                                        max_bytes=manager.projects.MAX_PATCH_BYTES)
            names = manager.projects._git(project, ["diff", "--name-only", "-z", *args])
            paths = [name.decode() for name in names.split(b"\0") if name]
    except (OSError, ProjectError, UnicodeError):
        raise TaskError("candidate_missing", "历史候选对象缺失或超限，未使用活动工作树替代。") from None
    digest = hashlib.sha256(raw).hexdigest()
    blocks = manager.plan.get("review.grouping")(raw, paths, digest)
    for block in blocks:
        suggestion = next((r["groups"][block["anchor"]] for r in reversed(value["reviews"])
                           if block["anchor"] in r["groups"]), None)
        block["group"] = value["groups"].get(block["anchor"], suggestion or block["group"])
        block["origin"] = "人工" if block["anchor"] in value["groups"] else "模型" if suggestion else "规则"
        block["previous_comments"] = [t["id"] for t in value["threads"] if t.get("context") == block["context"]]
    return {"patch": owned["patch_sha256"], "tree": owned["snapshot_tree"], "base": value["base_commit"],
            "regression": (view.result.validation_status if view.verification_kind else None),
            "compared": str(previous) if previous else None, "digest": digest, "blocks": blocks}


def locate(blocks: list, anchor: str, line: int | None, side: str) -> dict:
    """校验 anchor 所指真实代码块及 side 的 line 范围，拒绝在过期或未显示的行上落意见。"""
    item = next((b for b in blocks if b["anchor"] == anchor), None)
    if not item or line is not None and not item[side] <= line < item[side] + item[side + "_count"]:
        raise TaskError("anchor_invalid", "代码块位置已失效，请重新打开候选。")
    return item
