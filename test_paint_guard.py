"""qcol / apply_theme_palette / thumbnail paint guard tests.

theme.py / ui_widgets.py are PySide6 modules; importing them needs Qt.
Extract the relevant functions by AST and run them against fakes instead.
"""

import ast
import unittest
from pathlib import Path


def load_functions():
    src = Path(__file__).with_name("theme.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    widget_src = Path(__file__).with_name("ui_widgets.py").read_text(
        encoding="utf-8")
    widget_tree = ast.parse(widget_src)
    wanted = {"qcol", "apply_theme_palette"}
    nodes = [n for n in tree.body
             if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert {n.name for n in nodes} == wanted

    class FakeColor:
        def __init__(self, value):
            self.value = value
            self.alpha = None

        def isValid(self):
            return isinstance(self.value, str) and self.value.startswith("#")

        def setAlpha(self, alpha):
            self.alpha = alpha

    namespace = {
        "QColor": FakeColor,
        "COL": {"line": "#123456"},
        "THEMES": {
            "a": {"colors": {"line": "#111111"}},
            "b": {"colors": {"line": "#222222", "bone": "#333333"}},
        },
        "DEFAULT_THEME": "a",
        "_ACTIVE_THEME": ["a"],
    }
    code = compile(ast.Module(body=nodes, type_ignores=[]), "theme.py", "exec")
    exec(code, namespace)
    return namespace, widget_tree


class QcolTest(unittest.TestCase):
    def test_known_color(self):
        ns, _ = load_functions()
        self.assertEqual(ns["qcol"]("line").value, "#123456")

    def test_missing_color_falls_back(self):
        ns, _ = load_functions()
        self.assertEqual(ns["qcol"]("nope").value, "#888888")

    def test_bool_name_falls_back(self):
        # The crash log showed KeyError: True from inside paintEvent.
        ns, _ = load_functions()
        self.assertEqual(ns["qcol"](True).value, "#888888")

    def test_alpha_applies_to_fallback(self):
        ns, _ = load_functions()
        self.assertEqual(ns["qcol"]("nope", 42).alpha, 42)


class ThemePaletteTest(unittest.TestCase):
    def test_swap_replaces_dict_atomically(self):
        ns, _ = load_functions()
        before = ns["COL"]
        key = ns["apply_theme_palette"]("b")
        self.assertEqual(key, "b")
        self.assertIsNot(ns["COL"], before)
        # The old dict is untouched, so a paint already holding it
        # never sees an empty or partial palette.
        self.assertEqual(before, {"line": "#123456"})
        self.assertEqual(ns["COL"]["bone"], "#333333")

    def test_unknown_theme_uses_default(self):
        ns, _ = load_functions()
        self.assertEqual(ns["apply_theme_palette"]("zzz"), "a")


class PaintGuardStructureTest(unittest.TestCase):
    def test_thumbnail_paint_ends_painter_in_finally(self):
        _, tree = load_functions()
        found = False
        for cls in ast.walk(tree):
            if not isinstance(cls, ast.ClassDef):
                continue
            methods = {n.name: n for n in cls.body
                       if isinstance(n, ast.FunctionDef)}
            if "_paint_card" not in methods or "paintEvent" not in methods:
                continue
            paint = methods["paintEvent"]
            for node in ast.walk(paint):
                if isinstance(node, ast.Try) and node.finalbody:
                    calls = [n for n in ast.walk(node)
                             if isinstance(n, ast.Call)
                             and isinstance(n.func, ast.Attribute)
                             and n.func.attr == "end"]
                    self.assertTrue(calls)
                    found = True
        self.assertTrue(found)


if __name__ == "__main__":
    unittest.main()
