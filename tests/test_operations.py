import contextlib
import io
import os
import unittest
from unittest.mock import patch

from site_hosting import operations as ops
from site_hosting.sites import parse


class Operations(unittest.TestCase):
    def test_sudo_read_failure(self):
        inventory = parse("server: {host: server}\ndomains:\n - {name: live.test, site: {name: L, repo: a/l}}")
        with (
            patch("os.geteuid", return_value=1000, create=True),
            patch("shutil.which", return_value="sudo"),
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
                run.return_value.stderr = warning + b"cat: file not found"
                self.assertEqual(ops.apply(inventory, []), 0)
            self.assertEqual(run.call_count, 4)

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
