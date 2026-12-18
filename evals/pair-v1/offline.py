"""仅用内置小仓库离线走真实工具、复验及最终投影。无网络、无 Docker、无模型。"""

import base64
from difflib import unified_diff
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]  # 仓库根目录，不使用用户配置或运行根。
HOME = ROOT / ".runtime/pair-v1"  # 隔离的源快照和本轮临时文件根目录。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build import assemble

SOURCE = ROOT / ".runtime/abc-v1/C" if "--base" in sys.argv else assemble()  # --base 只重现冻结 C 的缺口。
GENERATE = "--sample" in sys.argv  # 仅显式请求时导出合成回执，用于真实页面离线验收。
if GENERATE:
    sys.argv.remove("--sample")
if "--base" in sys.argv:
    sys.argv.remove("--base")
sys.path.insert(0, str(SOURCE / "src"))
from agent_harness.evaluation.repository import RepositoryExecutor
from agent_harness.evaluation.reproduction import RepositoryDelivery
from agent_harness.schemas import RunConfig

if not Path(sys.modules[RepositoryDelivery.__module__].__file__).resolve().is_relative_to(SOURCE.resolve()):
    raise RuntimeError("未从指定的独立快照导入入口验证器")

BASE = 'def label(s):\n    return s.upper()\n'  # 公开约定为保留字母大小写，去除外围空格。
BROKEN = 'def label(s):\n    return s.strip().lower()\n'  # 只修好小写输入的空格问题。
FIXED = 'def label(s):\n    return s.strip()\n'  # 两种输入均符合约定。
SCRIPT = '''# HARNESS_PAIR {"primary":"trim","neighbor":"case","kind":"preserve","source":"labels.py:2"}
import json
checks = {
    "trim": {"actual": label(" a "), "expected": "a"},
    "case": {"actual": label("B"), "expected": "B"},
}
print("HARNESS_OBSERVATIONS", json.dumps(checks))
raise SystemExit(int(any(v["actual"] != v["expected"] for v in checks.values())))
'''  # 固定的自选脚本，不从待评仓库、历史回执或外部输入取程序。


class Example:
    """用固定的两份内置源码代替容器边界，保留宿主的选择、脚本冻结和补丁绑定。"""

    def __init__(self, root):
        """在独占临时目录 root 写入合成公开源码归档，无返回值。"""
        self.record = {"repo": "example/labels", "base_commit": "example"}  # 仅供协议识别入口与构造参数。
        self.directory = root  # 存放临时归档，测试后自动清理。
        self.write_roots = (root.resolve(),)  # 只允许测试写入本次临时目录。
        self.read_roots = self.write_roots  # 与写入使用相同的隔离边界。
        self.archive = root / "source.tar"  # 只含可核实的基线实现。
        self.script = SCRIPT  # 后续测试可模拟工作树的脚本编辑。
        self.code = BROKEN  # 候选版本，由测试切换，不接收外部输入。
        self.runs = 0  # 实际调用隔离回放的次数。
        self.interrupt = False  # 为真时模拟候选执行过程中宿主超时。
        with tarfile.open(self.archive, "w") as tar:
            info = tarfile.TarInfo("labels.py")
            info.size = len(BASE.encode())
            tar.addfile(info, io.BytesIO(BASE.encode()))

    async def command(self, path, argv, seconds):
        """只响应注册时读取脚本的 path、argv、秒数 seconds，返回该版本的编码字节，不执行命令。"""
        assert argv[2] == "register" and seconds > 0
        return {"exit_code": 0, "stdout": base64.b64encode(self.script.encode()).decode()}

    def full_stdout(self, result):
        """返回合成进程回执 result 内未截断的标准输出。"""
        return result["stdout"]

    async def patch(self, path, output, selected=(), **options):
        """按 path 与 selected 取内置文件差异，写入临时 output 并返回文本，options 不改变合成数据。"""
        assert not selected or tuple(selected) == ("labels.py",)
        patch = "".join(unified_diff(BASE.splitlines(True), self.code.splitlines(True),
                                     "a/labels.py", "b/labels.py"))
        output.write_bytes(patch.encode())
        return patch

    async def container(self, argv, mounts, seconds):
        """从 mounts 取本测试的冻结脚本和补丁，忽略容器 argv，用限时 seconds 的独立解释器返回回执。"""
        self.runs += 1
        if self.interrupt:
            raise TimeoutError
        inputs = {}
        for item in mounts:
            if item.startswith("type=bind,source="):
                path, _, dest = item.removeprefix("type=bind,source=").partition(",target=")
                inputs[dest.split(",")[0]] = Path(path)
        modified = bool(inputs["/probe/candidate.patch"].read_bytes())
        if "/probe/repro.py" not in inputs:
            # 只在专门的公开对照测试中模拟已有测试节点，干净基线通过，候选被跳过。
            state = "SKIPPED" if modified else "PASSED"
            return {"exit_code": 0, "stdout": f"test_labels.py::test_public {state}\n"}
        code = self.code if modified else BASE
        script = inputs["/probe/repro.py"].read_bytes().decode()
        proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code + script],
                              capture_output=True, timeout=seconds, cwd=self.directory)
        return {"exit_code": proc.returncode, "stdout": proc.stdout.decode(), "stderr": proc.stderr.decode()}

    def decision(self, name):
        """仅允许固定的协议工具名 name，返回合成授权结果。"""
        return "allow" if name in {"run_command", "write_file"} else "deny"

    def check(self, name, arguments, call_id, *, hook_operation=None):
        """按名称 name 与参数 arguments 核对测试写入，调用号 call_id 不参与授权，拒绝 hook_operation。"""
        if name != "write_file" or arguments["path"] != "labels.py" or hook_operation:
            raise ValueError("测试只能写入合成源码文件")
        return None


