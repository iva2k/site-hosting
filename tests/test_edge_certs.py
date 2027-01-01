import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

from site_hosting import edge_certs, edge_deploy

DAY = 86400
NOW = 1_800_000_000  # 2027-01-15
ROUTES = r"""
http:
  routers:
    apache:
      rule: 'HostRegexp(`^(.+\.)?a\.test$`)'
      tls: {certResolver: le-http, domains: [{main: A.test, sans: [www.a.test]}]}
    dev: {rule: "Host(`dev.a.test`) || Host(`dev2.a.test`)", tls: {certResolver: le-http}}
    wild: {rule: "HostRegexp(`^(.+\\.)?w\\.test$`)", tls: {certResolver: le-dns, domains: [{main: w.test, sans: ["*.w.test"]}]}}
    passed: {rule: "Host(`imap.a.test`)", entryPoints: [web]}
"""
FLAGS = [
    "--providers.file.directory=/etc/traefik/dynamic",
    "--certificatesresolvers.le-http.acme.storage=/letsencrypt/acme-le-http.json",
    "--certificatesresolvers.le-dns.acme.storage=/letsencrypt/acme-le-dns.json",
]


def item(names, resolver="le-http", days=60):
    main, *sans = names.split()
    end = {60: "Mar 16 08:00:00 2027 GMT", -1: "Jan 14 08:00:00 2027 GMT"}[days]
    key = [f"acme-{resolver}.json", resolver, main, sans, "checksum of " + names]
    return {"key": key, "notBefore": "Dec 16 08:00:00 2026 GMT", "notAfter": end}


def found(*certificates, routes=ROUTES, args=FLAGS, **files):
    files = {"dynamic/routes.yml": routes, **{f"dynamic/{name}.yml": text for name, text in files.items()}}
    return {"files": files, "state": "digest", "args": args, "certificates": list(certificates)}


def unused(*certificates, **options):
    rows, notes = edge_certs.judge(found(*certificates, **options), NOW)
    return [row.key[2] for row, users in rows if not users], notes


def router(rule, tls="{}"):
    return "http: {routers: {tool: {rule: '" + rule + "', tls: " + tls + "}}}"


