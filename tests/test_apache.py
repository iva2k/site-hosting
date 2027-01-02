import argparse
import contextlib
import io
import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from site_hosting import apache, cli
from site_hosting import operations as ops
from site_hosting.sites import load


class ApacheTest(unittest.TestCase):
    listing = """VirtualHost configuration:
*:880 is a NameVirtualHost
         default server parking.invalid (/etc/apache2/parking.conf:1)
         port 880 namevhost parking.invalid (/etc/apache2/parking.conf:1)
         port 880 namevhost www.example.test (/etc/apache2/site.conf:1)
                 alias example.test
                 wild alias *.example.test
*:8080 other.test (/etc/apache2/other.conf:1)
                 alias another.test
"""

    def test_listed(self):
        self.assertEqual(apache.listed(self.listing, 880), {"parking.invalid", "www.example.test", "example.test"})
        self.assertEqual(apache.listed(self.listing, 8080), {"other.test", "another.test"})
        more = """127.0.0.1:880          Local.test (/etc/apache2/local.conf:1)
[::1]:880              six.test (/etc/apache2/six.conf:1)
*:*                    any.test (/etc/apache2/any.conf:1)
*:8080                 elsewhere.test (/etc/apache2/other.conf:1)
ServerRoot: "/etc/apache2"
"""
        self.assertEqual(apache.listed(more, 880), {"local.test", "six.test", "any.test"})

    def test_listeners(self):
        listing = (
            self.listing
            + """127.0.0.1:880    local.test (/etc/apache2/local.conf:1)
127.0.0.2:8081  private.test (/etc/apache2/private.conf:1)
[::1]:8081      is a NameVirtualHost
         port 8081 namevhost six.test (/etc/apache2/six.conf:1)
         port 8081 namevhost other.test (/etc/apache2/other.conf:1)
*:*             any.test (/etc/apache2/any.conf:1)
"""
        )
        self.assertEqual(
            apache.listeners(listing),
            [("127.0.0.1", 880), ("127.0.0.1", 8080), ("127.0.0.2", 8081), ("::1", 8081)],
        )
        with (
            patch.object(apache.subprocess, "run"),
            patch.object(apache.subprocess, "check_output", return_value=listing),
            patch.object(apache.socket, "create_connection", side_effect=ConnectionRefusedError) as connect,
            patch.object(apache, "probe", return_value=(200, {"X-Site-Hosting-Parking": "1"}, b"")),
            patch("sys.stdin", io.StringIO("server: {host: server}\ndomains: [{name: reserved.test}]")),
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(apache.test(argparse.Namespace(config="-", port=880)), 1)
        self.assertEqual([c.args[0] for c in connect.call_args_list], apache.listeners(listing))
        self.assertIn("no listener on 127.0.0.2:8081", log.getvalue())
        self.assertIn("no listener on [::1]:8081", log.getvalue())

    def test_needs_inventory(self):
        options = argparse.Namespace(config="tests/no-default.yaml", port=880)
        with (
            patch.object(apache, "DEFAULT", "tests/no-default.yaml"),
            patch.object(apache.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "sites.EXAMPLE.yaml"):
                apache.test(options)
            run.assert_not_called()
            options.config = "tests/no-such-file.yaml"
            with self.assertRaises(FileNotFoundError):
                apache.test(options)

    def test_empty_config_is_not_the_default(self):
        # A client's unset variable must not test the server's own list instead.
        with patch.object(apache, "DEFAULT", "tests/sites.yaml"):
            self.assertIn(
                "unassigned.invalid",
                apache.names(apache.inventory_for_test(argparse.Namespace(config=apache.DEFAULT))),
            )
            with self.assertRaises(OSError):
                apache.inventory_for_test(argparse.Namespace(config=""))

    def test_apache2ctl_outside_path(self):
        with patch.object(apache.shutil, "which", return_value=None):
            self.assertEqual(apache.apache2ctl("-S"), ["/usr/sbin/apache2ctl", "-S"])
        with patch.object(apache.shutil, "which", return_value="/opt/apache2ctl"):
            self.assertEqual(apache.apache2ctl("configtest"), ["/opt/apache2ctl", "configtest"])

    def test_forwarded_https(self):
        with patch.object(apache.http.client, "HTTPConnection") as connection:
            apache.probe(880, "example.test", "/")
            connection.return_value.request.assert_called_once_with(
                "GET", "/", headers={"Host": "example.test", "X-Forwarded-Proto": "https"}
            )

    def test_page_is_ascii(self):
        # install() prints the page's diff, also where the locale isn't UTF-8.
        self.assertTrue(Path("apache/parking.html").read_bytes().isascii())

    def run_test(self, answers, domains, listing=None):
        """Test an inventory on stdin against these answers. Any other name is parked."""

        def probe(port, name, url):
            if url == "/server-status":
                return 200, {}, answers.get(name + url, b"")
            answer = answers.get(name, (200, {"X-Site-Hosting-Parking": "1"}))
            if isinstance(answer, Exception):
                raise answer
            return *answer, b""

        with (
            patch.object(apache.subprocess, "run"),
            patch.object(apache.subprocess, "check_output", return_value=listing or ""),
            patch.object(apache.socket, "create_connection"),
            patch.object(apache, "probe", probe),
            patch("sys.stdin", io.StringIO("server: {host: server}\ndomains:\n" + domains)),
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            code = apache.test(argparse.Namespace(config="-", port=880))
        return code, log.getvalue().splitlines()

    def test_right_answers(self):
        redirect = (301, {"Location": "https://www.example.test/"})
        answers = {"www.example.test": (200, {}), **dict.fromkeys(("example.test", "alias.test"), redirect)}
        domains = """ - {name: example.test, site: {name: Example, repo: test/site}}
 - {name: alias.test, www: false, alias_of: example.test}
 - {name: reserved.test, www: false}
"""
        names = ["unassigned.invalid", "example.test", "www.example.test", "alias.test", "reserved.test"]
        listing = self.listing + "*:880 forgotten.test (/etc/apache2/forgotten.conf:1)\n"
        self.assertEqual(
            self.run_test(answers, domains, listing),
            (
                0,
                [f"{name} ok" for name in names]
                + ["Warning: Apache has a vhost for forgotten.test, which is not in the inventory"],
            ),
        )

    def test_choice_in_parking_header(self):
        domains = """ - {name: example.test, parking: soon}
 - {name: alias.test, alias_of: example.test, www: false}
"""
        parked = (200, {"X-Site-Hosting-Parking": "page=soon"})
        answers = dict.fromkeys(("example.test", "www.example.test", "alias.test"), parked)
        self.assertEqual(self.run_test(answers, domains)[0], 0)
        answers.pop("alias.test")
        code, lines = self.run_test(answers, domains)
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1], "alias.test FAILED / parking header '1', expected 'page=soon'")

    def test_wrong_answers(self):
        parked = {"X-Site-Hosting-Parking": "1"}
        wrong = {
            "path.test": (301, {"Location": "https://path.test/en/"}),
            "dot.test": (301, {"Location": "https://dot.test./"}),
            "loop.test": (301, {"Location": "https://loop.test/"}),
            "http.test": (301, {"Location": "http://http.test/"}),
            "one.test": (301, {"Location": "https://two.test/"}),
            "two.test": (301, {"Location": "https://one.test/"}),
            "bad.test": (301, {"Location": "http://[bad/"}),
            "hidden.test": (200, parked),
            "locked.test": (401, {}),
        }
        domains = "".join(f" - {{name: {n}, www: false, site: {{name: N, repo: a/b}}}}\n" for n in wrong)
        code, lines = self.run_test(wrong, domains)
        self.assertEqual(code, 1)
        self.assertEqual(lines[0], "unassigned.invalid ok")
        for line, (name, (status, headers)) in zip(lines[1:], wrong.items(), strict=True):
            to = f" to {headers['Location']!r}" if "Location" in headers else ""
            park = " (parked)" if headers is parked else ""
            self.assertEqual(line, f"{name} FAILED / HTTP {status}{to}{park}, expected HTTP 200")

    def test_wrong_redirect_and_parking(self):
        answers = {
            "www.example.test": (200, {}),
            "example.test": (302, {"Location": "https://www.example.test/"}),
            "reserved.test": (200, {}),
            "gone.test": ConnectionRefusedError("refused"),
            "www.example.test/server-status": b"<title>Apache Status</title>",
        }
        domains = """ - {name: example.test, site: {name: Example, repo: test/site}}
 - {name: reserved.test, www: false}
 - {name: gone.test, www: false}
"""
        self.assertEqual(
            self.run_test(answers, domains),
            (
                1,
                [
                    "unassigned.invalid ok",
                    "example.test FAILED / HTTP 302 to 'https://www.example.test/', "
                    "expected HTTP 301 to 'https://www.example.test/'",
                    "www.example.test FAILED exposed Apache /server-status",
                    "reserved.test FAILED / HTTP 200, expected HTTP 200 (parked)",
                    "gone.test FAILED / refused",
                ],
            ),
        )


class Status(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        for name in ("sites-available", "sites-enabled", "conf-enabled", "mods-available", "page"):
            (root / name).mkdir()
        self.root = root
        paths = dict(
            APACHE=root,
            RECORD=root / "site-hosting.json",
            EDGE=root / "conf-enabled/site-hosting-edge.conf",
            PARKING_LOG=root / "parking.log",
            PARK=root / "sites-available/000-parking.conf",
            LINK=root / "sites-available/000-parking.conf",
            PAGE=root / "page/index.html",
            PORTS=root / "ports.conf",
            STATUS=root / "mods-available/status.conf",
            SHARED=root / "site-hosting/static-site.conf",
        )
        for name, path in paths.items():
            mock = patch.object(apache, name, path)
            mock.start()
            self.addCleanup(mock.stop)
        apache.PORTS.write_text("Listen 80\n")
        self.assertEqual(self.install(), 0)

    def status(
        self,
        page=None,
        stock=False,
        reinstall=None,
        action="status",
        port=None,
        output=None,
        config=None,
        pages=None,
        remove_listen=None,
        address=None,
        edge=None,
    ):
        options = argparse.Namespace(
            port=port,
            page=page,
            reinstall=reinstall,
            action=action,
            restart=False,
            config=config,
            pages=pages,
            remove_listen=remove_listen,
            address=address,
            edge=edge,
        )
        self.log = output or io.StringIO()
        with contextlib.redirect_stdout(self.log), patch.object(apache, "stock", lambda path: stock):
            return apache.manage(options)

    def test_parking_requests(self):
        self.assertEqual(self.status(), 0)
        self.assertIn("as root", self.log.getvalue())
        long_name = b"x" * 80 + b".test"
        apache.PARKING_LOG.write_bytes(
            b"[time] forgotten.test\n" * 500
            + b"[time] other.test\n" * 300
            + (b"[time] " + long_name + b"\n") * 699
            + b"[time] unsafe\x1b[31m.test"
        )
        self.assertEqual(self.status(), 0)
        lines = self.log.getvalue().splitlines()
        self.assertEqual(
            lines,
            [
                "Parking requests by Host (last 1000):",
                f"  699  '{long_name.decode()}'",
                "  300  'other.test'",
                r"    1  'unsafe\x1b[31m.test'",
            ],
        )
        with patch.object(Path, "open", autospec=True, side_effect=PermissionError):
            with contextlib.redirect_stdout(io.StringIO()) as log:
                apache.parking_requests()
        self.assertIn("as root", log.getvalue())

    def test_operator_vhost(self):
        apache.PARK.write_text("operator vhost")
        apache.PAGE.unlink()
        apache.PAGE.with_name("robots.txt").unlink()
        with patch.object(apache, "probe", return_value=(200, {}, b"")) as probe:
            self.assertEqual(self.status(), apache.KEPT)
            probe.assert_called_once_with(880, "unassigned.invalid", "/")
            self.assertIn("gets HTTP 200 on port 880, expected HTTP 200 (parked)", self.log.getvalue())
            self.assertNotIn(f"--- {apache.PAGE}", self.log.getvalue())
            self.assertNotIn(f"--- {apache.PAGE.with_name('robots.txt')}", self.log.getvalue())
            probe.return_value = (200, {"X-Site-Hosting-Parking": "1"}, b"")
            self.assertEqual(self.status(), apache.KEPT)
            self.assertNotIn("Warning", self.log.getvalue())
            for code in (403, 404, 500):  # the header alone isn't enough
                probe.return_value = (code, {"X-Site-Hosting-Parking": "1"}, b"")
                self.assertEqual(self.status(), apache.KEPT)
                self.assertIn(f"Warning: an unknown name gets HTTP {code} (parked)", self.log.getvalue())
            probe.side_effect = ConnectionRefusedError()
            self.assertEqual(self.status(), apache.KEPT)
            self.assertIn("cannot check", self.log.getvalue())
        self.assertEqual(self.status(reinstall=["000-parking.conf"]), 1)
        self.assertIn(f"--- {apache.PAGE}", self.log.getvalue())

    def test_selective_install(self):
        apache.PARK.write_text("operator vhost")
        apache.STATUS.write_text("changed")
        apache.PORTS.write_text("Listen 80\n")
        apache.PAGE.unlink()
        with (
            patch.object(apache.os, "geteuid", return_value=0, create=True),
            patch.object(apache.subprocess, "run"),
        ):
            self.assertEqual(self.status(reinstall=["status.conf"], action="install"), apache.KEPT)
            self.assertEqual(apache.PORTS.read_text(), "Listen 80\n")
            self.assertEqual(apache.PARK.read_text(), "operator vhost")
            self.assertFalse(apache.PAGE.exists())
            self.assertEqual(apache.STATUS.read_text(), apache.settings(880, None)[apache.STATUS])
            self.assertEqual(self.status(reinstall=["ports.conf", "000-parking.conf"], action="install"), 0)
            self.assertTrue(apache.PAGE.exists())
            self.assertEqual(self.status(), 0)

    def install(self, **options):
        with (
            patch.object(apache.os, "geteuid", return_value=0, create=True),
            patch.object(apache.subprocess, "run"),
        ):
            return self.status(action="install", **options)

    def check_shared_upgrades(self, shipped):
        shared = apache.SHARED
        resource = apache.resource

        def release(name):
            return shipped if name == "apache/static-site.conf" else resource(name)

        with patch.object(apache, "resource", release):
            for version in (1, 2):
                shipped.write_bytes(f"# later release {version}\n".encode())
                self.assertEqual(self.install(), 0)
                self.assertEqual(shared.read_bytes(), shipped.read_bytes())
                self.assertEqual(self.status(), 0)
            shared.write_bytes(b"# mine\n")
            self.assertEqual(self.install(), apache.KEPT)
            self.assertEqual(shared.read_bytes(), b"# mine\n")

    def test_shared_after_older_apply_conf(self):
        shared = apache.SHARED
        for missing in (True, False):
            with self.subTest(missing=missing):
                record = apache.read_record()
                if missing:
                    del record.hashes[shared.name]
                    record.save()
                # Older apply-conf --shared wrote the file but left the record alone.
                shared.write_bytes(apache.resource("apache/static-site.conf").read_bytes())
                self.assertEqual(self.status(), 1)
                self.assertEqual(apache.read_record(), record)
                self.assertEqual(self.install(), 0)
                self.assertEqual(
                    apache.read_record().hashes[shared.name], apache.digest(shared.read_bytes().decode())
                )
                self.assertEqual(self.status(), 0)
                self.check_shared_upgrades(self.root / "shipped.conf")

    def test_shared_record_before_next_install(self):
        shared = apache.SHARED
        shipped = self.root / "shipped.conf"
        for state in ("stale", "missing", "no record"):
            with self.subTest(state=state):
                before = apache.read_record()
                if state == "no record":
                    apache.RECORD.unlink()
                elif state == "missing":
                    del before.hashes[shared.name]
                    before.save()
                shipped.write_bytes(f"# via apply-conf {state}\n".encode())
                shared.write_bytes(shipped.read_bytes())
                apache.record_shared(shipped, reloaded=True)
                expected = apache.Record(None) if state == "no record" else before
                expected.hashes[shared.name] = apache.digest(shipped.read_text())
                self.assertEqual(apache.read_record(), expected)
                if state == "no record":
                    self.assertEqual(set(json.loads(apache.RECORD.read_bytes())), {"hashes"})
                # No intervening apache install with the same shipped file.
                self.check_shared_upgrades(shipped)

    def test_shared_refuses_changed_copy_or_damaged_record(self):
        source = apache.resource("apache/static-site.conf")
        before = apache.RECORD.read_bytes()
        apache.SHARED.write_bytes(b"# changed during review\n")
        with self.assertRaisesRegex(ValueError, "changed during apply-conf"):
            apache.record_shared(source, reloaded=True)
        self.assertEqual(apache.RECORD.read_bytes(), before)
        apache.SHARED.write_bytes(source.read_bytes())
        apache.RECORD.write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "damaged"):
            apache.record_shared(source, reloaded=True)
        self.assertEqual(apache.RECORD.read_bytes(), b"damaged")

    def test_shared_unchanged(self):
        record = apache.read_record()
        record.address, record.edges = "192.0.2.1", ["192.0.2.2"]
        record.parking = {"example.test": "soon"}
        del record.hashes[apache.SHARED.name]
        record.save()
        source = apache.resource("apache/static-site.conf")
        with patch.object(apache.subprocess, "run") as run:
            run.side_effect = subprocess.CalledProcessError(1, "configtest")
            with self.assertRaises(subprocess.CalledProcessError):
                apache.record_shared(source, reloaded=False)
            self.assertEqual(apache.read_record(), record)
            run.side_effect = None
            apache.record_shared(source, reloaded=False)
            record.hashes[apache.SHARED.name] = apache.digest(source.read_bytes().decode())
            self.assertEqual(apache.read_record(), record)
            with patch.object(apache.Record, "save") as save:
                apache.record_shared(source, reloaded=False)
                save.assert_not_called()

    def test_shared_only_record_keeps_port_unknown(self):
        self.install(port=8880)
        apache.RECORD.unlink()
        apache.record_shared(apache.resource("apache/static-site.conf"), reloaded=True)
        with self.assertRaisesRegex(ValueError, "--port"):
            self.install()
        self.assertEqual(self.install(port=8880), 0)
        self.assertEqual(apache.read_record().port, 8880)

    def test_shared_record_message_with_unrelated_edit(self):
        record = apache.read_record()
        del record.hashes[apache.SHARED.name]
        record.save()
        apache.STATUS.write_text("# operator edit\n")
        self.assertEqual(self.status(), 1)
        self.assertIn(f"{apache.RECORD} is missing or out of date", self.log.getvalue())
        self.assertIn(f"Keeping {apache.STATUS}", self.log.getvalue())

    def test_shared_upgrade_respects_later_edits(self):
        current = apache.SHARED.read_bytes()
        old = current.split(b"# The edge on another server,")[0]
        record = apache.read_record()
        del record.hashes[apache.SHARED.name]
        record.save()
        apache.SHARED.write_bytes(old)
        self.assertEqual(self.status(), 1)
        self.assertIn("SITE_HOSTING_EDGES", self.log.getvalue())
        self.assertEqual(self.install(), 0)
        self.assertEqual(apache.SHARED.read_bytes(), current)
        self.assertEqual(self.status(), 0)
        # Once recorded, even reverting to an earlier release is a local edit.
        apache.SHARED.write_bytes(old)
        self.assertEqual(self.install(), apache.KEPT)
        self.assertIn("--reinstall static-site.conf", self.log.getvalue())
        self.assertEqual(apache.SHARED.read_bytes(), old)
        self.assertEqual(self.install(reinstall=["static-site.conf"]), 0)
        self.assertEqual(apache.SHARED.read_bytes(), current)

    def test_edge_on_another_server(self):
        ports, record = apache.PORTS.read_text(), apache.RECORD.read_text()
        self.assertNotIn("address", record)
        text = """servers:
  router: {host: router.test, parts: [edge], address: 192.0.2.1}
  web1: {host: web1.test, parts: [web], address: 192.0.2.10}
domains: [{name: a.test}]
"""
        inventory = self.root / "sites.yaml"
        inventory.write_text(text)
        self.assertEqual(self.status(config=str(inventory)), 1)
        self.assertEqual(self.install(config=str(inventory)), 0)
        conf = apache.EDGE.read_text()
        self.assertIn("\nListen 192.0.2.10:880\n", conf)
        self.assertIn("in { '192.0.2.1', '192.0.2.10', '127.0.0.1' }", conf)
        self.assertEqual(apache.PORTS.read_text(), ports)  # loopback stays, for apache test
        self.assertEqual(self.status(), 0)  # from the record
        self.assertEqual(self.status(address="192.0.2.10", edge=["192.0.2.1"]), 0)
        self.assertEqual(self.status(address="192.0.2.10", edge=["192.0.2.2"]), 1)

        # A new port keeps the old one on both addresses until the edge has switched.
        inventory.write_text(text.replace("192.0.2.10}", "192.0.2.10, port: 8880}"))
        with self.assertRaisesRegex(ValueError, "the inventory has port 8880"):
            self.install(config=str(inventory), port=880)
        self.assertEqual(self.install(config=str(inventory)), 0)
        self.assertIn("Listen 192.0.2.10:8880\nListen 192.0.2.10:880\n", apache.EDGE.read_text())
        self.assertEqual(self.install(remove_listen=880), 0)
        self.assertNotIn(":880\n", apache.EDGE.read_text())

        for options, why in (
            (dict(address="192.0.2.10"), "needs --edge"),
            (dict(edge=["192.0.2.1"]), "needs --address"),
            (dict(address="web1.test", edge=["192.0.2.1"]), "web1.test"),
            (dict(address="127.0.0.1", edge=["192.0.2.1"]), "takes no --edge"),
            (dict(config=str(inventory), address="192.0.2.10"), "cannot be used with --config"),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, why):
                self.install(**options)
        self.assertEqual(self.install(address="127.0.0.1"), 0)
        self.assertFalse(apache.EDGE.exists())
        self.assertNotIn("address", apache.RECORD.read_text())

    def test_edge_with_a_wide_listener(self):
        """Apache can't listen on an address when it has the port on all of them already."""
        apache.PORTS.write_text("Listen 880\n")
        self.assertEqual(self.install(address="192.0.2.10", edge=["192.0.2.1"]), 0)
        self.assertNotIn("Listen", apache.EDGE.read_text())
        self.assertIn("Require all denied", apache.EDGE.read_text())

    def test_named_page_with_operator_vhost(self):
        apache.PARK.write_text("operator vhost")
        apache.PAGE.write_text("old")
        page = self.root / "new.html"
        page.write_text("new")
        self.assertEqual(self.install(page=page), apache.KEPT)
        self.assertIn("Ignoring --page", self.log.getvalue())
        self.assertEqual(apache.PAGE.read_text(), "old")
        self.assertEqual(self.install(page=page, reinstall=["index.html"]), apache.KEPT)
        self.assertNotIn("Ignoring --page", self.log.getvalue())
        self.assertEqual(apache.PAGE.read_text(), "new")
        self.assertEqual(apache.PARK.read_text(), "operator vhost")

    def test_vhost_hint_installs_missing_custom_page(self):
        apache.PARK.write_text("operator vhost")
        apache.PAGE.unlink()
        page = self.root / "my page.html"
        page.write_text("from the client")
        with patch.object(apache, "check_parking"):
            self.assertEqual(self.status(page=page), apache.KEPT)
        hint = next(line for line in self.log.getvalue().splitlines() if "after a review:" in line)
        command = shlex.split(hint.split("after a review: ")[1])
        self.assertEqual(command[:4], ["sudo", "site-hosting", "apache", "install"])
        with (
            patch("sys.argv", command[1:]),
            patch.object(apache.os, "geteuid", return_value=0, create=True),
            patch.object(apache.subprocess, "run"),
            patch.object(cli, "version_label", return_value="test"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(apache.PAGE.read_bytes(), page.read_bytes())

    def test_ports_with_operator_vhost(self):
        for address, reinstall, converted in (
            ("*", None, True),
            ("*:*", None, True),
            ("*:80", None, True),
            ("*:80 *:880", None, True),
            ("*:8880", None, False),
            ("*:80 *:8880", None, False),
            ("*:8880", ["ports.conf"], True),
        ):
            with self.subTest(address=address, reinstall=reinstall):
                apache.RECORD.unlink(missing_ok=True)
                vhost = f"<VirtualHost {address}>\n</VirtualHost>\n"
                apache.PARK.write_text(vhost)
                apache.PORTS.write_text("Listen 80\n")
                self.assertEqual(self.install(port=880, reinstall=reinstall), apache.KEPT)
                self.assertEqual(apache.PARK.read_text(), vhost)
                self.assertEqual("\nListen 127.0.0.1:880\n" in apache.PORTS.read_text(), converted)
                self.assertEqual("\nListen 80\n" in "\n" + apache.PORTS.read_text(), not converted)
                self.assertEqual(f"Keeping {apache.PORTS}" in self.log.getvalue(), not converted)

    def test_default_vhost_follows_ports(self):
        default = self.root / "sites-enabled/000-default.conf"
        target = self.root / "sites-available/000-default.conf"
        target.write_text("<VirtualHost *:80>\n</VirtualHost>\n")
        try:
            default.symlink_to(target)
        except OSError:
            self.skipTest("cannot make symlinks here")
        apache.PORTS.write_text("Listen 80\n")
        apache.STATUS.write_text("changed")
        self.assertEqual(self.install(reinstall=["status.conf"]), apache.KEPT)
        self.assertTrue(default.is_symlink())
        self.assertEqual(self.install(), 0)
        self.assertFalse(default.is_symlink())

    def test_upgrade(self):
        for port in (880, 8880):
            for missing in (True, False):
                apache.RECORD.unlink()
                apache.PARK.write_bytes(apache.OLD_VHOST.format(port=port, root=apache.PAGE.parent).encode())
                if missing:
                    apache.PAGE.unlink()
                else:
                    apache.PAGE.write_bytes(apache.OLD_PAGE.encode())
                self.assertEqual(self.status(port=port), 1)
                self.assertFalse(apache.RECORD.exists())
                self.assertEqual(self.install(port=port), 0)
                self.assertEqual(self.status(), 0)
                self.assertEqual(apache.PAGE.read_bytes(), Path("apache/parking.html").read_bytes())
                self.assertIn("CustomLog", apache.PARK.read_text())
                self.assertEqual(apache.read_record().port, port)
                for path in (apache.PARK, apache.PAGE):
                    self.assertEqual(apache.read_record().hashes[path.name], apache.digest(path.read_text()))

    def test_upgrade_without_record(self):
        # 1.1.0 installed the same files as this release and wrote no record.
        apache.RECORD.unlink()
        self.assertEqual(self.install(port=880), 0)
        for path in (apache.PARK, apache.PAGE):
            self.assertEqual(apache.read_record().hashes[path.name], apache.digest(path.read_text()))
        self.assertEqual(self.install(port=8880), 0)
        template = self.root / "template.html"
        template.write_text("new release")
        with patch.object(apache, "resource", return_value=template):
            self.assertEqual(self.install(), 0)
        self.assertEqual(apache.PAGE.read_text(), "new release")

    def test_first_install_changes_files_of_1_1_0(self):
        config = self.root / "sites.yaml"
        config.write_text(
            "server: {host: server, parking: welcome}\ndomains: [{name: reserved.test, parking: soon}]"
        )
        for page in ("welcome", "soon"):
            (self.root / f"{page}.html").write_text(page)
        choice = {"config": str(config), "pages": self.root}
        page = Path("apache/parking.html").read_bytes()
        for options in (choice, {"port": 8880}, {**choice, "port": 8880}):
            for edited in (False, True):
                with self.subTest(options=options, edited=edited):
                    apache.RECORD.unlink(missing_ok=True)
                    vhost = apache.OLD_VHOST_1_1.format(port=880, root=apache.PAGE.parent, page=apache.PAGE)
                    vhost += "# mine\n" * edited
                    apache.PARK.write_bytes(vhost.encode())
                    apache.PAGE.write_bytes(page)
                    apache.PORTS.write_text("Listen 127.0.0.1:880\n")
                    self.assertEqual(self.install(**options), apache.KEPT if edited else 0)
                    if edited:
                        self.assertEqual(apache.PARK.read_text(), vhost)
                        self.assertEqual(apache.PAGE.read_bytes(), page)
                        continue
                    self.assertEqual(self.status(), 0)
                    self.assertIn(f"<VirtualHost *:{options.get('port', 880)}>", apache.PARK.read_text())
                    self.assertEqual("page=soon" in apache.PARK.read_text(), "config" in options)
                    # The next release may change the vhost again.
                    self.assertTrue(apache.owned(apache.read_record(), apache.PARK, apache.PARK.read_text()))

    def test_status_names_a_missing_record(self):
        apache.RECORD.unlink()
        self.assertEqual(self.status(), 1)
        self.assertIn(f"{apache.RECORD} is missing", self.log.getvalue())
        self.assertEqual(self.install(), 0)
        self.assertEqual(self.status(), 0)
        self.assertNotIn("is missing", self.log.getvalue())

    def test_legacy_files_next_to_a_partial_record(self):
        apache.RECORD.unlink()
        apache.PARK.write_text("operator vhost")
        robots = apache.PAGE.with_name("robots.txt")
        self.assertEqual(self.install(), apache.KEPT)
        for path in (apache.PARK, apache.PAGE, robots):
            self.assertNotIn(path.name, apache.read_record().hashes)
        template = self.root / "template.html"
        template.write_text("new release")
        with patch.object(apache, "resource", return_value=template):
            self.assertEqual(self.install(reinstall=["000-parking.conf"]), 0)
        self.assertEqual(apache.PAGE.read_text(), "new release")
        for path in (apache.PARK, apache.PAGE, robots):
            self.assertEqual(apache.read_record().hashes[path.name], apache.digest(path.read_text()))
        config = self.root / "sites.yaml"
        config.write_text("server: {host: server, parking: welcome}\ndomains: [{name: reserved.test}]")
        (self.root / "welcome.html").write_text("welcome")
        self.assertEqual(self.install(config=str(config), pages=self.root), 0)
        self.assertEqual(apache.PAGE.read_text(), "welcome")

    def test_legacy_texts_with_a_different_recorded_hash(self):
        record = apache.read_record()
        for template in (apache.OLD_VHOST, apache.OLD_VHOST_1_1):
            text = template.format(port=8880, root=apache.PAGE.parent, page=apache.PAGE)
            self.assertTrue(apache.owned(record, apache.PARK, text))
            self.assertFalse(apache.owned(record, apache.PARK, text + "# edited\n"))
        self.assertTrue(apache.owned(record, apache.PAGE, apache.OLD_PAGE))
        self.assertFalse(apache.owned(record, apache.PAGE, apache.OLD_PAGE + "edited"))

    def test_hints_replace_edited_vhost_and_page(self):
        config = self.root / "sites.yaml"
        config.write_text("server: {host: server, parking: welcome}\ndomains: [{name: reserved.test}]")
        (self.root / "welcome.html").write_text("welcome")
        for first in (None, []):
            apache.PARK.write_text("operator vhost")
            apache.PAGE.write_text("mine")
            reinstall = first
            for expected in (apache.KEPT, apache.KEPT, 0)[first is not None :]:
                self.assertEqual(self.install(config=str(config), pages=self.root, reinstall=reinstall), expected)
                if expected:
                    hint = next(line for line in self.log.getvalue().splitlines() if "after a review:" in line)
                    reinstall = shlex.split(hint)[shlex.split(hint).index("--reinstall") + 1 :]
            self.assertEqual(apache.PAGE.read_text(), "welcome")
            self.assertIn("page=welcome", apache.PARK.read_text())

    def test_template_change_and_operator_page(self):
        template = self.root / "template.html"
        template.write_text("new release")
        with patch.object(apache, "resource", return_value=template):
            self.assertEqual(self.status(), 1)
            self.assertEqual(self.install(), 0)
            self.assertEqual(apache.PAGE.read_text(), "new release")
            apache.PAGE.write_text("local change")
            self.assertEqual(self.install(), 0)
            self.assertEqual(apache.PAGE.read_text(), "local change")
            self.assertEqual(self.install(page=template, reinstall=["index.html"]), 0)
        self.assertEqual(self.install(), 0)
        self.assertEqual(apache.PAGE.read_text(), "new release")
        self.assertNotIn("index.html", apache.read_record().hashes)

    def test_port_change(self):
        apache.PORTS.write_bytes(apache.PORTS.read_bytes() + b"Listen 1234\n")
        old = 880
        for port, files in ((8880, ["000-parking.conf"]), (8080, None)):
            self.assertEqual(self.install(port=port, reinstall=files), 0)
            self.assertIn(f"--remove-listen {old}", self.log.getvalue())
            self.assertIn(f"<VirtualHost *:{port} *:{old}>", apache.PARK.read_text())
            self.assertEqual(apache.PORTS.read_text().splitlines().count("Listen 1234"), 1)
            self.assertIn(apache.listener(old), apache.PORTS.read_text())
            self.assertIn(apache.listener(port), apache.PORTS.read_text())
            for _ in range(2):
                self.assertEqual(self.install(), 0)
                self.assertEqual(self.status(), 0)
                self.assertIn(f"--remove-listen {old}", self.log.getvalue())
            with patch.object(apache, "test", return_value=0) as test:
                self.status(action="test")
                self.assertEqual(test.call_args.args[0].port, port)
            self.assertEqual(self.status(remove_listen=old), 1)
            self.assertIn(f"-Listen 127.0.0.1:{old}", self.log.getvalue())
            self.assertIn(apache.listener(old), apache.PORTS.read_text())
            self.assertEqual(self.install(remove_listen=old), 0)
            self.assertNotIn(apache.listener(old), apache.PORTS.read_text())
            self.assertIn(f"<VirtualHost *:{port}>", apache.PARK.read_text())
            self.assertEqual(self.status(), 0)
            old = port
        apache.PARK.write_bytes(apache.PARK.read_bytes() + b"# mine\n")
        before = apache.PORTS.read_bytes()
        self.assertEqual(self.install(port=880), apache.KEPT)
        self.assertEqual(apache.PORTS.read_bytes(), before)
        self.assertEqual(apache.read_record().port, 8080)

    def test_no_cleanup_hint_when_the_vhost_keeps_the_old_port(self):
        apache.PARK.write_text("<VirtualHost *:880>\n</VirtualHost>\n")
        before = apache.PORTS.read_bytes()
        with patch.object(apache, "check_parking"):
            self.assertEqual(self.status(port=8880), apache.KEPT)
        self.assertNotIn("--remove-listen", self.log.getvalue())
        self.assertEqual(self.install(port=8880), apache.KEPT)
        self.assertIn(f"Keeping {apache.PORTS}", self.log.getvalue())
        self.assertNotIn("--remove-listen", self.log.getvalue())
        self.assertEqual(apache.PORTS.read_bytes(), before)
        self.assertEqual(apache.read_record().port, 880)

    def test_unmanaged_listener_stays(self):
        apache.PORTS.write_bytes(b"Listen 127.0.0.1:880\n")
        self.assertEqual(self.install(port=8880), 0)
        with self.assertRaisesRegex(ValueError, "no unedited"):
            self.install(remove_listen=880)
        self.assertIn("Listen 127.0.0.1:880\n", apache.PORTS.read_text())

    def test_only_remove_an_old_listener_after_the_move(self):
        self.install(port=8880)
        before = apache.PORTS.read_bytes()
        for options in (dict(remove_listen=8880), dict(port=880, remove_listen=8880)):
            with self.assertRaisesRegex(ValueError, "installed port"):
                self.install(**options)
        apache.RECORD.unlink()
        with self.assertRaisesRegex(ValueError, "valid record"):
            self.install(port=8880, remove_listen=880)
        self.assertEqual(apache.PORTS.read_bytes(), before)

    def test_missing_or_damaged_record(self):
        self.install(port=8880)
        self.install(remove_listen=880)
        before = apache.PORTS.read_bytes()
        apache.RECORD.unlink()
        for data in (None, "bad", "[]", '{"port":880,"hashes":{"index.html":false}}'):
            if data:
                apache.RECORD.write_text(data)
            for action in ("status", "test", "install", "install"):
                with self.assertRaisesRegex(ValueError, "--port"):
                    self.status(action=action)
            self.assertEqual(apache.PORTS.read_bytes(), before)
        ours = apache.PARK.read_bytes()
        apache.PARK.write_bytes(ours + b"# mine\n")
        self.assertEqual(self.install(port=880), apache.KEPT)
        self.assertIn("<VirtualHost *:8880>", apache.PARK.read_text())
        self.assertEqual(apache.PORTS.read_bytes(), before)
        # An unedited vhost follows an explicit port. Without a record, the old listener stays.
        apache.PARK.write_bytes(ours)
        self.assertEqual(self.install(port=880), 0)
        self.assertIn("<VirtualHost *:880 *:8880>", apache.PARK.read_text())
        self.assertEqual(apache.PORTS.read_bytes(), before + b"\n" + apache.listener(880).encode())

    def test_rollback(self):
        before = {p: p.read_bytes() for p in (apache.RECORD, apache.PORTS, apache.PARK)}
        with (
            patch.object(apache.os, "geteuid", return_value=0, create=True),
            patch.object(apache.subprocess, "run", side_effect=[None, OSError("restart"), None]),
            self.assertRaisesRegex(OSError, "restart"),
        ):
            self.status(action="install", port=8880)
        self.assertNotIn("--remove-listen", self.log.getvalue())
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_replace_page_only_by_name(self):
        apache.PAGE.write_text("mine")
        apache.STATUS.write_text("changed")
        self.assertEqual(self.status(reinstall=[]), 1)
        self.assertNotIn("index.html", self.log.getvalue())
        self.assertEqual(self.status(reinstall=["index.html"]), 1)
        self.assertIn("index.html", self.log.getvalue())

    def test_kept_files(self):
        self.assertEqual(self.status(), 0)
        apache.PAGE.write_text("mine")
        self.assertEqual(self.status(), 0)
        apache.STATUS.write_text("changed")
        self.assertEqual(self.status(), apache.KEPT)
        self.assertEqual(self.status(stock=True), 1)

    def test_inventory_parking(self):
        config = self.root / "sites.yaml"
        default = self.root / "fallback.html"
        other = self.root / "soon.html"
        named = apache.PAGE.with_name("parking-soon.html")
        config.write_text(
            "server: {host: server, parking: fallback}\ndomains:\n"
            " - {name: special.test, parking: soon}\n - {name: alias.test, alias_of: special.test}\n"
        )
        args = dict(config=str(config), pages=self.root)
        default.write_text("the default")
        with self.assertRaisesRegex(FileNotFoundError, "soon.html"):
            self.install(**args)
        self.assertFalse(named.exists())
        other.write_text("coming soon")
        self.assertEqual(self.status(**args), 1)
        self.assertIn("page=soon", self.log.getvalue())
        self.assertFalse(named.exists())
        self.assertEqual(self.install(**args), 0)
        self.assertEqual(self.status(**args), 0)
        self.assertEqual(apache.PAGE.read_text(), "the default")
        self.assertEqual(named.read_text(), "coming soon")
        for name in ("special.test", "alias.test", "www.alias.test", "www.special.test"):
            self.assertIn(" " + name + "\n", apache.PARK.read_text())
        other.unlink()
        default.unlink()
        before = apache.RECORD.read_bytes()
        self.assertEqual(self.install(port=880), 0)
        self.assertEqual(apache.RECORD.read_bytes(), before)
        self.assertEqual(self.install(port=8880), 0)
        self.assertEqual(apache.PARK.read_text().count("<VirtualHost *:8880 *:880>"), 2)
        self.assertEqual(named.read_text(), "coming soon")
        with self.assertRaisesRegex(ValueError, "--page"):
            self.install(page=other)
        config.write_text("server: {host: server}\ndomains: [{name: special.test}]")
        self.assertEqual(self.status(config=str(config)), 1)
        self.assertIn("-coming soon", self.log.getvalue())
        before = apache.RECORD.read_bytes()
        with (
            patch.object(apache.os, "geteuid", return_value=0, create=True),
            patch.object(apache.subprocess, "run", side_effect=OSError("configtest")),
            self.assertRaisesRegex(OSError, "configtest"),
        ):
            self.status(action="install", config=str(config))
        self.assertEqual(apache.RECORD.read_bytes(), before)
        self.assertEqual(named.read_text(), "coming soon")
        self.assertEqual(self.install(config=str(config)), 0)
        self.assertFalse(named.exists())
        self.assertEqual(apache.PAGE.read_bytes(), Path("apache/parking.html").read_bytes())
        self.assertEqual(apache.read_record().parking, {})

    def test_launch_of_parked_name(self):
        config = self.root / "sites.yaml"
        (self.root / "soon.html").write_text("soon")
        alias = " - {name: alias.test, alias_of: special.test}\n"
        config.write_text(
            "server: {host: server}\ndomains:\n - {name: special.test, parking: soon}\n"
            " - {name: other.test, parking: soon}\n" + alias
        )
        self.assertEqual(self.install(config=str(config), pages=self.root), 0)
        config.write_text(
            "server: {host: server}\ndomains:\n - {name: special.test, site: {name: S, repo: test/site}}\n"
            " - {name: other.test, parking: soon}\n" + alias
        )
        inventory = load(str(config))
        site = inventory.domains["special.test"]
        for launch in (lambda: ops.plan(inventory, site), lambda: ops.apply(inventory, ["special.test"])):
            with (
                patch.object(ops, "root_command", return_value=[]),
                patch.object(ops.subprocess, "run") as run,
                self.assertRaisesRegex(ValueError, "special.test, .*alias.test.*apache install --config"),
            ):
                launch()
            run.assert_not_called()
        apache.refuse_parked(["unrelated.test"])
        self.assertEqual(self.install(config=str(config), pages=self.root), 0)
        apache.refuse_parked(ops.site_names(inventory, site))
        with self.assertRaisesRegex(ValueError, "other.test"):
            apache.refuse_parked(["other.test"])
        apache.PARK.write_text("operator vhost")  # the record still has the name, the vhost doesn't
        apache.refuse_parked(["other.test"])

    def test_parking_alias_continuations(self):
        apache.PARK.write_text(
            "ServerAlias first.test \\\n    \"SECOND.TEST\" \\\n    'third.test'\n# ServerAlias unrelated.test\n"
        )
        with self.assertRaisesRegex(ValueError, r"parking page for second\.test, third\.test"):
            apache.refuse_parked(["second.test", "third.test"])
        apache.refuse_parked(["unrelated.test"])

    def test_unpaired_quote_does_not_block_unrelated_sites(self):
        for directive in ("ServerName", "ServerAlias"):
            with self.subTest(directive=directive):
                apache.PARK.write_text(f'{directive} "parked.test\n')
                apache.refuse_parked(["unrelated.test"])
                with self.assertRaisesRegex(ValueError, r"parking page for parked\.test"):
                    apache.refuse_parked(["parked.test"])

    def test_kept_vhost_blocks_launch_after_clearing_parking(self):
        config = self.root / "sites.yaml"
        config.write_text("server: {host: server}\ndomains: [{name: special.test, parking: soon}]")
        (self.root / "soon.html").write_text("soon")
        self.assertEqual(self.install(config=str(config), pages=self.root), 0)
        apache.PARK.write_text(apache.PARK.read_text() + "# local edit\n")
        config.write_text(
            "server: {host: server}\ndomains: [{name: special.test, site: {name: S, repo: test/site}}]"
        )
        inventory = load(str(config))
        site = inventory.domains["special.test"]
        self.assertEqual(self.install(config=str(config)), apache.KEPT)
        self.assertEqual(apache.read_record().parking, {})
        with (
            patch.object(ops, "root_command", return_value=[]),
            patch.object(ops, "terminal"),
            patch.object(ops.subprocess, "run") as run,
        ):
            for launch in (lambda: ops.plan(inventory, site), lambda: ops.apply(inventory, [site.name])):
                with self.assertRaisesRegex(ValueError, r"special\.test.*--reinstall 000-parking\.conf"):
                    launch()
            run.assert_not_called()
            apache.RECORD.unlink()
            apache.PARK.write_text("ServerAlias other.test WWW.SPECIAL.TEST\n")
            with self.assertRaisesRegex(ValueError, "www.special.test"):
                ops.apply(inventory, [site.name])
            apache.PARK.write_text("ServerAlias other.test\n")
            self.assertEqual(ops.apply(inventory, [site.name]), 0)
            run.assert_called_once()

    def test_page_sources(self):
        config = self.root / "sites.yaml"
        config.write_text("server: {host: server}\ndomains: [{name: special.test, parking: soon}]")
        with self.assertRaisesRegex(ValueError, "--config"):
            self.install(pages=self.root)
        with self.assertRaisesRegex(ValueError, "--pages"):
            self.install(config=str(config))
        with self.assertRaisesRegex(ValueError, "--page"):
            self.install(config=str(config), page=self.root / "other.html")
        source = self.root / "soon.html"
        source.write_text("soon")
        self.assertEqual(self.install(config=str(config), pages=self.root), 0)
        self.assertEqual(apache.PAGE.read_bytes(), Path("apache/parking.html").read_bytes())
        self.assertIn('Parking "1"', apache.PARK.read_text())
        named = apache.PAGE.with_name("parking-soon.html")
        named.write_text("edited")
        self.assertEqual(self.install(config=str(config), pages=self.root), apache.KEPT)
        self.assertEqual(named.read_text(), "edited")
        named.unlink()
        with self.assertRaisesRegex(ValueError, "missing recorded"):
            self.install()
        self.assertEqual(self.install(config=str(config), pages=self.root), 0)
        self.assertEqual(named.read_text(), "soon")

    def test_missing_recorded_page_with_kept_vhost(self):
        config = self.root / "sites.yaml"
        config.write_text("server: {host: server}\ndomains: [{name: special.test, parking: soon}]")
        (self.root / "soon.html").write_text("soon")
        self.assertEqual(self.install(config=str(config), pages=self.root), 0)
        named = apache.PAGE.with_name("parking-soon.html")
        named.unlink()
        apache.PARK.write_text("operator vhost")
        apache.PAGE.write_text("operator page")
        before = apache.RECORD.read_bytes()
        with patch.object(apache, "check_parking"):
            self.assertEqual(self.status(), apache.KEPT)
        self.assertEqual(self.install(), apache.KEPT)
        self.assertEqual(apache.RECORD.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "missing recorded"):
            self.install(reinstall=["000-parking.conf"])
        config.write_text("server: {host: server}\ndomains: [{name: special.test}]")
        with patch.object(apache, "check_parking"):
            self.assertEqual(self.status(config=str(config)), 1)
        self.assertIn("Clearing recorded parking choices", self.log.getvalue())
        self.assertEqual(apache.RECORD.read_bytes(), before)
        self.assertEqual(self.install(config=str(config)), apache.KEPT)
        self.assertEqual(apache.read_record().parking, {})
        self.assertEqual(apache.PARK.read_text(), "operator vhost")
        self.assertEqual(apache.PAGE.read_text(), "operator page")
        self.assertFalse(named.exists())
        self.assertEqual(self.install(reinstall=["000-parking.conf"]), 0)
        self.assertNotIn("page=soon", apache.PARK.read_text())

    def test_latin1_output(self):
        page = self.root / "page.html"
        page.write_bytes("Here\u2019s caf\u00e9\r\n".encode())
        for command, code in ((self.status, 1), (self.install, 0)):
            output = io.BytesIO()
            with io.TextIOWrapper(output, encoding="latin-1", write_through=True) as log:
                self.assertEqual(command(page=page, output=log), code)
                self.assertIn(b"Here\\u2019s caf\xe9", output.getvalue())
        self.assertEqual(apache.PAGE.read_bytes(), page.read_bytes())

    def test_parking_page(self):
        self.assertEqual(apache.PAGE.read_bytes(), Path("apache/parking.html").read_bytes())
        custom = self.root / "custom.html"
        custom.write_text("My own page")
        self.assertEqual(self.install(page=custom), 0)
        self.assertEqual(apache.PAGE.read_text(), "My own page")

    def test_blank_line_before_the_default_listener(self):
        # As in the distribution's own file. The comment sign belongs on the directive.
        for line in ("Listen 80", "  Listen\t80 http", "Listen 0.0.0.0:80"):
            apache.PORTS.write_text(f"# text\n\n{line}\n\nListen 127.0.0.1:880\n")
            self.assertEqual(
                apache.settings(880, None)[apache.PORTS], f"# text\n\n# {line}\n\nListen 127.0.0.1:880\n"
            )

    def test_listener_elsewhere(self):
        (self.root / "conf-enabled/port.conf").write_text("Listen 127.0.0.1:880\n")
        apache.PORTS.write_text("Listen 80\n")
        self.assertEqual(apache.settings(880, None)[apache.PORTS], "# Listen 80\n")
        (self.root / "conf-enabled/port.conf").unlink()
        apache.PORTS.write_text("Listen 880 http\n")
        with contextlib.redirect_stdout(io.StringIO()) as log:
            self.assertEqual(apache.settings(880, None)[apache.PORTS], "Listen 880 http\n")
        self.assertIn("other hosts", log.getvalue())
        apache.PORTS.write_text("Listen 8800\n")
        self.assertIn("Listen 127.0.0.1:880\n", apache.settings(880, None)[apache.PORTS])


if __name__ == "__main__":
    unittest.main()
