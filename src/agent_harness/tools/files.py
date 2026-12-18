"""工作区内的 UTF-8 分页、文本和 Python 定义检索、原子写入与版本核验的局部编辑。"""

import codecs
import fnmatch
import hashlib
import json
import keyword
import os
import re
import stat
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from agent_harness.schemas import DataModel
from agent_harness.execution.workspace import Workspace, WorkspaceError


# 文件工具的严格参数结构；使用类前注释，保持自动生成的工具 JSON Schema 不变。
class ReadFileArguments(DataModel):
    path: str = Field(min_length=1, description="工作区内的文件路径，推荐相对路径。")
    offset: int = Field(default=0, ge=0, description="从 UTF-8 字符边界开始的字节偏移。")
    max_bytes: int = Field(default=8192, ge=1, le=65536, description="本页最多返回的 UTF-8 字节数。")
    start_line: int | None = Field(default=None, ge=1, description="从 1 开始的文件行号；指定后使用按行读取。")
    max_lines: int | None = Field(default=None, ge=1, le=1000, description="按行读取的最多行数，省略时为 40。")

    @model_validator(mode="after")
    def validate_page(self) -> "ReadFileArguments":
        """核对按行或按字节的选择，返回原参数；互相冲突时抛 ValueError。"""
        if self.start_line is None and self.max_lines is not None:
            raise ValueError("max_lines 需要 start_line")
        if self.start_line is not None and self.offset:
            raise ValueError("start_line 与非零 offset 不能同时使用")
        return self

    @field_validator("path")
    @classmethod
    def nonblank_path(cls, value: str) -> str:
        """拒绝纯空白路径和空字节，合法路径原样交给工作区边界检查。"""
        if not value.strip() or "\x00" in value:
            raise ValueError("路径不能为空白或包含空字节")
        return value


# 保持既有文件工具异常导入接口，同时让所有工具共用同一套边界错误协议。
FileToolError = WorkspaceError


def _resolve_file(workspace: Path, runs_root: Path, requested: str) -> Path:
    """将文件工具的路径解析委托给统一工作区边界，保留既有调用接口。"""
    return Workspace(workspace, runs_root).resolve(requested)


def _decode_page(raw: bytes, max_bytes: int, preview_chars: int) -> tuple[str, int]:
    """在完整 UTF-8 字符边界截取一页，返回文本及其实际占用的字节数。

    raw 包含最多四字节前瞻，用于区分分页截断与损坏编码；文本再按字符限额裁剪，
    返回的字节数按最终文本重新计算，供调用方生成准确的 next_offset。
    """
    candidate = raw[:max_bytes]
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        # 增量解码器保留末尾未完整的字符，返回内容不会出现替代符或半个码点。
        content = decoder.decode(candidate, final=False)
        pending = decoder.getstate()[0]
        if pending:
            used = len(candidate) - len(pending)
            first_byte = pending[0]
            character_bytes = 2 if first_byte < 0xE0 else 3 if first_byte < 0xF0 else 4
            # 多读的至多四个字节只用来区分合法分页边界与真正损坏的 UTF-8。
            raw[used : used + character_bytes].decode("utf-8", errors="strict")
            if used == 0:
                raise FileToolError(
                    "max_bytes_too_small", "max_bytes 无法容纳下一个完整字符，请设置为至少 4。"
                )
    except UnicodeDecodeError:
        raise FileToolError("invalid_encoding", "文件不是有效的 UTF-8 文本，请先转换编码。") from None
    content = content[:preview_chars]
    return content, len(content.encode("utf-8"))


