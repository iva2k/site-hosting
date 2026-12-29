import io
import shutil
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from site_hosting import server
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
