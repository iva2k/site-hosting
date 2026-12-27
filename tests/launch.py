"""Exercise launch and retry state transitions without opening a real GitHub session."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from site_hosting import operations as ops
from site_hosting.sites import parse


class GitHub:
    def __init__(self):
        self.calls = []
        self.exists = False
        self.private = True
        self.sha = None
        self.env = False
        self.secrets = set()
        self.ssh_user = None
        self.events = []
        self.fail = None

    def __call__(self, *args, data=None, optional=False):
        self.calls.append(args)
        if self.fail == args[:2]:
            raise ValueError("stopped")
        if args[0] == "api":
            if args[1] == "user":
                return "test"
            if args[1] == "-X":
                self.env = True
            if args[1].endswith("/branches"):
                return "[{}]" if self.sha else "[]"
            if args[1].endswith("/main"):
                return self.sha
            if args[1].endswith("/production"):
                return "{}" if self.env else None
            if self.exists:
                return json.dumps({"permissions": {"push": True}, "private": self.private})
            return None
        if args[0] == "repo":
            self.exists = True
        if args[0] == "secret":
            assert self.env and data
            self.secrets.add(args[2])
            if args[2] == "SSH_USER":
                self.ssh_user = data.decode()
        if args[:2] == ("run", "list"):
            return json.dumps(self.events)
        if args[0] == "workflow":
            self.event("workflow_dispatch")
        if args[:2] == ("run", "watch"):
            self.events[-1]["conclusion"] = "success"

    def event(self, event):
        assert self.secrets == {"SSH_HOST", "SSH_USER", "SSH_KEY", "SSH_KNOWN_HOSTS"}
        self.events.append(dict(databaseId=len(self.events) + 1, event=event, headSha=self.sha, conclusion=None))


class Launch(unittest.TestCase):
    def setUp(self):
        self.inv = parse(
            "server: {host: server}\ndomains:\n - name: rotate.test\n   site: {name: Test, repo: test/site}"
        )
        self.domain = self.inv.primary("rotate.test")
        self.options = argparse.Namespace(command="add", public=False, server_notes=None, domain="rotate.test")
        self.gh = GitHub()
        self.home = tempfile.TemporaryDirectory(dir="/dev/shm")
        self.addCleanup(self.home.cleanup)
        self.env = patch.dict(
            os.environ,
            {
                "HOME": self.home.name,
                "XDG_RUNTIME_DIR": self.home.name,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.test",
                "GIT_COMMITTER_EMAIL": "test@example.test",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        real = ops.run

        def local(*args, **kwargs):
            if args[0] == "git" and args[3] == "push":
                self.gh.sha = ops.output("git", "-C", args[2], "rev-parse", "HEAD")
                self.gh.event("push")
                return
            return real(*args, **kwargs)

        for name, fn in [
            ("run", local),
            ("confirm", lambda prompt: None),
            ("apply", lambda *a: 0),
            ("check", lambda *a: 0),
        ]:
            mock = patch.object(ops, name, fn)
            mock.start()
            self.addCleanup(mock.stop)

    def launch(self):
        log = io.StringIO()
        log.isatty = lambda: True
        try:
            with contextlib.redirect_stdout(log), tempfile.TemporaryDirectory(dir=self.home.name) as directory:
                return ops.setup(self.gh, self.inv, self.domain, self.options, Path(directory))
        finally:
            self.assertNotIn("PRIVATE KEY", log.getvalue())
            self.assertFalse(Path(directory).exists())

    def test_custom_deploy_user(self):
        # commands.sh prepared this site with --user and an old gated key.
        self.inv = parse(Path("/tmp/custom.yaml").read_text())
        self.domain = self.inv.primary("custom.test")
        self.options.domain = self.domain.name
        self.gh.exists = True
        directory = Path("/var/www/custom.test")
        auth = Path("/home/publisher/.ssh/authorized_keys")
        old = auth.read_text()
        self.assertTrue(old.strip())
        event = self.gh.event
        pending = []

        def deploy(kind):
            self.assertEqual(directory.owner(), "publisher")
            self.assertEqual(self.gh.ssh_user, "publisher")
            self.assertIn(old, auth.read_text())
            pending.append(auth.read_text().splitlines()[-1])
            self.assertNotIn(pending[-1], old)
            event(kind)

        with patch.object(self.gh, "event", deploy):
            # Resume add with an empty repository, then retry rotation itself.
            self.gh.fail = ("run", "watch")
            for command in ("add", "new-key"):
                self.options.command = command
                with self.assertRaisesRegex(ValueError, "stopped"):
                    self.launch()
                self.assertIn(old, auth.read_text())
                self.assertIn(pending[-1], auth.read_text())
            self.gh.fail = None
            self.assertEqual(self.launch(), 0)
        self.assertEqual(len(set(pending)), 3)
        self.assertEqual(auth.read_text().splitlines(), [pending[-1]])
        self.assertEqual(directory.owner(), "publisher")
        self.assertFalse(Path("/home/deploy-custom-test").exists())

    def test_new_site_default_user(self):
        self.inv = parse(
            "server: {host: server}\ndomains:\n - {name: fresh.test, site: {name: Test, repo: test/site}}"
        )
        self.domain = self.inv.primary("fresh.test")
        self.options.domain = self.domain.name
        self.assertEqual(self.launch(), 0)
        self.assertEqual(self.gh.ssh_user, "deploy-fresh-test")
        self.assertEqual(Path("/var/www/fresh.test").owner(), "deploy-fresh-test")

    def test_sudo_retry_empty_repo(self):
        run = subprocess.run
        attempts = []
        outcome = "cancel"

        def sudo(args, **kwargs):
            if args[0] != "sudo":
                return run(args, **kwargs)
            if args[1:] == ["-n", "true"]:
                return subprocess.CompletedProcess(args, 0)
            attempts.append(args[-2])
            self.assertEqual(Path(args[1]).name, "site-setup.sh")
            if outcome == "cancel":
                raise subprocess.CalledProcessError(1, args)
            if outcome == "failure":
                raise subprocess.CalledProcessError(23, args)
            return run(args[1:], **kwargs)

        with (
            patch("os.geteuid", return_value=1000),
            patch("sys.stdin.isatty", return_value=True),
            patch("shutil.which", return_value="/usr/bin/sudo"),
            patch("subprocess.run", sudo),
        ):
            for outcome, code in (("cancel", 1), ("failure", 23)):
                attempts.clear()
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    self.launch()
                self.assertEqual(failure.exception.returncode, code)
                self.assertEqual(attempts, ["--public-key"])
                self.assertTrue(self.gh.exists)
                self.assertIsNone(self.gh.sha)
                self.assertFalse(self.gh.secrets)
            outcome = "success"
            attempts.clear()
            self.assertEqual(self.launch(), 0)
            self.assertTrue(self.gh.sha)
            self.assertEqual(sum(call[:2] == ("repo", "create") for call in self.gh.calls), 1)
            self.options.command = "new-key"
            self.assertEqual(self.launch(), 0)
            self.assertEqual(attempts, ["--public-key", "--only-key"] * 2)

    def test_resume(self):
        for failure in [
            ("repo", "create"),
            ("api", "-X"),
            ("secret", "set"),
            ("run", "watch"),
            ("variable", "set"),
            ("workflow", "run"),
        ]:
            self.gh.fail = failure
            with self.assertRaises(ValueError):
                self.launch()
        self.gh.fail = None
        self.assertEqual(self.launch(), 0)
        before = self.gh.calls.count(("secret", "set", "SSH_KEY", "-R", "test/site", "--env", "production"))
        self.assertEqual(self.launch(), 0)
        self.assertEqual(
            before, self.gh.calls.count(("secret", "set", "SSH_KEY", "-R", "test/site", "--env", "production"))
        )
        self.options.command = "new-key"
        for failure in [("secret", "set"), ("workflow", "run"), ("run", "watch")]:
            self.gh.fail = failure
            with self.assertRaises(ValueError):
                self.launch()
            self.gh.fail = None
            self.assertEqual(self.launch(), 0)

    def test_decline(self):
        self.gh.exists = True
        with patch.object(ops, "confirm", side_effect=ValueError("declined")), self.assertRaises(ValueError):
            self.launch()
        self.assertFalse(self.gh.secrets)
        with patch.object(ops, "apply", side_effect=ValueError("declined")), self.assertRaises(ValueError):
            self.launch()
        self.assertEqual(self.launch(), 0)
        self.gh.private = False
        self.options.server_notes = Path("notes")
        with self.assertRaises(ValueError):
            self.launch()

    def test_login(self):
        for outcome in (None, KeyboardInterrupt, ValueError):
            with patch("subprocess.run") as proc:
                proc.return_value.returncode = 1

                def login(*args, env):
                    assert "--insecure-storage" in args and "--skip-ssh-key" in args
                    auth = Path(env["GH_CONFIG_DIR"])
                    (auth / "hosts.yml").write_text("temporary-token")

                with (
                    patch.object(ops, "run", login),
                    patch.object(ops, "runtime", return_value=Path(self.home.name)),
                ):
                    try:
                        with ops.session():
                            if outcome:
                                raise outcome
                    except (KeyboardInterrupt, ValueError):
                        pass
                    self.assertEqual(list(Path(self.home.name).iterdir()), [])


unittest.main()
