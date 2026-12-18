"""验证自然语言工单的只读理解、定向追问与权限隔离。"""

import asyncio
import json
from pathlib import Path

import httpx

from agent_harness.providers.base import ModelResponse
from tests.web.test_issue_api import issue_app


class UnderstandingModel:
    """按测试提供的字典返回工单事实，拒绝工具与明文凭据。"""

    def __init__(self, data: dict) -> None:
        """保存 data 作为下一次离线结构化响应，允许用例模拟用户补充信息后的结果。"""
        self.data = data  # 只模拟理解模型，不接触真实项目与凭据。

    async def complete(self, messages: list[dict], tools: list[dict]) -> ModelResponse:
        """核对 messages 已脱敏且 tools 为空，返回固定响应，未调用外部接口。"""
        assert not tools and "PRIVATE" not in str(messages)
        return ModelResponse(message={"role": "assistant", "content": json.dumps(self.data)},
                             tool_calls=[], finish_reason="stop", response_model="offline-intake")


def test_clarify_then_build_draft_without_command_access(tmp_path: Path) -> None:
    """在 tmp_path 验证关键歧义需要追问，用户回复后得到可建单的草稿，整个过程不创建作业。"""
    async def scenario():
        """从缺预期到完整行为，再模拟模型试图注入非协议字段，核对每次返回。"""
        app = issue_app(tmp_path)
        model = UnderstandingModel({"actual": "取消后库存未变", "expected": ""})
        app.state.manager._model_client = model
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            url = "/api/issues/understand"
            body = {"project_id": "form", "description": "取消订单后库存未变\npassword: PRIVATE"}
            response = await client.post(url, json=body)
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["draft"] is None and "预期" in result["questions"][0]
            model.data.update(expected="返还预占库存", steps="取消订单", questions=["多次取消是否重复返还？"])
            assert (await client.post(url, json=body)).json()["questions"] == model.data["questions"]
            body["description"] += "\n同一订单只返还一次。"
            model.data.update(questions=[], criteria=["库存返还一次", "库存返还一次"])
            result = (await client.post(url, json=body)).json()
            assert result["model"] == "offline-intake" and not result["questions"]
            draft = result["draft"]
            assert draft["criteria"] == [{"id": "case-1", "text": "库存返还一次", "checks": []}]
            assert draft["verification_mode"] == "standard" and draft["steps"] == "取消订单"
            model.data.update(commands={"test": "do-not-run"})
            assert (await client.post(url, json=body)).status_code == 409
            assert not (await client.get("/api/issues")).json()["items"]
    asyncio.run(scenario())
