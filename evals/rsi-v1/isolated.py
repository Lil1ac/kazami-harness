"""每个有效工作进程使用自己的数据库与执行锁，运行时仍执行原始资源认领，不共享写权限。"""

from pathlib import Path
import shutil
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
import roster as r

CERTIFICATES = r.HOME/"r"  # 未启动任何模型的预检原件，以及已核验的首个单进程开发试次。
STAGE = {"dev":"d","formal":"f","ablation":"x"}  # 目录足够短，以免 Windows 路径长度截断。


def run_root(stage,index):
    """把签发 stage 中从零开始的 index 映射到唯一数据根；开发首个已完成试次保留原址。"""
    r.require(stage in STAGE and type(index) is int and 0<=index<1000,"槽位位置无效")
    if stage=="dev" and index==0:
        return CERTIFICATES
    return r.HOME/"s"/f"{STAGE[stage]}{index:03d}"


def attach(stage,index,decision):
    """在当前独立进程为 stage/index 附上 decision 的只读证书副本，完成后切换本进程记录根。

    证书引用的评分日志、请求身份及协议逐字节核对。失败不创建模型会话。
    """
    target=run_root(stage,index)
    r.require(r.RUNS==CERTIFICATES and target!=CERTIFICATES and target.resolve()==target,"工作进程数据根异常")
    src=CERTIFICATES/".evaluations"/decision["report"]
    dest=target/".evaluations"/decision["report"]
    cert=r.read(src/"preflight-certificate.json")
    r.require(cert["external_model_requests"]==0 and cert["report_id"]==decision["report"],"预检不是零模型证书")
    for name,expected in {**cert["files"],"preflight-certificate.json":decision["certificate"]}.items():
        old,new=src/name,dest/name
        r.require(old.resolve()==old and old.is_relative_to(src) and new.resolve()==new and new.is_relative_to(dest)
                  and old.is_file() and r.digest(old)==expected,"证书证据来源不可信")
        new.parent.mkdir(parents=True,exist_ok=True)
        if not new.exists():
            with old.open("rb") as incoming,new.open("xb") as output:
                shutil.copyfileobj(incoming,output)
        r.require(r.digest(new)==expected,"证书副本校验失败")
    r.RUNS=target
