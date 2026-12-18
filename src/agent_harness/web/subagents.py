"""直属子 Agent 的读取、审阅和停止入口，跟随子运行能力挂载。"""

import asyncio
from uuid import UUID

from fastapi import HTTPException, Query
from agent_harness.web.schemas import ReviewDecision


def install_subagent_routes(app, manager):
    """将子运行接口装入 app；manager 负责归属、停止与工作树租约。"""
    @app.get("/api/runs/{run_id}/subagents")
    async def subagents(run_id: UUID) -> dict:
        """只读run_id本轮委派列表；返回持久进度，不重投作业或调用模型。"""
        return manager.list_subagents(run_id)

    @app.get("/api/runs/{run_id}/subagents/{child_id}")
    async def subagent(run_id: UUID, child_id: UUID, after: int = Query(default=0, ge=0),
                       limit: int = Query(default=100, ge=1, le=100), offset: int = Query(default=0, ge=0)) -> dict:
        """返回直属child_id有界事件和报告页；after/offset分别为事件序号及UTF-8字节偏移。"""
        return manager.get_subagent(run_id, child_id, after, limit, offset)


    @app.get("/api/runs/{run_id}/subagents/{child_id}/diff")
    async def subagent_diff(run_id: UUID, child_id: UUID) -> dict:
        """返回run_id登记child_id的固定补丁预览，最多256KiB；读取不捕获现场或执行模型。"""
        detail = manager.get_subagent(run_id, child_id, 0, 1, 0)
        if detail["subagent"]["role"] != "develop" or detail["subagent"]["snapshot_status"] != "ready":
            raise HTTPException(409, detail="开发子成果尚无完整代码快照。")
        path = await asyncio.to_thread(manager.projects.patch_path, child_id)
        raw = await asyncio.to_thread(path.read_bytes)
        return {"content": raw[:256 * 1024].decode("utf-8", errors="replace"), "truncated": len(raw) > 256 * 1024}

    @app.post("/api/runs/{run_id}/subagents/{child_id}/review")
    async def subagent_review(run_id: UUID, child_id: UUID, request: ReviewDecision) -> dict:
        """明确保留或丢弃直属child_id工作树；run_id必须停止且无审批/集成待办，历史证据保持。"""
        detail = manager.get_subagent(run_id, child_id, 0, 1, 0)
        view = manager.get_run(run_id)
        manager.management.require_active(str(view.session_id))
        if detail["subagent"]["role"] != "develop" or view.active or manager.management.busy_reason(str(view.session_id)):
            raise HTTPException(409, detail="请先完成父运行及相关后台作业。")
        from agent_harness.permissions.store import PermissionStore
        if PermissionStore(manager.runs_root).waiting(manager._read_history(run_id)) is not None:
            raise HTTPException(409, detail="请先处理父会话中的子任务审批。")
        async with manager.workspace_action(run_id):
            operation = asyncio.create_task(asyncio.to_thread(manager.projects.decide, child_id, request.decision))
            try:
                return (await asyncio.shield(operation)).model_dump(mode="json")
            except asyncio.CancelledError:
                await asyncio.shield(operation)
                raise

    @app.post("/api/runs/{run_id}/subagents/{child_id}/cancel")
    async def cancel_subagent(run_id: UUID, child_id: UUID) -> dict:
        """停止run_id直属child_id，返回封存快照；同源与会话生命周期校验沿用公共中间件。"""
        return await manager.cancel_subagent(run_id, child_id)

