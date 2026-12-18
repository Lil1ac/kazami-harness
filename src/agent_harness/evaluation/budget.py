"""按冻结服务商的峰时费率逐请求预留与结算；各账本只使用一种整数费用单位。"""

from collections.abc import Callable
from dataclasses import dataclass

from agent_harness.evaluation.models import Experiment
from agent_harness.providers.usage import cache_counts
from agent_harness.runtime.runner import AgentStopped
from agent_harness.schemas import RunConfig


# 1 USD = 10^12 皮美元。以下单 token 峰时费率按本轮批准时的官方价格固定。
USD_PICOS = 10**12
PEAK_RATES = {"prompt_cache_hit_tokens": 6_000, "prompt_cache_miss_tokens": 300_000, "completion_tokens": 1_200_000}
RESERVATION_PICOS = 35 * (USD_PICOS // 100)
MODEL_NAME = "deepseek-flash"
MODEL_VERSION = "deepseek-v4.1-flash-1017"
PRICING_URL = "https://api-docs.deepseek.com/quick_start/pricing/"


@dataclass(frozen=True)
class Tariff:
    """绑定协议快照的费用单位、收据模型和单次预留；所有金额为整数最小单位。"""

    unit: str  # 字段单位，usd_picos 为皮美元，microcredits 为百万分之一 credit。
    model: str  # 归档的计价模型标识。
    response_ids: frozenset[str] | None  # 历史协议锁定回报版本；None 表示网关按固定请求模型计价，可轮换底层模型。
    rates: dict[str, int]  # 峰时每个命中输入、未命中输入及输出 token 的最小单位数。
    reserve: int  # 单次请求上界，在发单前冻结。
    source: str  # 冻结费率时采用的官方说明。


USD_TARIFF = Tariff("usd_picos", MODEL_VERSION, frozenset({MODEL_NAME, MODEL_VERSION}), PEAK_RATES,
                    RESERVATION_PICOS, PRICING_URL)  # 冻结 DeepSeek 实验的历史价格。
ECNU_RATES = {  # 官方对话入口按请求模型计价，元组依次为峰时三档单价与上下文窗口。
    "ecnu-plus": ((20, 200, 800), 256 * 1024),
    "ecnu-max": ((60, 600, 2400), 512 * 1024),
}


def validate_billing_config(config: RunConfig, *, credits: bool = False) -> Tariff:
    """用冻结 config 校验端点和发单边界，返回指定单位的费率；credits=True 只接受 ECNU 官方主模型。"""
    provider = config.custom_providers.get(config.provider)
    if credits:
        model = config.requested_model
        if (provider is None or provider.base_url.rstrip("/") != "https://chat.ecnu.edu.cn/open/api/v1"
                or model not in ECNU_RATES or not config.requires_model_key or config.limits.max_http_attempts_per_turn != 1):
            raise ValueError("credits 预算要求 ECNU 官方 plus 或 max 且关闭 HTTP 自动重试")
        prices, window = ECNU_RATES[model]
        rates = dict(zip(PEAK_RATES, prices, strict=True))
        # 整个模型窗口按未命中输入预留，输出再按独立请求上限计入，避免低估消息封装和系统输入。
        reserve = window * prices[1] + config.limits.model_max_output_tokens * prices[2]
        return Tariff("microcredits", model, None, rates, reserve,
                      "https://developer.ecnu.edu.cn/vitepress/llm/limit.html")
    if (provider is None or provider.base_url.rstrip("/") not in {"https://api.deepseek.com/v1", "https://api.deepseek.com"}
            or config.requested_model != MODEL_NAME or not config.requires_model_key
            or config.limits.max_http_attempts_per_turn != 1 or config.limits.model_max_output_tokens > 8192):
        raise ValueError("逐请求费用检查要求官方 DeepSeek Flash、至多8192输出 token 且关闭 HTTP 重试")
    return USD_TARIFF


def priced_usage(usage: dict | None, tariff: Tariff = USD_TARIFF) -> tuple[int, int] | None:
    """按 tariff 从 usage 返回总 token 和峰时金额；ECNU 缺缓存细分按全未命中估算，矛盾计数返回 None。"""
    if not isinstance(usage, dict):
        return None
    if tariff.unit == "microcredits":
        counts = cache_counts(usage, estimate_missing=True)
        if counts is None:
            return None
        usage = {**usage, "prompt_cache_hit_tokens": counts[0], "prompt_cache_miss_tokens": counts[1]}
    fields = (*tariff.rates, "prompt_tokens", "total_tokens")
    if any(type(usage.get(key)) is not int or usage[key] < 0 for key in fields):
        return None
    if (usage["prompt_tokens"] != usage["prompt_cache_hit_tokens"] + usage["prompt_cache_miss_tokens"]
            or usage["total_tokens"] != usage["prompt_tokens"] + usage["completion_tokens"]):
        return None
    return usage["total_tokens"], sum(usage[key] * rate for key, rate in tariff.rates.items())


class BatchBudget:
    """串行评测的批次账本。save 在每次发单前及回执后保存同一报告检查点。"""

    tariff = USD_TARIFF  # 历史多阶段 Campaign 单独构造美元账本，单批实验使用实例费率。

    def __init__(self, experiment: Experiment, report: dict, save: Callable[[], None], tariff: Tariff = USD_TARIFF) -> None:
        """按 tariff 将 experiment 指定的同单位限额写入 report；save 同步落盘，异常向宿主传播。"""
        self.tariff = tariff
        unit = tariff.unit
        if unit == "microcredits":
            assert experiment.max_cost_credits is not None
            limit = experiment.max_cost_credits * 10**6
        else:
            assert experiment.max_cost_cents is not None
            limit = experiment.max_cost_cents * (USD_PICOS // 100)
        self.report = report  # 与目标题单和当前活跃试次一起落盘。
        self.save = save  # 保存失败时让请求在发送前终止。
        self.state = {  # 每次同步更新，报告读取方看到一个原子快照。
            f"limit_{unit}": limit,
            f"reservation_{unit}": tariff.reserve,
            "pricing_url": tariff.source,
            "pricing_model": tariff.model,
            f"peak_{unit}_per_token": tariff.rates,
            "max_calls": experiment.max_model_calls,
            "max_known_tokens": experiment.max_known_tokens,
            "calls_admitted": 0,
            "known_tokens": 0,
            f"known_{unit}": 0,
            f"reserved_{unit}": 0,
            "stop_reason": None,
            "requests": [],
        }
        report["budget"] = self.state

    @property
    def stop_reason(self) -> str | None:
        """返回当前整批停止原因；空表示可继续接纳，额度拒绝同样先持久化。"""
        return self.state["stop_reason"]

    def blocking_reason(self) -> str | None:
        """返回下一次请求无法接纳的原因，额度足够且无停止原因时返回 None。"""
        state = self.state
        if self.stop_reason is not None:
            return self.stop_reason
        if state["calls_admitted"] >= state["max_calls"]:
            return "batch_model_limit"
        unit = self.tariff.unit
        if state[f"known_{unit}"] + state[f"reserved_{unit}"] + self.tariff.reserve > state[f"limit_{unit}"]:
            return "batch_cost_limit"
        return None

    def authorize(self, run_id: str, turn: int, purpose: str) -> None:
        """在发送 run_id 第 turn 个执行或摘要请求前落盘预留，预算拒绝抛 AgentStopped。"""
        state = self.state
        reason = self.blocking_reason()
        if reason:
            state["stop_reason"] = reason
            self.save()
            raise AgentStopped("limit_exceeded", reason)
        reserved = "reserved_" + self.tariff.unit
        if state[reserved]:
            raise ValueError("上次模型请求未结算")
        state["calls_admitted"] += 1
        state[reserved] += self.tariff.reserve
        state["requests"].append({"run_id": run_id, "turn": turn, "purpose": purpose,
                                  "status": "reserved", reserved: self.tariff.reserve})
        self.save()

    def _reservation(self, run_id: str, turn: int) -> dict:
        """返回 run_id/turn 对应的唯一待结算记录；顺序或身份错误抛 ValueError。"""
        requests = self.state["requests"]
        if not requests or (requests[-1]["run_id"], requests[-1]["turn"], requests[-1]["status"]) != (run_id, turn, "reserved"):
            raise ValueError("模型回执未绑定唯一预留")
        return requests[-1]

    def release_not_sent(self, run_id: str, turn: int, error_code: str) -> None:
        """释放 run_id/turn 明确未发送的费用预留；保留逻辑序号和 error_code 并原子保存。"""
        request = self._reservation(run_id, turn)
        request.update(status="not_sent", error_code=error_code)
        reserved = "reserved_" + self.tariff.unit
        self.state[reserved] -= request[reserved]
        self.save()

    def settle(self, run_id: str, turn: int, usage: dict | None, model: str | None,
               error_code: str | None = None) -> str | None:
        """结算 run_id/turn 对应的一次回执。缺失 usage 保留预留；异常模型或未知回执立即阻断执行。"""
        state = self.state
        request = self._reservation(run_id, turn)
        charge = priced_usage(usage, self.tariff)
        expected = self.tariff.response_ids
        unexpected = expected is not None and model is not None and (not isinstance(model, str) or model.lower() not in expected)
        if unexpected:
            charge = None  # 原费率不能用于已切换的服务端模型。
        request.update(model=model, usage=usage, error_code=error_code)
        if charge is None:
            request["status"] = "unknown"
            state["stop_reason"] = ("evaluation_model_changed" if unexpected else
                                    error_code if error_code in {"model_authentication", "model_rate_limited", "model_bad_request"} else
                                    "unknown_usage")
            self.save()
            return self.stop_reason
        tokens, cost = charge
        known, reserved = "known_" + self.tariff.unit, "reserved_" + self.tariff.unit
        request.update(status="settled", known_tokens=tokens)
        request[known] = cost
        state["known_tokens"] += tokens
        state[known] += cost
        state[reserved] -= self.tariff.reserve
        if cost > self.tariff.reserve:
            state["stop_reason"] = "evaluation_rate_mismatch"
        elif state["known_tokens"] >= state["max_known_tokens"]:
            state["stop_reason"] = "batch_known_token_threshold"
        self.save()
        return self.stop_reason if state["stop_reason"] == "evaluation_rate_mismatch" else None

    def run_cost(self, run_id: str) -> dict:
        """汇总 run_id 的已预留请求，返回该试次费用、保留预留及完整性，可在异常终态调用。"""
        requests = [item for item in self.state["requests"] if item["run_id"] == run_id]
        pending = [item for item in requests if item["status"] in {"reserved", "unknown"}]
        known, reserved = "known_" + self.tariff.unit, "reserved_" + self.tariff.unit
        return {known: sum(item.get(known, 0) for item in requests),
                reserved: sum(item[reserved] for item in pending),
                "complete": not pending}
