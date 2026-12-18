"""定向取得受控样本的公开源文件，只处理文本，不运行远程内容。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import sys

import httpx

sys.path.insert(0,str(Path(__file__).resolve().parent))
from dataset import HOME, parts, apply_lines, r

INDEX = HOME/"control-selection.json"  # 固定 Verified 行，十个题号和参考改动。
DEST = Path("D:/Codex/Downloads/kazami-pr-review-v1")  # 仅存这十份可重新取得的公开原始文件。


def records():
    """验证预定清单摘要，返回十个不含任务历史信息的公开记录。"""
    r.require(r.digest(INDEX)=="3ca01d7b2ea8f7f98166f2c4c1c037bb1cc4988ed1bcb3099776a72156c2990d","选材改变")
    return r.read(INDEX)


def fetch(row):
    """从固定 row 的 Git 提交取得唯一源文件，先校验补丁定位再原子保存，返回文件大小。"""
    key,commit,repo=row["instance_id"],row["base_commit"],row["repo"]
    (name,body),=parts(row["patch"]).items()
    r.require(r.KEY.fullmatch(key) and re.fullmatch("[a-f0-9]{40}",commit)
              and re.fullmatch(r"[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+",repo)
              and re.fullmatch(r"[a-zA-Z0-9._/-]+\.py",name),"公开路径不合规")
    path=DEST/(key+".txt")
    if not path.exists():
        url="https://raw.githubusercontent.com/"+repo+"/"+commit+"/"+name
        with httpx.Client(timeout=40,follow_redirects=False) as client:
            result=client.get(url)
            result.raise_for_status()
            raw=result.content
        r.require(0<len(raw)<2_000_000,"文件大小异常")
        apply_lines(raw.decode("utf-8"),body)
        with path.open("xb") as out:
            out.write(raw)
    apply_lines(path.read_bytes().decode("utf-8"),body)
    return path.stat().st_size


if __name__=="__main__":
    DEST.mkdir(parents=True,exist_ok=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        queue={key:pool.submit(fetch,row) for key,row in records().items()}
        for key,task in queue.items():
            print(key,type(task.exception()).__name__ if task.exception() else task.result())
    r.require(not any(t.exception() for t in queue.values()),"尚有公开文件未取得")
