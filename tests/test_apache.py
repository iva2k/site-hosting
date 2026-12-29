import argparse
import contextlib
import io
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from site_hosting import apache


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
            self.assertIn("unassigned.invalid", apache.names(argparse.Namespace(config=apache.DEFAULT)))
            with self.assertRaises(OSError):
                apache.names(argparse.Namespace(config=""))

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
            PARK=root / "sites-available/000-parking.conf",
            LINK=root / "sites-available/000-parking.conf",
            PAGE=root / "page/index.html",
            PORTS=root / "ports.conf",
            STATUS=root / "mods-available/status.conf",
        )
        for name, path in paths.items():
            mock = patch.object(apache, name, path)
            mock.start()
            self.addCleanup(mock.stop)
        apache.PORTS.write_text("Listen 80\n")
        for path, text in apache.settings(880, None).items():
            path.write_bytes(text.encode())

    def status(self, page=None, stock=False, reinstall=None, action="status", port=880):
        options = argparse.Namespace(port=port, page=page, reinstall=reinstall, action=action, restart=False)
        self.log = io.StringIO()
        with contextlib.redirect_stdout(self.log), patch.object(apache, "stock", lambda path: stock):
            return apache.install(options)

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

    def test_old_page_hint(self):
        hint = "--reinstall 000-parking.conf index.html"
        apache.PAGE.write_bytes(apache.OLD_PAGE.encode())
        self.assertEqual(self.status(), 0)
        self.assertIn(hint, self.log.getvalue())
        old = apache.OLD_VHOST.format(port=880, root=apache.PAGE.parent)
        with patch.object(apache, "check_parking"):
            # An operator's own vhost next to the old page: the hint would replace it.
            for custom in ("operator vhost", old + "# mine\n"):
                apache.PARK.write_text(custom)
                self.assertEqual(self.status(), apache.KEPT)
                self.assertNotIn("release 1.0.0", self.log.getvalue())
                self.assertEqual(self.install(), apache.KEPT)
                self.assertNotIn("release 1.0.0", self.log.getvalue())
                self.assertEqual(apache.PARK.read_text(), custom)
            apache.PARK.write_text(old)
            self.assertEqual(self.status(), apache.KEPT)
        self.assertIn(hint, self.log.getvalue())
        self.assertEqual(self.install(reinstall=["000-parking.conf", "index.html"]), 0)
        self.assertNotIn(hint, self.log.getvalue())
        self.assertEqual(self.status(), 0)
        self.assertNotIn(hint, self.log.getvalue())

    def test_hints_are_complete_commands(self):
        command = "sudo site-hosting apache install --port 8880 "
        for path, text in apache.settings(8880, None).items():
            path.write_bytes(text.encode())
        apache.PARK.write_text(apache.OLD_VHOST.format(port=8880, root=apache.PAGE.parent))
        apache.PAGE.write_bytes(apache.OLD_PAGE.encode())
        apache.STATUS.write_text("changed")
        with patch.object(apache, "check_parking"):
            self.assertEqual(self.status(port=8880), apache.KEPT)
            lines = self.log.getvalue().splitlines()
            for files in ("status.conf", "000-parking.conf", "000-parking.conf index.html"):
                self.assertTrue(
                    any(line.endswith(": " + command + "--reinstall " + files) for line in lines), files
                )
            # Without --page, the command would write the packaged page.
            page = self.root / "my page.html"
            page.write_text("mine")
            write = command + shlex.join(["--page", str(page), "--reinstall", "index.html"])
            self.assertEqual(self.status(port=8880, page=page), apache.KEPT)
            self.assertIn(f"anyway: {write}\n", self.log.getvalue())
        self.install(port=8880, reinstall=["000-parking.conf"])
        self.assertEqual(self.status(port=8880, page=page), apache.KEPT)
        self.assertIn(f"review: {write}\n", self.log.getvalue())

    def test_hint_for_another_port(self):
        for path, text in apache.settings(8880, None).items():
            path.write_bytes(text.encode())
        apache.PORTS.write_text("Listen 127.0.0.1:8880\n")
        with patch.object(apache, "check_parking"):
            self.assertEqual(self.status(port=8880), 0)
            self.assertNotIn("Warning", self.log.getvalue())
            self.assertEqual(self.status(), 1)
        # Replacing the vhost alone would leave it on a port without a listener.
        files = ["ports.conf", "000-parking.conf"]
        command = "sudo site-hosting apache install --port 880 --reinstall " + " ".join(files)
        self.assertIn(f"review: {command}\n", self.log.getvalue())
        self.assertIn("is for port 8880, and Apache has no Listen for port 880", self.log.getvalue())
        self.assertIn("add --port 8880", self.log.getvalue())
        self.assertEqual(self.install(reinstall=files), 0)
        self.assertIn("Listen 127.0.0.1:880\n", apache.PORTS.read_text())
        self.assertIn("<VirtualHost *:880>", apache.PARK.read_text())
        # With a listener, only the vhost is named.
        apache.PARK.write_text("operator vhost")
        with patch.object(apache, "check_parking"):
            self.assertEqual(self.status(), apache.KEPT)
        self.assertIn("--port 880 --reinstall 000-parking.conf\n", self.log.getvalue())
        self.assertNotIn("Warning", self.log.getvalue())

    def test_missing_page_of_old_vhost(self):
        old = apache.OLD_VHOST.format(port=880, root=apache.PAGE.parent)
        packaged = apache.PAGE.read_text()
        custom = self.root / "custom.html"
        custom.write_text("custom")
        with patch.object(apache, "check_parking"):
            for page, text in ((None, packaged), (custom, "custom")):
                apache.PARK.write_text(old)
                apache.PAGE.unlink()
                self.assertEqual(self.status(page=page), 1)
                self.assertEqual(self.install(page=page), apache.KEPT)
                self.assertNotIn("Ignoring --page", self.log.getvalue())
                self.assertEqual(apache.PAGE.read_text(), text)
                self.assertEqual(apache.PARK.read_text(), old)
                self.assertEqual(self.status(), apache.KEPT)
            # An operator's own vhost may not use the page at all.
            apache.PARK.write_text(old + "# mine\n")
            apache.PAGE.unlink()
            self.assertEqual(self.install(), apache.KEPT)
            self.assertFalse(apache.PAGE.exists())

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

    def test_parking_page(self):
        self.assertEqual(apache.PAGE.read_bytes(), Path("apache/parking.html").read_bytes())
        custom = self.root / "custom.html"
        custom.write_text("My own page")
        self.assertEqual(apache.settings(880, custom)[apache.PAGE], "My own page")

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
