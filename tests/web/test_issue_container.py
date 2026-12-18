"""工单容器批次的 HTTP 确认、固定版本证据和无回退行为。"""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest

from tests.web.job_helpers import submit_run
from tests.web.test_issue_api import issue_app, issue_request
from tests.web.test_projects import finished


def test_unavailable_container_never_runs_host_checks(tmp_path):
    """在 tmp_path 请求不存在的本地镜像，检查拒绝浮动标签、持久回执和异参数重试。"""
    asyncio.run(run_batch(tmp_path, "sha256:" + "0" * 64, False))


@pytest.mark.skipif(not os.environ.get("KAZAMI_TEST_IMAGE"), reason="须显式提供本地 Python 镜像 ID")
def test_docker_real_issue(tmp_path):
    """使用指定离线镜像和 tmp_path 临时仓库，真实验证两侧检查及回收。"""
    asyncio.run(run_batch(tmp_path, os.environ["KAZAMI_TEST_IMAGE"], True))


async def run_batch(root, image, available):
    """在 root 的项目用 image 执行验收，available 区分本地真镜像与确定不存在的镜像。"""
    app = issue_app(root)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        created = await submit_run(client, json=issue_request())
        first = await finished(client, created.json()["run_id"])
        path = "/api/runs/" + first["run_id"] + "/issue/checks"
        request = {"version": 0, "request_id": str(uuid4()), "docker_image": image}
        for invalid in ({"docker_image": "python:latest"}, {"docker_image": ""}, {"retry_transient": True}):
            assert (await client.post(path, json={**request, **invalid})).status_code == 422, invalid
        response = await client.post(path, json=request)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["docker_image"] == image
        assert (await client.post(path, json=request)).json() == result
        assert (await client.post(path, json={**request, "docker_image": None})).status_code == 409
        if available:
            assert [row["status"] for row in result["checks"]] == ["passed", "passed", "failed"], result
            assert len(result["steps"]) == 8
            assert result["checks"][0]["baseline"]["exit_code"] == 1
            assert result["checks"][0]["candidate"]["exit_code"] == 0
            assert result["checks"][0]["argv"] == ["python", "check.py", "editable"]
        else:
            assert all(row["status"] == "blocked" for row in result["checks"])
            assert result["checks"][0]["baseline"]["reason"] == "container_unavailable"
            assert not result["repair"]["eligible"]