class Certs(unittest.TestCase):
    def test_what_a_route_uses(self):
        names, notes = unused(
            item("a.test www.a.test"),
            item("dev2.a.test"),
            item("w.test *.w.test", "le-dns"),
            # Taken off the edge. The catch-all's pattern still matches it, but nothing asks for it.
            item("old.a.test"),
            item("gone.test"),
            # Passed on to another service on port 80, which has its own.
            item("imap.a.test"),
            # From before the wildcard.
            item("w.test www.w.test"),
        )
        self.assertEqual(names, ["old.a.test", "gone.test", "imap.a.test", "w.test"])
        self.assertEqual(notes, [])

    def test_a_name_without_a_valid_certificate_of_its_resolver(self):
        # Traefik asks for none while another one covers the name, so removing that would cause a request.
        old = item("w.test www.w.test")
        self.assertEqual(unused(old)[0], [])
        self.assertEqual(unused(old, item("w.test *.w.test", "le-dns", -1))[0], [])
        self.assertEqual(unused(old, item("w.test *.w.test", "le-dns"))[0], ["w.test"])

    def test_routers_without_a_resolver(self):
        wildcard = item("c.test *.c.test", "le-dns")
        self.assertEqual(unused(wildcard), (["c.test"], []))
        for rule, names in (
            ("Host(`tool.c.test`)", []),
            ("Host(`TOOL.c.test`) || Host(`o.test`)", []),
            ("Host(`tool.c.test`) && PathPrefix(`/x`) && !Method(`GET`)", []),
            ("Host(`a.b.c.test`)", ["c.test"]),  # two labels are too deep for the wildcard
            ("Host(`o.test`) && PathPrefix(`/x`)", ["c.test"]),
        ):
            with self.subTest(rule):
                self.assertEqual(unused(wildcard, tool=router(rule)), (names, []))

    def test_what_it_does_not_understand(self):
        """Traefik may read these in another way than this code, so nothing may be removed."""
        ok = "{rule: 'Host(`o.test`)', tls: {}}"
        for text, why in (
            # Each of these three served a certificate that was offered for removal before.
            ("http: {routers: {tool: {rule: 'Host(`tools.d.test`)', TLS: {}}}}", "has TLS"),
            (router("Host(`*.d.test`)"), "has the rule Host"),
            (router(r"HostRegexp(`^tools\.[ab]\.test$`)"), "has the rule HostRegexp"),
            (router("PathPrefix(`/x`)"), "has the rule"),
            (router("Host(`o.test`) || PathPrefix(`/x`)"), "has the rule"),
            (router("Host(`o.test`) && PathPrefix(`/x`) || Method(`GET`)"), "has the rule"),
            (router("!Host(`o.test`)"), "has the rule"),
            (router("host(`o.test`)"), "has the rule"),
            # Our own catch-all is one only in our own file, and with a resolver and domains.
            (
                router(r"HostRegexp(`^(.+\.)?o\.test$`)", "{certResolver: le-http, domains: [{main: o.test}]}"),
                "rule",
            ),
            (router("Host(`o.test`)", "{certResolver: other}"), "isn't in Traefik's settings"),
            (
                router("Host(`o.test`)", "{certResolver: le-http, domains: [{main: o.test, SANS: [x.test]}]}"),
                "SANS",
            ),
            (router("Host(`o.test`)", "{certResolver: le-http, domains: [{main: o}]}"), "domains have o"),
            (router("Host(`o.test`)", "{certResolver: le-http, options: x}"), "has options"),
            (router("Host(`o.test`)", "true"), "has tls: True"),
            (router("Host(`o.test`)", ""), "has tls: None"),
            ("http: {routers: {tool: {rule: 'Host(`o.test`)', ruleSyntax: v2}}}", "has ruleSyntax"),
            ("HTTP: {routers: {tool: " + ok + "}}", "has HTTP"),
            ("http: {Routers: {tool: " + ok + "}}", "has Routers"),
            ("http: {routers: [" + ok + "]}", "isn't a mapping"),
            ("http: {routers: {tool: 1}}", "isn't a mapping"),
            ("tcp: {routers: {tool: {rule: 'HostSNI(`o.test`)', tls: {}}}}", "has tcp"),
            ("tls: {stores: {default: {defaultGeneratedCert: {resolver: le-dns}}}}", "has stores"),
            ('http: {routers: {{ env "X" }}}', "Go template"),
            ("# {{ range }}", "Go template"),
            ("a: [", "isn't valid YAML"),
            ("- a", "isn't a mapping"),
        ):
            with self.subTest(text):
                names, unclear = unused(item("d.test *.d.test", "le-dns"), tool=text)
                self.assertEqual(names, ["d.test"])
                self.assertEqual(len(unclear), 1)
                self.assertIn("dynamic/tool.yml", unclear[0])
                self.assertIn(why, unclear[0])
        for text in (
            "",
            "# only a comment",
            "http: {middlewares: {users: '{{ env \"USERS\" }}'}}",
            "tls: {certificates: []}",
        ):
            self.assertEqual(unused(tool=text)[1], [], text)
        files = found()
        files["files"]["dynamic/extra.TOML"] = ""
        self.assertEqual(edge_certs.judge(files, NOW)[1], ["dynamic/extra.TOML isn't YAML"])

    def test_settings(self):
        # A store that no resolver reads any more serves nothing.
        self.assertEqual(unused(item("a.test", "le"), item("a.test www.a.test")), (["a.test"], []))
        for flags, why in (
            ([], "no resolver"),
            ([*FLAGS, "--providers.docker=true"], "routes from docker"),
            ([*FLAGS, "-Providers.Consul.endpoints=x"], "routes from consul"),
            ([*FLAGS, "--entrypoints.web.http.tls=true"], "entrypoints.web.http.tls"),
            ([*FLAGS, "--configFile=/x.yml"], "configFile"),
            ([*FLAGS, "--certificatesresolvers.new.acme.storage", "/letsencrypt/new.json"], "the resolver new"),
            ([*FLAGS, "--certificatesresolvers.new.acme.storage=/elsewhere/new.json"], "the resolver new"),
            (FLAGS[1:], "the folder dynamic"),
        ):
            with self.subTest(why):
                self.assertIn(why, "; ".join(unused(args=flags)[1]))

    def test_long_rules(self):
        """Neither is worked out by trying combinations."""
        many = " || ".join(f"PathPrefix(`/{n}`)" for n in range(200))
        start = time.perf_counter()
        for rule in (many, f"Host(`o.test`) && ({many})"):
            names, unclear = unused(item("gone.test"), tool=router(rule))
            self.assertEqual((names, len(unclear)), (["gone.test"], 1))
        hosts = " || ".join(f"Host(`h{n}.test`)" for n in range(200))
        paths = "Host(`gone.test`)" + " && ".join(["", *(f"PathPrefix(`/{n}`)" for n in range(200))])
        self.assertEqual(unused(item("h199.test"), tool=router(hosts)), ([], []))
        self.assertEqual(unused(item("gone.test"), tool=router(paths)), ([], []))
        self.assertLess(time.perf_counter() - start, 5)

    def test_generated_files(self):
        """All that the deploy writes is understood: resolvers, servers, the fallback and passed-on checks."""
        config = """acme: {email: me@a.test, tls_mode: http-01}
dev1: {host: dev.a.test, url: "http://192.0.2.1"}
prod1: {host: prod.a.test, url: "http://192.0.2.1"}
apache:
  url: http://127.0.0.1:880
  default_domain: www.a.test
  domains: [a.test, {main: b.test, tls_mode: dns-01-wildcard, dns_provider: cloudflare}, {main: c.test, sans: [x.test]}]
acme_passthrough:
  - {url: "http://127.0.0.1:881", labels: [mail, imap]}
  - {url: "http://127.0.0.1:882", hosts: [own.a.test]}
"""
        for passthrough in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                file = Path(tmp) / "config.yaml"
                file.write_text(config if passthrough else config.partition("acme_passthrough")[0])
                command = ["edge deploy", "x", "--config", str(file), "--render-only", tmp]
                with patch("sys.argv", command), redirect_stdout(io.StringIO()):
                    self.assertEqual(edge_deploy.main(), 0)
                routes = (Path(tmp) / "dynamic/routes.yml").read_text("utf-8")
                compose = yaml.safe_load((Path(tmp) / "docker-compose.yml").read_text("utf-8"))
            names, unclear = unused(
                item("a.test www.a.test"),
                item("prod.a.test"),
                item("b.test *.b.test", "le-dns-cloudflare"),
                item("c.test x.test"),
                item("old.a.test"),
                routes=routes,
                args=compose["services"]["traefik"]["command"],
            )
            self.assertEqual((names, unclear), (["old.a.test"], []))

    def command(self, *args, answer="y", certificates=(item("a.test www.a.test"), item("gone.test")), **files):
        """Run it with a made-up server, and return the code, the output and the calls."""
        calls = []

        def remote(command, script, *rest):
            calls.append((command, script, rest))
            return json.dumps(found(*certificates, **files)) if script == edge_certs.READ else "Removed 1.\n"

        log = io.StringIO()
        with (
            patch.object(edge_certs, "remote", remote),
            patch.object(edge_certs, "find_tools"),
            patch.object(edge_certs, "load_servers", return_value=[{"target": "me@edge", "port": 2222}]),
            patch.object(edge_certs.time, "time", return_value=NOW),
            patch("site_hosting.ask.interactive", return_value=answer is not None),
            patch("builtins.input", return_value=answer),
            redirect_stdout(log),
            redirect_stderr(log),
        ):
            try:
                code = edge_certs.main(list(args))
            except ValueError as error:
                code = str(error)
        return code, log.getvalue(), calls

    def test_list(self):
        code, log, calls = self.command()
        self.assertEqual((code, len(calls)), (0, 1))
        self.assertIn("a.test www.a.test\n    2026-12-16 to 2027-03-16, 60 days left; used by apache", log)
        self.assertIn("gone.test\n    2026-12-16 to 2027-03-16, 60 days left; unused", log)
        self.assertIn("2 certificates, 1 unused", log)
        self.assertEqual(calls[0][0][-3:], ["-p", "2222", "me@edge"])
        self.assertEqual(calls[0][2], ("~/site-edge",))

    def test_caller_records(self):
        """With --servers, only its servers, as for edge deploy."""
        one = {"servers": [{"target": "staging", "port": 2222, "remote_dir": "/edge"}]}
        two = {"servers": [*one["servers"], {"target": "live"}]}

        def ssh(records, *args):
            calls = []

            def remote(command, script, *rest):
                calls.append(([word for word in command if word != "BatchMode=yes"][-3:], rest))
                return json.dumps(found())

            log = io.StringIO()
            with (
                tempfile.TemporaryDirectory() as tmp,
                patch.object(edge_certs, "remote", remote),
                patch.object(edge_certs, "find_tools"),
                patch("sys.stdin", io.StringIO(json.dumps(records))),
                redirect_stdout(log),
            ):
                file = Path(tmp) / "servers.json"
                file.write_text(json.dumps(records))
                for source in (str(file), "-"):
                    edge_certs.main([*args, "--servers", source])
            self.assertEqual(calls[0], calls[1])
            return calls[0]

        for start in ([], ["prune"]):
            with self.subTest(start):
                self.assertEqual(ssh(one, *start), (["-p", "2222", "staging"], ("/edge",)))
                self.assertEqual(ssh(two, *start, "staging"), (["-p", "2222", "staging"], ("/edge",)))
                got = ssh(two, *start, "staging", "-p", "22", "--remote-dir", "/other")
                self.assertEqual(got, (["-p", "22", "staging"], ("/other",)))
                with self.assertRaisesRegex(ValueError, "other isn't in the caller's server records"):
                    ssh(one, *start, "other")
                with self.assertRaisesRegex(ValueError, "name a server"):
                    ssh(two, *start)
        # Without --servers any target goes.
        self.assertEqual(self.command("other")[2][0][0][-1], "other")

    def test_prune(self):
        code, log, calls = self.command("prune", "me@edge", "--remote-dir", "/edge")
        self.assertEqual((code, len(calls)), (0, 2))
        self.assertNotIn("www.a.test", log)
        self.assertEqual(calls[1][2][0], "/edge")
        order = json.loads(calls[1][2][1])
        self.assertEqual(order, {"state": "digest", "remove": [item("gone.test")["key"]]})
        for answer, why in (("n", "declined"), ("", "declined"), (None, "a terminal is required for this step")):
            code, log, calls = self.command("prune", answer=answer)
            self.assertEqual((code, len(calls)), (why, 1))
        # What it doesn't understand is named, and nothing goes: no question, no second call.
        certificates = [item("d.test *.d.test", "le-dns"), item("gone.test")]
        for tool in (
            "http: {routers: {tool: {rule: 'Host(`tools.d.test`)', TLS: {}}}}",
            router("Host(`*.d.test`)"),
        ):
            code, log, calls = self.command("prune", certificates=certificates, tool=tool)
            self.assertEqual((code, len(calls)), (1, 1))
            self.assertIn("dynamic/tool.yml: the router tool has", log)
            self.assertIn("nothing is removed", log)
            code, log, calls = self.command(certificates=certificates, tool=tool)
            self.assertEqual(code, 0)
            self.assertIn("60 days left; no use found", log)
            self.assertNotIn("; unused", log)
        tool = router("Host(`tools.d.test`)")
        calls = self.command("prune", certificates=certificates, tool=tool)[2]
        self.assertEqual(json.loads(calls[1][2][1])["remove"], [item("gone.test")["key"]])
        code, log, calls = self.command("prune", certificates=[item("a.test www.a.test")])
        self.assertEqual((code, len(calls)), (0, 1))


