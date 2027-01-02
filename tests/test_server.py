import io
import shutil
import subprocess
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from unittest.mock import patch

from site_hosting import cli, edge_deploy, server
from site_hosting.session import Session
from site_hosting.ssh import SshTools

# Run the generated scripts over stdin as SSH would. Only the inspection and
# the sudo wrapper are real. No package, checkout or server changes are made.
FIXTURE = """
apt-get() { :; }
dpkg-query() { :; }
missing_packages() { echo fixture; }
inspect_repo() { echo inspect >&2; echo 'set: upstream=abc'; }
review() { echo review >&2; echo 'diff:'; echo 'fixture change'; }
apply() { echo apply >&2; exit "$APPLY_STATUS"; }
"""

SUDO = """
id() { echo 1000; }
sudo() {
  if [[ $* == '-n true' ]]; then return 0; fi
  if [[ $1 == -S ]]; then
    read -r password && [[ $password == fixture ]] || return 1
  elif [[ $1 != -n || $NOPASS != 1 ]]; then
    return 1
  fi
  while [[ $1 != -- ]]; do shift || return 1; done
  shift
  "$@"
}
"""


class ServerExit(unittest.TestCase):
    def invoke(self, args, answer, pending=True, status=0):
        # A retry can find the checkout current with work still pending in Apache.
        report = "set: uid=0\nok: /opt/site-hosting at abc, the same as origin\n"
        if pending:
            report += "plan: update the shared Apache settings\n"
        login = Session("server", SshTools("ssh", None), [], [], None)
        with (
            patch("sys.argv", ["site-hosting", *args]),
            patch("sys.stdin", io.StringIO(answer)),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
            patch.object(cli, "session", return_value=nullcontext(login)),
            patch.object(edge_deploy, "session", return_value=nullcontext(login)),
            patch.object(server, "run_captured_ssh", return_value=(0, report)),
            patch.object(server, "run_streaming_ssh", return_value=status) as apply,
        ):
            return cli.main(), apply.call_count

    def test_server_plan(self):
        for command in (
            ["server", "install", "--config", "sites.EXAMPLE.yaml"],
            ["edge", "deploy", "host", "--config", "tests/edge.yaml", "--server-only"],
        ):
            with self.subTest(command=command):
                opted_in = [*command, "--exit-on-decline"]
                for answer in ("no\n", "", "\n"):
                    self.assertEqual(self.invoke(command, answer), (0, 0))
                    self.assertEqual(self.invoke(opted_in, answer), (3, 0))
                self.assertEqual(self.invoke(opted_in, "", pending=False), (0, 0))
                self.assertEqual(self.invoke(opted_in, "yes\n"), (0, 1))
                self.assertEqual(self.invoke(opted_in, "yes\n", status=3), (1, 1))

    def test_edge_continues_after_decline(self):
        args = ["edge", "deploy", "host", "--config", "tests/edge.yaml", "--no-record"]
        with patch.object(edge_deploy, "_deploy", return_value=0) as deploy:
            self.assertEqual(self.invoke(args, "no\n"), (0, 0))
            deploy.assert_called_once()
            with self.assertRaises(SystemExit) as error:
                self.invoke([*args, "--exit-on-decline"], "")
            self.assertEqual(error.exception.code, 2)

    def test_batch_decline(self):
        args = ["edge", "deploy", "--server-only", "--exit-on-decline"]
        records = [{"target": name, "config": "tests/edge.yaml"} for name in ("first", "second")]
        with patch.object(edge_deploy, "load_servers", return_value=records):
            self.assertEqual(self.invoke(args, "no\n"), (3, 0))
            self.assertEqual(self.invoke(args, "y\nn\ny\n"), (3, 1))
            self.assertEqual(self.invoke(args, "y\nn\ny\n", status=1), (1, 1))


@unittest.skipUnless(shutil.which("bash"), "server scripts require bash")
class ServerSudo(unittest.TestCase):
    def step(self, *, password="fixture", nopass=False, status=0, tty=True):
        calls = []

        def ssh(cmd, script, timeout=30):
            preamble = f"export APPLY_STATUS={status} NOPASS={int(nopass)}\n"
            proc = subprocess.run(
                ["bash", "-s"], input=(preamble + SUDO + script).encode(), capture_output=True, timeout=timeout
            )
            calls.extend(proc.stderr.decode().splitlines())
            return proc.returncode, proc.stdout.decode()

        login = Session("server", SshTools("ssh", None), [], [], None)
        log = io.StringIO()
        with (
            redirect_stdout(log),
            redirect_stderr(log),
            patch.object(log, "isatty", return_value=tty),
            patch("sys.stdin.isatty", return_value=tty),
            patch.object(server, "SERVER_SCRIPT_BODY", server.SERVER_SCRIPT_BODY + FIXTURE),
            patch.object(server, "run_captured_ssh", ssh),
            patch.object(server, "run_streaming_ssh", lambda cmd, script: ssh(cmd, script)[0]),
            patch.object(server, "ask_yes", return_value=True),
            patch.object(server.pydoc, "pager"),
            patch.object(server.getpass, "getpass", side_effect=[password]) as prompt,
        ):
            code = server.server_step(login)
        return code, prompt.call_count, calls

    def test_review_and_apply(self):
        steps = ["inspect", "review", "apply"]
        self.assertEqual(self.step(), (0, 1, steps))
        self.assertEqual(self.step(nopass=True), (0, 0, steps))
        self.assertEqual(self.step(status=23), (1, 1, steps))

    def test_no_password(self):
        self.assertEqual(self.step(password=KeyboardInterrupt), (1, 1, ["inspect"]))
        self.assertEqual(self.step(password=EOFError, tty=False), (1, 1, ["inspect"]))

    def test_password_with_piped_stdin(self):
        # --sites - uses stdin up. getpass still reaches the terminal.
        self.assertEqual(self.step(tty=False), (0, 1, ["inspect", "review", "apply"]))
