"""Smoke-test the artifact outside the checkout, including all tracked resources."""

from email.parser import BytesParser
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import venv
import zipfile

from site_hosting import package_version

root = Path.cwd()
dist = root / "dist"
stem = f"iva2k_site_hosting-{package_version()}"
wheel = dist / f"{stem}-py3-none-any.whl"
sdist = dist / f"{stem}.tar.gz"
missing = [path.name for path in (wheel, sdist) if not path.is_file()]
if missing:
    sys.exit(f"Missing from dist/: {', '.join(missing)}. Run ./poe build first.")
checksums = dist / "SHA256SUMS"
if checksums.exists():
    expected = {name: digest for digest, name in (line.split() for line in checksums.read_text().splitlines())}
    for path in (wheel, sdist):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected.get(path.name), path.name


def check_metadata(raw):
    metadata = BytesParser().parsebytes(raw)
    assert metadata["License-Expression"] == "MIT"
    assert metadata["Classifier"] and metadata["Project-URL"]
    assert metadata["Description-Content-Type"] == "text/markdown"
    base = f"https://github.com/iva2k/site-hosting/blob/v{metadata['Version']}/"
    description = metadata.get_payload(decode=True).decode()
    assert base + "docs/server-setup.md#check-a-site" in description
    assert not re.search(r"\]\((?!https?://|#)", description)


with tarfile.open(sdist) as source, zipfile.ZipFile(wheel) as archive:
    prefix = sdist.name.removesuffix(".tar.gz") + "/"
    check_metadata(source.extractfile(prefix + "PKG-INFO").read())
    check_metadata(archive.read(next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))))
    paths = subprocess.check_output(
        ["git", "ls-files", "edge", "examples", "scripts", "apache", "mail", "sites.EXAMPLE.yaml"], text=True
    )
    # A local build may have credentials and server records next to the edge templates.
    tracked = {name for name in paths.splitlines() if name.startswith("edge/")}
    assert {n.removeprefix(prefix) for n in source.getnames() if n.startswith(prefix + "edge/")} <= tracked
    data = "site_hosting/data/"
    assert {n.removeprefix(data) for n in archive.namelist() if n.startswith(data + "edge/")} <= tracked
    for name in paths.splitlines():
        if not name.endswith(".gitignore"):
            assert archive.read("site_hosting/data/" + name) == Path(name).read_bytes(), name

with tempfile.TemporaryDirectory(prefix="wheel test ") as tmp:
    folder = Path(tmp)
    venv.create(folder, with_pip=True)
    bin_dir = folder / ("Scripts" if os.name == "nt" else "bin")
    cli = bin_dir / ("site-hosting.exe" if os.name == "nt" else "site-hosting")
    subprocess.run([bin_dir / "python", "-m", "pip", "install", wheel], check=True, cwd=tmp)
    subprocess.run([cli, "--version"], check=True, cwd=tmp)
    for cmd, out in (([cli, "edge", "deploy"], "installed"), ([sys.executable, root / "edge/deploy.py"], "clone")):
        subprocess.run(
            [*cmd, "server", "--config", root / "tests/edge.yaml", "--render-only", out], cwd=tmp, check=True
        )
    for file in ("docker-compose.yml", "dynamic/routes.yml"):
        assert (folder / "installed" / file).read_bytes() == (folder / "clone" / file).read_bytes()
