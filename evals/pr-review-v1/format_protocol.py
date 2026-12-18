"""开发阶段发现大量 JSON 解码失败。正式阶段对 A/B/J 使用相同的机械解析规则，不修改意见。"""

from dataclasses import replace
from hashlib import sha256
import json
import re

from agent_harness.providers.factory import create_model_client

FENCE = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```",re.I|re.S)  # 不搜索正文中间，不接受多块。
FORMAT = " 直接返回单个 JSON 对象，首尾分别是 { 和 }。禁止 Markdown 围栏、解释性前缀和后记。"  # 三组相同。


def normalize(text):
    """仅对 text 的完整单一 JSON 对象或整段封闭代码块解包，返回文本与原始格式分类。"""
    if not isinstance(text,str):
        return text,"non_text"
    block=FENCE.fullmatch(text.strip())
    content=block[1] if block else text
    try:
        obj=json.loads(content)
    except ValueError:
        return text,"invalid"
    if not isinstance(obj,dict):
        return text,"non_object"
    return (content,"single_fence") if block else (text,"raw_json")


class ProtocolClient:
    """只在已校验完结的模型响应外面解包一层，底层真实行为与项目适配器一致。"""

    def __init__(self,*args,**kwargs):
        """透传原始模型工厂的 args 与 kwargs，复用本次实验的唯一计量实例。"""
        self.transport=kwargs["transport"]  # 对应固定槽位。
        self.client=create_model_client(*args,**kwargs)  # 真实客户端，无重试包装。

    async def __aenter__(self):
        """启动真实客户端，返回本次协议适配器。"""
        await self.client.__aenter__()
        return self

    async def __aexit__(self,*exc):
        """把 exc 异常三元组原样交回真实客户端，释放连接。"""
        return await self.client.__aexit__(*exc)

    async def complete(self,messages,tools):
        """仅追加通用格式要求至 messages 的系统消息，传空 tools 并返回原本的计量和结构化内容。"""
        start=dict(messages[0],content=messages[0]["content"]+FORMAT)
        answer=await self.client.complete([start,*messages[1:]],tools)
        raw=answer.message.get("content")
        text,kind=normalize(raw)
        self.transport.record(n=1,format=kind,answer_sha=sha256((raw or "").encode()).hexdigest())
        if kind=="single_fence" and not answer.tool_calls and answer.finish_reason=="stop":
            return replace(answer,message=dict(answer.message,content=text))
        return answer
