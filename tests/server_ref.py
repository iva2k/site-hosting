"""Exercise the edge server's checkout logic against local fixture releases only."""

import subprocess
import tempfile
from pathlib import Path

from site_hosting.server import SERVER_SCRIPT_BODY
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
