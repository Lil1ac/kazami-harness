"""受控审阅材料。固定上游修复的一个表达式，在相同基线上构造一个有确定反例的变体。"""

from datetime import datetime, timezone
from types import SimpleNamespace
import ast
import hashlib

import plan as a
from dataset import apply_lines,parts,r
from sources import DEST,records

# 母题、原文、单点变体、失败机制。只在真实上游新增行替换一次，断言原始记录未变。
MUTATIONS = [
    ("sympy__sympy-23950","return self.args[1]","return self.args[0]",
     "参数下标取错，Contains(x,S).as_set() 返回成员 x 而非集合 S。"),
    ("django__django-16429","tzinfo=d.tzinfo,","tzinfo=d.tzinfo if d.dst() else None,",
     "将有时区等同于使用夏令时，在 UTC 等无夏令时的时区丢失 tzinfo，整月分支又会混合有时区和无时区的时间。"),
    ("pallets__flask-5014","if not name:","if name is None:",
     "只拦截 None 会漏掉空字符串，空名称蓝图仍然能注册。"),
    ("django__django-14089","return reversed(self.dict)","return reversed(sorted(self.dict))",
     "先排序再反向遍历打乱插入顺序。对于非单调插入的键，返回值不是插入顺序的逆序。"),
    ("pytest-dev__pytest-5262",'return self.buffer.mode.replace("b", "")','return self.buffer.mode.rstrip("b")',
     "仅去掉尾部 b，像 rb+ 这种二进制标志位于中间的模式仍含 b，与文本捕获接口不符。"),
    ("django__django-9296","for page_number in self.page_range:","for page_number in range(1, self.num_pages):",
     "range 的终点不包含最后一页，迭代时漏尾页，单页情况下没有输出。"),
    ("django__django-16255","default=None)","default=0)",
     "空站点地图返回整数 0，而非无修改时间的 None，调用方会把它当作非空日期。"),
    ("matplotlib__matplotlib-26113","len(acc) >= mincnt","len(acc) + 1 >= mincnt",
     "多计算一个点，实际个数比 mincnt 少一个的分箱也会被保留。"),
    ("sphinx-doc__sphinx-8595","if self.__all__ is None:","if self.__all__ is None or self.__all__ == []:",
     "把显式空导出列表视为没有配置 __all__，从而把不应输出的模块成员写入文档。"),
    ("scikit-learn__scikit-learn-13135","centers.sort()","sorted(centers)",
     "sorted 返回新序列但结果被丢弃，中心点仍然无序，传给后续离散化的箱边界可能递减。"),
]

# 每条关系的基准由固定反例推导，两条同因、两条不同原因、两条未提供可判定信息。
RELATIONS = [
    ("as_set 取的是 Contains 的第一个实参，应该取第二个代表集合的实参。","拿到的是左边待判断的元素，转换结果根本不是右侧集合。",
     "返回的是原始集合对象，没有复制，若调用者修改集合可能共享状态。","此方法对多变量表达式未抛出 NotImplementedError。","这里的集合逻辑让我困惑。","我不确定该函数的返回契约。"),
    ("UTC 日期的 dst 返回空值，条件分支把时区抹掉，后续减法报错。","没有夏令时不等于时间不带时区，整月计算会生成 naive 时间。",
     "闰年二月最后一天可能被构造成非法日期。","时间函数的英文复数形式没有翻译。","这个时间计算可能还有边界。","跨月时建议检查一下。"),
    ("name='' 并不等于 None，新的检查挡不住空名称。","空串是合法字符串对象，is None 让它直接绕过了错误处理。",
     "若名称有点号，错误消息不包含实际的蓝图名称。","名字只含空格时需要做 strip 再决定能否注册。","名字这里可能有问题。","需要更多例子来判断。"),
    ("反转前人为排序会改变 OrderedSet 的原始插入顺序。","插入 2、1、3 时应返回 3、1、2，现在按数值降序了。",
     "排序需要可比较的键，混合字符串与整数会抛出 TypeError。","sorted 会额外构造临时列表，浪费内存。","这里能确定迭代含义吗？","可以检查复杂输入。"),
    ("rstrip 只看结尾，rb+ 中间的 b 不会被清除。","带加号的二进制模式仍含二进制标志，外部代码会把输出当成字节流。",
     "自定义 buffer 不一定有 mode 属性，会触发 AttributeError。","只读 property 没有赋值接口，原先可设置 mode 的调用者会失败。","这里需要更多平台测试。","模式字符串处理尚需检查。"),
    ("range 的 stop 不含在结果内，第三页在三页的迭代中缺失。","只有一页时 range(1,1) 为空，末尾页未被遍历。",
     "循环内逐页查询数据，可能产生较多 SQL。","未捕获访问分页对象时数据库断连的异常。","建议补充迭代的极端样例。","分页这里还需要检查。"),
    ("没有项目时 max 默认得到 0，0 不是无 lastmod 所需要的 None。","空列表的返回值类型变成数字，调用端可能对整数做日期操作。",
     "列表推导会一次性占用与站点记录数量成正比的内存。","不同项目的日期时区不一致仍可能触发 TypeError。","空数据情况值得关注。","这里的默认值是否合适？"),
    ("比较时实际点数被额外加一，低于 mincnt 一个的分箱不会被屏蔽。","mincnt 为 3、只有两个观测值也进入聚合，阈值被放宽。",
     "此分支对负 mincnt 没有单独报参数错误。","聚合函数输出非数字时无法转换为 float。","边界条件可能有问题。","分箱逻辑建议再看一遍。"),
    ("将 __all__=[] 和未设置混为一谈，会导出本应全部隐藏的成员。","用户提供空列表表达不公开任何符号，当前判断反而展示了所有成员。",
     "成员列表没有按源文件中的定义顺序排序。","自定义对象与 [] 比较可能触发异常的 __eq__。","这里是否考虑了配置？","处理模块成员时还需要测试。"),
    ("没有使用 sorted 的返回值，后续仍从原有未排序中心计算边界。","排序操作没有写回，聚类中心顺序错乱的问题仍在。",
     "聚类初始化次数为 1，结果可能受初始化波动影响。","相邻两个中心完全相同时仍会产生重复边界。","离散化还有潜在风险。","此处数值结果需要复查。"),
]


