"""从已批准的 Git 树创建专用提交，远端分支与草稿 PR 分步骤核对。"""

import asyncio
import base64
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from uuid import UUID, uuid4

from agent_harness.work.tasks import TaskError
from .github import branch_name, clean
from .store import digest, get, put, rows, notice


def git(directory, *args, objects=None, token=None, message=None):
    """在宿主管理的 directory 中执行固定 Git 参数，objects 只读原仓库对象，token 仅给 HTTPS 推送进程。"""
    exe = shutil.which("git")
    if not exe:
        raise TaskError("forge_git", "找不到 Git。")
    env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC"}}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_NAME="Kazami", GIT_AUTHOR_EMAIL="kazami@localhost",
               GIT_COMMITTER_NAME="Kazami", GIT_COMMITTER_EMAIL="kazami@localhost")
    if objects:
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(objects)
    if token:
        auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
                   GIT_CONFIG_VALUE_0="Authorization: Basic " + auth)
    try:
        result = subprocess.run([exe, "-c", "core.hooksPath=" + os.devnull, "-c", "http.followRedirects=false",
                                 "-c", "credential.helper=", *args], cwd=directory, env=env, check=True,
                                input=(message or "").encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=65, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout.decode().strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise TaskError("forge_git", "Git 操作未取得回执，请核对提交、分支和推送权限。") from None


def storage(forge, value):
    """为 value 选择独立的裸仓库与已登记项目对象库，不读取用户索引和未提交文件。"""
    project = forge.manager.issue_book.preset(value["project"])
    location = forge.manager.projects._git(project.path, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    objects = Path(location.decode().strip()) / "objects"
    folder = forge.manager.runs_root / ".forge" / digest(value["project"], value["repo_id"])
    if not objects.is_dir() or folder.resolve() != folder.absolute():
        raise TaskError("forge_storage", "发布对象目录不可用。")
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / "HEAD").exists():
        git(folder, "init", "--bare", "-q")
    return folder, objects


def commit(forge, value):
    """为 value 的固定树生成唯一提交，返修父提交必须为上次发布头，返回完整提交 SHA。"""
    folder, objects = storage(forge, value)
    parent = value["previous"] or value["base_sha"]
    sha = git(folder, "commit-tree", value["tree"], "-p", parent, objects=objects, message=value["message"] + "\n")
    if git(folder, "rev-parse", sha + "^{tree}", objects=objects) != value["tree"]:
        raise TaskError("forge_tree", "生成的提交与批准的文件树不一致。")
    git(folder, "update-ref", "refs/kazami/" + value["id"], sha, objects=objects)
    return sha


def push(forge, value, token):
    """将 value 指定的提交快进推至固定 GitHub 仓库；测试使用独立注入的本地裸仓库。"""
    folder, objects = storage(forge, value)
    if git(folder, "rev-parse", value["commit"] + "^", objects=objects) != (value["previous"] or value["base_sha"]):
        raise TaskError("forge_parent", "提交父版本无法核对。")
    target = "https://github.com/" + value["repo"] + ".git"
    git(folder, "push", "--no-verify", "--no-follow-tags", target, value["commit"] + ":refs/heads/" + value["branch"],
        objects=objects, token=token)


def approved(forge, issue, run):
    """从宿主重新核对 issue 和 run 的最新批准、逐项验收与原补丁，拒绝其他项目成果。"""
    manager = forge.manager
    view = manager.get_run(UUID(str(run)))
    if not view.issue or not view.project or str(view.issue.id) != str(issue):
        raise TaskError("forge_candidate", "该候选不属于当前工单。")
    if manager.run_config.permission_policy.write == "deny" or "." not in manager.run_config.permission_policy.read_roots:
        raise TaskError("permission_denied", "项目禁止发布。")
    manager.issues.require_approval(str(run))
    state = manager.issues.read(view.run_id)
    return view, state


def verify(forge, binding, value):
    """每次外部写入前复验 value 绑定的授权、审阅结论和交接代次。"""
    forge.check(binding)
    view, state = approved(forge, value["issue"], value["run"])
    with forge.store.transaction() as db:
        handoff = get(db, "handoffs", value["issue"]) or {}
    if (str(view.session_id or view.run_id) != value["session"] or view.project.project_id != value["project"]
            or binding["version"] != value["binding"] or view.project.base_commit != value["base_sha"]
            or state["version"] != value["review"] or state["snapshot_tree"] != value["tree"]
            or state["patch_sha256"] != value["patch"] or handoff.get("version", "0") != value["handoff"]
            or time.time() > value["expires"]):
        raise TaskError("forge_stale", "原发布确认已失效，请重新预览。")


def matches(remote, value):
    """确认 remote 是同一仓库、来源分支和目标分支上的开放草稿。"""
    return (remote.get("draft") and remote["state"] == "open" and remote["head"]["ref"] == value["branch"]
            and str((remote["head"].get("repo") or {}).get("id")) == value["repo_id"]
            and remote["base"]["ref"] == value["base"] and remote["base"]["sha"] == value["base_sha"])


async def preview(forge, issue, request):
    """根据 issue 和 request 生成本地预览；从真实验收项填充正文，不推送或发送评论。"""
    view, state = approved(forge, issue, request.run)
    project = view.project.project_id
    binding = forge.binding(project)
    client, _ = await forge.open(binding)
    repo = binding["repo"]
    with forge.store.transaction() as db:
        pr = get(db, "pull_requests", issue)
        links = rows(db, "external_issues", project, issue)
        handoff = get(db, "handoffs", issue) or {}
        unresolved = [x for x in rows(db, "publications", project, issue) if x["state"] in {"pushing", "pushed", "writing", "unknown"}]
    if pr and pr["run"] == str(request.run):
        raise TaskError("forge_published", "此候选已发布，请查看关联 PR。")
    if unresolved:
        raise TaskError("forge_pending", "已有待核对的发布，请先确认其远端结果。")
    number = links[0]["number"] if links else None
    base = branch_name(request.base or (pr or {}).get("base") or binding["base"])
    branch = branch_name(request.branch or (pr or {}).get("branch") or f"{binding['prefix']}/issue-{number or 'local'}-{str(issue)[:8]}")
    if branch == base or (not pr and not branch.startswith(binding["prefix"] + "/")):
        raise TaskError("forge_branch", "只能使用项目专用前缀下的修复分支。")
    base_sha = await client.head(repo, base)
    previous = await client.head(repo, branch)
    if base_sha != view.project.base_commit:
        raise TaskError("forge_base", "目标分支与验收基线不同，需要在新基线上修复并重新验收。")
    old_text = ""
    if pr:
        remote = await forge.manager.plan.get("forge.pull_requests")(client, repo, pr["number"])
        if (not matches(remote, dict(pr, repo_id=binding["repo_id"])) or previous != pr["head"]
                or remote["head"]["sha"] != previous or pr["branch"] != branch or pr["base"] != base):
            raise TaskError("forge_changed", "PR 已关闭、已转正式或分支被修改，请核对远端。")
        old_text = digest(remote["title"], remote.get("body"))
    elif previous:
        raise TaskError("forge_conflict", "修复分支已存在，请改用新的分支名。")
    title = request.title.strip() or clean(view.issue.title, 140)
    changes = "\n".join("- `" + clean(x.path, 200).replace("`", "") + "`" for x in view.project.files[:20])
    from agent_harness.issues.contract import checks_for
    # 批准时已逐一核对绑定检查；普通工单可同时包含独立验证和明确接受风险的条件。
    lines = []
    for item in view.issue.criteria:
        names = checks_for(view.issue, item.id)
        evidence = "已验证（原版失败、候选通过）" if names else "未经独立差分验证，已人工审阅"
        lines.append(f"- {evidence} · " + clean(item.text, 200))
    criteria = "\n".join(lines)
    regression = "通过" if view.result.validation_status == "passed" else "未验证"
    content = request.body.strip() or f"## 修复内容\n\n{title}\n\n## 变更文件\n\n{changes}\n\n## 验收结果\n\n{criteria}\n\n项目回归 · {regression}"
    if number and request.reference and f"Refs #{number}" not in content:
        content += f"\n\nRefs #{number}"
    message = request.message.strip() or title
    for string in (title, content, message):
        if (not string or clean(string, 30000) != string or "\0" in string or
                re.search(r"(?i)(?:[a-z]:[\\/]|/(?:home|users|mnt|var|tmp)/|\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+(?:[\w.-]+/[\w.-]+)?#\d+)", string)):
            raise TaskError("forge_private", "发布内容含敏感字段、本地路径或自动关闭指令，请修改。")
    key = str(uuid4())
    value = dict(id=key, project=project, issue=str(issue), run=str(request.run), session=str(view.session_id or request.run),
        title=title, body=content, message=message, repo=repo, repo_id=binding["repo_id"], base=base, base_sha=base_sha,
        branch=branch, previous=previous, number=pr and pr["number"], old_text=old_text, tree=state["snapshot_tree"],
        review=state["version"], patch=state["patch_sha256"], binding=binding["version"], handoff=handoff.get("version", "0"),
        expires=time.time()+1800, state="preview", marker="<!-- kazami:" + digest(key, str(issue))[:24] + " -->")
    value["fingerprint"] = digest(value)
    with forge.store.transaction() as db:
        forge.check(binding, db)
        return put(db, "publications", key, value)


def receipt(forge, value, state, **data):
    """将 value 的 state 与 data 同事务记入不可变步骤，只有远端回读通过才绑定 PR。"""
    value.update(data, state=state)
    with forge.store.transaction() as db:
        put(db, "publication_steps", uuid4(), dict(project=value["project"], issue=value["issue"],
            preview=value["id"], state=state, commit=value.get("commit"), number=value.get("number")))
        put(db, "publications", value["id"], value)
        if state == "published":
            pr = {key: value[key] for key in ("issue", "project", "run", "number", "repo", "base", "base_sha", "branch")}
            put(db, "pull_requests", value["issue"], dict(pr, head=value["commit"], state="open",
                draft=True, changed=False, ci="等待同步", checks=[], gaps=[], eligible=False, evidence=""))
            notice(db, value["issue"], value["id"], "草稿 PR 已发布", f"PR #{value['number']}，等待远端检查。", value["run"])
        elif state == "unknown":
            notice(db, value["issue"], value["id"] + state, "发布结果待核对", "请先核对远端回执。", value["run"])


async def inspect(forge, client, value):
    """只读核对 value 对应的引用与开放草稿；无法唯一匹配时阻止覆盖或重复创建。"""
    repo = value["repo"]
    if await client.head(repo, value["base"]) != value["base_sha"]:
        raise TaskError("forge_base", "目标分支已变化，请重新核对基线。")
    head = await client.head(repo, value["branch"])
    if head not in {value["previous"], value.get("commit")} or (value["previous"] and not head):
        raise TaskError("forge_changed", "远端修复分支已变化，已停止发布。")
    pull = forge.manager.plan.get("forge.pull_requests")
    if value["number"]:
        remote = await pull(client, repo, value["number"])
    else:
        found = await pull(client, repo, branch=value["branch"], base=value["base"])
        if len(found) > 1:
            raise TaskError("forge_conflict", "发现多个关联 PR，请人工核对。")
        remote = found[0] if found else None
    if remote:
        if not matches(remote, value) or remote["head"]["sha"] != head:
            raise TaskError("forge_changed", "PR 版本、状态或目标已改变，请人工核对。")
        if value["marker"] in (remote.get("body") or "") and head and head == value.get("commit"):
            return head, remote["number"]
        if not value["number"] or digest(remote["title"], remote.get("body")) != value["old_text"]:
            raise TaskError("forge_conflict", "远端正文或关联关系发生变化，请人工核对。")
    return head, None


async def reconcile(forge, value):
    """只查询未决 value 的结果，不执行推送和 PR 写入；确定缺失步骤后才允许再次确认。"""
    binding = forge.binding(value["project"])
    if value["state"] == "published":
        return value
    client, _ = await forge.open(binding)
    head, number = await inspect(forge, client, value)
    if number:
        receipt(forge, value, "published", number=number)
    else:
        # 对账不重新授予写权限。客户端必须展示相同预览并单独确认剩余步骤。
        if value["binding"] != binding["version"]:
            raise TaskError("forge_stale", "绑定已变化，仅允许回读既有发布。")
        receipt(forge, value, "retry", pushed=bool(head and head == value.get("commit")),
                retry=str(uuid4()), expires=time.time()+1800)
    return value


async def publish(forge, binding, key):
    """在统一作业租约内发布已确认的 key，远端结果不明时保留证据而不自动重放。"""
    with forge.store.transaction() as db:
        value = get(db, "publications", key, True)
    if value["state"] == "published":
        return
    # 多窗口可同时生成不同预览，真正推送前仍须独占该工单的交付链。
    with forge.store.transaction() as db:
        pr = get(db, "pull_requests", value["issue"])
        if (pr or {}).get("head") != value["previous"] or any(
                x["id"] != key and x["state"] in {"pushing", "writing", "pushed", "unknown"}
                for x in rows(db, "publications", issue=value["issue"], limit=-1)):
            raise TaskError("forge_changed", "另一版本已发布或等待核对，请刷新。")
    verify(forge, binding, value)
    client, token = await forge.open(binding)
    head, number = await inspect(forge, client, value)
    if number:
        receipt(forge, value, "published", number=number)
        return
    if not value.get("commit"):
        receipt(forge, value, "committed", commit=await asyncio.to_thread(commit, forge, value))
    try:
        if head != value["commit"]:
            verify(forge, binding, value)
            receipt(forge, value, "pushing")
            await asyncio.to_thread(push, forge, value, token)
        receipt(forge, value, "pushed")
        head, number = await inspect(forge, client, value)
        if head != value["commit"]:
            raise TaskError("forge_unknown", "远端分支尚未确认，请稍后核对。")
        if not number:
            verify(forge, binding, value)
            receipt(forge, value, "writing")
            await forge.manager.plan.get("forge.pull_requests")(client, value["repo"], value["number"],
                branch=value["branch"], base=value["base"], fields={"title": value["title"], "body": value["body"] + "\n\n" + value["marker"]})
            _, number = await inspect(forge, client, value)
        if not number:
            raise TaskError("forge_unknown", "PR 尚未确认，请核对远端。")
        receipt(forge, value, "published", number=number)
    except Exception:
        receipt(forge, value, "unknown")
        raise
