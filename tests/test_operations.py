import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from site_hosting import checks
from site_hosting import operations as ops
from site_hosting.sites import parse


class Operations(unittest.TestCase):
    def test_sudo_read_failure(self):
        inventory = parse("server: {host: server}\ndomains:\n - {name: live.test, site: {name: L, repo: a/l}}")
        with (
            patch("os.geteuid", return_value=1000, create=True),
            patch("shutil.which", return_value="sudo"),
            patch.object(checks, "site_owner", return_value="publisher"),
            patch("sys.stdin.isatty", return_value=True),
            patch.object(ops, "terminal"),
            patch("subprocess.run") as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            run.return_value.returncode = 1
            run.return_value.stderr = b"sudo: a password is required"
            self.assertEqual(ops.check(inventory, [], "deploy", as_json=True), 2)
            self.assertEqual(run.call_args.args[0][:3], ["sudo", "-n", "runuser"])
            with self.assertRaises(PermissionError):
                ops.apply(inventory, [])
            self.assertEqual(run.call_args.args[0][:2], ["sudo", "runuser"])
            for warning in (b"", b"sudo: unable to resolve host server\n"):
                run.return_value.stderr = (
                    warning + b"cat: /var/www/live.test/live.test.conf: No such file or directory"
                )
                self.assertEqual(ops.apply(inventory, []), 0)
            self.assertEqual(run.call_count, 4)

    def test_plan_wants_the_edge_in_dns(self):
        """A name of a site behind an edge on another server must lead there, not to this server."""
        inventory = parse("""servers:
  router: {host: router.test, parts: [edge], address: 10.0.0.1}
  web1: {host: web1.test, parts: [web], address: 10.0.0.2}
domains:
  - {name: live.test, www: false, site: {name: L, repo: a/l}}
""").narrow("web")
        hosts = {"router.test": "192.0.2.1", "web1.test": "192.0.2.2"}
        with (
            patch.object(ops, "runtime"),
            patch.object(ops, "SHARED"),
            patch.object(ops, "output", return_value="192.0.2.2"),
            patch.object(ops, "request") as request,
            patch.object(ops, "Path"),
            patch.object(ops.shutil, "which", return_value="gh"),
            patch.object(ops.apache, "refuse_parked"),
            patch("subprocess.run") as run,
            patch("socket.getaddrinfo", side_effect=lambda name, *_, **__: [(0, 0, 0, "", (hosts[name], 0))]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            run.return_value.returncode = 0
            run.return_value.stderr = "successfully authenticated"
            hosts["live.test"] = "192.0.2.2"
            with self.assertRaisesRegex(ValueError, "check DNS for live.test: expected router.test"):
                ops.plan(inventory, inventory.primary("live.test"))
            request.assert_not_called()
            hosts["live.test"] = "192.0.2.1"
            ops.plan(inventory, inventory.primary("live.test"))
            request.assert_called_once_with("live.test")

    def test_starter_port(self):
        """The vhosts of a new site answer on the port where the edge asks."""
        text = "servers:\n  router: {host: r.test, parts: [edge], address: 10.0.0.1}\n  web1: {host: w.test, parts: [web]WHERE}\n"
        text += "domains: [{name: live.test, site: {name: L, repo: a/l}}]"
        one = "server: {host: server}\ndomains: [{name: live.test, site: {name: L, repo: a/l}}]"
        for inventory, port in (
            (text.replace("WHERE", ", address: 10.0.0.2, port: 888"), 888),
            (text.replace("WHERE", ", address: 10.0.0.2"), 880),
            (text.replace("WHERE", ""), 880),
            (one, 880),
        ):
            with self.subTest(inventory), tempfile.TemporaryDirectory() as tmp:
                parsed = parse(inventory).narrow("web")

                def run(*args):
                    if args[0] == sys.executable:
                        subprocess.run(args, check=True, stdout=subprocess.DEVNULL)

                with patch.object(ops, "run", run), patch.object(ops, "confirm"):
                    ops.starter(parsed, parsed.primary("live.test"), Path(tmp), None)
                conf = (Path(tmp) / "live.test.conf").read_text("utf-8")
                self.assertEqual(conf.count(f"<VirtualHost *:{port}>"), 2)
                for name in ("live.test.conf", "README.md"):
                    self.assertEqual(
                        set(re.findall(r":(88\d)", (Path(tmp) / name).read_text("utf-8"))), {str(port)}
                    )

    def test_missing_site_directory(self):
        inventory = parse("server: {host: server}\ndomains:\n - {name: live.test, site: {name: L, repo: a/l}}")
        with (
            patch.object(ops, "root_command", return_value=[]),
            patch.object(checks, "site_owner", side_effect=FileNotFoundError),
            patch("subprocess.run") as run,
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(ops.apply(inventory, []), 0)
            self.assertIn("no conf deployed yet", log.getvalue())
            run.assert_not_called()

    def test_read_as_site_owner(self):
        inventory = parse("server: {host: server}\ndomains:\n - {name: live.test, site: {name: L, repo: a/l}}")
        domain = inventory.primary("live.test")
        with (
            patch.object(checks, "site_owner", return_value="publisher") as owner,
            patch("subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = b"the conf"
            self.assertEqual(checks.deployed(domain, "live.test.conf", []), b"the conf")
            directory = Path("/var/www/live.test")
            owner.assert_called_once_with(directory)
            self.assertEqual(
                run.call_args.args[0],
                ["runuser", "-u", "publisher", "--", "env", "LC_ALL=C", "cat", "--", directory / "live.test.conf"],
            )

    def test_unreadable_site_is_an_error(self):
        inventory = parse("server: {host: server}\ndomains:\n - {name: live.test, site: {name: L, repo: a/l}}")
        domain = inventory.primary("live.test")
        with (
            patch.object(checks, "site_owner", return_value="publisher"),
            patch("subprocess.run") as run,
            patch.object(ops, "root_command", return_value=["sudo"]),
        ):
            run.return_value.returncode = 1
            for message in (
                "cat: live.test.conf: Permission denied",
                "runuser: user publisher does not exist",
                "runuser: failed to execute env: No such file or directory",
            ):
                run.return_value.stderr = ("sudo: warning\n" + message).encode()
                with self.assertRaisesRegex(checks.SiteReadError, message):
                    ops.apply(inventory, [])
                for area in ("vhost", "deploy"):
                    result = checks.local(domain, area, ["sudo", "-n"])
                    self.assertEqual(result.code, 2)
                    self.assertIn(message, result.message)
                    self.assertIn("permissions", result.fix)

            run.side_effect = FileNotFoundError("runuser")
            with self.assertRaisesRegex(checks.SiteReadError, "runuser"):
                ops.apply(inventory, [])

    def test_batch_with_passwordless_sudo(self):
        inventory = parse("server: {host: server}\ndomains:\n - {name: live.test, site: {name: L, repo: a/l}}")
        with (
            patch("os.geteuid", return_value=1000, create=True),
            patch("shutil.which", return_value="sudo"),
            patch("sys.stdin.isatty", return_value=False),
            patch.object(ops, "deployed") as read,
            patch.object(ops, "conf_current", return_value=True) as current,
            patch("subprocess.run") as run,
        ):
            self.assertEqual(ops.apply(inventory, []), 0)
            self.assertEqual(read.call_args.args[2], ["sudo", "-n"])
            current.return_value = False
            with self.assertRaisesRegex(ValueError, "terminal"):
                ops.apply(inventory, [])
            run.assert_not_called()

    def test_no_sudo_prompt_in_batch(self):
        with (
            patch("os.geteuid", return_value=1000, create=True),
            patch("shutil.which", return_value="sudo"),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch.dict(os.environ, SITE_HOSTING_BATCH="1"),
            patch("subprocess.run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "terminal"):
                ops.apply(None, [], shared=True)
            with patch.dict(os.environ, SITE_HOSTING_BATCH=""), patch("sys.stdin.isatty", return_value=False):
                with self.assertRaisesRegex(ValueError, "terminal"):
                    ops.apply(None, [], shared=True)
            run.assert_not_called()

    def test_apply_skips_undeployed_sites(self):
        inventory = parse(
            "server: {host: server}\ndomains:\n"
            " - {name: pending.test, site: {name: P, repo: a/p}}\n"
            " - {name: live.test, site: {name: L, repo: a/l}}\n"
        )

        def deployed(domain, name, prefix):
            if domain.name == "pending.test":
                raise FileNotFoundError(name)

        with (
            patch.object(ops, "root_command", lambda: []),
            patch.object(ops, "terminal"),
            patch.object(ops, "deployed", deployed),
            patch.object(ops, "conf_current", lambda *a: False),
            patch("subprocess.run") as run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(ops.apply(inventory, []), 0)
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["live.test"])

    def test_dispatch_waits_for_a_new_workflow(self):
        answers = [None, '[{"databaseId": 1, "headSha": "abc", "conclusion": null, "event": "push"}]', ""]
        with patch.object(ops, "run"), patch.object(ops.time, "sleep"):
            ops.dispatch(lambda *a, **k: answers.pop(0), "a/b", "deploy.yml", "abc", push="folder")
        self.assertEqual(answers, [])


if __name__ == "__main__":
    unittest.main()
