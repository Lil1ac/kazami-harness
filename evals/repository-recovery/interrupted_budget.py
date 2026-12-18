"""补充宿主会话中断后的单笔授权校验，费用和请求始终使用同一份原始账本。"""

import hashlib
import json

from agent_harness.evaluation.campaign_budget import CampaignBudget, receipt_sha256


class ResumedCampaignBudget(CampaignBudget):
    """支持按摘要保留已中断请求的全额预留；所有新请求沿用冻结执行器的接纳和结算。"""

    def has_pending_request(self) -> bool:
        """校验明确批准且已关闭的试次；其余缺少用量的请求返回 True，继续阻止发单。"""
        approval = self.state.get("operator_hold")
        if approval:
            identity = (approval["run_id"], approval["turn"])
            if identity not in self._held_requests:
                folder = self.path.parent / "operator-resume"
                raw = (folder / "decision.json").read_bytes()
                decision = json.loads(raw)
                row, = [r for r in self.state["requests"] if (r["run_id"], r["turn"]) == identity]
                if (hashlib.sha256(raw).hexdigest() != approval["decision_sha256"]
                        or decision["protocol_sha256"] != self.state["protocol_sha256"]
                        or (decision["run_id"], decision["turn"]) != identity
                        or decision["closed_request_sha256"] != receipt_sha256(row)
                        or decision["hold_picos"] != row["reserved_usd_picos"] or row["status"] != "unknown"
                        or row.get("error_code") != "operator_interrupted" or row.get("usage") is not None):
                    raise ValueError("中断请求、费用预留或续跑授权与原件不符")
                self._held_requests.add(identity)
        return super().has_pending_request()