class Server:
    """Docker with one Traefik, for the scripts that run on the server."""

    def __init__(self, stores):
        self.stores, self.args, self.running = stores, FLAGS, True
        self.calls, self.at_stop = [], lambda: None

    def run(self, command, input=None, **_):
        words = command[1:]
        out = b""
        if command[0] == "openssl":
            out = b"notBefore=Dec 16 08:00:00 2026 GMT\nnotAfter=Mar 16 08:00:00 2027 GMT\n"
        elif words[:2] == ["compose", "ps"]:
            out = b"traefik-1\n"
        elif words[0] == "inspect":
            state = {"Running": self.running}
            out = json.dumps([{"Id": "traefik-1", "Args": self.args, "State": state, "RestartCount": 0}]).encode()
        elif words[:2] == ["cp", "traefik-1:/letsencrypt/."]:
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w") as tar:
                for name, content in self.stores.items():
                    info = tarfile.TarInfo("./" + name)
                    info.size = len(json.dumps(content))
                    tar.addfile(info, io.BytesIO(json.dumps(content).encode()))
            out = data.getvalue()
        else:
            self.calls.append(words[1])
            if words[1] == "-":
                assert not self.running
                with tarfile.open(fileobj=io.BytesIO(input)) as tar:
                    for info in tar:
                        self.stores[info.name] = json.loads(tar.extractfile(info).read())
            else:
                self.running = words[1] == "start"
                if words[1] == "stop":
                    self.at_stop()
        return subprocess.CompletedProcess(command, 0, out)


