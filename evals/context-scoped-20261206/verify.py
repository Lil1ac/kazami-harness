"""结案时离线逐项核对冻结顺序、原始评分、交付判定、请求归属及费用门禁。"""

from collections import Counter
from pathlib import Path
import runpy

from agent_harness.evaluation.campaign_budget import atomic_json
from agent_harness.storage.runs import RunStore

study = runpy.run_path(str(Path(__file__).with_name("run.py")))
OUT, old = study["OUT"], study["old"]


def verify() -> None:
    """检查唯一试次和每次准入时的峰值费用，写入机器可读的验收结果；任何不一致都会中止。"""
    protocol = old.read_json(OUT / "protocol.json")
    assert study["make_protocol"]() == protocol
    state = old.read_json(OUT / "live.json")
    assert not state["active"]
    rows = state["trials"]
    assert [[r["case"], r["arm"]] for r in rows] == protocol["order"][:len(rows)]
    assert len(rows) <= 108 and (state["state"] != "complete" or len(rows) == 108)
    ids = {r["run_id"] for r in rows}
    assert len(ids) == len(rows)
    for row in rows:
        folder = OUT / "live" / row["case"] / study["LABEL"][row["arm"]]
        score = old.read_json(folder / "score.json")
        assert score["status"] in {"passed", "failed"} and score["status"] == row["grade"]
        assert (score["status"] == "passed") == row["patch_passed"]
        result = RunStore.read(OUT / "live/runs", row["run_id"]).result
        assert result and row["stop"] == result.stop_reason and (folder / "candidate.patch").exists()
        assert row["delivered"] == bool(row["patch_passed"] and row["changed"] and result.final_answer
                                        and result.execution_status == "completed" and result.cleanup_status in {"complete", "not_needed"})
    budget = state["budget"]
    requests = budget["requests"]
    assert len(requests) == budget["calls_admitted"]
    known, reserved, max_admitted, tokens = 0, 0, 0, 0
    for request in requests:
        assert request["run_id"] in ids
        admitted = known + reserved + request["reserved_microcredits"]
        assert admitted <= budget["limit_microcredits"] == study["available_microcredits"]()
        max_admitted = max(max_admitted, admitted)
        if request["status"] == "settled":
            known += request["known_microcredits"]
            tokens += request["known_tokens"]
        else:
            assert request["status"] == "unknown" and request["usage"] is None
            reserved += request["reserved_microcredits"]
    assert (known, reserved, tokens) == (budget["known_microcredits"], budget["reserved_microcredits"], budget["known_tokens"])
    audit = {"state": state["state"], "closed_trials": len(rows), "scored_candidates":len(rows),
             "requests": dict(Counter(r["status"] for r in requests)), "known_credits": known/1e6,
             "reserved_credits":reserved/1e6, "max_credits_at_admission":max_admitted/1e6, "known_tokens":tokens}
    atomic_json(OUT / "verification.json", audit)
    print(audit, flush=True)


if __name__ == "__main__":
    verify()
