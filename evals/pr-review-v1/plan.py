"""PR 研究的封卷、分组与核验。提交模型的题面和局部差异与离线证据严格分开。"""

import collections
from pathlib import Path
import sys
from uuid import NAMESPACE_URL, uuid5

sys.path.insert(0,str(Path(__file__).resolve().parent))
from dataset import HERE, HOME, ROOT, original, prep, r, rebuild
import freeze as frozen

frozen.mount(r.HOME,r.read(r.HOME/"sources.json"))
from agent_harness.evaluation.datasets import diff
from agent_harness.evaluation.engine import fingerprint
from agent_harness.evaluation.review_routes import file_info, verify_labels
from agent_harness.evaluation.review_scoring import Span
from agent_harness.issues.materials import redact
from agent_harness.work.tasks import encode

SEED = "kazami-pr-review-20261214-v1"  # 题族、候选和重复顺序的共同种子。
B = (" 逐项核对工单要求，检查边界输入、既有行为回归、针对单个样例的硬编码。"
     "只列出可以解释触发条件、代码根因及具体影响的问题。一个根因只报告一次，指向最相关的改动区间。")  # 唯一指令差异。
SIZES = {"dev":16,"formal":320,"calibrate":10}  # 每次校准包含 6 对关系。


def uid(*parts):
    """由已冻结的 parts 生成不包含样本标签的本地 ID，返回 UUID 字符串。"""
    return str(uuid5(NAMESPACE_URL,SEED+"/"+"/".join(map(str,parts))))


def material(family, kind, prompt, bundle, defects, proof, calibration=None):
    """用 family 原题、kind 来源、公开 prompt 和前后文本 bundle 构建盲审材料，离线保留 defects、proof 和可选 calibration。"""
    changes = [dict(file=c["file"],diff=redact(c["diff"])) for c in diff(bundle["source"],bundle["candidate"])]
    files = file_info(bundle,changes)
    labels = [Span.model_validate(d).model_dump() for d in defects]
    verify_labels(labels,files)
    public = dict(problem=redact(prompt),diff=changes)
    r.require(changes and len(encode(public).encode())<88000 and family not in r.registry()["catalog"],"材料越界")
    digest = fingerprint(public)
    item = dict(family=family,kind=kind,key=uid(digest),public=public,files=files,defects=labels,proof=proof,
                bundle=bundle,calibration=calibration)
    sha = r.put(HOME/"cases"/(item["key"]+".json"),item)
    return dict(key=item["key"],family=family,kind=kind,error=bool(labels),sha=sha,public_sha=digest)


def real(stage):
    """从 stage 事先列出的历史样本定位实际改动，将官方行为结果与错误注释逐项交叉检查。"""
    choices = r.read(HERE/(stage+"-labels.json"))
    pool = {row["index"]:row for row in r.read(HOME/"inventory.json")}
    expected = 4 if stage=="dev" else 30
    r.require(len(choices["good"])==len(choices["bad"])==expected, "标签数量不符")
    selected = []
    for idx,*label in choices["bad"]+[[idx] for idx in choices["good"]]:
        row = pool[idx]
        rec,patch,official,path = original(row)
        bundle,edits = rebuild(path,patch)
        tests = official["tests_status"]
        counts = {k:[len(tests[k]["success"]),len(tests[k]["failure"])] for k in ("FAIL_TO_PASS","PASS_TO_PASS")}
        r.require(official["resolved"]==row["correct"]== (not bool(label)) and
                  bool(sum(v[1] for v in counts.values()))==bool(label),"标注与历史测试矛盾")
        # 候选中的临时复现脚本与自写测试不用于审阅；只向模型发送公开的生产文件差异。
        selected_paths = {p for p in edits if p.startswith(("django/","lib/matplotlib/","xarray/","sympy/",
                        "sphinx/","astropy/","sklearn/","pylint/","src/_pytest/"))
                        and "/tests/" not in p and not Path(p).name.startswith("test_") and p.endswith(".py")}
        clean = {side:{p:text for p,text in files.items() if p in selected_paths} for side,files in bundle.items()}
        labels = []
        if label:
            p,start,end,reason,*override = label
            side = override[0] if override else "after"
            op = "+" if side=="after" else "-"
            r.require(any(t==op and start<=n<=end for t,n,_ in edits[p]),"标签与改动不相交 "+str(idx))
            labels = [dict(path=p,side=side,start=start,end=end,text=reason)]
        proof = {k:row[k] for k in ("index","archive","sha","official","record","run","failures")}
        proof.update(reference=fingerprint(rec["patch"]),target_tests=fingerprint(rec["test_patch"]),tests=counts,
                     omitted=sorted(set(edits)-selected_paths))
        selected.append(material(row["key"],"real",rec["problem_statement"],clean,labels,proof))
    return selected


