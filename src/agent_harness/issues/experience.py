"""从已采纳、已验证的目标提取有证据范围的项目经验。"""

import json
from pathlib import Path

from agent_harness.memory.service import MemoryContent, digest
from agent_harness.projects.integration_files import git, identity
from agent_harness.review.patches import candidate
from agent_harness.web.memory import project_memory_service
from agent_harness.work.tasks import TaskError


def remember(manager, value, body):
    """核实 value 的采纳记录和最新目标测试，按 body 的人工总结保存，返回实际记忆标识。"""
    view, owned = candidate(manager, value, body.run_id)
    state = manager.issues.read(body.run_id)
    if state["decision"] != "approve" or state["patch_sha256"] != owned["patch_sha256"]:
        raise TaskError("experience_unverified", "请先批准已通过验收的补丁。")
    with manager.management.store.transaction() as db:
        rows = db.execute("SELECT body FROM integrations WHERE json_extract(body,'$.run_id')=? "
                          "AND json_extract(body,'$.kind')='apply' AND json_extract(body,'$.status')='applied'",
                          (str(body.run_id),)).fetchall()
    root = manager.issue_book.preset(value["project_id"]).path
    for row in rows:
        entry = json.loads(row[0])
        after = entry["target_after"]
        last = next((c for c in reversed(entry["checks"]) if c["scope"] == "target"), None)
        if (Path(after["path"]) == root and after["identity"] == identity(root) and last and last.get("applicable") and last["result"]["status"] == "passed"
                and git(root, "rev-parse", "HEAD").decode().strip() == after["head"]):
            from agent_harness.projects.integration_files import IntegrationFiles
            store = manager.integrations.store
            if store.target(root, IntegrationFiles(store.directory(entry["id"])))["fingerprint"] != after["fingerprint"]:
                continue
            files = [f.path for f in view.project.files if f.status != "deleted" and not f.binary][:8]
            if not files:
                raise TaskError("experience_missing", "没有可固定的文本证据。")
            try:
                content = MemoryContent(type="experience", title=view.issue.actual[:150], origin="run_experience",
                    details={"situation": view.issue.actual[:2000], "action": body.action,
                             "outcome": ("目标复验通过。已核验 " + "、".join(c.text for c in view.issue.criteria))[:2000],
                             "limitations": body.limits}, commit=after["head"], evidence=files,
                    content=f"工单 {value['id']} / {entry['id']} / {state['check_request_id']} / {state['patch_sha256']}")
            except ValueError:
                raise TaskError("experience_invalid", "请检查经验文本是否含有敏感信息或无效内容。") from None
            source = {"kind": "manual_confirmation", "run_id": str(body.run_id),
                      "sha256": digest(manager._read_history(body.run_id).manifest.task.prompt)}
            saved = project_memory_service(manager, value["project_id"]).create(content, str(body.request_id), provenance=source)
            return {"memory_id": saved["id"], "run_id": str(body.run_id), "integration": entry["id"]}
    raise TaskError("experience_unverified", "需要在登记项目完成采纳及目标复验，且目标文件仍与采纳记录一致。")