class OnTheServer(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.chdir, os.getcwd())
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        (Path(self.root) / "dynamic").mkdir()
        (Path(self.root) / "dynamic/routes.yml").write_text(ROUTES)

        def store(resolver, *names):
            made = [{"domain": {"main": n}, "certificate": "bm90IG9uZQ==", "key": "hidden"} for n in names]
            return {f"acme-{resolver}.json": {resolver: {"Account": None, "Certificates": made}}}

        self.server = Server({**store("le-http", "a.test", "w.test"), **store("le-dns", "*.w.test", "w.test")})

    def script(self, script, *args):
        log = io.StringIO()
        with (
            patch("subprocess.run", self.server.run),
            patch("sys.argv", ["-c", self.root, *args]),
            patch("signal.signal"),
            patch("signal.SIGHUP", 1, create=True),
            patch("time.sleep"),
            redirect_stdout(log),
        ):
            try:
                exec(compile(script, "script", "exec"), {"__name__": "__main__"})
            except SystemExit as stop:
                return stop.code, log.getvalue()
            finally:
                os.chdir(Path(__file__).parent)
        return 0, log.getvalue()

    def order(self):
        read = json.loads(self.script(edge_certs.READ)[1])
        self.assertNotIn("hidden", json.dumps(read))
        old = [c["key"] for c in read["certificates"] if c["key"][1:3] == ["le-http", "w.test"]]
        self.assertEqual(len(old), 1)
        return json.dumps({"state": read["state"], "remove": old})

    def names(self, file):
        return [c["domain"]["main"] for body in self.server.stores[file].values() for c in body["Certificates"]]

    def test_prune(self):
        code, log = self.script(edge_certs.PRUNE, self.order())
        self.assertEqual((code, self.server.calls), (0, ["stop", "-", "-", "start"]), log)
        self.assertEqual(self.names("acme-le-http.json"), ["a.test"])
        self.assertEqual(self.names("acme-le-dns.json"), ["*.w.test", "w.test"])
        (backup,) = [name for name in self.server.stores if ".bak-" in name]
        self.assertEqual(self.names(backup), ["a.test", "w.test"])

    def test_changes_since_the_list(self):
        def drop():  # the wildcard, for which the older certificate could go
            self.server.stores["acme-le-dns.json"]["le-dns"]["Certificates"].pop(0)

        def renew():
            self.server.stores["acme-le-dns.json"]["le-dns"]["Certificates"][0]["certificate"] = "bmV3"

        def settings():
            self.server.args = [flag for flag in FLAGS if "le-dns" not in flag]

        def routes():
            (Path(self.root) / "dynamic/tool.yml").write_text("http: {}")

        def other_case():
            (Path(self.root) / "dynamic/extra.YML").write_text("http: {}")

        for change in (drop, renew, settings, routes, other_case):
            for when in ("before", "at the stop"):
                with self.subTest(change=change.__name__, when=when):
                    self.setUp()
                    order = self.order()
                    if when == "before":
                        change()
                        calls = []
                    else:
                        self.server.at_stop = change
                        calls = ["stop", "start"]
                    code, _ = self.script(edge_certs.PRUNE, order)
                    self.assertRegex(str(code), "have changed since the list was made. Nothing was removed")
                    self.assertEqual((self.server.calls, self.server.running), (calls, True))
                    self.assertIn("w.test", self.names("acme-le-http.json"))

    def lock(self, folder):
        """Take away the right to list a folder. Root and Windows have it anyway, so there the call fails instead."""
        if hasattr(os, "geteuid") and os.geteuid():
            folder.chmod(0)
            self.addCleanup(folder.chmod, 0o700)
            return
        scandir = os.scandir

        def refuse(path):
            if Path(path) == folder.relative_to(self.root):
                raise PermissionError(13, "Permission denied", str(path))
            return scandir(path)

        patcher = patch("os.scandir", refuse)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_folders_that_cannot_be_listed(self):
        def nested():
            self.setUp()
            folder = Path(self.root) / "dynamic/nested/deeper"
            folder.mkdir(parents=True)
            (folder / "app.yml").write_text(router("Host(`tools.g.test`)"))
            return folder

        nested()
        files = json.loads(self.script(edge_certs.READ)[1])["files"]
        self.assertEqual(list(files), ["dynamic/nested/deeper/app.yml", "dynamic/routes.yml"])
        why = r"can't read .*/dynamic.nested.deeper \(Permission denied\)"
        self.lock(nested())
        code, log = self.script(edge_certs.READ)
        self.assertRegex(str(code), why)
        self.assertEqual(log, "")
        self.doCleanups()
        for when, calls in (("before", []), ("at the stop", ["stop", "start"])):
            with self.subTest(when):
                folder = nested()
                order, stores = self.order(), json.dumps(self.server.stores)
                if when == "before":
                    self.lock(folder)
                else:
                    self.server.at_stop = lambda folder=folder: self.lock(folder)
                self.assertRegex(str(self.script(edge_certs.PRUNE, order)[0]), why)
                self.assertEqual((self.server.calls, self.server.running), (calls, True))
                self.assertEqual(json.dumps(self.server.stores), stores)
                self.doCleanups()

    def test_files_that_cannot_be_read(self):
        (Path(self.root) / "dynamic/bad.yml").write_bytes(b"\xff\xfe")
        self.assertIn("bad.yml isn't UTF-8", self.script(edge_certs.READ)[0])
        (Path(self.root) / "dynamic/bad.yml").unlink()
        shutil.rmtree(Path(self.root) / "dynamic")
        self.assertRegex(self.script(edge_certs.READ)[0], "can't read .*/dynamic ")

    def test_a_stopped_edge_stays_stopped(self):
        order = self.order()
        self.server.running = False
        self.assertEqual(self.script(edge_certs.PRUNE, order)[0], 0)
        self.assertEqual((self.server.calls, self.server.running), (["-", "-"], False))


if __name__ == "__main__":
    unittest.main()