def drivers():
    """返回可能影响模型输入、运行和审阅结果的文件摘要；不含后续的报告工具。"""
    files = [HERE/n for n in ("plan.py","dataset.py","dispatch.py","preregistration.md")]
    files += [r.HERE/n for n in ("freeze.py","prepare.py","roster.py","meter.py")]
    files.append(HERE.parent/"live_experiment.cjs")
    files.extend([HERE/"formal-protocol.md",HERE/"format_protocol.py",HERE/"control.py",HERE/"formal-labels.json"])
    return {p.relative_to(ROOT).as_posix():r.digest(p) for p in files}


def get(ref):
    """用 ref 校验已封存的单题，包括证据与输入，返回本机完整材料。"""
    path = HOME/"cases"/(ref["key"]+".json")
    r.require(r.digest(path)==ref["sha"],"材料版本不符")
    item = r.read(path)
    r.require(item["key"]==ref["key"] and fingerprint(item["public"])==ref["public_sha"],"公开输入发生变化")
    return item


def load(stage):
    """核对 stage 签发摘要与运行器，返回只读执行计划。"""
    path = HOME/(stage+".json")
    r.require(stage in SIZES and r.digest(path)==r.read(HERE/(stage+"-seal.json"))["sha"],"执行计划损坏")
    plan = r.read(path)
    permitted = plan["drivers"]
    if stage=="dev":
        # 首次 200 响应无法解析，追加诊断后仅继续未发单槽位。开发协议及历史驱动保留原件。
        amendment = r.read(HERE/"dev-receipts.json")
        r.require(amendment["base"]==r.digest(path) and amendment["original"]==permitted,"开发诊断登记不符")
        r.require(r.digest(HERE/"dev-receipts.json")=="17aeb889ac543512d4193791566467a6ad8df836bc2094888fc3cac4b6b7baa7"
                  and r.digest(HOME/"dev-verified.json")=="214d7387962141f482720fd9edd6abf2db7e7ebed03188cb36450ac26c1680a2",
                  "已结项开发阶段发生变化")
        for rel,sha in amendment["drivers"].items():
            r.require(r.digest(HOME/"dev-revisions"/"receipts"/Path(rel).name)==sha,"开发代码归档变化")
        return plan
    r.require(plan["stage"]==stage and permitted==drivers() and plan["endpoint"]==prep.ENDPOINT
              and plan["model"]==prep.MODEL and plan["limits"]==prep.LIMITS,"运行器或模型配置漂移")
    return plan


def create(stage):
    """先于模型调用签发 stage 的固定协议；开发、正式和独立校准分别记账。"""
    if stage=="calibrate":
        # 仅用预先登记的受控错误材料进行关系标定，不读取模型审阅结果。
        rows = [v for v in load("formal")["refs"].values() if v["kind"]=="control" and v["error"]]
        r.require(all(len(get(ref)["calibration"])==6 for ref in rows),"关系不足")
    else:
        rows = real(stage)
        if stage=="formal":
            from control import pairs
            r.require((HOME/"dev-verified.json").is_file(),"开发实验待确认")
            rows.extend(pairs())
            dev = load("dev")["refs"].values()
            r.require(not {x["family"] for x in dev}.intersection(x["family"] for x in rows),"与开发题重叠")
            r.require(not {x["family"] for x in rows if x["kind"]=="control"}.intersection(
                      x["family"] for x in rows if x["kind"]=="real"),"受控材料混入真实候选")
    refs = {x["key"]:x for x in sorted(rows,key=lambda v:uid("shuffle",v["key"]))}
    r.require(len(rows)==len(refs),"存在完全相同的审阅输入")
    slots = []
    for repeat in range(2 if stage=="formal" else 1):
        for j,key in enumerate(refs):
            arms = "J" if stage=="calibrate" else "AB" if (repeat+j)%2==0 else "BA"
            for arm in arms:
                slots.append(dict(run=uid(stage,key,repeat,arm),arm=arm,repeat=repeat,key=key))
    r.require(len(slots)==SIZES[stage]==len({x["run"] for x in slots}),"日程不完整")
    data = dict(stage=stage,drivers=drivers(),model=prep.MODEL,endpoint=prep.ENDPOINT,limits=prep.LIMITS,
                snapshot=r.digest(r.HOME/"sources.json"),refs=refs,slots=slots)
    receipt = dict(stage=stage,sha=r.put(HOME/(stage+".json"),data),examples=len(refs),
                   slots=len(slots),families=len({x["family"] for x in rows}),
                   strata=collections.Counter(x["kind"]+("-bad" if x["error"] else "-pass") for x in rows))
    r.put(HERE/(stage+"-seal.json"),receipt)
    print(receipt)


if __name__=="__main__":
    # 允许受控材料工厂引用同一已挂载的运行时。
    sys.modules["plan"] = sys.modules[__name__]
    create(sys.argv[1])