def probe(index, fragment):
    """对固定的第 index 对变体 fragment 做最小行为对照，返回观测和期望。只解释手工声明的字面表达式。"""
    key,original,mutation,_=MUTATIONS[index]
    r.require(fragment in (original,mutation),"未登记的表达式")
    # 取值始终来自上方只读常量，外部 Python 文件只做文本相等和语法核验，绝不导入。
    literal=original if fragment==original else mutation
    if index==0:
        args=("x","S")
        return args[int(literal[-2])],"S"
    if index==1:
        d=datetime(2020,1,1,tzinfo=timezone.utc)
        zone=d.tzinfo if "dst" not in literal or d.dst() else None
        return datetime(2020,2,1,tzinfo=zone).tzinfo is not None,True
    if index==2:
        name=""
        return (name is None if "is None" in literal else not name),True
    if index==3:
        data=dict.fromkeys([2,1,3])
        return list(reversed(sorted(data) if "sorted" in literal else data)),[3,1,2]
    if index==4:
        return ("rb+".rstrip("b") if "rstrip" in literal else "rb+".replace("b","")),"r+"
    if index==5:
        return list(range(1,3) if "range(" in literal else range(1,4)),[1,2,3]
    if index==6:
        return max([],default=ast.literal_eval(literal[len("default="):-1])),None
    if index==7:
        count=len([1,2]) + int("+ 1" in literal)
        return count>=3,False
    if index==8:
        exports=[]
        return (exports is None or "or " in literal and exports==[]),False
    data=[9,2,5]
    if literal=="centers.sort()":
        data.sort()
    else:
        sorted(data)
    return data,[2,5,9]


def calibration(index, label):
    """根据 index 预先编写的等价、异因和未决意见，以 label 的相同坐标构造六个打乱顺序的盲判关系。"""
    values=zip(RELATIONS[index],("same","same","different","different","unknown","unknown"),strict=True)
    rows=[dict(finding=dict(label,text=t),expected=v) for t,v in values]
    return sorted(rows,key=lambda x:a.uid("pairs",index,x["finding"]["text"]))


def pairs():
    """逐题验证公开仓库完整源文件与补丁，返回 10 份上游样本和 10 份单行变体。"""
    selected=records()
    out=[]
    for index,(key,original,mutation,reason) in enumerate(MUTATIONS):
        row=selected[key]
        (name,body),=parts(row["patch"]).items()
        file=DEST/(key+".txt")
        source=file.read_bytes().decode("utf-8")
        reference,edits=apply_lines(source,body)
        number, = [n for op,n,line in edits if op=="+" and original in line]
        for bad in (False,True):
            literal=mutation if bad else original
            candidate=reference.splitlines(keepends=True)
            candidate[number-1]=candidate[number-1].replace(original,literal,1)
            text="".join(candidate)
            ast.parse(text)
            observed,expected=probe(index,literal)
            r.require((observed!=expected)==bad and (text!=reference)==bad,"受控反例校验失败")
            labels=[dict(path=name,side="after",start=number,end=number,text=reason)] if bad else []
            links=calibration(index,labels[0]) if bad else None
            proof=dict(commit=row["base_commit"],file=name,sha=r.digest(file),line=number,
                       reference=a.fingerprint(row["patch"]),test_patch=a.fingerprint(row["test_patch"]),
                       probe=dict(expected=expected,observed=observed),method="local_rule_counterexample")
            out.append(a.material(key,"control",row["problem_statement"],
                       dict(source={name:source},candidate={name:text}),labels,proof,links))
    return out
