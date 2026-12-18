"""保存模型输入外置内容，按不可变引用有界回读；不向模型开放运行目录路径。"""

import codecs
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID

from pydantic import Field

from agent_harness.schemas import ArtifactRef, DataModel, RunManifest
from agent_harness.storage.runs import RunStore, StorageError
from agent_harness.execution.workspace import WorkspaceError
from agent_harness.execution.processes import native_io_path


_REFERENCE = re.compile(r"^ctx:([a-f0-9-]{36}):([a-f0-9]{64})$")


def encode(value: object) -> str:
    """把可 JSON 序列化的 value 编码为键序固定的文本，供归档和校验使用；非法值抛出异常。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


# 参数只允许内容引用，不接受磁盘路径；分页单位为字节。
class ReadContextArguments(DataModel):
    reference: str = Field(pattern=r"^ctx:[a-f0-9-]{36}:[a-f0-9]{64}$", description="外置结果或历史摘要提供的 ctx 引用。")
    offset: int = Field(default=0, ge=0, description="UTF-8 字节偏移，首次为0，后续使用 next_offset。")
    max_bytes: int = Field(default=4096, ge=64, le=16384, description="本次最多读取64至16384字节，默认4096。")


class ContextArchive:
    """管理内容寻址证据；只读工具限于本运行、线性父链及开发审批接续链核验的祖先。"""

    MAX_OBJECT_BYTES = 8 * 1024 * 1024  # 单对象上限8MiB，超过时保留原输入而不外置。
    MAX_TOTAL_BYTES = 64 * 1024 * 1024  # 本运行新增对象总上限64MiB。
    MAX_ANCESTORS = 256  # 回读祖先时最多核对256个父关系，拒绝循环和无界访问。

    def __init__(self, run_dir: Path, manifest: RunManifest) -> None:
        """绑定已创建的 run_dir 和当前 manifest；不创建对象、不启动外部执行。"""
        self.run_dir = run_dir.resolve(strict=True)  # Runner已创建的实际运行目录。
        self.runs_root = self.run_dir.parent  # 固定的记录根目录。
        self.manifest = manifest.model_copy(deep=True)  # 固定会话身份及直接父关系。
        self.total_bytes = 0  # 本运行新写对象的累计字节数。
        self._authorized = {str(manifest.run_id)}  # 已核验归属的运行编号缓存。
        self._directories = {str(manifest.run_id): self.run_dir}  # 宿主核验的实际日志目录，开发接续可能跨父目录。


    def _path(self, owner: str, digest: str) -> Path:
        """生成固定对象路径；owner/digest 必须来自合法引用，链接和越界抛 WorkspaceError。"""
        run = native_io_path(self._directories.get(owner, self.runs_root / owner))
        folder = run / "context"
        path = folder / (digest + ".txt")
        for candidate in (run, folder, path):
            if candidate.resolve() != candidate or candidate.is_symlink():
                raise WorkspaceError("context_reference_changed", "历史证据路径发生变化。")
        return path

    def save(self, raw: str | bytes) -> str | None:
        """不可变保存 raw，返回内容引用；超过8MiB/累计64MiB返回None，写入失败抛StorageError。"""
        data = raw.encode("utf-8") if isinstance(raw, str) else raw
        if len(data) > self.MAX_OBJECT_BYTES:
            return None
        digest = hashlib.sha256(data).hexdigest()
        owner = str(self.manifest.run_id)
        try:
            path = self._path(owner, digest)
            if path.exists():
                if self._read_raw(owner, digest) != data:
                    raise ValueError("digest mismatch")
            else:
                if self.total_bytes + len(data) > self.MAX_TOTAL_BYTES:
                    return None
                path.parent.mkdir(exist_ok=True)
                path = self._path(owner, digest)
                # 排他创建，不覆盖既有证据；引用只会在完整写入并fsync后发布。
                with path.open("xb") as target:
                    target.write(data)
                    target.flush()
                    os.fsync(target.fileno())
                self.total_bytes += len(data)
            return f"ctx:{owner}:{digest}"
        except (OSError, ValueError, WorkspaceError):
            raise StorageError("无法保存上下文证据，未发布外置引用。") from None

    def save_artifact(self, owner: str, relative: str) -> str | None:
        """将已捕获的stdout/stderr有界归档；owner须属当前父链，relative限artifacts内。

        返回当前运行引用；来源缺失、变化、不是普通文件或容量不足时返回None，
        调用方必须展示不可用，不将已有预览称为完整输出。不执行命令或读取任意路径。
        """
        try:
            owner = str(UUID(owner))
            self._authorize(owner)
            ArtifactRef(location="run", path=relative)
            directory = self._directories.get(owner, self.runs_root / owner)
            directory = native_io_path(directory)  # 子运行内的命令 UUID 和内容摘要可能跨越传统路径长度上限。
            root = directory / "artifacts"
            path = directory / relative
            if root.resolve() != root or path.resolve() != path or not path.is_relative_to(root):
                return None
            before = path.stat()
            if not stat.S_ISREG(before.st_mode) or before.st_size > self.MAX_OBJECT_BYTES:
                return None
            with path.open("rb") as source:
                opened = os.fstat(source.fileno())
                raw = source.read(self.MAX_OBJECT_BYTES + 1)
                after = os.fstat(source.fileno())
            values = [(item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns) for item in (before, opened, after, path.stat())]
            if len(set(values)) != 1 or len(raw) > self.MAX_OBJECT_BYTES or path.resolve() != path:
                return None
            return self.save(raw)
        except (OSError, ValueError, WorkspaceError):
            return None

    def _authorize(self, owner: str) -> None:
        """核对 owner 是本运行的可信祖先；仅沿manifest父链读取，其他会话或缺失记录抛受控错误。"""
        if owner in self._authorized:
            return
        if self.manifest.delegation is not None:
            self._authorize_delegation(owner)
            return
        parent = self.manifest.parent_run_id
        child_manifest = self.manifest  # 中断祖先须由直接子轮固定的历史来源核验。
        session = self.manifest.session_id or self.manifest.run_id
        visited = {str(self.manifest.run_id)}
        try:
            for _ in range(self.MAX_ANCESTORS):
                if parent is None or str(parent) in visited:
                    break
                identifier = str(parent)
                visited.add(identifier)
                history = RunStore.read(self.runs_root, identifier)
                parent_session = history.manifest.session_id or history.manifest.run_id
                if parent_session != session or history.warnings:
                    break
                if history.result is None or history.interrupted:
                    from agent_harness.storage.sessions import SessionError, history_messages, payload_digest
                    source = child_manifest.history_source
                    try:
                        if source is None or not source.interrupted or not history.events or history.events[-1].seq != source.last_seq:
                            break
                        # 崩溃接续可能已核验暂存写入或补齐跳过回执，必须与建立历史来源时使用同一份结果。
                        crash = child_manifest.crash_resume
                        if crash is not None and str(crash.source_run_id) != identifier:
                            break
                        messages = history_messages(history, allow_interrupted=True,
                                                    recovered=crash.tool_results if crash else None)
                        if payload_digest(messages) != source.messages_sha256:
                            break
                    except SessionError:
                        break
                self._authorized.add(identifier)
                if identifier == owner:
                    return
                child_manifest = history.manifest
                parent = history.manifest.parent_run_id
        except StorageError:
            pass
        raise WorkspaceError("context_reference_forbidden", "只能读取本运行及可信前轮提供的历史证据。")

    def _authorize_delegation(self, owner: str) -> None:
        """仅沿开发审批接续链授权owner，返回None；同任务、会话及工作树不一致或兄弟引用拒绝。"""
        from agent_harness.subagents.service import read_child
        current = self.manifest
        root = self.run_dir.parents[2]
        visited = {str(current.run_id)}
        if self.run_dir.parent.name != "subagents" or self.run_dir.parent.parent.name != str(current.delegation.parent_run_id):
            raise WorkspaceError("context_reference_forbidden", "子运行日志归属无法核对。")
        try:
            for _ in range(self.MAX_ANCESTORS):
                origin = current.delegation
                if origin is None or origin.role != "develop" or origin.previous_run_id is None or origin.previous_parent_id is None:
                    break
                identifier = str(origin.previous_run_id)
                if identifier in visited:
                    break
                visited.add(identifier)
                history = read_child(root, origin.previous_parent_id, origin.previous_run_id)
                previous = history.manifest
                if (history.warnings or history.result is None or previous.delegation is None
                        or previous.delegation.role != "develop" or previous.delegation.task_id != self.manifest.delegation.task_id
                        or previous.session_id != self.manifest.session_id or previous.task.workspace != self.manifest.task.workspace):
                    break
                directory = root / str(origin.previous_parent_id) / "subagents" / identifier
                self._directories[identifier] = directory
                self._authorized.add(identifier)
                if identifier == owner:
                    return
                current = previous
        except (StorageError, OSError, ValueError):
            pass
        raise WorkspaceError("context_reference_forbidden", "只能回读本开发子任务已核验的接续历史，不能读取兄弟或父模型证据。")

    def _read_raw(self, owner: str, digest: str) -> bytes:
        """读取有界原始对象并核验摘要和身份；缺失、替换、特殊文件或损坏抛受控错误。"""
        try:
            path = self._path(owner, digest)
            before = path.stat()
            if not stat.S_ISREG(before.st_mode) or before.st_size > self.MAX_OBJECT_BYTES:
                raise ValueError("object type or size")
            with path.open("rb") as source:
                opened = os.fstat(source.fileno())
                data = source.read(self.MAX_OBJECT_BYTES + 1)
                after = os.fstat(source.fileno())
            # 防止读取期间替换为其他对象；最终摘要还验证内容。
            identities = [(value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns) for value in (before, opened, after, path.stat())]
            if len(set(identities)) != 1 or len(data) > self.MAX_OBJECT_BYTES or hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("changed object")
            self._path(owner, digest)
            return data
        except WorkspaceError:
            raise
        except (OSError, ValueError):
            raise WorkspaceError("context_reference_unreadable", "历史证据缺失、损坏或无法核对。") from None

    def load(self, reference: str) -> bytes:
        """供宿主完整核验reference原文；最多8MiB，返回字节，不向模型开放无界读取入口。"""
        match = _REFERENCE.fullmatch(reference)
        if match is None:
            raise WorkspaceError("context_reference_invalid", "历史证据引用无效。")
        owner, digest = match.groups()
        owner = str(UUID(owner))
        self._authorize(owner)
        return self._read_raw(owner, digest)

    def read(self, arguments: ReadContextArguments) -> dict:
        """按reference读取一页，返回文本和字节游标；无副作用，不自动执行或恢复历史工具。"""
        match = _REFERENCE.fullmatch(arguments.reference)
        if match is None:
            raise WorkspaceError("context_reference_invalid", "历史证据引用无效。")
        owner, digest = match.groups()
        try:
            owner = str(UUID(owner))
        except ValueError:
            raise WorkspaceError("context_reference_invalid", "历史证据引用无效。") from None
        self._authorize(owner)
        raw = self._read_raw(owner, digest)
        if arguments.offset > len(raw):
            raise WorkspaceError("context_offset_invalid", "历史证据偏移超过内容大小。")
        end = min(arguments.offset + arguments.max_bytes, len(raw))
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        text = decoder.decode(raw[arguments.offset:end], final=end == len(raw))
        buffered, _ = decoder.getstate()
        next_offset = end - len(buffered)
        return {
            "reference": arguments.reference, "sha256": digest, "size_bytes": len(raw),
            "offset": arguments.offset, "next_offset": next_offset, "eof": next_offset == len(raw),
            "content": text, "decoding_replaced": "\ufffd" in text,
        }