class Offline(unittest.IsolatedAsyncioTestCase):
    """按宿主的实际工具调用顺序核验观察结果，确保合成脚本不会替换正式回执。"""

    def setUp(self):
        """建立全新的隔离目录、模型无关配置和真实评测工具，不返回数据。"""
        HOME.mkdir(parents=True, exist_ok=True)
        area = tempfile.TemporaryDirectory(dir=HOME)
        self.addCleanup(area.cleanup)
        root = Path(area.name)
        self.env = Example(root)  # 每次测试独占一个内存小仓库。
        # 只启用合成测试所需的两类工具，真实命令边界由 Example 隔离。
        self.executor = RepositoryExecutor(self.env, root, root / "runs", RunConfig(tools=["run_command", "write_file"]))
        self.executor.permissions = self.env
        # 公开题面只描述本地构造的小例子。
        self.delivery = RepositoryDelivery(self.env, root, root / "evidence", "Trim spaces and preserve case")
        self.executor.delivery = self.delivery

    async def call(self, action):
        """按 action 对登记或候选执行真实工具校验并返回回执，不经过模型。"""
        args = [action, "harness-repro.py" if action == "harness-reproduce" else "labels.py"]
        return await self.executor.execute("run_command", json.dumps({"cwd": ".", "argv": args}))

    async def test_regression(self):
        """主例修复且关联行为回退时，要求反馈具体失败和公开出处，重复复验不重复建议。"""
        registered = await self.call("harness-reproduce")
        self.assertTrue(registered["ok"], registered.get("error"))
        result = await self.call("harness-deliver")
        self.assertFalse(result["ok"])
        self.assertEqual(self.env.runs, 2)
        self.assertIn("labels.py:2", result["error"]["message"])
        summary = result["data"]["behavior_pair"]
        self.assertEqual((summary["primary"], summary["neighbor"]), ("passed", "failed"))
        self.assertTrue(summary["feedback"])
        repeated = await self.call("harness-deliver")
        self.assertNotIn("labels.py:2", repeated["error"]["message"])


    async def test_versions(self):
        """验证早登记、同版复用、源码变化和换脚本后的证据隔离，只有真实回放能产生通过。"""
        initial = (await self.call("harness-reproduce"))["data"]["behavior_pair"]
        self.assertEqual((initial["timing"], initial["version"]), ("before", 1))
        self.env.code = FIXED
        accepted = await self.call("harness-deliver")
        self.assertTrue(accepted["ok"])
        patch = await self.env.patch(None, self.env.directory / "current")
        pair = self.delivery.final(patch)["behavior_pair"]
        self.assertEqual((pair["primary"], pair["neighbor"]), ("passed", "passed"))
        self.assertTrue((await self.call("harness-deliver"))["ok"])
        self.assertEqual(self.env.runs, 2)
        self.env.code = BROKEN
        patch = await self.env.patch(None, self.env.directory / "changed")
        self.assertEqual(self.delivery.final(patch)["behavior_pair"]["neighbor"], "stale")
        self.env.script = SCRIPT.replace(',"neighbor":"case","kind":"preserve","source":"labels.py:2"',
                                         ',"reason":"旧示例修正"').replace(
                                             '    "case": {"actual": label("B"), "expected": "B"},', '')
        updated = (await self.call("harness-reproduce"))["data"]["behavior_pair"]
        self.assertEqual((updated["reason"], updated["version"], updated["neighbor"]), ("removed", 2, "missing"))
        self.assertEqual(updated["timing"], "after")
        self.assertEqual(self.delivery.final(patch)["status"], "unverified")
        limited = await self.call("harness-deliver")
        self.assertTrue(limited["ok"])
        self.assertEqual(limited["data"]["behavior_pair"]["primary"], "passed")
        self.assertEqual(self.env.runs, 4)


    async def test_sample(self):
        """顺序运行正常、回退、源码变化、异常和无相邻依据的例子，只为页面保存脱敏结果。"""
        samples = [(await self.call("harness-reproduce"))["data"]["behavior_pair"]]
        for code in (BROKEN, FIXED):
            self.env.code = code
            await self.call("harness-deliver")
            patch = await self.env.patch(None, self.env.directory / "sample")
            samples.append(self.delivery.final(patch)["behavior_pair"])
        self.env.code = 'def label(s):\n    raise ValueError("sample")\n'
        patch = await self.env.patch(None, self.env.directory / "sample")
        samples.append(self.delivery.final(patch)["behavior_pair"])
        await self.call("harness-deliver")
        samples.append(self.delivery.final(patch)["behavior_pair"])
        self.env.script = SCRIPT.replace(',"neighbor":"case","kind":"preserve","source":"labels.py:2"',
                                         ',"reason":"缺少公开依据"')
        self.env.code = FIXED
        await self.call("harness-reproduce")
        await self.call("harness-deliver")
        samples.append(self.delivery.final(await self.env.patch(None, self.env.directory / "final"))["behavior_pair"])
        self.assertEqual([p["neighbor"] for p in samples],
                         ["pending", "failed", "passed", "stale", "error", "missing"])
        self.assertTrue(all(set(s) == {"primary", "neighbor", "kind", "timing", "reason", "version", "feedback"}
                            for s in samples))
        expected = json.loads(Path(__file__).with_name("sample.json").read_bytes())
        self.assertEqual(samples, expected)
        if GENERATE:
            target = ROOT / "output/pair-v1/sample.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            # 与 Windows 验收样例保持同一字节形式，供浏览器回执核对 SHA-256。
            target.write_text(json.dumps(samples, indent=2) + "\n", encoding="utf-8", newline="\r\n")


    async def test_coverage(self):
        """重复调用换名、字面量、无出处、只有打印和不满足保持条件的声明都不能计为相邻覆盖。"""
        twin = SCRIPT.replace('"preserve"', '"repair"').replace('label("B")', 'label(" a ")').replace(
            '"expected": "B"', '"expected": "a"')
        for script, reason in (
            (twin, "duplicate"),
            (SCRIPT.replace('label("B")', '"B"'), "invalid"),
            (SCRIPT.replace("labels.py:2", "missing.py:1"), "unlocated"),
            (SCRIPT.replace("labels.py:2", "../secret:1"), "unlocated"),
            (SCRIPT.replace("labels.py:2", "labels.py:457"), "unlocated"),
            (SCRIPT.replace('"neighbor":"case"', '"neighbor":"printed"') + '\nprint("printed")', "absent"),
            (SCRIPT.replace('"preserve"', '"repair"'), "invalid"),
        ):
            with self.subTest(reason=reason):
                self.env.script = script
                result = await self.call("harness-reproduce")
                self.assertTrue(result["ok"])
                proof = result["data"]["behavior_pair"]
                self.assertEqual((proof["neighbor"], proof["reason"]), ("missing", reason))

    async def test_two_repairs(self):
        """相邻输入同样存在缺陷时允许共同修复，验证来源也可指向公开题面。"""
        self.env.script = SCRIPT.replace('"preserve"', '"repair"').replace('label("B")', 'label(" B ")').replace(
            "labels.py:2", "issue:1")
        self.env.code = FIXED
        await self.call("harness-reproduce")
        trial = (await self.call("harness-deliver"))["data"]
        self.assertEqual(trial["status"], "verified")
        proof = trial["behavior_pair"]
        self.assertEqual((proof["primary"], proof["neighbor"], proof["kind"]), ("passed", "passed", "repair"))


    async def test_interruption(self):
        """前一个候选通过后，新的候选超时不能继承旧版本的通过证据。"""
        self.env.code = FIXED
        await self.call("harness-reproduce")
        await self.call("harness-deliver")
        self.env.code = BROKEN
        self.env.interrupt = True
        with self.assertRaises(TimeoutError):
            await self.delivery.candidate(["labels.py"], 10)
        now = self.delivery.final(await self.env.patch(None, self.env.directory / "changed"))
        self.assertEqual(now["status"], "unverified")
        self.assertEqual(now["behavior_pair"]["primary"], "error")

    async def test_late(self):
        """先用真实写工具改源码，再登记时必须留下晚登记标记。"""
        folder = self.env.directory / "runs" / "offline"
        folder.mkdir(parents=True)
        self.executor.bind_run(folder)
        result = await self.executor.execute("write_file", json.dumps({"path": "labels.py", "content": FIXED}))
        self.assertTrue(result["ok"], result["error"])
        pair = (await self.call("harness-reproduce"))["data"]["behavior_pair"]
        self.assertEqual(pair["timing"], "after")


    async def test_public_unresolved(self):
        """即使主例和关联例通过，只要同补丁的公开检查被跳过，仍应保留未决状态。"""
        self.env.code = FIXED
        await self.call("harness-reproduce")
        await self.call("harness-deliver")
        comparison = await self.delivery.compare("pytest", "test_labels.py::test_public", 10, [])
        self.assertEqual(comparison["status"], "inconclusive")
        self.assertEqual(await self.executor.delivery_feedback(), comparison["next_action"])
        self.assertEqual(self.env.runs, 4)

    async def test_automatic_feedback(self):
        """在进入收尾前改过补丁时，已有的自动复验分支也只反馈一次具体差异。"""
        self.env.code = FIXED
        await self.call("harness-reproduce")
        await self.call("harness-deliver")
        self.env.code = BROKEN
        first = await self.executor.delivery_feedback()
        self.assertIn("labels.py:2", first)
        second = await self.executor.delivery_feedback()
        self.assertNotIn("labels.py:2", second)
        self.assertEqual(self.env.runs, 3)

    async def test_correction(self):
        """更正错误预期必须重新跑基线，审计中保留替换依据，断言失败不得计为通过。"""
        self.env.script = SCRIPT.replace('"expected": "a"', '"expected": "bad"')
        self.env.code = FIXED
        await self.call("harness-reproduce")
        self.assertFalse((await self.call("harness-deliver"))["ok"])
        self.env.script = SCRIPT.replace('"primary":', '"reason":"题面要求保持原字符","primary":')
        await self.call("harness-reproduce")
        proof = (await self.call("harness-deliver"))["data"]["behavior_pair"]
        self.assertEqual((proof["reason"], proof["primary"]), ("changed", "passed"))
        record = json.loads((self.env.directory / "evidence/3-baseline/pair.json").read_bytes())
        self.assertEqual((record["first"], record["previous"], record["timing"]), ("before", 1, "after"))
        self.assertTrue(record["correction"])
        self.assertEqual(self.env.runs, 4)


    async def test_weakened_preservation(self):
        """把原先正常的输入改为期待异常时，不把原有保持条件记为已满足。"""
        await self.call("harness-reproduce")
        self.env.code = 'def label(s):\n    if s == "B": raise ValueError\n    return s.strip()\n'
        self.assertFalse((await self.call("harness-deliver"))["ok"])
        catch = 'def alternate():\n    try: return label("B")\n    except ValueError: return "ValueError"\n'
        self.env.script = SCRIPT.replace("import json", "import json\n" + catch).replace(
            '"actual": label("B"), "expected": "B"', '"actual": alternate(), "expected": "ValueError"').replace(
            '"preserve"', '"repair"')
        await self.call("harness-reproduce")
        changed = await self.call("harness-deliver")
        proof = changed["data"]["behavior_pair"]
        self.assertEqual((proof["neighbor"], proof["reason"]), ("missing", "changed"))
        self.assertEqual(changed["data"]["status"], "verified")  # 与 C 原有脚本资格分开。

    async def test_no_second_observation(self):
        """缺少相邻证据不增加硬门槛，也不把一项验证包装成两项。"""
        self.env.script = SCRIPT.replace(',"neighbor":"case","kind":"preserve","source":"labels.py:2"',
                                         ',"reason":"无可核对的第二路径"').replace(
                                             '    "case": {"actual": label("B"), "expected": "B"},', '')
        await self.call("harness-reproduce")
        result = await self.call("harness-deliver")
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["behavior_pair"]["neighbor"], "missing")

    async def test_special_entry(self):
        """保留有专用观察器的原始入口，不能灌入自选脚本的补充状态。"""
        special = RepositoryDelivery(self.env, self.env.directory, self.env.directory / "special",
                                     "Improve CLI command\n$ sphinx-build -b html")
        self.assertEqual(special.requirement[0], "cli")
        result = await special.register(10)
        self.assertNotIn("behavior_pair", result)
        self.assertIn("next_action", result)


if __name__ == "__main__":
    unittest.main()
