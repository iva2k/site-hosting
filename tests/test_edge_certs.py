import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from site_hosting import edge_certs

DAY = 86400
NOW = 1_800_000_000  # 2027-01-15
ROUTES = r"""
http:
  routers:
    apache:
      rule: 'HostRegexp(`^(.+\.)?a\.test$`)'
      tls: {certResolver: le-http, domains: [{main: A.test, sans: [www.a.test]}]}
    dev: {rule: "Host(`dev.a.test`) || Host(`dev2.a.test`)", tls: {certResolver: le-http}}
    wild: {rule: "HostRegexp(`w`)", tls: {certResolver: le-dns, domains: [{main: w.test, sans: ["*.w.test"]}]}}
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
        self.assertEqual(unused(wildcard)[0], ["c.test"])
        for router in (
            "{rule: 'Host(`tool.c.test`)', tls: {}}",
            '{rule: "PathPrefix(`/x`) && Host(`o.test`, `tool.c.test`)", tls: true}',
            r"{rule: 'HostRegexp(`^[a-z]+\.c\.test$`)', tls: {}}",
            r"{rule: 'HostRegexp(`^(one|two)\.c\.test$`)', tls: {}}",
            "{rule: 'HostRegexp(`(?<x>[`)', tls: {}}",
            "{rule: 'HostRegexp(`.+`)', tls: {}}",
            "{rule: 'HostRegexp(`{sub:[a-z]+}.c.test`)', tls: {}}",
        ):
            with self.subTest(router):
                tool = "http: {routers: {tool: " + router + "}}"
                self.assertEqual(unused(wildcard, tool=tool)[0], [])
        for tool in (
            "tcp: {routers: {tool: {rule: 'HostSNI(`tool.c.test`)', tls: {}}}}",
            "tls: {stores: {default: {defaultGeneratedCert: {resolver: le-dns, domain: {main: c.test}}}}}",
        ):
            self.assertEqual(unused(wildcard, tool=tool)[0], [])
        # The pattern takes tools.b.test, which only this wildcard covers.
        other = item("b.test *.b.test", "le-dns")
        tool = r"http: {routers: {tool: {rule: 'HostRegexp(`^tools\.[ab]\.test$`)', tls: {}}}}"
        self.assertEqual(unused(other, item("gone.test"), tool=tool)[0], ["gone.test"])
        # Domains without a resolver ask for nothing, so the pattern counts.
        tool = tool.replace("{}}}}", "{domains: [{main: x.test}]}}}}")
        self.assertEqual(unused(other, item("gone.test"), tool=tool)[0], ["gone.test"])
        # Two labels are too deep for the wildcard, and a TLS passthrough needs no certificate here.
        for tool in (
            "http: {routers: {tool: {rule: 'Host(`a.b.c.test`)', tls: {}}}}",
            "tcp: {routers: {tool: {rule: 'HostSNI(`tool.c.test`)', tls: {passthrough: true}}}}",
        ):
            self.assertEqual(unused(wildcard, tool=tool)[0], ["c.test"])

    def test_rules_that_do_not_say_which_names(self):
        for rule in (
            "PathPrefix(`/x`)",
            "Host(`o.test`) || PathPrefix(`/x`)",
            "!Host(`o.test`)",
            "Host(`o.test`) && (",
            "HostRegexp(`{sub:[a-z]+}.any.test`) || Method(`GET`)",
        ):
            with self.subTest(rule):
                tool = "http: {routers: {tool: {rule: '" + rule + "', tls: {}}}}"
                names, notes = unused(item("gone.test"), item("a.test", "le"), tool=tool)
                self.assertEqual(names, ["a.test"])  # no resolver reads its store
                self.assertIn("router tool doesn't say which names", notes[0])
        tool = "tcp: {routers: {tool: {rule: 'HostSNI(`*`)', tls: {}}}}"
        self.assertEqual(unused(item("gone.test"), tool=tool)[0], [])
        for rule in (
            "Host(`o.test`) && PathPrefix(`/x`)",
            "Host(`o.test`) && !PathPrefix(`/(x)`)",
            "(Host(`o.test`) || Host(`p.test`)) && (Method(`GET`) || Path(`/a`, `/b`))",
            "!(!Host(`o.test`))",
        ):
            with self.subTest(rule):
                tool = "http: {routers: {tool: {rule: '" + rule + "', tls: {}}}}"
                self.assertEqual(unused(item("gone.test"), tool=tool), (["gone.test"], []))

    def test_settings(self):
        # A store that no resolver reads any more serves nothing.
        self.assertEqual(unused(item("a.test", "le"), item("a.test www.a.test"))[0], ["a.test"])
        self.assertEqual(unused(item("a.test", "le"))[0], ["a.test"])
        self.assertEqual(unused(item("a.test", "le"), args=[])[0], [])
        self.assertEqual(unused(item("imap.a.test"), args=[*FLAGS, "--entrypoints.web.http.tls=true"])[0], [])
        self.assertIn("docker", unused(args=[*FLAGS, "--providers.docker=true"])[1][0])

    def test_files_that_cannot_be_read(self):
        for text in ('http: {routers: {{ env "X" }}}', "a: [", "- a"):
            with self.subTest(text), self.assertRaisesRegex(ValueError, "dynamic/tool.yml"):
                unused(tool=text)
        self.assertEqual(unused(tool="# {{ a comment }}\n")[0], [])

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
        # What only a pattern or a rule without names can use isn't in the order.
        mixed = [item("b.test *.b.test", "le-dns"), item("gone.test"), item("a.test", "le")]
        for rule, wanted in ((r"HostRegexp(`^tools\.[ab]\.test$`)", mixed[1:]), ("PathPrefix(`/x`)", mixed[2:])):
            tool = "http: {routers: {tool: {rule: '" + rule + "', tls: {}}}}"
            self.assertIn(
                "b.test *.b.test\n    2026-12-16 to 2027-03-16, 60 days left; used by tool",
                self.command(certificates=mixed, tool=tool)[1],
            )
            calls = self.command("prune", certificates=mixed, tool=tool)[2]
            self.assertEqual(json.loads(calls[1][2][1])["remove"], [each["key"] for each in wanted])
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

        for change in (drop, renew, settings, routes):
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

    def test_a_stopped_edge_stays_stopped(self):
        order = self.order()
        self.server.running = False
        self.assertEqual(self.script(edge_certs.PRUNE, order)[0], 0)
        self.assertEqual((self.server.calls, self.server.running), (["-", "-"], False))


if __name__ == "__main__":
    unittest.main()
