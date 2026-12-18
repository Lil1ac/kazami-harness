"""只针对本次 ecnu-plus 服务实验的费率与请求保护，不改变其他实验的历史费率或原始模型回执。"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from agent_harness.evaluation.budget import validate_billing_config
from agent_harness.evaluation.participant import Guard
from agent_harness.providers.usage import cache_counts

from prepare import ENDPOINT, MODEL, RESPONSE_IDS

BEIJING = timezone(timedelta(hours=8))  # 固定按北京时间计算工作日和计费时段。
BASE = dict(prompt_cache_hit_tokens=8, prompt_cache_miss_tokens=80, completion_tokens=320)  # 谷时微点/token。
WINDOW = 512 * 1024  # 官方输入及输出总窗口，预留时再加输出上限以保守控制。


def tariff(config):
    """按 config 校验单次尝试、ECNU 官方地址与请求模型，返回含峰时预留的本实验专用费率。"""
    billing = validate_billing_config(config, credits=True)
    if config.requested_model != MODEL or config.custom_providers[config.provider].endpoint != ENDPOINT:
        raise ValueError("本研究仅允许指定的 ecnu-plus 官方请求入口")
    peak = {k: 2 * v for k, v in BASE.items()}
    reserve = WINDOW * peak["prompt_cache_miss_tokens"] + config.limits.model_max_output_tokens * peak["completion_tokens"]
    return replace(billing, rates=peak, reserve=reserve)


def period(when):
    """按有时区的请求时间 when 判定费率，工作日 08:00 含至 22:00 不含为峰时。"""
    if when.utcoffset() is None:
        raise ValueError("缺少带时区的计费时间")
    local = when.astimezone(BEIJING)
    return "peak" if local.weekday() < 5 and 8 <= local.hour < 22 else "off_peak"


def applied(peak, band):
    """由已验证的 peak 和实际档位 band 选择费率，跨时段请求按较高档预留和估算。"""
    if band not in {"peak", "off_peak"}:
        raise ValueError("计费时段不明")
    return peak if band == "peak" else replace(peak, rates=BASE.copy())


def detail(usage):
    """从模型 usage 返回三档计数，缺缓存明细时按全部未命中估算并标记。无效用量由 Guard 阻断。"""
    if not isinstance(usage, dict) or not (counts := cache_counts(usage, estimate_missing=True)):
        return None
    return dict(hit=counts[0], miss=counts[1], output=usage.get("completion_tokens"),
                estimated=cache_counts(usage, estimate_missing=False) is None)


class ServiceGuard(Guard):
    """逐笔保留原始回执名和时段，始终以峰时最大值预算。异名只在本服务明示的范围内允许。"""

    def authorize(self, run_id, turn, purpose):
        """为 run_id、turn 和 purpose 预留单次峰时费用，落盘带时区的时间后才能实际发单。"""
        super().authorize(run_id, turn, purpose)
        self.pending(run_id, turn)["requested_at"] = datetime.now(BEIJING).isoformat()
        self.save()

    def settle(self, run_id, turn, usage, model, error_code=None):
        """按 run_id 与 turn 核对 usage、model 及可选 error_code，返回停止原因。原始回执从不改名。"""
        row = self.pending(run_id, turn)
        before = datetime.fromisoformat(row["requested_at"])
        after = datetime.now(BEIJING)
        band = "peak" if "peak" in (period(before), period(after)) else "off_peak"
        row.update(settled_at=after.isoformat(), period=band, breakdown=detail(usage))
        name = row["arm"]
        peak = self.tariffs[name]
        if model not in RESPONSE_IDS:
            self.batch["reason"] = self.batch["reason"] or "response_model_mismatch"
        # 基类同步结算并落盘；即使结算失败，下一笔授权也只能看到峰时费率。
        try:
            if peak:
                self.tariffs[name] = applied(peak, band)
            return super().settle(run_id, turn, usage, model, error_code)
        finally:
            self.tariffs[name] = peak
