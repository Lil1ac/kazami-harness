"""用原项目的离线 Agent Loop 夹具，核对冻结 C 的退出码并追踪候选反馈是否进入下一请求。"""

from contextlib import ExitStack
import gc
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent  # 测试夹具和候选构建脚本所在处。
sys.path[:0] = [str(HERE), str(HERE.parents[1])]
from offline import BROKEN, FIXED, HOME, SOURCE, Example
from agent_harness.evaluation.repository import RepositoryExecutor
from agent_harness.evaluation.reproduction import RepositoryDelivery
from agent_harness.runtime.runner import run_task
from tests.runtime.test_progress import read, run_repository
from tests.tools.test_tool_workflow import _call, _manifest, _reply, _transport

PARENT = SOURCE.name == "C"  # 原始冻结 C 不应发出候选专有的观察定位。


class Batch(unittest.TestCase):
    """按冻结 C 的原有含义核对三处与工作树默认版本不同的退出码。"""

    def setUp(self):
        """在 D 盘项目目录为每个场景生成独立工作区，结束自动回收，返回 None。"""
        area = tempfile.TemporaryDirectory(dir=HOME)
        self.addCleanup(area.cleanup)
        self.addCleanup(gc.collect)
        self.root = Path(area.name)  # 使用真实 Runner 持久化本场景的离线事件。

    def test_batch(self):
        """还有额度但连续整批超额时，拒绝批次，不消耗剩余工具。"""
        result, requests, events = run_repository(self.root, [
            _reply(read("a"), read("b")), _reply(read("c"), read("d"))], limit=1)
        self.assertEqual((result.stop_reason, result.tool_calls, len(requests)), ("batch_rejected", 0, 2))
        self.assertEqual(sum(e.type == "tool_result" for e in events), 4)

    def check_block(self, status):
        """输入公开对照状态 status，断言仍可用工具、不可宣称已验证，返回 None。"""
        result, requests, events = run_repository(self.root, [
            _reply(read("a")), _reply(read("b"), read("c"), read("d")), _reply(read("e"), read("f"), read("g"))],
            verified=True, comparison=status, limit=3)
        self.assertEqual(result.stop_reason, "batch_rejected")
        self.assertTrue(requests[1].get("tools"))
        self.assertFalse(any(e.type == "agent_progress" and e.payload.get("reason") == "verified" for e in events))

    def test_regression(self):
        """仍有公开回归时维持阻塞，无额外模型调用。"""
        self.check_block("regression")

    def test_unknown(self):
        """未能判定时不把原入口成功当作可收尾证据。"""
        self.check_block("inconclusive")


class RoundTrip(unittest.IsolatedAsyncioTestCase):
    """用完全本地的流式响应序列驱动单轮运行，验证诊断实际进入下一次请求。"""

    async def test_feedback(self):
        """保持脚本不变，第一次改动只修主例，第二次纠正回归，最后进入只读收尾。"""
        with ExitStack() as resources:
            folder = resources.enter_context(tempfile.TemporaryDirectory(dir=HOME))
            # 先回收运行结束后待释放的 SQLite 连接，避免 Windows 对临时工作账本的占用。
            resources.callback(gc.collect)
            root = Path(folder)
            tree = root / "workspace"
            tree.mkdir()
            manifest = _manifest(tree, max_tool_calls=8)
            env = Example(root)
            executor = RepositoryExecutor(env, tree, root / "runs", manifest.config)
            delivery = RepositoryDelivery(env, tree, root / "entries", "Trim spaces and preserve case")
            executor.delivery = delivery
            requests = []
            replies = [
                _reply(_call("register", "run_command", {"argv": ["harness-reproduce", "harness-repro.py"]})),
                _reply(_call("first", "run_command", {"argv": ["harness-deliver", "labels.py"]})),
                _reply(_call("second", "run_command", {"argv": ["harness-deliver", "labels.py"]})),
                _reply(answer="已复验当前候选。"),
            ]
            # 使用合成源码切换模拟两次选择之间的编辑，不为测试向外发请求。
            transport = _transport(replies, requests)
            send = transport.handle_async_request

            async def scripted(request):
                """按当前本地 request 的序号切换合成候选，返回固定的流式响应。"""
                env.code = BROKEN if len(requests) < 2 else FIXED
                return await send(request)

            transport.handle_async_request = scripted
            result = await run_task(manifest, root / "runs", "offline", executor=executor,
                                    local_progress_enabled=False, transport=transport)
            self.assertEqual((result.result.stop_reason, len(requests)), ("final_answer", 4))
            self.assertEqual((result.result.tool_calls, env.runs), (3, 3))
            self.assertFalse(requests[-1].get("tools"))
            messages = requests[2]["messages"]
            observation = next(m["content"] for m in messages if m.get("tool_call_id") == "first")
            self.assertEqual("关联行为在基线" in observation, not PARENT)
            self.assertEqual(delivery.fact["status"], "verified")


if __name__ == "__main__":
    unittest.main()
