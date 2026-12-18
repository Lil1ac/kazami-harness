"""为重复在 CLI 等待上限中断的官方镜像做独立预取。不修改模型运行配置、评分、选择或 Docker 全局设置。"""

from pathlib import Path
import sys
import time

import docker
from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roster as r
import prepare as p

DAEMON = "npipe:////./pipe/dockerDesktopLinuxEngine"  # 已核对的本机 Docker Desktop Linux 引擎。


def fetch(key):
    """预取入选 key 原有的公开标签，保留原始初始清单、所有权与锁；仅打印该镜像进度与配置摘要。"""
    order = r.registry()
    rejected = {v.stem for v in p.DECISIONS.glob("*.json") if r.read(v)["status"]=="rejected"}
    selected, _ = r.choose(order,rejected)
    if (r.HOME/"formal.json").exists():
        selected = list(r.read(r.HOME/"formal.json")["checks"])
    r.require(key in selected and not (r.HOME/"safety.pause").exists(), "不在本批次的正式清单")
    p.healthy()
    label = p.tag(key)
    folder = p.IMAGES/key
    folder.mkdir(parents=True, exist_ok=True)
    with FileLock(str(p.DECISIONS/(key+".lock")),timeout=10), FileLock(str(folder/"state.lock"),timeout=10):
        receipt = folder / "receipt.json"
        initial = (r.HOME/"initial-images.txt").read_text(encoding="utf-8-sig")
        r.require(initial.strip() and label not in initial and not (receipt.exists() and r.read(receipt)["owned"]),
                  "有既有归属，停止独立预取")
        if p.image_id(label):
            print("already_present", key, flush=True)
            return
        repo, tag = label.rsplit(":",1)
        # 仍由 Docker 处理官方清单、校验和与分层。延长的只是拉取等待时间，不占模型推理预算。
        with docker.APIClient(base_url=DAEMON,version="auto",timeout=1200) as api:
            r.require(api.version()["Os"]=="linux", "引擎非本机 Linux")
            started = time.monotonic()
            seen = {}
            for event in api.pull(repo, tag=tag, stream=True, decode=True):
                if event.get("error"):
                    message = event["error"].lower()
                    problem = next((s for s in ("toomanyrequests","rate limit","timeout","not found","unexpected eof",
                                               "connection reset","no space") if s in message), "pull error")
                    raise RuntimeError(problem)
                layer, status = event.get("id",""), event.get("status","")
                if not layer or len(layer)!=12 or not all(s in "0123456789abcdef" for s in layer):
                    continue
                progress = event.get("progressDetail",{})
                if layer not in seen or time.monotonic()-seen[layer]>45 or status in {"Download complete","Pull complete"}:
                    seen[layer] = time.monotonic()
                    print(key,layer,status[:35],progress.get("current",0),progress.get("total",0),flush=True)
                if time.monotonic()-started>3600:
                    raise TimeoutError("单次独立预取已等待一小时")
            identity = p.image_id(label)
            r.require(identity and api.inspect_image(label)["Id"]==identity and api.inspect_image(label)["Os"]=="linux",
                      "本机镜像或引擎身份不符")
            r.put(receipt,dict(owned=identity not in initial, image=identity, tag=label, acquired=time.time()), update=True)
            print("verified",key,identity,flush=True)


if __name__=="__main__":
    try:
        fetch(sys.argv[1])
    except Exception as error:
        # 代理、引擎和注册表的异常可能带临时链接，只输出归一化分类。
        print("interrupted",type(error).__name__,str(error)[:40] if type(error) is RuntimeError else "",flush=True)
        raise SystemExit(2) from None

