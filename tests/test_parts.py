"""A part imports the core, never another part, and the core imports no part."""

import argparse
import ast
import contextlib
import unittest
from pathlib import Path
from unittest.mock import patch

import site_hosting
from site_hosting import cli
from site_hosting.edge_deploy import check_backend
from site_hosting.sites import parse

SERVERS = """servers:
  router: {host: router.test, parts: [edge]}
  web1: {host: web1.test, ssh: admin, parts: [web]}
  both: {host: both.test, parts: [edge, web]}
domains:
  - {name: a.test, edge: router, web: web1, www: false, site: {name: A, repo: a/a}}
  - {name: b.test, edge: both, web: both, www: false}
"""

CORE = {"__init__", "ask", "files", "login", "remote", "server", "session", "sites", "ssh"}
PARTS = {
    "edge": {
        "edge_deploy",
        "edge_diff",
        "edge_interview",
        "edge_needs",
        "edge_records",
        "edge_render",
        "edge_upload",
    },
    "mail": {"mail_certs", "mail_check", "mail_config", "mail_hub", "mail_relay", "mail_sender"},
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

    def test_backend(self):
        inv = parse(SERVERS)
        check_backend(inv.narrow("edge", "both"), {})
        router = inv.narrow("edge", "router")
        check_backend(router, {"apache": {"url": "http://192.0.2.10:880"}})
        for config in ({}, {"apache": {"url": "http://127.0.0.1:880"}}):
            with self.assertRaisesRegex(
                SystemExit, "a.test's website isn't on router but on web1: set apache.url"
            ):
                check_backend(router, config)
        mixed = parse(SERVERS.replace("edge: both", "edge: router")).narrow("edge", "router")
        with self.assertRaisesRegex(SystemExit, "several servers"):
            check_backend(mixed, {"apache": {"url": "http://192.0.2.10:880"}})

    def test_needs(self):
        needs = cli.needs(parse(SERVERS))
        ports = {name: [(p["part"], p["port"]) for p in s["ports"]] for name, s in needs["servers"].items()}
        edge = [("edge", 80), ("edge", 443)]
        self.assertEqual(ports, {"router": edge, "web1": [("web", 22)], "both": edge})
        self.assertEqual(
            [(r["name"], r["server"]) for r in needs["dns"]], [("a.test", "router"), ("b.test", "both")]
        )

    def test_install(self):
        with (
            patch.object(cli, "session") as session,
            patch.object(cli, "server_step", return_value=0) as step,
            patch.object(cli, "load", return_value=parse(SERVERS)) as load,
        ):

            @contextlib.contextmanager
            def login(target, *_):
                yield target

            session.side_effect = login

            def install(name):
                cli.install(argparse.Namespace(name=name, config="x", server_ref=None, port=None, identity=None))
                return step.call_args.args[0], [s.name for s in step.call_args.args[1]]

            self.assertEqual(install("router"), ("router.test", []))
            self.assertEqual(install("web1"), ("admin", ["web"]))
            for name in (None, "typo"):
                with self.assertRaises(ValueError):
                    install(name)
            load.return_value = parse("server: {host: one.test}\ndomains: [{name: a.test}]")
            self.assertEqual(install(None), ("one.test", ["web"]))
            with self.assertRaises(ValueError):
                install("typo")
