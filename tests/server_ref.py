"""Exercise the edge server's checkout logic against local fixture releases only."""

import io
import subprocess
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from site_hosting import apache, server
from site_hosting.server import SERVER_SCRIPT_BODY, server_step
from site_hosting.session import Session
from site_hosting.ssh import SshTools
from site_hosting.web_server import web_step

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    repo = root / "fixture"
    target = root / "installed"

    def git(*args, cwd=repo):
        return subprocess.check_output(["git", "-C", cwd, *args], text=True).strip()

    repo.mkdir()
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.test")
    for version, code in (("1.0.0", 0), ("1.1.0", 3)):  # 3: Apache settings were kept
        (repo / "version").write_text(version)
        (repo / "bin").mkdir(exist_ok=True)
        cli = repo / "bin/site-hosting"
        cli.write_text(f"#!/bin/sh\nexit {code}\n")
        cli.chmod(0o755)
        git("add", ".")
        git("commit", "-qm", version)
        git("tag", "v" + version)
    git("clone", "-q", str(repo), str(target))

    def script(mode, ref, allow=0):
        body = SERVER_SCRIPT_BODY.replace("/usr/local/bin/site-hosting", str(root / "link"))
        command = f"""
DIR={target}
REPO={repo}
REF={ref}
ALLOW_BACK={allow}
TARGET={git("rev-parse", ref)}
PARTS=web
{web_step("127.0.0.1:8880").script}
{body}
PACKAGES=""
MODULES=""
{mode}
"""
        return subprocess.check_output(["bash", "-c", command], text=True)

    review = f"{target}/bin/site-hosting apache status --port 8880\n"
    inspected = script("inspect_repo", "v1.0.0")
    assert "ahead" in inspected
    assert review in inspected
    assert "-1.1.0" in script("review", "v1.0.0", 1)
    assert git("branch", "--show-current", cwd=target) == "main"
    script("apply", "v1.0.0", 1)
    assert (target / "version").read_text() == "1.0.0"
    assert "+1.1.0" in script("review", "v1.1.0")
    assert review in script("apply", "v1.1.0")
    assert (target / "version").read_text() == "1.1.0"

    # Use the disposable server's real Apache and the same prompt as over SSH.
    if not Path("/.dockerenv").exists() or Path.cwd() != Path("/repo"):
        raise SystemExit("The shared settings test runs only in the disposable server")
    shared = apache.SHARED
    current = Path("apache/static-site.conf").read_bytes()
    old = current.split(b"# The edge on another server,")[0]
    shared.write_bytes(old)
    record = apache.read_record()
    del record.hashes[shared.name]
    record.save()
    (repo / "apache").mkdir()
    (repo / "apache/static-site.conf").write_bytes(current)
    cli.write_text('#!/bin/sh\nexec /repo/bin/site-hosting "$@"\n')
    git("add", "apache", "bin")
    git("commit", "-qm", "shared settings")

    def update(web=True, approve=True):
        # env NAME=value bash -s runs the generated SSH input locally.
        login = Session("TEST=local", SshTools("env", None), [], [], None)
        body = SERVER_SCRIPT_BODY.replace("/usr/local/bin/site-hosting", str(root / "link"))
        with (
            redirect_stdout(io.StringIO()) as output,
            patch.object(server, "SERVER_SCRIPT_BODY", body),
            patch.object(server, "ask_yes", return_value=approve) as prompt,
        ):
            steps = [web_step()] if web else []
            assert server_step(login, steps, directory=str(target), server_ref="main") == 0, output.getvalue()
            return prompt.call_count, output.getvalue()

    prompts, log = update(approve=False)
    assert prompts == 1 and f"--- {shared}" in log and "+<IfDefine SITE_HOSTING_EDGES>" in log, log
    assert shared.read_bytes() == old and (target / "version").read_text() == "1.1.0"
    assert update()[0] == 1 and shared.read_bytes() == current
    assert update()[0] == 0
    # A separate apply-conf --shared can leave the record behind, even with another local edit.
    record = apache.read_record()
    del record.hashes[shared.name]
    record.save()
    status = apache.STATUS.read_bytes()
    apache.STATUS.write_bytes(status + b"# local edit\n")
    assert update()[0] == 1
    assert apache.read_record().hashes[shared.name] == apache.digest(current.decode())
    assert update()[0] == 0 and apache.STATUS.read_bytes() == status + b"# local edit\n"
    apache.STATUS.write_bytes(status)
    shared.write_bytes(current + b"# operator edit\n")
    prompts, log = update()
    assert prompts == 0 and "-# operator edit" in log and shared.read_bytes().endswith(b"# operator edit\n"), log
    shared.unlink()
    prompts, log = update(web=False)
    assert prompts == 0 and "static-site.conf" not in log and not shared.exists(), log
    assert update()[0] == 1 and shared.read_bytes() == current
