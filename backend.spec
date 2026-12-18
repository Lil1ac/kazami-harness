# Electron 的独立 Python 后台进程；标准输入输出用于宿主协议，启动时由 Electron 隐藏控制台。
from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_data_files

# 资源与后台二进制一起分发，用户无需安装 Python、uv 或 Node.js。
root = Path(SPECPATH)
# 安装包仅包含可选的研究公开副本，不收录运行目录、控制标记、留出题或评分原件。
study = root / "evals/study-v5"
study_files = []  # 无发布结果时仍可正常打包旧版对照资料。
if (study / "published.json").is_file():
    sys.path.insert(0, str(root / "src"))
    from agent_harness.evaluation.study_versions import publication
    if publication() is None:
        raise ValueError("缺少当前研究的公开登记文件")
    study_files = [(str(study / name), "evals/study-v5") for name in ("protocol.json", "published.json")]
# 已安装桌面端无法接收本机实验的实时公告，只随包发布已核验完毕且含统计的四组结果。
single = root / "evals/abc-v1"
if (single / "mechanisms.json").is_file():
    sys.path.insert(0, str(root / "src"))
    from agent_harness.evaluation.single_study import read_single
    result = read_single()
    if not result or not result["unsealed"] or not result["effects"]:
        raise ValueError("单项实验尚未结束或缺少配对统计")
    study_files.extend((str(single / name), "evals/abc-v1")
                       for name in ("protocol.json", "seal.json", "published.json", "mechanisms.json"))
# 自进化公告是独立的只读快照。仅打包已校验的单文件，不包含执行脚本、留出原件或研究账本。
evolution = root / "evals/evolution-v1/published.json"
if evolution.is_file():
    sys.path.insert(0, str(root / "src"))
    from agent_harness.evaluation.evolution.publication import read_public
    if read_public() is None:
        raise ValueError("自进化研究公告缺失")
    study_files.append((str(evolution), "evals/evolution-v1"))
a = Analysis(
    [str(root / "backend_entry.py")],
    pathex=[str(root / "src")], binaries=[],
    # Windows没有系统IANA数据库，发布包必须包含tzdata，不能只在开发环境中通过时区计算。
    # 安装包只带版本对照的公开题单与脱敏回执，私有评分材料不随包发布。
    datas=[(str(root / "evals/versions/protocol.json"), "evals/versions"),
           (str(root / "evals/versions/offline.json"), "evals/versions"),
           (str(root / "evals/versions/development.json"), "evals/versions"),
           (str(root / "frontend/dist"), "frontend/dist"), (str(root / "harness.example.toml"), "."), (str(root / "src/agent_harness/ecnu.toml"), "agent_harness"), (str(root / "examples/skills"), "examples/skills")] + study_files + collect_data_files("tzdata"),
    hiddenimports=["uvicorn.logging", "uvicorn.loops.asyncio", "uvicorn.protocols.http.h11_impl", "uvicorn.lifespan.on"],
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=["pytest", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="harness-backend", debug=False, strip=False, upx=False, console=True)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="harness-backend")
