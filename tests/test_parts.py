"""A part imports the core, never another part, and the core imports no part."""

import ast
import unittest
from pathlib import Path

import site_hosting

CORE = {"__init__", "ask", "files", "login", "remote", "server", "session", "sites", "ssh"}
PARTS = {
    "edge": {"edge_deploy", "edge_diff", "edge_interview", "edge_records", "edge_render", "edge_upload"},
    "web": {"agents", "apache", "checks", "operations", "web_server"},
}
ALL = {"__main__", "cli"}  # know every part


def imported(path):
    for node in ast.walk(ast.parse(path.read_text("utf-8"))):
        if isinstance(node, ast.ImportFrom):
            module = (node.module or "").removeprefix("site_hosting").strip(".")
            if node.level or (node.module or "").startswith("site_hosting"):
                yield from [module.split(".")[0]] if module else [name.name for name in node.names]
        elif isinstance(node, ast.Import):
            for name in node.names:
                if name.name.startswith("site_hosting"):
                    yield name.name.partition(".")[2]


class Parts(unittest.TestCase):
    def test_imports(self):
        modules = {path.stem: path for path in Path(site_hosting.__file__).parent.glob("*.py")}
        self.assertEqual(
            set(modules), CORE.union(ALL, *PARTS.values()), "put a new module into a part or the core"
        )
        for part, names in {"core": CORE, **PARTS}.items():
            for name in names:
                wrong = set(imported(modules[name])) & set(modules) - CORE - names
                self.assertFalse(wrong, f"{name} belongs to {part} and imports {wrong}")
