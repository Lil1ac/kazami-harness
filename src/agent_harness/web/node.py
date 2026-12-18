"""独立执行节点。一个数据目录只服务一份登记项目清单，凭据只在两端宿主的内存中。"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from agent_harness.config import ConfigurationError
from agent_harness.execution.containers import Sandbox
from agent_harness.projects.issue_docker import IMAGE_ID
from agent_harness.work.tasks import ExecutionLease, TaskError

NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}"  # 便于在请求头固定目标，不允许 URL、路径或控制符。
MARKER = ".kazami-node.json"  # 记录目录与宿主白名单的绑定，不写令牌和项目路径。


def credential(key: str, *, optional: bool = False) -> str:
    """只从环境 key 获取令牌，optional 允许未配置的观察者凭据，拒绝短值与非安全字符。"""
    value = os.environ.get(key, "")
    if not value and optional:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9._~-]{32,256}", value):
        raise ConfigurationError(f"请通过 {key} 提供独立的高强度令牌（32 至 256 个 URL 安全字符）。")
    return value


@dataclass(frozen=True)
class Worker:
    """受限 Web 宿主的身份、进程隔离策略和认证边界，不作为任务数据序列化。"""

    name: str  # 连接端必须明确声明该目标名称。
    sandbox: Sandbox  # 命令、构建、回归及手工验收共用的固定镜像。
    projects: frozenset[str]  # 该节点唯一可处理的项目白名单。
    token: str = field(repr=False)  # 操作者凭据，仅在宿主内存中保管。
    observer: str = field(repr=False)  # 可选只读令牌，空串表示不启用。

    @classmethod
    def create(cls, name: str, image: str, config, root: Path) -> "Worker":
        """将 config 登记项目、镜像 image 和节点 name 固定到专用 root。拒绝复用普通宿主或其他项目记录。"""
        token = credential("KAZAMI_WORKER_TOKEN")
        viewer = credential("KAZAMI_WORKER_VIEWER_TOKEN", optional=True)
        if not re.fullmatch(NAME, name) or not re.fullmatch(IMAGE_ID, image) or token == viewer:
            raise ConfigurationError("节点名、镜像 ID 或只读身份不合法。请核对启动参数和独立凭据。")
        if not config.projects or config.workspaces or config.verifiers:
            raise ConfigurationError("执行节点只接受明确登记的 Git 项目，不支持普通目录或宿主私有验收器。")
        root = root.resolve()
        trees = config.worktrees_root.resolve()
        locations = [root, trees, *(p.path.resolve() for p in config.projects)]
        if any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(locations) for b in locations[i+1:]):
            raise ConfigurationError("节点记录、工作树和各 Git 项目必须使用彼此独立的目录。")
        if any(not (p.path / ".git").exists() for p in config.projects):
            raise ConfigurationError("执行节点项目必须是已检出的 Git 仓库。")
        signature = hashlib.sha256(json.dumps([name, str(trees), sorted((p.id, str(p.path.resolve()))
                                   for p in config.projects)]).encode()).hexdigest()
        marker = root / MARKER
        try:
            root.mkdir(parents=True, exist_ok=True)
            if marker.is_symlink() or marker.resolve() != marker:
                raise ValueError
            if not marker.exists():
                if any(root.iterdir()):
                    raise ConfigurationError("首次启动执行节点请使用空的专用记录目录。")
                with marker.open("x", encoding="utf8") as stream:
                    json.dump({"owner": uuid4().hex, "scope": signature}, stream)
            entry = json.loads(marker.read_text(encoding="utf8"))
            if entry["scope"] != signature or not re.fullmatch(r"[a-f0-9]{32}", entry["owner"]):
                raise ValueError
        except (ValueError, TypeError, KeyError, OSError):
            raise ConfigurationError("节点记录归属或项目清单发生变化，请核对配置和目录。") from None
        return cls(name, Sandbox(image, entry["owner"], root, trees), frozenset(p.id for p in config.projects), token, viewer)

    def authenticate(self, request) -> str:
        """对 request 核验独立节点号与 Bearer 凭据，不接受 URL、Cookie 或浏览器直接提交的身份。"""
        headers = request.headers
        if (headers.getlist("x-kazami-worker") != [self.name] or len(headers.getlist("authorization")) != 1
                or len(headers.getlist("x-kazami-role")) != 1
                or "origin" in headers or not request.url.path.startswith("/api/")):
            return ""
        auth = headers.get("authorization", "").encode("utf8")
        # 只读网关误配成操作令牌时也不能偷偷升权；令牌和明确请求的角色必须同时吻合。
        role = headers["x-kazami-role"]
        if role == "operator" and hmac.compare_digest(auth, ("Bearer " + self.token).encode("ascii")):
            return "operator"
        if role == "viewer" and self.observer and hmac.compare_digest(auth, ("Bearer " + self.observer).encode("ascii")):
            return "viewer"
        return ""

    def permits(self, request, role: str) -> bool:
        """按 role 限制 request。项目、模型、MCP、技能与评测环境必须由节点维护者单独管理。"""
        path = request.url.path
        if request.method in {"GET", "HEAD"}:
            return bool(role)
        if role == "viewer" and request.method == "POST":
            return path in {"/api/assistant/query", "/api/issue-routing/preview"}
        if role != "operator" or request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return False
        if re.fullmatch(r"/api/projects/[^/]+/open", path):
            return path.split("/")[3] in self.projects
        return bool(re.fullmatch(r"/api/(?:assistant|issue-routing|issues|jobs|queue|runs|integrations|conversations|forge|automations|file-references)(?:/.*)?", path)
                    and not re.search(r"/(?:hooks|mcp|skill[s]?)(?:/|$)", path))

    def validate_request(self, request) -> None:
        """校验作业 request 的宿主边界。前端、规则和助手都只能在登记仓库的独立工作树提交。"""
        create = request.create
        config = (create or request.followup).config
        if (create and (create.project_id not in self.projects or create.execution_mode != "isolated" or create.verifier_id)
                or config.mcp_tools or config.skills or config.skill_auto):
            raise TaskError("worker_scope", "执行节点仅允许登记 Git 项目的独立工作树，不能加载外部工具或技能。")

    def public(self, role: str) -> dict:
        """返回当前连接角色 role 和可见能力，不包含凭据、地址、记录根或 Docker 所有权标签。"""
        return dict(id=self.name, role=role, image=self.sandbox.image, projects=sorted(self.projects), protocol=1)


@asynccontextmanager
async def node_lifetime(manager):
    """为 manager 的托管执行申请跨进程独占租约，认证和孤儿容器对账完成后才允许调度。"""
    worker = manager.worker
    if worker is None:
        yield
        return
    lease = ExecutionLease(manager.runs_root / ".node")
    lease.acquire()
    try:
        projects, workspaces, _ = manager.catalog.snapshot()
        if workspaces or {p.id: p.path for p in projects} != {p.id: p.path for p in manager.web_config.projects}:
            raise ConfigurationError("节点实际登记的项目与启动白名单不一致。")
        await asyncio.to_thread(worker.sandbox.reconcile)
        yield
    finally:
        lease.release()
