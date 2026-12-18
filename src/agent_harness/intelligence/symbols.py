"""供固定版本索引与受监督的检索进程共用的纯 Python 解析器。"""

import ast


class Symbols(ast.NodeVisitor):
    """只沿语法树记录可验证的定义、引用、调用和词法作用域。"""

    def __init__(self):
        """为每个文件创建独立的作用域与导入别名表。"""
        self.scope = []  # 由外到内的类名与函数名。
        self.imports = [{}]  # 每层可见的别名，退出作用域即移除。
        self.rows = []  # 静态关系记录，行号从 1 开始。

    def record(self, node, kind, name, uncertain=False):
        """把 node 的位置、kind、name 写入当前作用域，uncertain 表示接收者类型未知。"""
        head, _, tail = name.partition(".")
        target = next((layer[head] for layer in reversed(self.imports) if head in layer), head)
        self.rows.append([node.lineno, kind, name, target + ("." + tail if tail else ""), ".".join(self.scope), uncertain])

    def visit_FunctionDef(self, node):
        """记录 node 定义，在独立作用域中继续扫描函数和嵌套类。"""
        self.record(node, "definition", node.name)
        self.scope.append(node.name)
        self.imports.append({})
        self.generic_visit(node)
        self.imports.pop()
        self.scope.pop()

    visit_ClassDef = visit_FunctionDef  # 类及异步函数同样建立独立词法作用域。
    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ImportFrom(self, node):
        """将 node 的显式 from 导入映射到模块符号，星号导入不猜测归属。"""
        for item in node.names:
            if item.name != "*":
                self.imports[-1][item.asname or item.name] = "." * node.level + (node.module or "") + "." + item.name

    def visit_Import(self, node):
        """登记 node 中模块的显式别名，保留完整模块限定名。"""
        for item in node.names:
            self.imports[-1][item.asname or item.name.split(".")[0]] = item.name if item.asname else item.name.split(".")[0]

    def visit_Call(self, node):
        """记录 node 的调用点；动态表达式只标为候选，不推断运行时派发。"""
        target = node.func
        if isinstance(target, ast.Name):
            self.record(node, "call", target.id, target.id in {"eval", "getattr", "exec"})
        elif isinstance(target, ast.Attribute):
            receiver = target.value.id if isinstance(target.value, ast.Name) else "?"
            self.record(node, "call", receiver + "." + target.attr,
                        not any(receiver in layer for layer in self.imports))
        else:
            self.record(node, "call", "<动态调用>", True)
        self.generic_visit(node)

    def visit_Name(self, node):
        """只记录 node 的读引用，避免将本地赋值当作调用方。"""
        if isinstance(node.ctx, ast.Load):
            self.record(node, "reference", node.id)


def parse_python(text: str) -> dict:
    """解析 text 返回静态记录和完整性标记，非法代码保留文本回退。"""
    visitor = Symbols()
    try:
        visitor.visit(ast.parse(text.removeprefix("\ufeff")))
    except (SyntaxError, RecursionError, ValueError, OverflowError):
        return {"rows": [], "partial": True}
    return {"rows": visitor.rows[:6000], "partial": len(visitor.rows) > 6000}


def matches(mode: str, target: str, row: list, tests: bool) -> bool:
    """按 mode 在静态 row 中匹配 target；tests 表示文件来自测试路径，动态分派仅作候选。"""
    _, kind, name, resolved, caller, _ = row
    if mode == "callees":
        return kind == "call" and caller.split(".")[-1] == target
    if target not in {name.split(".")[-1], resolved.split(".")[-1]}:
        return False
    return (mode in {"impact", "search"} or mode == "definition" and kind == "definition"
            or mode == "references" and kind != "definition" or mode == "callers" and kind == "call"
            or mode == "tests" and tests)
