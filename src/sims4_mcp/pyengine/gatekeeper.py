"""Python 3.7.0 AST gatekeeper for The Sims 4's embedded CPython.

The game ships CPython **3.7.0** (64-bit).  Anything parsed by a newer
``ast`` module that uses post-3.7 syntax must be rejected or rewritten.
Blocked constructs:

- walrus operator ``:=`` (3.8)
- positional-only parameters ``def f(a, /)`` (3.8)
- ``match``/``case`` soft keywords (3.10)
- ``f"...{x=}"`` self-documenting f-strings (3.8)
- ``dict | dict`` / ``dict |= dict`` merge operator (3.9)
- PEP 585 builtin generic subscripts evaluated at runtime
  (``list[int]``, ``dict[str, int]`` outside ``from __future__ import
  annotations``) (3.9)
- ``X | Y`` type unions in evaluated annotations (3.10)
"""

from __future__ import annotations

import ast
import io
import tokenize
from dataclasses import dataclass, field


@dataclass
class CompatIssue:
    line: int
    col: int
    construct: str
    message: str
    min_python: str


@dataclass
class GateResult:
    compatible: bool
    issues: list[CompatIssue] = field(default_factory=list)
    rewritten_source: str | None = None

    def as_dict(self) -> dict:
        return {
            "compatible": self.compatible,
            "issues": [{"line": i.line, "col": i.col,
                        "construct": i.construct, "message": i.message,
                        "requires_python": i.min_python}
                       for i in self.issues],
        }


