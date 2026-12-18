"""从单次请求的供应商用量拆分缓存输入，供运行视图和评测账本共同使用。"""


def cache_counts(usage: dict, *, estimate_missing: bool = False) -> tuple[int, int] | None:
    """从 usage 读取网关缓存命中与未命中数；缺失时返回 None，estimate_missing=True 时按全未命中预估。"""
    total = usage.get("prompt_tokens")
    details = usage.get("prompt_tokens_details") or {}
    if type(total) is not int or total < 0 or not isinstance(details, dict):
        return None
    hits = usage.get("prompt_cache_hit_tokens", details.get("cached_tokens"))
    misses = usage.get("prompt_cache_miss_tokens")
    if hits is None and misses is None:
        return (0, total) if estimate_missing else None
    if hits is None and type(misses) is int:
        hits = total - misses
    if type(hits) is not int or not 0 <= hits <= total or details.get("cached_tokens", hits) != hits:
        return None
    if misses is not None and (type(misses) is not int or misses != total - hits):
        return None
    return hits, total - hits
