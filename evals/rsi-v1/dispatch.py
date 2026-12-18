"""本机调度器。凭据只经匿名管道给已签发的单次工作进程，正式成绩维持封卷到全量完成。"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections import Counter
from itertools import groupby
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from filelock import FileLock

sys.path.insert(0,str(Path(__file__).resolve().parent))
import roster as r
import prepare as p
import freeze as f

STOP = r.HOME/"safety.pause"  # 必须复核模型账本、清理或评分异常才能继续。


def one(plan,index,secret):
    """按 plan 的 index 使用一次 secret；已结束则只复核归属，未确认的网络请求绝不重发。"""
    item = plan["slots"][index]
    folder = r.HOME/"trials"/item["run"]
    folder.mkdir(exist_ok=True,parents=True)
    if (folder/"result.json").exists():
        result = r.read(folder/"result.json")
        r.require(all(result[k]==v for k,v in item.items()),"已完成的试次归属异常")
        return
    r.require(not (folder/"requests.jsonl").exists() and not STOP.exists(),"有未确认发单记录")
    p.healthy()
    temp = folder/"tmp"
    temp.mkdir(exist_ok=True)
    env = {k:os.environ[k] for k in ("SystemRoot","SYSTEMROOT","WINDIR","PATH","PATHEXT","COMSPEC","USERPROFILE",
        "APPDATA","LOCALAPPDATA","PROGRAMDATA","ProgramFiles","HOMEDRIVE","HOMEPATH","NUMBER_OF_PROCESSORS")
        if k in os.environ}
    env.update(TMP=str(temp),TEMP=str(temp),PYTHONDONTWRITEBYTECODE="1")
    log = folder/("execution-"+uuid4().hex+".log")
    r.put(folder/"started.json",dict(index=index,at=time.time(),phase=plan["stage"]),update=True)
    with log.open("xb") as out:
        proc = subprocess.run([sys.executable,"-I","-B","-X","utf8","-u",str(r.HERE/"worker.py"),plan["stage"],str(index)],
                              cwd=r.ROOT,env=env,input=secret,stdout=out,stderr=out,
                              creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    if proc.returncode or not (folder/"result.json").exists():
        STOP.touch()
        raise RuntimeError("待核验工作进程 " + item["run"])


def ready(plan, key):
    """按 plan 中的证书为 key 准备精确版本镜像，预取时不触及凭据或评分。"""
    r.require(not STOP.exists(),"待核验安全暂停")
    expected = plan["checks"][key]["image"]
    r.require(p.ownership(key,expected) == expected,"无法匹配已预检的题目镜像")


def stream(plan,tasks,secret):
    """按固定槽位顺序填充正式队列，已签发的 plan 与未开始的 tasks 只读，secret 仅传给子进程。

    不因单一长题阻塞空闲槽位。新题只预取一个镜像，最后一个同题工作进程完整退出才回收。
    不窥视效果。允许在任务边界收紧或恢复宿主容量，三组共用一个上限，单次资源不改变。
    """
    ids=list(tasks)
    pending=[(i,key,j) for i,key in enumerate(ids) for j in tasks[key]]
    left=Counter(key for i,key,j in pending)
    active,images={},{}
    cursor=0
    with ThreadPoolExecutor(max_workers=4) as executor, ThreadPoolExecutor(max_workers=1) as fetcher:
        if ids:
            images[ids[0]]=fetcher.submit(ready,plan,ids[0])
        while active or cursor<len(pending):
            paused=(r.HOME/"frozen.pause").exists()
            path=r.HOME/"capacity.json"
            lanes=r.read(path)["slots"] if path.exists() else 3
            r.require(type(lanes) is int and 1<=lanes<=4,"宿主并发设置超出范围")
            if not paused and not STOP.exists() and cursor<len(pending) and len(active)<lanes:
                i,key,index=pending[cursor]
                job=images[key]
                if job.done() or not active:
                    job.result()
                    if i+1<len(ids) and ids[i+1] not in images:
                        images[ids[i+1]]=fetcher.submit(ready,plan,ids[i+1])
                    if (r.HOME/"frozen.pause").exists() or STOP.exists():
                        continue
                    p.healthy()
                    print("running",plan["stage"],key,index,len(plan["slots"]),flush=True)
                    active[executor.submit(one,plan,index,secret)]=key
                    cursor+=1
                    time.sleep(1)
                    continue
            if not active:
                r.require(not STOP.exists(),"停止派发，须核对回执")
                if paused:
                    print("paused",flush=True)
                    return False
                continue
            finished,_=wait(active,timeout=3,return_when=FIRST_COMPLETED)
            for future in finished:
                key=active.pop(future)
                future.result()
                left[key]-=1
                if not left[key]:
                    p.ownership(key,plan["checks"][key]["image"],release=True)
                    print("done",plan["stage"],key,flush=True)
    return True


def dispatch(stage, secret):
    """按 stage 固定次序派发，secret 不写入命令行。人工暂停在组边界生效，不中止已收费试次。"""
    plan = f.load(stage)
    slots = plan["slots"]
    threads = 2
    r.require(secret and not STOP.exists(),"待核对凭据或停止状态")
    tasks = {}
    for i,item in enumerate(slots):
        folder = r.HOME/"trials"/item["run"]
        if not (folder/"result.json").exists():
            r.require(not (folder/"requests.jsonl").exists(),"存在未决回执 " + item["run"])
            tasks.setdefault(item["case"],[]).append(i)
    if stage!="dev":
        if not stream(plan,tasks,secret):
            return
        tasks={}
    ids = list(tasks)
    with ThreadPoolExecutor(max_workers=threads) as pool, ThreadPoolExecutor(max_workers=1) as prefetch:
        waiting = None
        for n,key in enumerate(ids):
            if (r.HOME/"frozen.pause").exists():
                print("paused",flush=True)
                return
            p.healthy()
            if waiting:
                waiting.result()
            else:
                ready(plan,key)
            waiting = prefetch.submit(ready,plan,ids[n+1]) if n+1<len(ids) else None
            print("running",stage,key,tasks[key][0],len(slots),flush=True)
            for _,indices in groupby(tasks[key],key=lambda i:slots[i]["repeat"]):
                queue = list(indices)
                if stage=="dev" and queue[0]==0:
                    one(plan,queue.pop(0),secret)
                for start in range(0,len(queue),threads):
                    if (r.HOME/"frozen.pause").exists():
                        return
                    active = []
                    for index in queue[start:start+threads]:
                        if active:
                            time.sleep(1)
                        active.append(pool.submit(one,plan,index,secret))
                    for task in active:
                        task.result()
            p.ownership(key,plan["checks"][key]["image"],release=True)
            print("done",stage,key,flush=True)
    r.require(all((r.HOME/"trials"/x["run"]/"result.json").is_file() for x in slots),"批次尚未完成")
    r.put(r.HOME/(stage+"-finished.json"),dict(stage=stage,slots=len(slots),sha=r.digest(r.HOME/(stage+".json"))))
    print("completed",stage,len(slots),flush=True)


if __name__=="__main__":
    with FileLock(str(r.HOME/"dispatch.lock"),timeout=0):
        dispatch(sys.argv[1],sys.stdin.buffer.read().strip())