class _GateVisitor(ast.NodeVisitor):
    def __init__(self, has_future_annotations: bool):
        self.issues: list[CompatIssue] = []
        self._future_annotations = has_future_annotations

    def _add(self, node, construct, message, min_python="3.8"):
        self.issues.append(CompatIssue(
            line=getattr(node, "lineno", 0),
            col=getattr(node, "col_offset", 0),
            construct=construct, message=message, min_python=min_python))

    # 3.8 walrus
    def visit_NamedExpr(self, node):
        self._add(node, "walrus :=",
                  "Assignment expressions require Python 3.8")

    # 3.8 positional-only params
    def visit_arguments(self, node):
        if getattr(node, "posonlyargs", None):
            pos = node.posonlyargs[0]
            self._add(pos, "positional-only /",
                      "Positional-only parameters require Python 3.8")
        self.generic_visit(node)

    # 3.10 match
    def visit_Match(self, node):
        self._add(node, "match/case",
                  "Structural pattern matching requires Python 3.10",
                  min_python="3.10")

    # 3.9 dict merge
    def visit_BinOp(self, node):
        if isinstance(node.op, ast.BitOr):
            if _is_dict_like(node.left) or _is_dict_like(node.right):
                self._add(node, "dict | dict",
                          "Dict merge operator requires Python 3.9",
                          min_python="3.9")
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        if isinstance(node.op, ast.BitOr) and _is_dict_like(node.target):
            self._add(node, "dict |= ...",
                      "Dict union operator requires Python 3.9",
                      min_python="3.9")
        self.generic_visit(node)

    # annotations: PEP585 subscripts & X | Y unions
    def _check_annotation(self, ann):
        if ann is None:
            return
        for node in ast.walk(ann):
            # visit_Subscript() flags generics unless tagged + future import
            if isinstance(node, ast.Subscript):
                node._annotation_context = True  # type: ignore[attr-defined]
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
                if not self._future_annotations and _is_type_union(node):
                    self._add(node, "X | Y annotation",
                              "PEP 604 union annotations require Python "
                              "3.10 (or 'from __future__ import "
                              "annotations')", min_python="3.10")

    def visit_Subscript(self, node):
        # PEP 585 builtin generics evaluated at runtime anywhere
        if (isinstance(node.value, ast.Name)
                and node.value.id in _BUILTIN_GENERICS):
            context = getattr(node, "_annotation_context", False)
            if not (context and self._future_annotations):
                where = " annotation" if context else ""
                self._add(node, f"{node.value.id}[...]{where}".strip(),
                          "Builtin generic subscripts are evaluated at "
                          "runtime and require Python 3.9 (or "
                          "'from __future__ import annotations')",
                          min_python="3.9")
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        all_args = list(node.args.args) + list(node.args.kwonlyargs) + list(getattr(node.args, "posonlyargs", ()))
        if node.args.vararg is not None:
            all_args.append(node.args.vararg)
        if node.args.kwarg is not None:
            all_args.append(node.args.kwarg)
        for a in all_args:
            self._check_annotation(a.annotation)
        if getattr(node, "type_params", None):
            self._add(node, "type params (PEP 695)",
                      "Type parameter syntax requires Python 3.12",
                      min_python="3.12")
        self._check_annotation(node.returns)
        self._check_fstring_defaults(node)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        if getattr(node, "type_params", None):
            self._add(node, "type params (PEP 695)",
                      "Type parameter syntax requires Python 3.12",
                      min_python="3.12")
        self.generic_visit(node)

    def visit_TryStar(self, node):
        self._add(node, "except*",
                  "Exception groups (except*) require Python 3.11",
                  min_python="3.11")
        self.generic_visit(node)

    def visit_TypeAlias(self, node):
        self._add(node, "type alias statement",
                  "PEP 695 type alias statements require Python 3.12",
                  min_python="3.12")
        self.generic_visit(node)

    def visit_Try(self, node):
        def _walk_finally(stmts):
            for st in stmts:
                if isinstance(st, ast.Continue):
                    self._add(st, "continue in finally",
                              "'continue' inside a finally block requires Python 3.8",
                              min_python="3.8")
                elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.For, ast.AsyncFor, ast.While)):
                    continue
                else:
                    for child in ast.iter_child_nodes(st):
                        if isinstance(child, ast.stmt):
                            _walk_finally([child])
        _walk_finally(node.finalbody)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        self._check_annotation(node.annotation)
        self.generic_visit(node)

    def _check_fstring_defaults(self, node):
        for d in node.args.defaults + node.args.kw_defaults:
            if isinstance(d, ast.JoinedStr):
                for part in ast.walk(d):
                    if isinstance(part, ast.FormattedValue) and part.format_spec is None \
                       and getattr(part, "conversion", -1) == -1:
                        # '=' self-documenting specifier lives in the source;
                        # detect via f-string raw text below instead
                        pass

    def visit_JoinedStr(self, node):
        # f"{x=}" self-documenting specifier (3.8): detect by looking for
        # a FormattedValue whose expression source ends with '=' in the
        # original line — approximated by checking the AST dump for the
        # literal marker lxml doesn't keep.  We instead scan raw source in
        # check_source().
        self.generic_visit(node)

    def visit_Import(self, node):
        for alias in node.names:
            top = alias.name.split(".")[0]
            if top in _STDLIB_POST_37:
                min_py = _STDLIB_POST_37[top]
                self._add(node, f"import {top}",
                          f"Module {top!r} requires Python {min_py}",
                          min_python=min_py)
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        mod = (node.module or "").split(".")[0]
        if mod in _STDLIB_POST_37:
            min_py = _STDLIB_POST_37[mod]
            self._add(node, f"from {mod} import ...",
                      f"Module {mod!r} requires Python {min_py}",
                      min_python=min_py)
        elif node.module == "typing":
            for alias in node.names:
                if alias.name in _TYPING_POST_37:
                    min_py = _TYPING_POST_37[alias.name]
                    self._add(node, f"typing.{alias.name}",
                              f"typing.{alias.name} requires Python {min_py}",
                              min_python=min_py)
        elif node.module == "functools":
            for alias in node.names:
                if alias.name in ("cached_property", "singledispatchmethod"):
                    self._add(node, f"functools.{alias.name}",
                              f"functools.{alias.name} requires Python 3.8",
                              min_python="3.8")
        self.generic_visit(node)

    def visit_Attribute(self, node):
        if node.attr in ("removeprefix", "removesuffix"):
            self._add(node, f"str.{node.attr}",
                      f"str.{node.attr} requires Python 3.9",
                      min_python="3.9")
        elif (node.attr == "to_thread"
              and isinstance(node.value, ast.Name)
              and node.value.id == "asyncio"):
            self._add(node, "asyncio.to_thread",
                      "asyncio.to_thread requires Python 3.9",
                      min_python="3.9")
        elif (node.attr in _TYPING_POST_37
              and isinstance(node.value, ast.Name)
              and node.value.id == "typing"):
            min_py = _TYPING_POST_37[node.attr]
            self._add(node, f"typing.{node.attr}",
                      f"typing.{node.attr} requires Python {min_py}",
                      min_python=min_py)
        elif (node.attr in ("cached_property", "singledispatchmethod")
              and isinstance(node.value, ast.Name)
              and node.value.id == "functools"):
            self._add(node, f"functools.{node.attr}",
                      f"functools.{node.attr} requires Python 3.8",
                      min_python="3.8")
        self.generic_visit(node)


_STDLIB_POST_37 = {
    "zoneinfo": "3.9",
    "graphlib": "3.9",
    "tomllib": "3.11",
}

_TYPING_POST_37 = {
    "Literal": "3.8",
    "TypedDict": "3.8",
    "Final": "3.8",
    "Protocol": "3.8",
    "Annotated": "3.9",
    "ParamSpec": "3.10",
    "TypeAlias": "3.10",
    "Self": "3.11",
}


