"""真实评测的共同统计约定。以独立题族配对重采样，始终保留未完成记录。"""

from collections import Counter
from csv import DictWriter
from hashlib import sha256
from io import StringIO
from math import comb
from pathlib import Path
import json
from statistics import median

import numpy as np

NBOOT = 10_000  # 每个配对置信区间的抽样次数。
SEED = 20261214  # 分析前固定，按组外题族的稳定排序给定位置。


def ratio(n,d):
    """返回 n 除以 d，分母为零时保留空值，不把无数据解释成零效果。"""
    return n/d if d else None


def percent(n,places=1):
    """把比例 n 格式化成百分数，places 表示小数位；None 在中文报告显示为无数据。"""
    return f"{100*n:.{places}f}%" if n is not None else "—"


def points(n,places=1):
    """把比例差 n 表达为带方向的百分点，places 为小数位，None 表示不可计算。"""
    return f"{100*n:+.{places}f}" if n is not None else "—"


def distribution(values):
    """对有效 values 返回样本量、和、均值、中位数、线性插值 P95。None 不参与分位数。"""
    data=[x for x in values if x is not None]
    if not data:
        return dict(n=0,total=None,mean=None,p50=None,p95=None)
    return dict(n=len(data),total=sum(data),mean=sum(data)/len(data),p50=median(data),p95=float(np.quantile(data,.95)))


def exact(wins,losses):
    """执行双侧精确 McNemar 检验。wins 与 losses 为方向相反的两类不一致配对数。"""
    total=wins+losses
    return min(1.0, 2*sum(comb(total,i) for i in range(min(wins,losses)+1))/2**total)


def clustered(cells,seed=SEED):
    """对每个独立单元一行的 cells 进行整簇配对抽样，返回两组比例、差值及 95% 区间。

    每行依次给对照组分子、分母，实验组分子、分母。重复轮次和同源补丁在进函数前聚合。
    某一抽样分母为零时不假造结果，返回有效重采样次数。seed 保证同一题序复现。
    """
    if not cells:
        return dict(clusters=0,a=None,b=None,delta=None,low=None,high=None,boot=0)
    source=np.asarray(cells,dtype=float)
    a,den_a,b,den_b=source.sum(axis=0).tolist()
    ctrl,test=ratio(a,den_a),ratio(b,den_b)
    rng=np.random.default_rng(seed)
    diffs=[]
    # 在内存有限的 Windows 电脑上避免一次构造全部三维抽样数组。
    for start in range(0,NBOOT,250):
        indices=rng.integers(len(source),size=(min(250,NBOOT-start),len(source)))
        totals=source[indices].sum(axis=1)
        valid=totals[(totals[:,1]>0)&(totals[:,3]>0)]
        diffs.extend((valid[:,2]/valid[:,3]-valid[:,0]/valid[:,1]).tolist())
    low,high=np.quantile(diffs,[.025,.975]).tolist() if diffs else (None,None)
    return dict(clusters=len(cells),a=ctrl,b=test,delta=test-ctrl if None not in (test,ctrl) else None,
                low=low,high=high,boot=len(diffs))


def binary(pairs):
    """对独立题目的布尔结果 pairs 计算实验减对照、精确检验和四格配对计数。"""
    counts=Counter((bool(a),bool(b)) for a,b in pairs)
    wins=counts[False,True]
    losses=counts[True,False]
    return dict(**clustered([[int(a),1,int(b),1] for a,b in pairs]),wins=wins,losses=losses,
                both=counts[True,True],neither=counts[False,False],p=exact(wins,losses) if pairs else None)


def bytes_sha(path):
    """分块计算普通文件 path 的 SHA-256，不将大型证据载入内存。"""
    digest=sha256()
    with path.open("rb") as src:
        for buf in iter(lambda:src.read(1<<20),b""):
            digest.update(buf)
    return digest.hexdigest()


def csv_file(path,rows):
    """把脱敏 rows 保存到 path，列顺序按首次出现固定，防止 Excel 误执行文本公式。"""
    keys=list(dict.fromkeys(k for row in rows for k in row))
    output=StringIO(newline="")
    writer=DictWriter(output,fieldnames=keys)
    writer.writeheader()
    for row in rows:
        safe={}
        for key,value in row.items():
            if isinstance(value,(dict,tuple,list)):
                value=json.dumps(value,ensure_ascii=False,sort_keys=True)
            if isinstance(value,str) and value.lstrip().startswith(("=","+","-","@")):
                value="'"+value
            safe[key]=value
        writer.writerow(safe)
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_bytes(output.getvalue().encode("utf-8-sig"))


def export(folder, name, data):
    """将 data 保存为 folder 下的 name，强制严格 JSON 以供独立网页离线读取。"""
    folder.mkdir(exist_ok=True,parents=True)
    output=folder/name
    output.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+"\n",encoding="utf-8")
    return bytes_sha(output)
