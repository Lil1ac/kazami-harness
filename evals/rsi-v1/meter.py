"""真实 HTTPS 请求账本。只接受已批准的 ECNU 端点，不在日志中保存凭据或模型上下文。"""

from hashlib import sha256
import json
import os
import time

import httpx

from agent_harness.guidance import RULES
from agent_harness.providers.connection import ConnectionTransport
from prepare import ENDPOINT, MODEL
from roster import require


class ReceiptStream(httpx.AsyncByteStream):
    """透传服务响应，单独保留原始字节摘要；模型适配器仍负责解析账单和结构化结果。"""

    def __init__(self, source, owner, number):
        """将 source 的实际流绑定到 owner 账本的第 number 个请求。"""
        self.source = source  # 未改写的 HTTPX 流。
        self.owner = owner  # 专属于该试次的持久化账本。
        self.number = number  # 从 1 开始的生成编号。
        self.digest = sha256()  # 包含收到 DONE 帧的最后一个字节块，正常提前关闭时仍可核对。
        self.count = 0  # 传输层已经交给模型适配器的字节数。
        self.closed = False  # 防止连接释放钩子重复计量。

    async def __aiter__(self):
        """完整读取时才记录流终态；发生中断留下未完成回执，不重放。"""
        partial = b""
        async for data in self.source:
            if not self.count:
                self.owner.inspect_start(data)
            self.digest.update(data)
            self.count += len(data)
            # 格式无效的审阅仍可能收费。只观察 SSE 给出的模型和用量，不保留回答正文。
            if self.owner.limit == 1 and len(partial) < 1024*1024:
                *lines, partial = (partial+data).split(b"\n")
                for line in lines:
                    if line.startswith(b"data:") and b'"usage"' in line:
                        self.owner.observe_usage(line[5:])
            yield data
        self.owner.record(n=self.number, stream_exhausted=True)

    async def aclose(self):
        """模型结束或主动取消均释放实际 HTTPS 连接。"""
        await self.source.aclose()
        if not self.closed:
            self.owner.record(n=self.number,body_sha=self.digest.hexdigest(),received=self.count)
            self.closed=True


class Meter(ConnectionTransport):
    """直连官方 HTTPS 服务并核验端点、模型、物理发送和提示内容。"""

    def __init__(self, folder, limit, stop, guidance=None):
        """folder 仅持有本试次，limit 为生成数；stop 是暂停标记，guidance 为空时禁止额外注入。"""
        super().__init__(httpx.AsyncHTTPTransport(trust_env=False, retries=0), self.retry)
        self.file = folder/"requests.jsonl"  # 已有发单记录即不可重启本次调用。
        self.limit = limit  # 1 为审阅或根因复核，60 为仓库执行。
        self.stop = stop  # 鉴权等异常阻断新请求。
        self.count = 0  # 只增加，附加建连不算独立生成。
        self.guidance = guidance  # 允许进入系统消息的唯一策略。
        self.marks = []  # 请求真正写入网络前观察到的建议轮次。
        self.codes = []  # 每次响应的 HTTP 状态，用于剔除异常成本计量。
        self.account = {}  # 服务端响应的计量证据，不依赖审阅意见是否为有效 JSON。
        require(not self.file.exists(), "此槽位已有模型请求")

    def observe_usage(self, raw):
        """从单个未压缩 SSE 数据行 raw 中提取可信计量；无效行交由原客户端处置。"""
        from agent_harness.providers.chat import _usage
        try:
            event = json.loads(raw)
            use = _usage(event.get("usage"))
            model = event.get("model")
            if use and isinstance(model,str) and len(model)<160:
                self.account = dict(model=model,usage=use)
                self.record(n=self.count,account=self.account)
        except Exception:
            # 旁路统计不能阻塞原有的模型校验路径。
            return

    def inspect_start(self, raw):
        """按首块 raw 区分服务端伪成功和正常流，只输出预定义分类，舍弃原始错误和消息。"""
        value=raw[:4096].decode("utf8","ignore").strip().lower()
        flags = {"event":value.startswith("data:"),"json":value.startswith("{"),
                 "html":value.startswith("<"),"choices":'"choices"' in value,
                 "error":'"error"' in value,"gzip":raw.startswith(b"\x1f\x8b")}
        reasons = {"quota":["余额","限额","额度","配额","用量已","quota","balance","积分","欠费"],
                   "login":["登录","鉴权","凭证","授权","无效","authentication","unauthorized","invalid api"],
                   "busy":["频繁","限流","速率","繁忙","并发","rate limit","too many","overload"],
                   "unavailable":["不可用","不存在","停用","模型已","unavailable","not found","no available"],
                   "blocked":["审核未","敏感","安全审查","content_filter","blocked"],
                   "input":["上下文长度","参数错误","超长","context length","bad request"]}
        self.record(n=self.count,first=flags,hints=[k for k,words in reasons.items() if any(w in value for w in words)])

    def record(self, **data):
        """追加经过筛选的 data 字段，首次尝试和真实请求写头之前强制落盘。"""
        with self.file.open("a",encoding="utf-8") as out:
            out.write(json.dumps(dict(data,at=time.time()),ensure_ascii=False)+"\n")
            if data.get("started") or data.get("wire"):
                out.flush()
                os.fsync(out.fileno())

    def retry(self, index, exception):
        """在当前请求下登记建连重试次序 index 及异常类型 exception。"""
        self.record(n=self.count,reconnect=index,kind=exception)

    async def handle_async_request(self, request):
        """验证 request、绑定 HTTPS 证书，返回只附加传输计量的服务响应。"""
        body = json.loads(request.content)
        require(str(request.url) == ENDPOINT and request.method == "POST" and body["model"] == MODEL
                and body.get("max_tokens",body.get("max_completion_tokens")) == 4096
                and self.count < self.limit and (self.count or not self.stop.exists()), "请求身份、限额或暂停状态异常")
        require(not body.get("tools") or self.limit > 1,"审阅模型无工具")
        system = body["messages"][0]["content"]
        # 消融阶段两条规则共用同一文本。按本次登记的触发条件归属，并核对提示只出现一次。
        candidates = [k for k,rule in RULES.items() if ("\n工单提示："+rule.text) in system]
        markers = [self.guidance] if self.guidance in candidates and system.count("\n工单提示：")==1 else candidates
        require(not markers or (markers == [self.guidance] and not self.marks and system.count("\n工单提示：")==1),
                "出现未登记或重复提示")
        self.count += 1
        n = self.count
        if markers:
            self.marks.append(n)
        self.record(n=n,started=True,model=MODEL,size=len(request.content),request_sha=sha256(request.content).hexdigest(),
                    guidance=markers,stream=body.get("stream",False))
        previous = request.extensions.get("trace")

        async def trace(event, info):
            """在传输层的发头事件 event 之前记账；info 仅传递给原跟踪器。"""
            if ".send_request_headers.started" in event:
                self.record(n=n,wire=True)
            if previous:
                await previous(event,info)

        request.extensions["trace"] = trace
        response = await super().handle_async_request(request)
        stream = response.extensions.get("network_stream")
        tls = stream.get_extra_info("ssl_object") if stream else None
        require(tls and tls.getpeercert(binary_form=True), "未确认受信 HTTPS")
        self.codes.append(response.status_code)
        self.record(n=n,status=response.status_code,peer=sha256(tls.getpeercert(binary_form=True)).hexdigest(),
                    sse="event-stream" in response.headers.get("content-type",""),compressed="content-encoding" in response.headers)
        if response.status_code in {401,403,429}:
            self.stop.touch()
        response.stream = ReceiptStream(response.stream,self,n)
        return response
