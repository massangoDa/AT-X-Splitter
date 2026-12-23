#!/usr/bin/env python3
"""抽出モジュールに未定義名が残っていないことをASTで確認する。

PySide6が無い環境でも実行できるよう、importはせず構文木だけを見る。
ローカル変数・引数・関数内import・トップレベル定義・import済み名を
束縛済みとして扱い、それ以外のLoadがあれば失敗する。
"""

from __future__ import annotations

import ast
import builtins
import unittest
from pathlib import Path

MODULES = (
    "atx.py",
    "theme.py",
    "thumbnail_service.py",
    "ui_widgets.py",
    "win_common.py",
    "win_ui.py",
    "win_jobs.py",
    "win_boundaries.py",
    "win_reverify.py",
    "win_correction.py",
    "win_split.py",
)


def undefined_names(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bound = set(dir(builtins)) | {"__file__", "__name__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bound.update(alias.asname or alias.name.split(".")[0]
                         for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            bound.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                               ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
    loads = {node.id for node in ast.walk(tree)
             if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    return sorted(loads - bound)


class ModuleImportsTest(unittest.TestCase):
    def test_no_undefined_names_in_extracted_modules(self):
        root = Path(__file__).parent
        problems = {
            name: undefined_names(root / name)
            for name in MODULES
            if undefined_names(root / name)
        }
        self.assertEqual(problems, {})


if __name__ == "__main__":
    unittest.main()
