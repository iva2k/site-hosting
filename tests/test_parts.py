"""A part imports the core, never another part, and the core imports no part."""

import argparse
import ast
import contextlib
import difflib
import io
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

import site_hosting
from site_hosting import cli, edge_deploy, web_server
from site_hosting.edge_deploy import send_to_servers
from site_hosting.edge_interview import interview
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
        "edge_certs",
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

    def test_deploy_ends_access_from_elsewhere(self):
        """edge deploy with an inventory sets Apache up as server install does; without one it leaves the record."""
        for sites, wanted in ((SERVERS, "127.0.0.1"), (None, None)):
            args = ["edge deploy", "both.test", "--no-record", "--server-only"]
            with (
                self.subTest(sites),
                patch("sys.argv", [*args, "--sites", "x"] if sites else args),
                patch.object(edge_deploy, "load", return_value=parse(SERVERS)),
                patch.object(edge_deploy, "session"),
                patch.object(edge_deploy, "server_step", return_value=0),
                patch.object(cli, "web_step") as step,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli.edge(), 0)
                step.assert_called_once_with("127.0.0.1:880", wanted)

    def test_backend(self):
        inv = parse(SERVERS)
        send_to_servers(inv.narrow("edge", "both"), {})
        router = inv.narrow("edge", "router")
        config = {"apache": {"url": "http://192.0.2.10:880"}}
        send_to_servers(router, config)
        self.assertEqual(config["apache"]["servers"], {})
        self.assertNotIn("server", config["apache"]["domains"][0])
        for config in ({}, {"apache": {"url": "http://127.0.0.1:880"}}):
            with self.assertRaisesRegex(SystemExit, "a.test's website isn't on router but on web1: give web1"):
                send_to_servers(router, config)
        mixed = parse(SERVERS.replace("edge: both", "edge: router")).narrow("edge", "router")
        with self.assertRaisesRegex(SystemExit, "several servers"):
            send_to_servers(mixed, {"apache": {"url": "http://192.0.2.10:880"}})

    def routes(self, text, edge="both", default=""):
        config = {
            "acme": {"email": "me@a.test", "tls_mode": "http-01"},
            "dev1": {"host": "dev.a.test", "url": "http://192.0.2.1"},
            "prod1": {"host": "prod.a.test", "url": "http://192.0.2.1"},
            "apache": {"url": "http://127.0.0.1:880", "default_domain": default},
        }
        send_to_servers(parse(text).narrow("edge", edge), config)
        options = argparse.Namespace(ssh_target="x", env_file=Path("missing"), diff_only=True)
        with contextlib.redirect_stdout(io.StringIO()):
            return interview(options, config)[1]

    def test_a_server_per_domain(self):
        text = """servers:
  both: {host: both.test, parts: [edge, web], address: 192.0.2.1}
  web1: {host: web1.test, parts: [web], address: 192.0.2.10}
  web2: {host: web2.test, parts: [web], address: 192.0.2.20, port: 8880}
domains:
  - {name: a.test, web: both}
  - {name: b.test, web: both, tls_mode: dns-01-wildcard, dns_provider: cloudflare}
  - {name: c.test, web: both}
  - {name: sub.a.test, web: both}
"""
        before = self.routes(text)
        self.assertNotIn("web-", before.replace("web-secure", ""))
        moved = self.routes(text.replace("c.test, web: both", "c.test, web: web1"))
        changed = [
            line[1:].strip()
            for line in difflib.unified_diff(before.splitlines(), moved.splitlines(), lineterm="", n=0)
            if line[0] in "+-" and not line.startswith(("+++", "---")) and line[1:].strip()
        ]
        for line in changed:  # the shared rule of the server that it left, and what is new
            self.assertNotIn("main: 'a.test'", line)
            self.assertNotIn("b.test", line)
        data = yaml.safe_load(moved)["http"]
        self.assertEqual(
            data["services"]["web-web1"]["loadBalancer"]["servers"], [{"url": "http://192.0.2.10:880"}]
        )
        router = data["routers"]["web-web1-http"]
        self.assertEqual((router["service"], router["priority"]), ("web-web1", 2))
        self.assertEqual(router["tls"]["domains"], [{"main": "c.test", "sans": ["www.c.test"]}])
        self.assertEqual(data["routers"]["apache-http"]["service"], "apache")
        self.assertEqual(data["routers"]["apache-dns-cloudflare"]["service"], "apache")

        # A subdomain on another server must win against its parent's router, which matches it too.
        data = yaml.safe_load(self.routes(text.replace("sub.a.test, web: both", "sub.a.test, web: web2")))["http"]
        router = data["routers"]["web-web2-http-over-1"]
        self.assertEqual((router["service"], router["priority"]), ("web-web2", 3))
        self.assertEqual(
            data["services"]["web-web2"]["loadBalancer"]["servers"], [{"url": "http://192.0.2.20:8880"}]
        )

        # Server names that look like the end of another router's name.
        text = """servers:
  both: {host: both.test, parts: [edge, web], address: 192.0.2.1}
  w: {host: w.test, parts: [web], address: 192.0.2.10}
  w-over-1: {host: w1.test, parts: [web], address: 192.0.2.11}
  w-over-1-2: {host: w2.test, parts: [web], address: 192.0.2.12}
domains:
  - {name: a.test, web: both}
  - {name: sub.a.test, web: w}
  - {name: b.test, web: w-over-1}
  - {name: c.test, web: w-over-1-2}
"""
        routes = self.routes(text)
        keys = re.findall(r"(?m)^    ([\w-]+):$", routes.partition("\n  services:")[0])
        self.assertEqual(len(keys), len(set(keys)), keys)
        routers = yaml.safe_load(routes)["http"]["routers"].values()
        served = {item["main"]: r["service"] for r in routers for item in r["tls"].get("domains", ())}
        wanted = {"a.test": "apache", "sub.a.test": "web-w", "b.test": "web-w-over-1", "c.test": "web-w-over-1-2"}
        self.assertEqual(served, wanted)

    def test_default_domain(self):
        """Unknown hosts follow the default domain to its server."""
        text = """servers:
  router: {host: router.test, parts: [edge], address: 192.0.2.1}
  web1: {host: web1.test, parts: [web], address: 192.0.2.10}
  web2: {host: web2.test, parts: [web], address: 192.0.2.20}
domains:
  - {name: a.test, web: web1, tls_mode: dns-01-wildcard, dns_provider: cloudflare}
  - {name: www.b.test, web: web2, www: false}
  - {name: b.test, web: web1, www: false}
  - {name: sub.a.test, web: web2}
"""
        for default, service, resolver in (
            ("a.test", "web-web1", "le-dns-cloudflare"),
            ("www.a.test", "web-web1", "le-dns-cloudflare"),
            ("WWW.a.test", "web-web1", "le-dns-cloudflare"),
            ("www.b.test", "web-web2", "le-http"),  # b.test's router matches it too
            ("x.sub.a.test", "web-web2", "le-http"),
            ("else.test", "apache", "le-http"),
        ):
            with self.subTest(default):
                router = yaml.safe_load(self.routes(text, "router", default))["http"]["routers"]["apache-default"]
                self.assertEqual((router["service"], router["tls"]["certResolver"]), (service, resolver))
        self.assertNotIn("apache-default:", self.routes(text, "router", ""))

    def test_default_domain_that_moved(self):
        text = """servers:
  both: {host: both.test, parts: [edge, web], address: 192.0.2.1}
  web1: {host: web1.test, parts: [web], address: 192.0.2.10}
domains:
  - {name: c.test, web: both}
"""
        data = yaml.safe_load(
            self.routes(text.replace("c.test, web: both", "c.test, web: web1"), default="c.test")
        )
        self.assertEqual(data["http"]["routers"]["apache-default"]["service"], "web-web1")

    def test_needs(self):
        needs = cli.needs(parse(SERVERS))
        ports = {name: [(p["part"], p["port"]) for p in s["ports"]] for name, s in needs["servers"].items()}
        edge = [("edge", 80), ("edge", 443)]
        self.assertEqual(ports, {"router": edge, "web1": [("web", 22)], "both": edge})
        self.assertEqual(
            [(r["name"], r["server"]) for r in needs["dns"]], [("a.test", "router"), ("b.test", "both")]
        )
        text = SERVERS.replace("[web]", "[web], address: 192.0.2.10").replace(
            "[edge]", "[edge], address: 192.0.2.1"
        )
        apache = {"port": 880, "protocol": "tcp", "from": "edge", "part": "web"}
        self.assertEqual(cli.needs(parse(text))["servers"]["web1"]["ports"][1:], [apache])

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
                options = argparse.Namespace(
                    name=name, config="x", server_ref=None, port=None, identity=None, exit_on_decline=False
                )
                cli.install(options)
                return step.call_args.args[0], [s.name for s in step.call_args.args[1]]

            self.assertEqual(install("router"), ("router.test", []))
            self.assertEqual(install("web1"), ("admin", ["web"]))
            text = SERVERS.replace("[web]", "[web], address: 192.0.2.10, port: 8880")
            load.return_value = parse(text.replace("[edge]", "[edge], address: 192.0.2.1"))
            self.assertEqual(install("web1"), ("admin", ["web"]))
            script = step.call_args.args[1][0].script
            self.assertIn("LISTEN=127.0.0.1:8880\nACCESS=(--address 192.0.2.10 --edge 192.0.2.1)\n", script)
            # Both parts on one server: whatever an install before let in is ended.
            self.assertEqual(install("both"), ("both.test", ["web"]))
            self.assertIn(web_server.RECORDED_ACCESS, step.call_args.args[1][0].script)
            self.assertIn("\nACCESS=()\n", web_server.web_step("127.0.0.1:880").script)
            self.assertNotIn(web_server.RECORDED_ACCESS, web_server.web_step("127.0.0.1:880").script)
            for name in (None, "typo"):
                with self.assertRaises(ValueError):
                    install(name)
            load.return_value = parse("server: {host: one.test}\ndomains: [{name: a.test}]")
            self.assertEqual(install(None), ("one.test", ["web"]))
            with self.assertRaises(ValueError):
                install("typo")