def _file_signature(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """返回对象、长度、修改时间及权限；info 为 stat/fstat 结果，内容版本另用 SHA-256。

    Windows 的 stat/fstat 对 ctime 的语义可能不同，不能用它比较同一文件的句柄和路径。
    """
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode


# 整份文件的换行类型；none表示没有换行，mixed包含多种换行，超出扫描预算另用None表示未知。
NewlineStyle = Literal["lf", "crlf", "cr", "mixed", "none"]


def _newline_style(line_feeds: int, carriage_returns: int, pairs: int) -> NewlineStyle:
    """根据完整计数返回换行类型，不访问文件；line_feeds/carriage_returns包含pairs中的字符。

    三个参数分别是LF、CR字符总数与CRLF对数；无换行返回none，多种换行返回mixed。
    """
    counts = {"lf": line_feeds - pairs, "crlf": pairs, "cr": carriage_returns - pairs}
    present = [kind for kind, count in counts.items() if count]
    return "none" if not present else present[0] if len(present) == 1 else "mixed"


def _inspect_open_file(stream: BinaryIO, max_bytes: int) -> tuple[str, NewlineStyle]:
    """从stream同时计算完整SHA-256和换行类型，返回二元组；max_bytes为完整检查的字节预算。

    最多读取max_bytes+1字节，超限抛file_changed；以64KiB块扫描且处理跨块CRLF。
    句柄位置移至末尾，调用方负责路径、普通文件和前后状态检查，不扩大模型可见内容。
    """
    stream.seek(0)
    digest = hashlib.sha256()
    remaining = max_bytes + 1
    line_feeds = carriage_returns = pairs = 0  # 原始字符和配对数量，用于完整文件分类。
    previous_cr = False  # 上一个块以CR结尾时，下一块首个LF仍与其属于同一CRLF。
    while remaining:
        block = stream.read(min(65536, remaining))
        if not block:
            return digest.hexdigest(), _newline_style(line_feeds, carriage_returns, pairs)
        digest.update(block)
        line_feeds += block.count(b"\n")
        carriage_returns += block.count(b"\r")
        pairs += block.count(b"\r\n") + int(previous_cr and block.startswith(b"\n"))
        previous_cr = block.endswith(b"\r")
        remaining -= len(block)
    raise FileToolError("file_changed", "文件在读取期间变大，请重新读取后编辑。")


@contextmanager
def _open_checked_file(workspace: Path, runs_root: Path, requested: str) -> Iterator[tuple[Path, BinaryIO, os.stat_result]]:
    """在工作区内打开 requested，提供实际路径、只读句柄和初始状态；退出时核对路径和文件版本。"""
    path = _resolve_file(workspace, runs_root, requested)
    try:
        before = path.stat()
        if not stat.S_ISREG(before.st_mode):
            raise FileToolError("not_regular_file", "只能读取普通文件，不能读取目录或设备。")
        # POSIX 使用 NONBLOCK 避免路径被替换为 FIFO 后阻塞；再用 fstat 检查实际句柄。
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb", buffering=0) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise FileToolError("not_regular_file", "只能读取普通文件，不能读取目录或设备。")
            # 文件解析与打开之间若发生变化，拒绝本次读取；本地模式不承诺抵御恶意宿主。
            if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                raise FileToolError("file_read_error", "读取期间文件发生变化，请重试。")
            if _resolve_file(workspace, runs_root, requested) != path:
                raise FileToolError("file_read_error", "读取期间文件路径发生变化，请重试。")
            yield path, stream, opened
            if (_file_signature(before) != _file_signature(opened)
                    or _file_signature(os.fstat(stream.fileno())) != _file_signature(opened)
                    or _file_signature(path.stat()) != _file_signature(opened)
                    or _resolve_file(workspace, runs_root, requested) != path):
                raise FileToolError("file_changed", "读取期间文件发生变化，请重新读取后编辑。")
    except FileToolError:
        raise
    except FileNotFoundError:
        raise FileToolError("file_not_found", "文件不存在，请检查工作区内的路径。") from None
    except PermissionError:
        raise FileToolError("permission_denied", "没有读取此文件的权限。") from None
    except (OSError, ValueError, OverflowError):
        raise FileToolError("file_read_error", "文件读取失败，请检查文件状态后重试。") from None


_LINE_BREAK = re.compile(rb"\r\n|[\n\r\v\f\x1c-\x1e]|\xc2\x85|\xe2\x80[\xa8\xa9]")  # 与搜索的 splitlines 行号一致。
_MAX_LINE_SCAN_BYTES = 8 * 1024 * 1024  # 按行定位需要从头找边界；大型文本可按字节分页。


def _line_range(source: bytes, start_line: int, max_lines: int) -> tuple[int, int]:
    """返回 source 中从 1 起的 start_line、最多 max_lines 行对应的半开 UTF-8 字节区间。

    空文件第一行返回空范围；其他超出文件的行抛 invalid_line。按原始行结束符计量，
    CRLF 作为同一个行边界，返回范围不改变换行字节。
    """
    start = 0 if start_line == 1 else None
    for number, delimiter in enumerate(_LINE_BREAK.finditer(source), start=1):
        if number + 1 == start_line:
            start = delimiter.end()
        if start is not None and number == start_line + max_lines - 1:
            return start, delimiter.end()
    if start is None or (start_line > 1 and start == len(source)):
        raise FileToolError("invalid_line", "start_line 超过文件最后一行。")
    return start, len(source)


def read_file(
    workspace: Path,
    runs_root: Path,
    arguments: ReadFileArguments,
    preview_chars: int,
    max_edit_bytes: int,
) -> dict:
    """读取工作区普通文件的一页UTF-8内容，返回分页位置、大小、完整内容指纹与换行类型。

    workspace/runs_root 限定访问范围。offset/max_bytes 为字节，start_line 非空时
    从指定行起读取至 max_lines 或页面预算。preview_chars 限制回执可见字符。
    文件大小不超过 max_edit_bytes 时给出完整 SHA-256 和换行类型；大文件这两项为 None。
    按行读取有独立扫描大小上限，超限可用字节分页。回执游标始终对应实际可见内容。
    """
    offset = arguments.offset
    line_limit = arguments.max_lines or 40
    page_end: int | None = None  # 按行时为所选区间的原始结束字节；字节模式沿用文件尾。
    with _open_checked_file(workspace, runs_root, arguments.path) as (path, stream, opened):
        sha256, newline = None, None
        if arguments.start_line is None:
            if offset > opened.st_size:
                raise FileToolError("invalid_offset", "offset 超过文件末尾，请使用上页的 next_offset。")
            stream.seek(offset)
            raw = stream.read(arguments.max_bytes + 4)
            if opened.st_size <= max_edit_bytes:
                sha256, newline = _inspect_open_file(stream, max_edit_bytes)
        else:
            if opened.st_size > _MAX_LINE_SCAN_BYTES:
                raise FileToolError("line_scan_limit", "文件超过按行定位预算，请用 offset 分页。")
            source = stream.read(opened.st_size + 1)
            if len(source) != opened.st_size:
                raise FileToolError("file_changed", "文件在读取期间发生变化，请重读。")
            offset, page_end = _line_range(source, arguments.start_line, line_limit)
            raw = source[offset : min(page_end, offset + arguments.max_bytes + 4)]
            if opened.st_size <= max_edit_bytes:
                sha256 = hashlib.sha256(source).hexdigest()
                newline = _newline_style(source.count(b"\n"), source.count(b"\r"), source.count(b"\r\n"))
    if raw and raw[0] & 0xC0 == 0x80 and offset == 0:
        raise FileToolError("invalid_encoding", "文件不是有效的 UTF-8 文本，请先转换编码。")
    if raw and raw[0] & 0xC0 == 0x80:
        raise FileToolError("invalid_offset", "offset 位于字符内部，请使用上页的 next_offset。")
    content, bytes_read = _decode_page(raw, arguments.max_bytes, preview_chars)
    end = offset + bytes_read
    eof = end == opened.st_size
    result = {
        "path": path.relative_to(workspace).as_posix(),
        "content": content,
        "offset": offset,
        "next_offset": None if eof else end,
        "bytes_read": bytes_read,
        "eof": eof,
        "size_bytes": opened.st_size,
        "sha256": sha256,
        "newline": newline,
    }
    if arguments.start_line is not None:
        result.update(start_line=arguments.start_line,
                      end_line=arguments.start_line + len(content.splitlines()) - 1 if content else None,
                      # 字节或字符限额截断时，使用准确的 next_offset 继续这一段。
                      next_line=arguments.start_line + line_limit if not eof and end == page_end else None)
    return result


def fit_read_page(receipt: dict, inline_bytes: int) -> dict:
    """按实际序列化字节预算收窄一次成功的 read_file 回执，返回与可见文本一致的游标。

    receipt 是已附带运行及调用证据的工具结果；inline_bytes 是外置判断使用的 UTF-8 上限。
    不重新访问文件或改写传入字典。原页可放下直接复用，连一个字符也无法容纳时沿用外置回读。
    """
    data = receipt.get("data")
    if not isinstance(data, dict) or not data.get("content") or "offset" not in data:
        return receipt

    def fits(candidate: dict) -> bool:
        """按运行时写入消息的相同 JSON 格式判断候选回执 candidate 是否无需外置。"""
        return len(json.dumps(candidate, ensure_ascii=False, allow_nan=False).encode("utf-8")) <= inline_bytes

    if fits(receipt):
        return receipt
    text = data["content"]
    # 在字符边界二分，实际占用包含 JSON 转义、完整文件指纹、调用编号及分页元数据。
    left, right = 1, len(text) - 1
    best = receipt
    while left <= right:
        count = (left + right) // 2
        visible = text[:count]
        size = len(visible.encode("utf-8"))
        page = {**data, "content": visible, "bytes_read": size,
                "next_offset": data["offset"] + size, "eof": False}
        if data.get("start_line") is not None:
            # 截断点可能在一行中间，按字节续读才能避免跳过该行后半部分。
            page.update(end_line=data["start_line"] + len(visible.splitlines()) - 1, next_line=None)
        candidate = {**receipt, "data": page, "truncated": True}
        if fits(candidate):
            best = candidate
            left = count + 1
        else:
            right = count - 1
    return best


def read_file_snapshot(workspace: Path, runs_root: Path, requested: str, max_bytes: int) -> bytes:
    """读取并核对 workspace 内 requested 的完整字节；max_bytes 是上限，超限拒绝，无写入。"""
    with _open_checked_file(workspace, runs_root, requested) as (_, stream, opened):
        if opened.st_size > max_bytes:
            raise FileToolError("reference_source_too_large", "源文件超过项目引用的读取上限。")
        raw = stream.read(max_bytes + 1)
        if len(raw) != opened.st_size:
            raise FileToolError("file_changed", "读取期间文件发生变化，请重新预览。")
    return raw

# 搜索参数只表达字面量匹配与有界结果，不接受正则执行或额外宿主路径。
class SearchFilesArguments(DataModel):
    query: str = Field(min_length=1, max_length=4096, description="区分大小写的单行字面量文本，不使用正则。")
    directory: str = Field(default=".", min_length=1, description="工作区内的起始目录。")
    glob: str = Field(default="*", min_length=1, max_length=512, description="相对于起始目录的通配模式；**/ 匹配零或多级目录，例如 **/*.py 包含根目录和嵌套文件。")
    limit: int = Field(default=50, ge=1, le=200, description="最多返回的匹配行数。")

    @field_validator("query")
    @classmethod
    def single_line_query(cls, value: str) -> str:
        """限制查询为非空单行字面量，避免跨行含义和空字节路径混淆。"""
        if any(character in value for character in "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00"):
            raise ValueError("查询必须为单行字面量")
        return value

    @field_validator("directory", "glob")
    @classmethod
    def valid_search_path(cls, value: str) -> str:
        """拒绝空白路径或模式及空字节，其余路径交由统一边界判断。"""
        if not value.strip() or "\x00" in value:
            raise ValueError("路径或模式无效")
        return value


# Python 检索插件按需公开符号模式，共享字面量查询的路径、预览和数量约束。
class PythonSearchArguments(SearchFilesArguments):
    mode: Literal["literal", "python_symbol", "find_references", "find_callers", "find_callees",
                  "find_related_tests", "get_impact_scope"] = Field(
        default="literal", description="literal 查原文，python_symbol 查定义，其他模式按完整标识符查引用、调用、测试或影响范围。"
    )

    @model_validator(mode="after")
    def check_symbol(self) -> "PythonSearchArguments":
        """返回已校验参数；符号模式的 query 不是合法的单个 Python 标识符时抛 ValueError。"""
        if self.mode != "literal" and (not self.query.isidentifier() or keyword.iskeyword(self.query)):
            raise ValueError("Python 符号检索需要单个类名、函数名或方法名")
        return self


# 写入参数要求调用方显式允许覆盖，默认仅能创建新文件。
class WriteFileArguments(DataModel):
    path: str = Field(min_length=1, description="工作区内的目标文件路径，父目录可自动创建。")
    content: str = Field(description="要写入的完整 UTF-8 文本。")
    overwrite: bool = Field(default=False, description="仅为 true 时允许原子替换已有普通文件。")

    @field_validator("path")
    @classmethod
    def nonblank_path(cls, value: str) -> str:
        """拒绝空白路径和空字节，保持与读取工具一致的路径输入约束。"""
        if not value.strip() or "\x00" in value:
            raise ValueError("路径不能为空白或包含空字节")
        return value


# 固定扫描上限独立于结果上限，避免无匹配目录或超大文件拖住 Agent 循环。
MAX_SEARCH_FILES = 1000
MAX_SEARCH_ENTRIES = 10000
MAX_SEARCH_FILE_BYTES = 1024 * 1024
MAX_SEARCH_TOTAL_BYTES = 8 * 1024 * 1024


def _search_file_text(boundary: Workspace, path: Path, available_bytes: int) -> tuple[str | None, int, str | None]:
    """有界读取已枚举的普通文件 path，返回 UTF-8 文本、读取字节数和可选跳过原因。

    boundary 为已校验的工作区，available_bytes 是本次全局尚可读取的字节数。
    文件在打开或读取期间变化时丢弃文本；从句柄读取前复核路径及文件身份。
    """
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return None, 0, "not_regular_file"
        if before.st_size > MAX_SEARCH_FILE_BYTES:
            return None, 0, "file_size_limit"
        if before.st_size > available_bytes:
            return None, 0, "total_bytes_limit"
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb", buffering=0) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                return None, 0, "not_regular_file"
            boundary.check_scanned_path(path)
            if _file_signature(before) != _file_signature(opened) or _file_signature(path.lstat()) != _file_signature(opened):
                return None, 0, "file_changed"
            raw = stream.read(min(MAX_SEARCH_FILE_BYTES, available_bytes) + 1)
            if _file_signature(os.fstat(stream.fileno())) != _file_signature(opened) or _file_signature(path.lstat()) != _file_signature(opened):
                return None, len(raw), "file_changed"
        if len(raw) > MAX_SEARCH_FILE_BYTES:
            return None, len(raw), "file_size_limit"
        if len(raw) > available_bytes:
            return None, len(raw), "total_bytes_limit"
        if b"\x00" in raw:
            return None, len(raw), "binary_file"
        try:
            return raw.decode("utf-8", errors="strict"), len(raw), None
        except UnicodeDecodeError:
            return None, len(raw), "invalid_encoding"
    except WorkspaceError:
        return None, 0, "path_changed"
    except PermissionError:
        return None, 0, "permission_denied"
    except (OSError, ValueError, OverflowError):
        return None, 0, "unreadable_file"


def _entry_name(entry: os.DirEntry) -> str:
    """按目录项名称稳定排序，保证同样目录结构下的搜索顺序可复现。"""
    return entry.name


def _glob_matches(relative: str, pattern: str) -> bool:
    """匹配 relative 相对路径与 pattern；独立 ** 段匹配零或多级目录，返回布尔值。

    不含独立 ** 的模式沿用 fnmatchcase，保留普通 * 跨目录及大小写行为。
    递归模式按 POSIX 路径分段，用可达下标迭代避免深层路径或重复 ** 递归爆栈。
    """
    patterns = pattern.split("/")
    if "**" not in patterns:
        return fnmatch.fnmatchcase(relative, pattern)
    parts = relative.split("/")
    positions = {0}  # 已匹配的路径分段数；每次只保留当前模式可到达的下标。
    for segment in patterns:
        if segment == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {index + 1 for index in positions
                         if index < len(parts) and fnmatch.fnmatchcase(parts[index], segment)}
        if not positions:
            return False
    return len(parts) in positions


def _literal_search_prefix(pattern: str) -> tuple[str, ...]:
    """提取相对 glob 的固定路径分段，供搜索跳过不可能命中的分支；无固定前缀返回空元组。"""
    parts = []
    for segment in pattern.split("/"):
        if segment in {"", ".", ".."} or any(mark in segment for mark in "*?["):
            break
        parts.append(segment)
    return tuple(parts)


def _symbol_lines(text: str, query: str, mode: str, path: str) -> set[int]:
    """按 mode 在已核验的 text 中查询 query，path 判定是否为测试，返回 1 起始行号。"""
    from agent_harness.intelligence.symbols import matches, parse_python
    parsed = parse_python(text)
    if parsed["partial"]:
        raise ValueError("Python 解析不完整")
    direction = {"python_symbol": "definition", "find_related_tests": "tests", "get_impact_scope": "impact"}.get(
        mode, mode.removeprefix("find_"))
    tests = bool(re.search(r"(^|/)(tests?/|test_)|_test\.py$", path))
    return {row[0] for row in parsed["rows"] if matches(direction, query, row, tests)}


def search_files(
    workspace: Path,
    runs_root: Path,
    arguments: SearchFilesArguments,
    preview_chars: int,
) -> dict:
    """递归搜索有界普通 UTF-8 文件，返回相对路径、行号与明确的不完整标记。

    不跟随链接或 junction 目录，记录目录也不会进入扫描。匹配数、扫描目录项、
    文件数、单文件与累计字节均设上限；跳过只报告固定原因的计数而不泄露路径。
    """
    boundary = Workspace(workspace, runs_root)
    start = boundary.resolve(arguments.directory, must_exist=True)
    if not start.is_dir():
        raise FileToolError("not_directory", "搜索起点必须是工作区内的目录。")
    if preview_chars < 1:
        raise FileToolError("invalid_limit", "搜索预览字符限额必须大于零。")
    matches: list[dict] = []
    skipped: Counter[str] = Counter()
    scanned_files = 0
    scanned_entries = 0
    scanned_bytes = 0
    remaining_chars = preview_chars
    truncated = False
    directories = [start]
    symbols = isinstance(arguments, PythonSearchArguments) and arguments.mode != "literal"
    prefix = _literal_search_prefix(arguments.glob)
    exact_file = len(prefix) == len(arguments.glob.split("/"))
    stop = False
    while directories and not stop:
        directory = directories.pop()
        try:
            boundary.check_scanned_path(directory, directory=True)
            entries = []
            # 只缓存受全局目录项预算约束的一小段，避免先整目录排序造成无界内存占用。
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    if scanned_entries >= MAX_SEARCH_ENTRIES:
                        skipped["entry_limit"] += 1
                        truncated = stop = True
                        break
                    scanned_entries += 1
                    entries.append(entry)
        except WorkspaceError as error:
            reason = {
                "run_records_forbidden": "run_records",
                "permission_path_denied": "outside_workspace",
                "path_outside_workspace": "outside_workspace",
            }.get(error.code, "path_changed")
            skipped[reason] += 1
            continue
        except PermissionError:
            skipped["permission_denied"] += 1
            continue
        except OSError:
            skipped["unreadable_directory"] += 1
            continue
        children: list[Path] = []
        for entry in sorted(entries, key=_entry_name):
            path = Path(entry.path)
            try:
                relative = path.relative_to(start)
                parts = relative.parts
                if parts[:len(prefix)] != prefix[:len(parts)]:
                    continue  # glob 指定的固定路径以外，无需打开目录或校验文件。
                if entry.is_symlink() or entry.is_junction():
                    skipped["symbolic_link"] += 1
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if not exact_file or len(parts) < len(prefix):
                        children.append(path)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    skipped["not_regular_file"] += 1
                    continue
                if not _glob_matches(relative.as_posix(), arguments.glob):
                    continue
                if symbols and path.suffix.lower() not in {".py", ".pyi"}:
                    continue
                boundary.check_scanned_path(path, resolve=False)
                if scanned_files >= MAX_SEARCH_FILES:
                    skipped["file_count_limit"] += 1
                    truncated = stop = True
                    break
                if scanned_bytes >= MAX_SEARCH_TOTAL_BYTES:
                    skipped["total_bytes_limit"] += 1
                    truncated = stop = True
                    break
                scanned_files += 1
                text, count, reason = _search_file_text(
                    boundary, path, MAX_SEARCH_TOTAL_BYTES - scanned_bytes
                )
                scanned_bytes += count
                if reason is not None:
                    skipped[reason] += 1
                    if reason in {"file_size_limit", "total_bytes_limit"}:
                        truncated = True
                    continue
                if symbols:
                    try:
                        definitions = _symbol_lines(text, arguments.query, arguments.mode, relative.as_posix())
                    except (SyntaxError, ValueError, RecursionError):
                        skipped["python_parse_error"] += 1
                        truncated = True
                        continue
                    # AST 使用物理行号。换页符等字符会被 splitlines 误当成额外换行。
                    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                    hits = ((number, lines[number - 1]) for number in sorted(definitions))
                else:
                    hits = ((number, line) for number, line in enumerate(text.splitlines(), 1)
                            if arguments.query in line)
                for line_number, line in hits:
                    visible = line[:remaining_chars]
                    clipped = len(visible) < len(line)
                    match = {
                        "path": path.relative_to(boundary.workspace).as_posix(),
                        "line_number": line_number,
                        "line": visible,
                    }
                    if clipped:
                        match["line_truncated"] = True
                    matches.append(match)
                    remaining_chars -= len(visible)
                    if clipped or remaining_chars == 0 or len(matches) >= arguments.limit:
                        truncated = stop = True
                        break
                if stop:
                    break
            except WorkspaceError as error:
                reason = "run_records" if error.code == "run_records_forbidden" else "outside_workspace"
                skipped[reason] += 1
            except PermissionError:
                skipped["permission_denied"] += 1
            except (OSError, ValueError):
                skipped["unreadable_file"] += 1
        directories.extend(reversed(children))
    return {
        "matches": matches,
        "scanned_files": scanned_files,
        "scanned_bytes": scanned_bytes,
        "skipped_count": sum(skipped.values()),
        "skipped": dict(sorted(skipped.items())),
        "truncated": truncated,
    }


def _ensure_write_parent(boundary: Workspace, path: Path) -> None:
    """逐级创建目标父目录，每步重验边界并拒绝变化后的链接或非目录组件。"""
    current = boundary.workspace
    for component in path.parent.relative_to(boundary.workspace).parts:
        current = current / component
        if boundary.resolve(str(current)) != current:
            raise FileToolError("file_write_error", "写入期间父目录路径发生变化，请重试。")
        current.mkdir(exist_ok=True)
        if boundary.resolve(str(current), must_exist=True) != current or not current.is_dir():
            raise FileToolError("file_write_error", "目标父路径不是可写目录。")


def _recovery_stage(boundary: Workspace, requested: str, path: Path, raw: bytes,
                    before: dict | None, journal: Callable[[str, dict], None] | None) -> tuple[Path | None, dict]:
    """为可核对写入登记独占暂存路径和内容指纹。非普通路径或缺少既有父目录时返回空。"""
    lexical = Path(os.path.abspath(boundary.workspace / requested))
    if journal is None or lexical != path or not path.parent.is_dir():
        return None, {}
    parent = path.parent.stat()
    if not parent.st_ino:
        return None, {}
    temporary = path.parent / f".harness-write-{uuid4().hex}.tmp"
    facts = {"path": path.relative_to(boundary.workspace).as_posix(),
             "stage": temporary.name, "parent_identity": [parent.st_dev, parent.st_ino],
             "before": before, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
    journal("file_write_preparing", facts)
    return temporary, facts


def _stage_file(path: Path, staged: Path | None, prefix: str) -> tuple[int, Path]:
    """排他创建同目录暂存文件，返回描述符与路径。staged 为 None 时由系统生成名字。"""
    if staged is None:
        descriptor, name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=path.parent)
        return descriptor, Path(name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    return os.open(staged, flags, 0o600), staged


def _write_intent(staged: Path | None, facts: dict, journal: Callable[[str, dict], None] | None) -> None:
    """暂存文件落盘后记录其身份，再允许提交目标。记录失败会阻止目标写入。"""
    if staged is not None and journal is not None:
        identity = staged.stat()
        journal("file_write_intent", {**facts, "after_identity": [identity.st_dev, identity.st_ino]})


def inspect_file_write(workspace: Path, runs_root: Path, preparing: dict, intent: dict | None,
                       *, clean: bool = False) -> str:
    """核对已登记的普通文件及暂存对象，返回 applied、not_applied 或 unknown。

    clean 仅由已认领原工作区的恢复入口传入，只移除身份和内容均匹配的暂存文件。
    缺少目标写入证据时，只有未提交意图或仍留在原位置的原子替换暂存对象可证明未提交。
    """
    boundary = Workspace(workspace, runs_root)
    path = boundary.resolve(preparing["path"])
    name = preparing["stage"]
    if (path != workspace / preparing["path"] or not name.startswith(".harness-write-")
            or not name.endswith(".tmp") or Path(name).name != name):
        return "unknown"
    stage = path.parent / name
    parent = path.parent.stat()
    if [parent.st_dev, parent.st_ino] != preparing["parent_identity"] or boundary.resolve(str(stage)) != stage:
        return "unknown"
    if intent is None:
        return "unknown" if stage.exists() else "not_applied"
    if any(intent[key] != value for key, value in preparing.items()):
        return "unknown"

    def matches(candidate: Path) -> bool:
        """核对 candidate 的对象身份、字节长度和完整指纹，缺少路径则返回 False。"""
        if not candidate.exists() or boundary.resolve(str(candidate)) != candidate:
            return False
        with _open_checked_file(workspace, runs_root, str(candidate)) as (_, stream, info):
            return (bool(info.st_ino) and [info.st_dev, info.st_ino] == intent["after_identity"]
                    and info.st_size == intent["size"]
                    and _inspect_open_file(stream, info.st_size)[0] == intent["sha256"])

    staged = matches(stage)
    if stage.exists() and not staged:
        return "unknown"
    if matches(path):
        status = "applied"
    elif staged and preparing["before"] is not None and path.is_file():
        before = preparing["before"]
        with _open_checked_file(workspace, runs_root, str(path)) as (_, stream, info):
            if (list(_file_signature(info)) != before["signature"]
                    or _inspect_open_file(stream, info.st_size)[0] != before["sha256"]):
                return "unknown"
        status = "not_applied"  # 原子替换会消耗暂存路径，仍在原位置表示替换未发生。
    else:
        return "unknown"
    if staged and clean:
        stage.unlink()
    return status


def write_file(
    workspace: Path,
    runs_root: Path,
    arguments: WriteFileArguments,
    max_bytes: int,
    *, journal: Callable[[str, dict], None] | None = None,
) -> dict:
    """将完整 UTF-8 内容先写入同目录临时文件，再原子提交为目标文件。

    默认使用原子硬链接创建而非先判断再替换，避免竞态覆盖现有文件。显式覆盖才用
    replace；任何提交前失败都保留原目标，临时文件在结束时尽力清理。
    journal 由宿主提供时为既有父目录下的新建文件保存写入意图，None 表示普通写入。
    """
    boundary = Workspace(workspace, runs_root)
    path = boundary.resolve(arguments.path)
    try:
        raw = arguments.content.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise FileToolError("invalid_encoding", "内容不能编码为有效 UTF-8 文本。") from None
    if len(raw) > max_bytes:
        raise FileToolError("file_size_limit", "文件内容超过本次运行允许的写入字节数。")
    temporary: Path | None = None
    try:
        existed = path.exists()
        if existed and not path.is_file():
            raise FileToolError("not_regular_file", "只能写入普通文件，不能替换目录或设备。")
        if existed and not arguments.overwrite:
            raise FileToolError("file_exists", "目标文件已存在；如需替换，请显式设置 overwrite 为 true。")
        staged, facts = _recovery_stage(boundary, arguments.path, path, raw, None, journal if not arguments.overwrite else None)
        _ensure_write_parent(boundary, path)
        if boundary.resolve(arguments.path) != path:
            raise FileToolError("file_write_error", "写入期间文件路径发生变化，请重试。")
        descriptor, temporary = _stage_file(path, staged, ".harness-write-")
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if boundary.resolve(arguments.path) != path or path.parent.resolve() != path.parent:
            raise FileToolError("file_write_error", "写入期间文件路径发生变化，请重试。")
        existed = path.exists()
        if existed and not path.is_file():
            raise FileToolError("not_regular_file", "只能写入普通文件，不能替换目录或设备。")
        _write_intent(staged, facts, journal)
        if arguments.overwrite:
            os.replace(temporary, path)
        else:
            # link 的目标创建是排他的；不支持硬链接的文件系统安全失败，绝不退回无条件覆盖。
            os.link(temporary, path)
        return {
            "path": path.relative_to(boundary.workspace).as_posix(),
            "bytes_written": len(raw),
            "created": not existed,
            "overwritten": existed,
        }
    except FileToolError:
        raise
    except FileExistsError:
        raise FileToolError("file_exists", "目标文件已存在；如需替换，请显式设置 overwrite 为 true。") from None
    except PermissionError:
        raise FileToolError("permission_denied", "没有写入此文件的权限。") from None
    except (OSError, ValueError, OverflowError):
        raise FileToolError("file_write_error", "文件写入失败；原目标未被本次失败提交替换。") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                # 不能用清理异常覆盖真实提交结果，且不将临时路径或系统异常暴露给模型。
                pass


class EditFileArguments(DataModel):
    """已有文件的单片段替换；仅统一LF/CRLF等价，版本与唯一匹配通过后才允许提交。"""

    path: str = Field(min_length=1, description="工作区内已存在的普通 UTF-8 文件。")
    old_text: str = Field(min_length=1, description="区分大小写的完整旧片段，必须唯一匹配。统一LF/CRLF文件允许这两种换行等价；混合换行或仅CR文件须保留原换行。")
    new_text: str = Field(description="替换文本，空字符串表示删除；统一LF/CRLF文件按原格式写入，混合换行、仅CR或无换行文件按传入文本写入。不改缩进或其他内容。")
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", description="最近 read_file 或成功 edit_file 返回的完整文件 sha256；不可使用历史证据中的过期值。")

    @field_validator("path")
    @classmethod
    def nonblank_path(cls, value: str) -> str:
        """校验请求路径；空白/空字节抛 ValueError，其余原样交给工作区边界解析。"""
        if not value.strip() or "\x00" in value:
            raise ValueError("路径不能为空白或包含空字节")
        return value


def _edit_source(boundary: Workspace, requested: str, path: Path, expected: str, max_bytes: int) -> tuple[bytes, os.stat_result]:
    """读取并核对待编辑文件，返回原字节和状态；版本不符时抛 file_changed。

    boundary/requested/path 固定允许的路径；expected 为完整 SHA-256；max_bytes 是
    原文件大小上限。句柄前后及路径对象都核对，不跟随外部链接，不创建任何文件。
    """
    if boundary.resolve(requested) != path:
        raise FileToolError("file_changed", "文件路径发生变化，请重新读取后编辑。")
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise FileToolError("not_regular_file", "只能编辑已有普通文件，不能编辑目录或设备。")
    if before.st_size > max_bytes:
        raise FileToolError("file_size_limit", "原文件超过文件编辑字节上限，不能局部编辑。")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb", buffering=0) as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise FileToolError("not_regular_file", "只能编辑已有普通文件，不能编辑目录或设备。")
        if _file_signature(before) != _file_signature(opened):
            raise FileToolError("file_changed", "文件对象发生变化，请重新读取后编辑。")
        raw = stream.read(max_bytes + 1)
        if (len(raw) > max_bytes
                or _file_signature(os.fstat(stream.fileno())) != _file_signature(opened)
                or _file_signature(path.stat()) != _file_signature(opened)
                or boundary.resolve(requested) != path
                or hashlib.sha256(raw).hexdigest() != expected):
            raise FileToolError("file_changed", "文件已在读取后变化，请重新 read_file，再决定如何编辑。")
    return raw, opened


def _edit_fragments(text: str, old: str, new: str) -> tuple[str, str, NewlineStyle]:
    """按text整份原文的换行处理old/new片段，返回匹配片段、替换片段及原换行类型。

    仅统一LF/CRLF文件执行等价转换，孤立CR抛edit_newline_mismatch，避免截断CRLF；
    混合、仅CR和无换行文件按原片段精确处理。不改原文、空格、大小写或Unicode字符。
    """
    style = _newline_style(text.count("\n"), text.count("\r"), text.count("\r\n"))
    if style not in {"lf", "crlf"}:
        return old, new, style
    old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
    if "\r" in old or "\r" in new:
        raise FileToolError("edit_newline_mismatch", "片段含有独立CR，请使用完整LF或CRLF换行；原文件未修改。")
    if style == "crlf":
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
    return old, new, style


def edit_file(workspace: Path, runs_root: Path, arguments: EditFileArguments, max_bytes: int,
              *, journal: Callable[[str, dict], None] | None = None) -> dict:
    """按版本校验替换已有文件的唯一片段，返回新指纹、替换数量和文件字节数。

    workspace/runs_root 固定路径边界；arguments 提供原片段、新片段及最近读取指纹。
    max_bytes同时约束原文件和结果大小；统一LF/CRLF文件转换请求片段的换行后匹配，
    混合、仅CR和无换行文件精确匹配。原BOM及未匹配内容保持，统一换行格式保持；
    不存在、歧义、版本冲突或失败提交均保留原目标。提交前再次核对版本和路径，
    然后同目录原子替换并保留权限位；这是乐观并发检查，不是跨进程文件锁。
    journal 非空时在替换前固定暂存身份及目标指纹，供中断后只读核对。
    """
    boundary = Workspace(workspace, runs_root)
    path = boundary.resolve(arguments.path)
    temporary: Path | None = None
    try:
        raw, original = _edit_source(boundary, arguments.path, path, arguments.expected_sha256, max_bytes)
        if b"\x00" in raw or "\x00" in arguments.new_text:
            raise FileToolError("binary_file", "局部编辑只支持不含空字节的 UTF-8 文本。")
        try:
            text = raw.decode("utf-8", errors="strict")
            arguments.old_text.encode("utf-8", errors="strict")
            arguments.new_text.encode("utf-8", errors="strict")
        except (UnicodeDecodeError, UnicodeEncodeError):
            raise FileToolError("invalid_encoding", "原文件和替换片段必须是有效 UTF-8 文本。") from None
        old, new, newline = _edit_fragments(text, arguments.old_text, arguments.new_text)
        first = text.find(old)
        if first < 0:
            hint = "文件包含混合换行，old_text必须保留读取结果中的原换行。" if newline == "mixed" else "请重新read_file并核对原文、大小写和空白。"
            raise FileToolError("edit_not_found", "没有找到原片段；" + hint)
        # 从 first+1 继续检查，重复且重叠的片段也属于歧义，不能只用 str.count。
        if text.find(old, first + 1) >= 0:
            raise FileToolError("edit_ambiguous", "原片段匹配多处，请包含更多上下文使其唯一。")
        updated = text[:first] + new + text[first + len(old):]
        # BOM属于原文件编码格式，整段替换时模型省略BOM也不应把它删除。
        if text.startswith("\ufeff") and not updated.startswith("\ufeff"):
            updated = "\ufeff" + updated
        result = updated.encode("utf-8")
        if result == raw:
            raise FileToolError("edit_no_change", "替换后内容没有变化，原文件未修改。")
        if len(result) > max_bytes:
            raise FileToolError("file_size_limit", "编辑结果超过文件写入字节上限。")
        before = {"signature": list(_file_signature(original)), "sha256": arguments.expected_sha256}
        staged, facts = _recovery_stage(boundary, arguments.path, path, result, before, journal)
        descriptor, temporary = _stage_file(path, staged, ".harness-edit-")
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(result)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, stat.S_IMODE(original.st_mode))
        # 临时文件落盘期间用户仍可能编辑目标；提交前重新读版本，避免使用过期原文。
        _, current = _edit_source(boundary, arguments.path, path, arguments.expected_sha256, max_bytes)
        if _file_signature(current) != _file_signature(original):
            raise FileToolError("file_changed", "文件对象发生变化，请重新读取后编辑。")
        _write_intent(staged, facts, journal)
        if staged is not None:
            # 日志提交后再次验证版本，保持文件编辑原有的乐观并发语义。
            _, current = _edit_source(boundary, arguments.path, path, arguments.expected_sha256, max_bytes)
            if _file_signature(current) != _file_signature(original):
                raise FileToolError("file_changed", "文件对象发生变化，请重新读取后编辑。")
        os.replace(temporary, path)
        return {"path": path.relative_to(boundary.workspace).as_posix(), "replacements": 1,
                "bytes_written": len(result), "sha256": hashlib.sha256(result).hexdigest()}
    except FileToolError:
        raise
    except FileNotFoundError:
        raise FileToolError("file_not_found", "待编辑文件不存在，请重新读取确认。") from None
    except PermissionError:
        raise FileToolError("permission_denied", "没有编辑此文件的权限。") from None
    except (OSError, ValueError, OverflowError):
        raise FileToolError("file_edit_error", "文件编辑提交失败，请重新读取并检查文件状态。") from None
    finally:
        if temporary is not None:
            try:
                if temporary.exists():
                    # Windows 不允许删除只读临时文件；只调整本次拥有的临时文件，绝不改原目标。
                    temporary.chmod(temporary.stat().st_mode | stat.S_IWRITE)
                temporary.unlink(missing_ok=True)
            except OSError:
                # 清理错误不覆盖真实提交结果；不把临时路径回传模型。
                pass
