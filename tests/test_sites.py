import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from site_hosting.sites import parse

BASE = "server: {host: example.test}\ndomains:\n  - name: example.test\n"

SERVERS = """servers:
  both: {host: both.example.test, parts: [edge, web]}
  web1: {host: web1.example.test, parts: [web], parking: soon}
domains:
  - {name: a.test, web: web1}
  - {name: alias.test, alias_of: a.test}
  - {name: b.test, web: both, parking: own}
"""
PLACED = {"a.test": ("both", "web1"), "alias.test": ("both", "web1"), "b.test": ("both", "both")}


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

    def test_servers(self):
        inv = parse(SERVERS)
        self.assertEqual({d.name: (d.edge_server, d.web_server) for d in inv.domains.values()}, PLACED)
        self.assertEqual(inv.servers["web1"]["ssh"], "web1.example.test")
        self.assertNotIn("edge_dir", inv.servers["web1"])
        web1 = inv.narrow("web", "web1.example.test")
        self.assertEqual(list(web1.domains), ["a.test", "alias.test"])
        self.assertEqual(web1.server["host"], "web1.example.test")
        self.assertEqual(web1.parking(), {"*": "soon"})
        self.assertEqual(inv.narrow("web", "both").parking(), {"b.test": "own", "www.b.test": "own"})
        self.assertEqual(list(inv.narrow("edge").domains), list(PLACED))
        for part, name, why in (
            ("web", None, "several servers"),
            ("web", "other", "no server other"),
            ("edge", "web1", "does not have"),
        ):
            with self.assertRaisesRegex(ValueError, why):
                inv.narrow(part, name)

    def test_address(self):
        text = SERVERS.replace("[edge, web]", "[edge, web], address: 192.0.2.1")
        inv = parse(text.replace("[web]", "[web], address: 192.0.2.2"))
        self.assertEqual((inv.listen("web1"), inv.listen("both")), (("192.0.2.2", 880), None))
        self.assertEqual(inv.narrow("web", "web1").edges(), ["192.0.2.1"])
        self.assertIsNone(parse(BASE).listen("server"))

    def test_single_server_is_named_freely(self):
        inv = parse(BASE)
        self.assertIs(inv.narrow("edge", "me@anything"), inv)
        self.assertEqual(inv.domains["example.test"].web_server, "server")

    def test_bad_servers(self):
        for old, new, why in (
            ("servers:", "server: {host: x.test}\nservers:", "line 2: servers: use either"),
            ("  web1:", "  Web1:", "line 3: Web1: malformed"),
            ("[web]", "[database]", "line 3: parts"),
            ("[web]", "[]", "line 3: parts"),
            ("[web]", "[web, web]", "line 3: parts"),
            ("[web]", "web", "line 3: parts"),
            (", parts: [web]", "", "line 3: parts: required"),
            ("parking: soon", "edge_dir: x", "line 3: edge_dir"),
            ("[edge, web]", "[edge], parking: soon", "line 2: parking"),
            ("host: web1.example.test", "host: both.example.test", "line 3: web1: another server"),
            ("web: web1", "web: web2", "line 5: web: unknown server web2"),
            ("web: web1", "web: [web1, both]", "line 5: web: invalid"),
            (", web: web1", "", "line 5: web: required"),
            ("web: web1", "web: web1, edge: web1", "line 5: edge: server web1 does not have"),
            ("alias_of: a.test", "alias_of: a.test, web: both", "line 6: web: an alias"),
            ("[web]", "[web], address: 127.0.0.1", "line 3: address"),
            ("[web]", "[web], address: web1.test", "line 3: address"),
            ("[web]", "[web], port: 880", "line 3: port"),
            ("[web]", "[web], address: 192.0.2.2, port: 0", "line 3: port"),
            ("[edge, web]", "[edge, web], address: 192.0.2.1, port: 880", "line 2: port"),
            ("[web]", "[web], address: 192.0.2.2", "line 2: both: needs an address too"),
        ):
            with self.subTest(new=new), self.assertRaisesRegex(ValueError, why):
                self.assertIn(old, SERVERS)
                parse(SERVERS.replace(old, new, 1))
        with self.assertRaisesRegex(ValueError, "line 4: web: only with servers"):
            parse(BASE + "    web: server")
        with self.assertRaisesRegex(ValueError, "line 4: site: no server has the part web"):
            parse(
                "servers: {e: {host: e.test, parts: [edge]}}\ndomains:\n - name: a.test\n   site: {name: N, repo: a/b}"
            )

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
