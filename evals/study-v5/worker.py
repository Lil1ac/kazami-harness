"""单试次入口。独立解释器只从指定源码快照构建执行器，凭据只从匿名管道获取。"""

import asyncio
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

import httpx
from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as reg


def runtime(arm, source, fingerprint, split):
    """核验内部 arm 或 M 所依赖的 source、摘要 fingerprint 和划分 split，返回配置、分组与建连类。"""
    tree = reg.mount(source, fingerprint)
    sys.path.insert(0, str(tree))
    import agent_harness
    from agent_harness.config import load_config
    from agent_harness.evaluation.models import Experiment, EvaluationGroup
    from agent_harness.providers.connection import ConnectionTransport

    reg.require(Path(agent_harness.__file__).resolve().is_relative_to(tree), "未从冻结源码加载执行器")
    provider = dict(name="华东师范大学（ECNU）", base_url=reg.ENDPOINT.removesuffix("/chat/completions"),
                    api_key_env="CHATECNU_API_KEY", default_model=reg.MODEL)
    cfg = load_config(None, dict(provider="custom-ecnu", requested_model=reg.MODEL,
        custom_providers={"custom-ecnu": provider}, memory=dict(use=False, capture=False),
        tools=["read_file", "search_files", "write_file", "edit_file", "run_command"],
        permission_policy=dict(command="allow", verification="allow"), limits=reg.LIMITS))
    reg.require(cfg.custom_providers[cfg.provider].endpoint == reg.ENDPOINT and cfg.requested_model == reg.MODEL
                and cfg.context.max_input_bytes == 262144 and not cfg.generation.request_fields(),
                "模型绑定已变化")
    external = arm == "M"
    group = EvaluationGroup(id=arm, executor="mini_swe_agent" if external else "agent_harness",
                            context_policy="native" if external else "hybrid_budgeted")
    return cfg, Experiment(split=split, groups=[group], max_model_calls=60, seed=reg.SEED), ConnectionTransport


def evidence_ids(messages):
    """提取拟发送 messages 中可见区间提示的调用 ID 摘要与是否无新增区间，重复投影可按摘要去重。"""
    marks = {}
    for msg in messages:
        if msg.get("role") != "tool" or not msg.get("tool_call_id"):
            continue
        try:
            content = json.loads(msg.get("content"))
        except (TypeError, ValueError):
            continue
        data = content.get("data") if isinstance(content, dict) else None
        mark = data.get("read_coverage") if isinstance(data, dict) else None
        if isinstance(mark, dict) and type(mark.get("already_visible_bytes")) is int and mark["already_visible_bytes"] > 0:
            marks[reg.sha(msg["tool_call_id"].encode())] = not mark.get("new_ranges")
    return marks


def transport_for(connection, slot):
    """用冻结的 connection 类创建真实受限传输。slot 只保存事件计量和经 TLS 校验的请求证据。"""
    def record(**fields):
        """将无正文的 fields 追加到试次账本，发出生成请求前落盘，不记录请求头。"""
        with (slot / "requests.jsonl").open("a", encoding="utf8") as f:
            f.write(json.dumps(dict(fields, at=time.time())) + "\n")
            if "started" in fields:
                f.flush()
                os.fsync(f.fileno())

    class VerifiedTransport(connection):
        """在唯一受控端点发单，底层不自动重试，额外连接与生成分开。"""

        def __init__(self):
            """创建本试次的无代理 HTTPX 连接池，计数从零开始。"""
            super().__init__(httpx.AsyncHTTPTransport(trust_env=False, retries=0), self.on_retry)
            self.count = 0  # 已开始的逻辑生成次数，绝不回退。
            self.limited = False  # 上次响应是否限流，连续限流终止后续派发。

        def on_retry(self, index, exception):
            """记录当前逻辑请求的附加连接序号 index 与异常类 exception，禁止记录原文。"""
            record(n=self.count, retry=index, exception=exception)

        async def handle_async_request(self, request):
            """验证 request 的请求体、模型、目标和额度，返回未经更改的响应，拒绝越界调用。"""
            body = json.loads(request.content)
            reg.require(not (reg.HOME / "safety.pause").exists(), "安全停机，禁止新生成")
            reg.require(str(request.url) == reg.ENDPOINT and request.method == "POST"
                        and body["model"] == reg.MODEL and self.count < reg.LIMITS["max_model_turns"]
                        and body.get("max_tokens", body.get("max_completion_tokens")) == reg.LIMITS["model_max_output_tokens"],
                        "试次额度或模型偏移")
            self.count += 1
            record(n=self.count, started=True, request_sha=reg.sha(request.content), size=len(request.content),
                   model=body["model"], stream=body.get("stream", False), coverage=evidence_ids(body["messages"]))
            response = await super().handle_async_request(request)
            network = response.extensions.get("network_stream")
            tls = network.get_extra_info("ssl_object") if network is not None else None
            reg.require(tls is not None and tls.getpeercert(binary_form=True), "无法确认真实 HTTPS 连接")
            record(n=self.count, status=response.status_code, peer=reg.sha(tls.getpeercert(binary_form=True)))
            if response.status_code in (401, 403) or self.limited and response.status_code == 429:
                (reg.HOME / "safety.pause").touch()
            self.limited = response.status_code == 429
            return response

    return VerifiedTransport()


