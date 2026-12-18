"""只保存有界本地材料，模型上下文只包含经用户选用的脱敏片段。"""

import base64
import hashlib
from io import BytesIO
import re
from uuid import uuid4

from agent_harness.issues.models import Material
from agent_harness.work.tasks import TaskError


def redact(text: str) -> str:
    """遮盖 text 中常见凭据并返回预览；该规则不能替代用户对敏感内容的检查。"""
    text = re.sub(r"(?i)(authorization|cookie|password|api[-_]?key|token|secret)([\"']?\s*[:=]\s*).*", r"\1\2[已隐藏]", text)
    return re.sub(r"(?i)\b(?:bearer\s+|sk-)[a-z0-9_.-]{8,}", "[已隐藏]", text)


def verified_image(raw: bytes) -> str | None:
    """核验 raw 是不超过 2 MiB、1600 万像素的完整单帧 PNG 或 JPEG，返回媒体类型，损坏或超限返回 None。"""
    if not 0 < len(raw) <= 2 * 1024**2:
        return None
    from PIL import Image
    try:
        # 校验结构与实际解码分别进行，避免只保留图片头、损坏压缩数据或截断文件也能成为截图证据。
        with Image.open(BytesIO(raw), formats=("PNG", "JPEG")) as image:
            kind = image.format
            if image.width * image.height > 16_000_000 or getattr(image, "n_frames", 1) != 1:
                return None
            end = b"\x00\x00\x00\x00IEND\xaeB\x60\x82" if kind == "PNG" else b"\xff\xd9"
            if not raw.endswith(end):
                return None
            image.verify()
        with Image.open(BytesIO(raw), formats=("PNG", "JPEG")) as image:
            image.load()
        return "image/png" if kind == "PNG" else "image/jpeg"
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, OverflowError):
        return None


def prepare_material(body: Material) -> tuple[dict, bytes]:
    """校验 body 的格式和体积，返回展示记录与原始字节。拒绝未知图片及混合内容。"""
    mime = "text/plain"
    if body.kind == "image":
        try:
            raw = base64.b64decode(body.image, validate=True)
        except ValueError:
            raise TaskError("invalid_image", "无法读取图片内容。") from None
    else:
        if body.image or not body.text.strip():
            raise TaskError("invalid_material", "请填写文本内容。")
        raw = body.text.encode("utf-8")
    if len(raw) > 2 * 1024 * 1024:
        raise TaskError("material_too_large", "单个材料不能超过 2 MiB。")
    if body.kind == "image":
        mime = verified_image(raw)
        if not mime:
            raise TaskError("invalid_image", "请使用完整的单帧 PNG 或 JPEG 图片，最多 1600 万像素。")
    preview = redact(body.text)
    locations = re.findall(r'(?:File "([^"\n]+)", line (\d+)|([\w./\\-]+\.(?:py|ts|js|java)):(\d+))', preview)
    return {
        **body.model_dump(mode="json", exclude={"version", "text", "image"}),
        "id": str(uuid4()), "mime": mime, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
        "preview": preview[:4000], "truncated": len(preview) > 4000,
        "signals": [line.strip()[:240] for line in preview.splitlines() if re.search(
            r"(?i)error\b|exception\b|assertion|request[_ -]?id|trace[_ -]?id|^\d{4}-\d\d-\d\d|版本|验收条件|预期|实际表现", line)][:12],
        "locations": [f"{a or c}:{b or d}" for a, b, c, d in locations[:20]],
    }, raw


def terms(text: str) -> set[str]:
    """提取 text 的英文标识符及中文二元词，忽略短噪声用于本地工单推荐。"""
    return set(re.findall(r"[a-z0-9_]{2,}|(?=([\u4e00-\u9fff]{2}))", text.lower())) - {""} | set(
        re.findall(r"[a-z0-9_]{2,}", text.lower())
    )
