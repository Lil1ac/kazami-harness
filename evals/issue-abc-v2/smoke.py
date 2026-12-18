"""无模型联调。替代流式响应，只验证普通理解、基线复现、回归证据和受限评分，不计入任何正式成绩。"""

import asyncio
import json
from pathlib import Path
import sys
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import protocol as u


def offline(request):
    """根据 request 是否携带工具判断工单理解或修复阶段，返回固定的本地 SSE，不访问网络。"""
    body = json.loads(request.content)
    u.r.require(body["model"] == u.p.MODEL and body["max_tokens"] == 4096 and body["stream"] is True,
                "模拟请求参数不符")
    content = "已核对题面，未修改仓库。" if body.get("tools") else json.dumps(
        dict(actual="当前缺少排队功能", expected="取消后递补", criteria=["取消后递补"]), ensure_ascii=False)
    usage = dict(prompt_tokens=12, completion_tokens=4, total_tokens=16)
    frame = dict(id="self-test", model="offline", object="chat.completion.chunk",
                 choices=[dict(index=0, delta=dict(role="assistant", content=content), finish_reason="stop")], usage=usage)
    return httpx.Response(200, headers={"content-type":"text/event-stream"},
                          content=("data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n").encode())


async def smoke(arm):
    """为固定 arm 在临时槽位走一遍空候选流程；缺失对应模式证据时失败，返回脱敏联调结果。"""
    item = next(v for v in u.schedule() if v["arm"] == arm and v["case"] == "T01")
    u.mount(arm, u.snapshot())
    from experiment import execute
    folder = u.HOME / "smoke" / uuid4().hex
    result = await execute(item, folder, "selftest", fake=httpx.MockTransport(offline))
    print(arm, {k:result[k] for k in ("execution","baseline","smoke","calls","measured","reason","public","intake")})
    u.r.require(result["simulation"] and result["valid"] and result["reason"] == "no_changes"
                and not result["correct"] and not result["delivered"] and result["measured"]
                and result["intake"] == ("extracted" if arm == "B" else "manual")
                and (arm != "B" or result["baseline"] == "passed")
                and result["smoke"] == "passed" and result["public"] == "failed", "离线联调结果异常")
    u.r.put(u.HOME/"smoke"/(arm+".json"), dict(folder=folder.name, sha=u.r.digest(folder/"result.json")),
            update=True)


if __name__ == "__main__":
    asyncio.run(smoke(sys.argv[1]))