def certified_case(key, expected, suite):
    """复核 key 对应单题 suite、原始双向评分及 expected 固定环境，返回只读证据和证书指纹。"""
    from agent_harness.evaluation import preflight
    import materials

    folder = materials.preflight_folder(key)
    certificate = reg.read(folder / "preflight-certificate.json")
    original, protocol = preflight.validate_original(folder)
    reg.require(preflight.evidence_files(folder) == certificate["files"]
                and original["environments"] == {key: expected} == certificate["environments"]
                and len(protocol["frozen"]) == 1 and protocol["frozen"][0]["record"] == reg.read(suite.parent / "record.json"),
                "双向预检与单题材料不符")
    outcome, = original["preflight"]
    return outcome, reg.digest(folder / "preflight-certificate.json")


async def repository(item, slot, config, experiment, connection, secret):
    """按 item、slot、固定 config 和 experiment 运行真实仓库，connection 计量、secret 仅用来鉴权，返回报告。"""
    from agent_harness.evaluation import preflight
    from agent_harness.evaluation.engine import evaluate
    from agent_harness.evaluation.repository import RepositoryEnvironment
    import materials

    key = item["case"]
    expected, suite = materials.material(key)
    original, certificate = certified_case(key, expected, suite)
    prepare = RepositoryEnvironment.prepare
    verify = preflight.verify_repository

    async def prepared(self, previous=None):
        """将本次 prepare 与已有镜像指纹绑定。previous 为空时也必须对齐全部环境证据。"""
        reg.require(previous is None or previous == expected, "预检环境有歧义")
        result = await prepare(self, expected)
        reg.require(result == expected, "工作树、评分器或镜像发生变化")
        return result

    async def verified(environment, directory, work_root, *, previous=None):
        """复用已核验的双向评分，仍由执行器为 environment 建立和检查新工作树；其他参数沿用原验证接口。"""
        reg.require(previous is None and environment.image == expected["image_id"]
                    and environment.record["instance_id"] == key, "缺少本题原始预检证据")
        return await verify(environment, directory, work_root, previous=original)

    def checkpoint(report):
        """将 report 的唯一编号与健康状态写入私有进度文件，不向调优阶段泄露正式成绩。"""
        reg.store(slot / "progress.json", dict(id=report["id"], state=report["state"], certificate=certificate),
                  replace=True)

    # 适配器只在该独立子进程中生效；原引擎仍执行工作树验证和最终独立评分。
    RepositoryEnvironment.prepare = prepared
    preflight.verify_repository = verified
    schedule = [dict(case_id=key, strategy=item["arm"], repeat=0, run_id=item["run"])]
    try:
        # 仓库与受限账本分目录，避免宿主路径过长；首次发单前环境故障重建也不复用旧工作树。
        workspace = reg.HOME / "repos" / uuid4().hex[:12]
        reg.store(slot / (workspace.name + ".workspace.json"), dict(root=workspace.name, run=item["run"]))
        return await evaluate(suite, config, experiment, slot / "r", workspace, secret,
                              transport=connection, swe_python=materials.SWE,
                              progress=checkpoint, frozen_schedule=schedule)
    finally:
        RepositoryEnvironment.prepare = prepare
        preflight.verify_repository = verify


async def execute(batch, index):
    """从冻结的 batch 选择第 index 个槽位，执行一次；绝不重开已发单的槽位。"""
    from batches import load_batch, check_health

    spec = load_batch(batch)
    item = spec["slots"][index]
    slot = reg.TRIALS / item["run"]
    slot.mkdir(exist_ok=True, parents=True)
    reg.require(not (slot / "requests.jsonl").exists() and not (slot / "result.json").exists(), "禁止再次发单")
    check_health()
    source = spec["sources"][item["arm"]]
    cfg, experiment, cls = runtime(item["arm"], source, spec["digests"][source],
                                   "test" if batch == "formal" else "dev")
    secret = sys.stdin.buffer.read().decode("utf8").strip()
    reg.require(bool(secret), "缺少 ECNU 连接")
    transport = transport_for(cls, slot)
    if batch == "tickets":
        from ticket_worker import ticket
        report = await ticket(item, slot, cfg, transport, secret)
    else:
        report = await repository(item, slot, cfg, experiment, transport, secret)
    if not report["trials"] or not transport.count:
        reg.store(slot / ("early-" + report["id"] + ".json"),
                  dict(state=report["state"], reason=report["stop_reason"], count=transport.count))
        raise RuntimeError("尚未取得有效的执行记录")
    reg.store(slot / "worker.json", dict(id=report["id"], run=item["run"], calls=transport.count,
                                        reconnects=transport.reconnections, mode="https_counted",
                                        snapshot=spec["digests"][source]))


if __name__ == "__main__":
    try:
        from batches import load_batch
        phase, index = sys.argv[1], int(sys.argv[2])
        run_id = load_batch(phase)["slots"][index]["run"]
        with FileLock(str(reg.HOME / (run_id + ".lock")), timeout=0):
            asyncio.run(execute(phase, index))
    except Exception as exc:
        # 避免远端异常携带的输入内容、路径或凭据进入控制台。
        import traceback
        print("worker_failed", type(exc).__name__,
              [(Path(e.filename).name, e.lineno) for e in traceback.extract_tb(exc.__traceback__)[-6:]], flush=True)
        raise SystemExit(2) from None
