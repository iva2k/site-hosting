import argparse
import contextlib
import io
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

    def test_no_inventory(self):
        options = argparse.Namespace(config=None, port=880)
        with patch.object(apache, "load", side_effect=FileNotFoundError):
            self.assertEqual(
                apache.test_hosts(options, self.listing),
                {"unassigned.invalid": None, "parking.invalid": None, "www.example.test": "", "example.test": ""},
            )
            options.config = apache.DEFAULT
            with self.assertRaises(FileNotFoundError):
                apache.test_hosts(options, self.listing)
        self.assertEqual(apache.vhosts(self.listing, 8080), {"other.test": None, "another.test": None})

    def test_other_addresses(self):
        other = """10.0.0.5:880 is a NameVirtualHost
         default server internal.test (/etc/apache2/internal.conf:1)
         port 880 namevhost internal.test (/etc/apache2/internal.conf:1)
                 alias inside.test
[::1]:880 six.test (/etc/apache2/six.conf:1)
"""
        expected = {"parking.invalid": None, "www.example.test": "", "example.test": ""}
        self.assertEqual(apache.vhosts(other + self.listing, 880), expected)
        self.assertEqual(apache.vhosts(self.listing + other, 880), expected)
        # The exact address hides the vhosts of *, so the test fails for them.
        exact = "127.0.0.1:880 local.test (/etc/apache2/local.conf:1)\n"
        hidden = {"local.test": None, "parking.invalid": "", "www.example.test": "", "example.test": ""}
        self.assertEqual(apache.vhosts(exact + self.listing, 880), hidden)
        self.assertEqual(apache.vhosts(self.listing + exact, 880), hidden)
        # A name that the exact address has too is not hidden.
        both = exact.replace("local.test", "parking.invalid")
        self.assertEqual(apache.vhosts(both + self.listing, 880), expected)
        with self.assertRaises(ValueError):
            apache.vhosts(other, 880)

    def test_any_port(self):
        site = "*:* site.test (/etc/apache2/any.conf:1)\n"
        park = "*:880 parking.invalid (/etc/apache2/parking.conf:1)\n"
        self.assertEqual(apache.vhosts(site, 880), {"site.test": None})
        # Apache hides the site behind *:880, whatever the order. It is not parking, so the test fails for it.
        for listing in (site + park, park + site):
            self.assertEqual(apache.vhosts(listing, 880), {"parking.invalid": None, "site.test": ""})
        self.assertEqual(apache.vhosts(site + park + park.replace("*:880", "*:*"), 880)["parking.invalid"], None)
        local = "127.0.0.1:* local.test (/etc/apache2/local.conf:1)\n"
        self.assertEqual(
            apache.vhosts(site + park + local, 880), {"local.test": None, "parking.invalid": "", "site.test": ""}
        )
        named = """*:* is a NameVirtualHost
         default server parking.invalid (/etc/apache2/parking.conf:1)
         port * namevhost parking.invalid (/etc/apache2/parking.conf:1)
         port * namevhost site.test (/etc/apache2/any.conf:1)
                 alias www.site.test
"""
        expected = {"parking.invalid": None, "site.test": "", "www.site.test": ""}
        self.assertEqual(apache.vhosts(named, 880), expected)

    def test_forwarded_https(self):
        with patch.object(apache.http.client, "HTTPConnection") as connection:
            apache.probe(880, "example.test", "/")
            connection.return_value.request.assert_called_once_with(
                "GET", "/", headers={"Host": "example.test", "X-Forwarded-Proto": "https"}
            )

    def test_page_is_ascii(self):
        # install() prints the page's diff, also where the locale isn't UTF-8.
        self.assertTrue(Path("apache/parking.html").read_bytes().isascii())

    def test_redirect_loop(self):
        for location in (
            "https://www.example.test/",
            "https://WWW.example.test",
            "https://www.example.test:443/",
            "http://www.example.test/",
            "http://www.example.test",
            "http://www.example.test:80/",
            "/",
        ):
            self.assertEqual(apache.redirect_name("www.example.test", location), "www.example.test", location)
        for location in (
            "http://www.example.test/en/",
            "https://www.example.test/en/",
            "https://www.example.test:8443/",
            "https://www.example.test/?en",
            "/en/",
        ):
            self.assertIsNone(apache.redirect_name("www.example.test", location), location)
        for location in ("https://example.test/", "http://EXAMPLE.test"):
            self.assertEqual(apache.redirect_name("www.example.test", location), "example.test", location)

        def probe(port, name, url):
            if name.endswith("example.test"):
                return 301, {"Location": "https://www.example.test/"}, b""
            return 200, {"X-Site-Hosting-Parking": "1"}, b""

        with (
            patch.object(apache, "load", side_effect=FileNotFoundError),
            patch.object(apache.subprocess, "run"),
            patch.object(apache.subprocess, "check_output", return_value=self.listing),
            patch.object(apache.socket, "create_connection"),
            patch.object(apache, "probe", probe),
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(apache.test(argparse.Namespace(config=None, port=880)), 1)
        self.assertEqual(
            log.getvalue().splitlines(),
            [
                "unassigned.invalid ok",
                "parking.invalid ok",
                "www.example.test FAILED / HTTP 301 redirects to itself",
                "example.test ok",
            ],
        )

    def redirects(self, locations):
        """Run the test without an inventory on sites that only redirect."""

        def probe(port, name, url):
            if name in locations:
                return 301, {"Location": locations[name]}, b""
            return 200, {"X-Site-Hosting-Parking": "1"}, b""

        hosts = {"unassigned.invalid": None, **dict.fromkeys(locations, "")}
        with (
            patch.object(apache, "test_hosts", return_value=hosts),
            patch.object(apache.subprocess, "run"),
            patch.object(apache.subprocess, "check_output", return_value=self.listing),
            patch.object(apache.socket, "create_connection"),
            patch.object(apache, "probe", probe),
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            code = apache.test(argparse.Namespace(config=None, port=880))
        return code, log.getvalue().splitlines()

    def test_redirect_loop_through_names(self):
        self.assertEqual(
            self.redirects(
                {
                    "a.test": "https://b.test/",
                    "b.test": "http://c.test/",
                    "c.test": "https://a.test/",
                    "into-loop.test": "https://a.test/",
                    "elsewhere.test": "https://not-here.test/",
                }
            ),
            (
                1,
                [
                    "unassigned.invalid ok",
                    "a.test FAILED / HTTP 301 redirects in a loop through b.test",
                    "b.test FAILED / HTTP 301 redirects in a loop through c.test",
                    "c.test FAILED / HTTP 301 redirects in a loop through a.test",
                    "into-loop.test ok",
                    "elsewhere.test ok",
                ],
            ),
        )

    def test_invalid_location(self):
        self.assertEqual(
            self.redirects(
                {"host.test": "http://[bad/", "port.test": "http://port.test:x/", "later.test": "https://x.test/"}
            ),
            (
                1,
                [
                    "unassigned.invalid ok",
                    "host.test FAILED / HTTP 301 with an invalid Location 'http://[bad/'",
                    "port.test FAILED / HTTP 301 with an invalid Location 'http://port.test:x/'",
                    "later.test ok",
                ],
            ),
        )

    def test_results(self):
        options = argparse.Namespace(config="tests/sites.yaml", port=880)
        parked = {"X-Site-Hosting-Parking": "1"}

        def probe(port, name, url):
            if name == "unassigned.invalid":
                return 200, parked, b"Reserved"
            if name == "example.test":
                return 301, {"Location": "https://wrong.test/"}, b""
            return 200, {}, b"<title>Apache Status</title>" if url == "/server-status" else b""

        with (
            patch.object(apache.subprocess, "run"),
            patch.object(apache.subprocess, "check_output", return_value=self.listing),
            patch.object(apache.socket, "create_connection"),
            patch.object(apache, "probe", probe),
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(apache.test(options), 1)
        self.assertEqual(
            log.getvalue().splitlines(),
            [
                "unassigned.invalid ok",
                "example.test FAILED / HTTP 301",
                "www.example.test FAILED exposed Apache /server-status",
            ],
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

    def status(self, page=None, stock=False, reinstall=None, action="status"):
        options = argparse.Namespace(port=880, page=page, reinstall=reinstall, action=action, restart=False)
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
            self.assertIn("without X-Site-Hosting-Parking", self.log.getvalue())
            self.assertNotIn(f"--- {apache.PAGE}", self.log.getvalue())
            self.assertNotIn(f"--- {apache.PAGE.with_name('robots.txt')}", self.log.getvalue())
            probe.return_value = (200, {"X-Site-Hosting-Parking": "1"}, b"")
            self.assertEqual(self.status(), apache.KEPT)
            self.assertNotIn("Warning", self.log.getvalue())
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
        with patch.object(apache, "check_parking_header"):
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
