#!/usr/bin/env python3
"""抽出モジュールに未定義名・存在しない参照が残っていないことをASTで確認する。

PySide6が無い環境でも実行できるよう、importはせず構文木だけを見る。
対象は手書きリストではなく、リポジトリ直下の全モジュール（test_*を除く）。
新しいモジュールを切り出しても、検査対象から漏れない。

見るのは3種類:
1. 未定義名（import漏れ。win_reverify.py の theme 漏れはこれ）
2. `from ローカルモジュール import 名前` で、名前が相手に無いもの
3. `ローカルモジュール.属性` で、属性が相手に無いもの
"""

from __future__ import annotations

import ast
import builtins
import symtable
import unittest
from pathlib import Path


def module_paths(root: Path) -> list[Path]:
    return sorted(
        p for p in root.glob("*.py") if not p.name.startswith("test_")
    )


def top_level_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(x.id for x in ast.walk(target)
                             if isinstance(x, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target,
                                                             ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Import):
            names.update(alias.asname or alias.name.split(".")[0]
                         for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name
                         for alias in node.names)
    return names


def undefined_names(source: str, filename: str) -> list[str]:
    """スコープを正しく見て、どこにも束縛されていない名前を返す。

    単純なAST走査だと、別関数でローカル変数として使われた同名
    （例: `for key, theme in entries` の theme）まで束縛済みに
    見えてしまい、import漏れを見逃す。symtableなら関数ごとの
    global参照として区別できる。
    """
    table = symtable.symtable(source, filename, "exec")
    module_bound = {
        symbol.get_name()
        for symbol in table.get_symbols()
        if symbol.is_assigned() or symbol.is_imported()
        or symbol.is_namespace()
    }
    allowed = module_bound | set(dir(builtins)) | {"__file__", "__name__"}
    found: set[str] = set()

    def walk(scope: symtable.SymbolTable, is_module: bool) -> None:
        for symbol in scope.get_symbols():
            if not symbol.is_referenced():
                continue
            if is_module or symbol.is_global():
                if symbol.get_name() not in allowed:
                    found.add(symbol.get_name())
        for child in scope.get_children():
            walk(child, False)

    walk(table, True)
    return sorted(found)


def problems_in(root: Path) -> dict[str, list[str]]:
    paths = module_paths(root)
    trees = {p.stem: ast.parse(p.read_text(encoding="utf-8"))
             for p in paths}
    defined = {name: top_level_names(tree) for name, tree in trees.items()}
    problems: dict[str, list[str]] = {}

    for path in paths:
        tree = trees[path.stem]
        source = path.read_text(encoding="utf-8")
        found = [f"未定義名: {name}"
                 for name in undefined_names(source, path.name)]

        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in trees:
                        aliases[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom) and node.module in trees:
                for alias in node.names:
                    if alias.name != "*" and \
                            alias.name not in defined[node.module]:
                        found.append(
                            f"{node.lineno}行目: from {node.module} import "
                            f"{alias.name} は {node.module}.py に無い")

        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) \
                    and isinstance(node.value, ast.Name) \
                    and node.value.id in aliases \
                    and not node.attr.startswith("__"):
                target = aliases[node.value.id]
                if node.attr not in defined[target]:
                    found.append(
                        f"{node.lineno}行目: {node.value.id}.{node.attr} は "
                        f"{target}.py に無い")

        if found:
            problems[path.name] = sorted(set(found))
    return problems


class ModuleImportsTest(unittest.TestCase):
    def test_no_undefined_or_missing_references(self):
        root = Path(__file__).parent
        self.assertEqual(problems_in(root), {})


if __name__ == "__main__":
    unittest.main()
