import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from site_hosting.sites import parse

BASE = "server: {host: example.test}\ndomains:\n  - name: example.test\n"


class Sites(unittest.TestCase):
    def test_bad(self):
        for extra in (
            "    foo: no",
            "  - name: www.example.test",
            "  - name: -x.test",
            "    name: x.com",
            "  - name: a.test\n    alias_of: example.test\n  - name: b.test\n    alias_of: a.test",
        ):
            with self.assertRaisesRegex(ValueError, "line [0-9]"):
                parse(BASE + extra)

    def test_parking(self):
        for value in ("../secret", "/x", "sub/x", "x.html", "a b", "false", "[]", "''"):
            with self.assertRaisesRegex(ValueError, "line 1: parking"):
                parse(BASE.replace("example.test}", f"example.test, parking: {value}}}"))
            with self.assertRaisesRegex(ValueError, "line 4: parking"):
                parse(BASE + f"    parking: {value}")
        for extra in ("alias_of: other.test", "site: {name: N, repo: a/b}"):
            with self.assertRaisesRegex(ValueError, "line 4: parking"):
                parse(BASE + "    parking: test\n    " + extra)
        inv = parse(
            BASE.replace("example.test}", "example.test, parking: fallback}")
            + """    parking: soon
  - {name: alias.test, alias_of: example.test, www: false}
  - {name: other.test}
"""
        )
        self.assertEqual(
            inv.parking(),
            {"*": "fallback", "example.test": "soon", "www.example.test": "soon", "alias.test": "soon"},
        )
        self.assertEqual(parse(BASE).parking(), {})

    def test_single(self):
        site = parse(BASE + "    www: false\n    site: {repo: test/site, name: Example}").primary("example.test")
        self.assertEqual(site.names, ["example.test"])
        self.assertEqual(site.canonical, site.name)

    def test_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, extra in (("legacy", []), ("inventory", ["--sites", "-"])):
                subprocess.run(
                    [
                        sys.executable,
                        "edge/deploy.py",
                        "server",
                        "--config",
                        "tests/edge.yaml",
                        "--render-only",
                        Path(tmp) / name,
                        *extra,
                    ],
                    input=BASE.encode(),
                    stdout=subprocess.PIPE,
                    check=True,
                )
            for file in ["docker-compose.yml", "dynamic/routes.yml"]:
                self.assertEqual(
                    (Path(tmp) / "legacy" / file).read_bytes(), (Path(tmp) / "inventory" / file).read_bytes()
                )