_BUILTIN_GENERICS = {
    "list", "dict", "set", "frozenset", "tuple", "type",
    "deque", "defaultdict", "Counter", "OrderedDict",
}


def _is_dict_like(node: ast.expr | ast.stmt) -> bool:
    if isinstance(node, ast.Dict):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return node.func.id in ("dict", "OrderedDict", "defaultdict")
    return False


def _is_type_union(node: ast.BinOp) -> bool:
    def side(n) -> bool:
        return (isinstance(n, (ast.Name, ast.Attribute))
                or (isinstance(n, ast.Constant) and n.value is None)
                or (isinstance(n, ast.Subscript)
                    and isinstance(n.value, (ast.Name, ast.Attribute)))
                or (isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr)))
    return side(node.left) and side(node.right)


def _find_fstring_equals_in_source(source: str) -> list[tuple[int, int]]:
    """Find ``(line, col)`` of all ``f"{x=}"`` self-documenting f-string specs."""
    hits: list[tuple[int, int]] = []
    if hasattr(tokenize, "FSTRING_START"):
        # Python 3.12+ emits structured f-string tokens (handles fr/rf, spaces, multiline, format specs)
        stack: list[list[int]] = []  # per active f-string: [brace_depth, paren_depth]
        try:
            for tok in tokenize.generate_tokens(io.StringIO(source).readline):
                ttype = tok.type
                if ttype == tokenize.FSTRING_START:
                    stack.append([0, 0])
                elif ttype == tokenize.FSTRING_END:
                    if stack:
                        stack.pop()
                elif stack and ttype == tokenize.OP:
                    state = stack[-1]
                    val = tok.string
                    if val == "{":
                        state[0] += 1
                    elif val == "}":
                        if state[0] > 0:
                            state[0] -= 1
                    elif val in ("(", "["):
                        state[1] += 1
                    elif val in (")", "]"):
                        if state[1] > 0:
                            state[1] -= 1
                    elif val == "=" and state[0] == 1 and state[1] == 0:
                        hits.append((tok.start[0], tok.start[1]))
        except tokenize.TokenError:
            pass
        return hits

    for i, line in enumerate(source.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        col = _find_fstring_equals(line)
        if col is not None:
            hits.append((i, col))
    return hits


def _find_fstring_equals(line: str) -> int | None:
    """Return the column of an ``f"{x=}"`` self-documenting field, if any."""
    i = 0
    n = len(line)
    while i < n:
        if line[i] in "fF" and i + 1 < n and (
            line[i + 1] in "\"'"
            or (line[i + 1] in "rR" and i + 2 < n and line[i + 2] in "\"'")
        ):
            q_idx = i + 1 if line[i + 1] in "\"'" else i + 2
            quote = line[q_idx]
            triple = line[q_idx + 1:q_idx + 3] == quote * 2
            start = q_idx + 3 if triple else q_idx + 1
            j = start
            depth = 0
            in_fmt = False
            while j < n:
                ch = line[j]
                if depth == 0 and ch == quote:
                    if not triple or line[j:j + 3] == quote * 3:
                        break
                if ch == "{":
                    if j + 1 < n and line[j + 1] == "{":
                        j += 2
                        continue
                    depth += 1
                    in_fmt = False
                elif ch == "}":
                    depth = max(0, depth - 1)
                    if depth == 0:
                        in_fmt = False
                elif depth == 1 and ch == ":" and not in_fmt:
                    in_fmt = True
                elif ch == "=" and depth == 1 and not in_fmt and j + 1 < n and line[j + 1] in "}>!: \t":
                    return i
                j += 1
            i = j + 1
        else:
            i += 1
    return None


def check_source(source: str, filename: str = "<string>") -> GateResult:
    """Parse ``source`` and report 3.7.0 incompatibilities."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as e:
        return GateResult(compatible=False, issues=[CompatIssue(
            line=e.lineno or 0, col=e.offset or 0,
            construct="SyntaxError", message=str(e.msg),
            min_python="unknown")])

    has_future = any(
        isinstance(n, ast.ImportFrom) and n.module == "__future__"
        and any(a.name == "annotations" for a in n.names)
        for n in ast.walk(tree))

    v = _GateVisitor(has_future_annotations=has_future)
    v.visit(tree)

    # raw-source scan for f-string '=' specifier
    for line_no, col in _find_fstring_equals_in_source(source):
        v.issues.append(CompatIssue(
            line=line_no, col=col, construct="f'{x=}'",
            message="Self-documenting f-strings require Python 3.8",
            min_python="3.8"))

    return GateResult(compatible=not v.issues, issues=v.issues)


def check_file(path: str) -> GateResult:
    with open(path, "r", encoding="utf-8") as fh:
        return check_source(fh.read(), filename=path)
