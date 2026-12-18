"""在普通文件系统上核对节点向断网命令交付一次性副本的范围和权限。"""

import os
from pathlib import Path
import stat

import pytest

from agent_harness.execution.containers import Sandbox
from agent_harness.projects import integration_files


@pytest.mark.parametrize("probe", [False, True], ids=["worktree", "probe"])
def test_export_permissions_and_scope(tmp_path: Path, monkeypatch, probe: bool) -> None:
    """在 tmp_path 导出工作树或临时自测仓库，probe 为真时包括被忽略的冻结文件。

    monkeypatch 只替代 Git 文件枚举，使无 Git 的纯 Python 镜像也能复查权限。
    实际复制、路径校验、空目录和权限变更均在测试目录执行，返回 None。
    """
    sandbox = Sandbox("sha256:" + "a" * 64, "b" * 32, tmp_path / "records", tmp_path / "trees")
    workspace = (sandbox.records / ".issue-probes" if probe else sandbox.trees) / "work"
    code = workspace / "pkg"
    code.mkdir(parents=True)
    cwd = workspace / "empty" / "nested"
    cwd.mkdir(parents=True)
    if probe:
        (workspace / ".git").mkdir()
    else:
        (workspace / ".git").write_text("gitdir: private", encoding="utf8")
    program = code / "check.py"
    program.write_bytes(b"print('ok')\n")
    data = code / "text.txt"
    data.write_bytes(b"data")
    (workspace / "ignored.txt").write_bytes(b"fixture")
    if os.name != "nt":
        code.chmod(0o700)
        data.chmod(0o600)
        program.chmod(0o700)

    def listing(root: Path, *args: str) -> bytes:
        """检查 root 和 Git 参数 args，只返回本次允许复制的零字节分隔清单。"""
        assert root == workspace
        flags = [] if probe else ["--exclude-standard"]
        assert args == ("ls-files", "--cached", "--others", *flags, "-z")
        # 已删除的跟踪路径可能仍在 Git 清单里，不能凭空重建。
        names = ["pkg/check.py", "pkg/text.txt", "deleted.txt"]
        if probe:
            names.append("ignored.txt")
        return b"".join(name.encode("utf8") + b"\0" for name in names)

    monkeypatch.setattr(integration_files, "git", listing)
    private = tmp_path / "one-use"
    private.mkdir(mode=0o700)
    dest = private / "source"
    dest.mkdir(mode=0o700)
    sandbox.export(workspace, dest, cwd)

    assert (dest / "pkg/check.py").read_bytes() == program.read_bytes()
    assert (dest / "pkg/text.txt").read_bytes() == data.read_bytes()
    assert (dest / "empty/nested").is_dir()
    assert (dest / "ignored.txt").exists() is probe
    assert not (dest / ".git").exists() and not (dest / "deleted.txt").exists()
    if os.name != "nt":
        # 仅副本对容器用户可读，外层私有目录和宿主原件不能被放宽。
        for directory in (dest, dest / "pkg", dest / "empty", dest / "empty/nested"):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o755
        assert stat.S_IMODE((dest / "pkg/check.py").stat().st_mode) == 0o755
        assert stat.S_IMODE((dest / "pkg/text.txt").stat().st_mode) == 0o644
        for original in (private, code, program):
            assert stat.S_IMODE(original.stat().st_mode) == 0o700
        assert stat.S_IMODE(data.stat().st_mode) == 0o600
