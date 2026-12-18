"""从已归档的命令捕获流提取有界诊断，保留错误位置与测试结论。"""

from io import StringIO
import re


_COLOR = re.compile(r"\x1b\[[0-9;]*m")  # 仅清理展示用颜色控制符，原始归档不变。
_LOCATION = re.compile(r"(?:\.\w{1,12}:\d+|File [\"'].+?[\"'], line \d+|Traceback \(most recent)")  # 文件行号或栈起点。
_ASSERTION = re.compile(r"^\s*(?:E\s+|>\s+assert\b|assert\b|AssertionError\b|Expected:|Received:)")  # 失败断言和预期值。
_OUTCOME = re.compile(r"(^\s*(?:FAILED|ERROR|FAIL:|OK\b|Ran \d+ tests?)|\b\d+\s+(?:passed|failed|errors?)\b)", re.I)  # 测试汇总。


def command_excerpt(text: str, limit: int) -> str:
    """从单个 stdout 或 stderr 的 text 中取不超过 limit 个字符的预览，不读取或执行外部内容。

    limit 为正数；优先列出诊断行，找不到时保留开头及末尾的上下文。只记录有界行，避免长日志产生
    与行数成比例的额外索引；对整行超长的输入仅检查行首。返回文本不改变实际退出码的语义。
    """
    if len(text) <= limit:
        return text
    # 每类保留首条和最近一条，避免警告堆栈挤掉真正的失败断言和测试汇总。
    markers = (_ASSERTION, _LOCATION, _OUTCOME)
    lines: dict[tuple[int, bool], str] = {}
    for line in StringIO(text):
        row = _COLOR.sub("", line[:1024]).strip()
        if not row:
            continue
        for index, marker in enumerate(markers):
            if marker.search(row):
                lines[index, (index, False) in lines] = row[:min(240, limit // 6)]
    selected = dict.fromkeys(lines[k] for k in sorted(lines))
    if selected:
        return "\n".join(selected)[:limit]
    half = (limit - 3) // 2
    return (text[:half] + "\n…\n" + text[-half:])[:limit] if limit > 4 else text[:limit]
