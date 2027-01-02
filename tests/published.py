"""Verify both index files against CI, then install the exact published wheel with pipx."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


def lookup(target, version):
    host = {"testpypi": "test.pypi.org", "pypi": "pypi.org"}[target]
    url = f"https://{host}/pypi/iva2k-site-hosting/{version}/json"
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            return {item["filename"]: item for item in json.load(response)["urls"]}
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        return None


def prepare(target, dist=Path("dist"), packages=Path("packages")):
    """A partial production upload is recoverable only if the existing files match."""
    (wheel,) = dist.glob("*.whl")
    version = wheel.name.split("-")[1]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Invalid distribution version")
    names = [f"iva2k_site_hosting-{version}-py3-none-any.whl", f"iva2k_site_hosting-{version}.tar.gz"]
    expected = {name: hashlib.sha256((dist / name).read_bytes()).hexdigest() for name in names}
    if (dist / "SHA256SUMS").read_bytes() != "".join(f"{v}  {k}\n" for k, v in expected.items()).encode():
        raise ValueError("Artifacts differ from the tested build")
    files = lookup(target, version)
    if target == "testpypi" and files is not None:
        raise ValueError(f"Version {version} already exists on TestPyPI")
    for name, item in (files or {}).items():
        if item.get("yanked") or expected.get(name) != item["digests"]["sha256"]:
            raise ValueError(f"Conflicting {target} file: {name}")
    missing = expected.keys() - (files or {}).keys()
    packages.mkdir()
    for name in missing:
        shutil.copyfile(dist / name, packages / name)
    return bool(missing)


def index_files(target, version):
    # The pre-upload 404 can stay cached for about a minute, even with a query string.
    # Allow five minutes for that entry to expire and for both files to appear.
    attempts = 31
    for attempt in range(1, attempts + 1):
        files = lookup(target, version)
        result = "HTTP 404" if files is None else f"{len(files)} file(s)"
        print(f"{target} {version}, attempt {attempt}/{attempts}: {result}", flush=True)
        if files and len(files) >= 2:
            return files
        if attempt < attempts:
            time.sleep(10)
    raise RuntimeError(
        f"Still waiting for both distributions on {target} for {version} after five minutes. "
        "Once both files appear, choose Re-run failed jobs on this GitHub Actions run."
    )


def verify(target, directory, dist=Path("dist")):
    (wheel,) = dist.glob("*.whl")
    version = wheel.name.split("-")[1]
    manifest = (dist / "SHA256SUMS").read_bytes()
    files = index_files(target, version)
    expected = {name: digest for digest, name in (line.split() for line in manifest.decode().splitlines())}
    if {name: item["digests"]["sha256"] for name, item in files.items() if not item.get("yanked")} != expected:
        raise ValueError(f"{target} checksums differ from CI")
    for name, digest in expected.items():
        with urllib.request.urlopen(files[name]["url"], timeout=30) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Download differs from CI: {name}")
        (directory / name).write_bytes(data)
        print(digest, name)
    return directory / wheel.name, version


def install(wheel, version):
    # Only the project wheel comes from TestPyPI. Resolve dependencies on PyPI.
    folder = wheel.parent
    env = dict(os.environ, PIPX_HOME=str(folder / "pipx"), PIPX_BIN_DIR=str(folder / "bin"))
    subprocess.run([sys.executable, "-m", "pipx", "install", wheel], env=env, cwd=folder, check=True)
    cli = folder / "bin" / ("site-hosting.exe" if os.name == "nt" else "site-hosting")
    actual = subprocess.check_output([cli, "--version"], cwd=folder, text=True).strip()
    if actual != version:
        raise ValueError(f"Expected {version}, got {actual}")
    print("site-hosting", actual)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        if sys.argv[1:] == ["--prepare"]:
            upload = prepare(os.environ["TARGET"])
            with open(os.environ["GITHUB_OUTPUT"], "a") as out:
                print(f"upload={str(upload).lower()}", file=out)
        elif sys.argv[1:] == ["--check-rehearsal"]:
            verify("testpypi", Path(tmp))
        else:
            install(*verify(os.environ["TARGET"], Path(tmp)))
