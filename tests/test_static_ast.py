#!/usr/bin/env python3
"""Static AST undefined-name check across all Python files in scripts/."""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
import ast
import builtins
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILTIN_NAMES = set(dir(builtins)) | {
    "__file__",
    "__name__",
    "__doc__",
    "__package__",
    "__spec__",
    "__annotations__",
}


class UndefinedNameFinder(ast.NodeVisitor):
    """Lightweight scope-aware undefined variable detector (catches NameErrors statically)."""

    def __init__(self) -> None:
        self.scopes: list[set[str]] = [set(BUILTIN_NAMES)]
        self.undefined: list[tuple[int, str]] = []

    def _collect_targets(self, node: ast.AST, target_set: set[str]) -> None:
        if isinstance(node, ast.Name):
            target_set.add(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for elem in node.elts:
                self._collect_targets(elem, target_set)
        elif isinstance(node, ast.Starred):
            self._collect_targets(node.value, target_set)

    def _prescan(self, stmts: list[ast.stmt]) -> set[str]:
        names: set[str] = set()
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(stmt.name)
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    names.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(stmt, ast.ImportFrom):
                for alias in stmt.names:
                    if alias.name != "*":
                        names.add(alias.asname or alias.name)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    self._collect_targets(target, names)
            elif isinstance(stmt, ast.AnnAssign) and stmt.target:
                self._collect_targets(stmt.target, names)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                self._collect_targets(stmt.target, names)
                names |= self._prescan(stmt.body) | self._prescan(stmt.orelse)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    if item.optional_vars:
                        self._collect_targets(item.optional_vars, names)
                names |= self._prescan(stmt.body)
            elif isinstance(stmt, ast.If):
                names |= self._prescan(stmt.body) | self._prescan(stmt.orelse)
            elif isinstance(stmt, ast.Try):
                names |= self._prescan(stmt.body) | self._prescan(stmt.orelse) | self._prescan(stmt.finalbody)
                for handler in stmt.handlers:
                    if handler.name:
                        names.add(handler.name)
                    names |= self._prescan(handler.body)
            elif isinstance(stmt, ast.While):
                names |= self._prescan(stmt.body) | self._prescan(stmt.orelse)
            elif isinstance(stmt, (ast.Global, ast.Nonlocal)):
                names.update(stmt.names)
        return names

    def visit_Module(self, node: ast.Module) -> None:
        self.scopes[-1] |= self._prescan(node.body)
        self.generic_visit(node)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for default in node.args.defaults + [x for x in node.args.kw_defaults if x is not None]:
            self.visit(default)
        local: set[str] = set()
        for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
            local.add(arg.arg)
        if node.args.vararg:
            local.add(node.args.vararg.arg)
        if node.args.kwarg:
            local.add(node.args.kwarg.arg)
        local |= self._prescan(node.body)
        self.scopes.append(local)
        for stmt in node.body:
            self.visit(stmt)
        self.scopes.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for base in node.bases:
            self.visit(base)
        for dec in node.decorator_list:
            self.visit(dec)
        local = self._prescan(node.body)
        self.scopes.append(local)
        for stmt in node.body:
            self.visit(stmt)
        self.scopes.pop()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        local = {a.arg for a in node.args.args + node.args.posonlyargs + node.args.kwonlyargs}
        if node.args.vararg:
            local.add(node.args.vararg.arg)
        if node.args.kwarg:
            local.add(node.args.kwarg.arg)
        self.scopes.append(local)
        self.visit(node.body)
        self.scopes.pop()

    def _visit_comp(self, node: ast.AST, elts: list[ast.AST]) -> None:
        local: set[str] = set()
        for gen in getattr(node, "generators", []):
            self._collect_targets(gen.target, local)
        self.scopes.append(local)
        for gen in getattr(node, "generators", []):
            self.visit(gen.iter)
            for cond in gen.ifs:
                self.visit(cond)
        for elem in elts:
            self.visit(elem)
        self.scopes.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comp(node, [node.elt])

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comp(node, [node.elt])

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comp(node, [node.elt])

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comp(node, [node.key, node.value])

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.scopes[-1].add(node.target.id)
        self.visit(node.value)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            if not any(node.id in scope for scope in self.scopes):
                self.undefined.append((node.lineno, node.id))


def run_tests() -> None:
    failures: list[str] = []
    scanned = 0
    for path in sorted((ROOT / "scripts").rglob("*.py")):
        scanned += 1
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        finder = UndefinedNameFinder()
        finder.visit(tree)
        if finder.undefined:
            rel = path.relative_to(ROOT)
            failures.append(f"{rel}: {finder.undefined}")
    if failures:
        print("[FAIL] STATIC_AST undefined names detected:")
        for item in failures:
            print(f"  - {item}")
        sys.exit(1)

    import re as _re

    deploy_sh = (ROOT / "scripts" / "deploy_workspace.sh").read_text(encoding="utf-8")
    listed = set(_re.findall(r"\b([A-Za-z0-9_]+\.(?:py|sh|js|html|jsonl))\b", deploy_sh))
    top_py = {p.name for p in (ROOT / "scripts").glob("*.py")}
    missing_from_deploy = sorted(top_py - listed)
    if missing_from_deploy:
        print(f"[FAIL] STATIC_AST scripts missing from deploy_workspace.sh: {missing_from_deploy}")
        sys.exit(1)

    print(f"[PASS] STATIC_AST 扫描 {scanned} 个脚本，0 个未定义变量 / 潜在 NameError（部署清单完整）")


if __name__ == "__main__":
    run_tests()
