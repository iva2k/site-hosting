"""Stage the tested files in a GitHub draft. Resume an interrupted upload by digest."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True).strip()


def stage(tag, dist=Path("dist")):
    pages = json.loads(gh("api", "--paginate", "--slurp", "repos/{owner}/{repo}/releases?per_page=100"))
    matches = [r for page in pages for r in page if r["tag_name"] == tag]
    if not matches:
        gh("release", "create", tag, "--verify-tag", "--generate-notes", "--draft")
    else:
        (release,) = matches
        if release["prerelease"]:
            raise ValueError(f"{tag} is a prerelease")
    version = tag.removeprefix("v")
    files = [
        dist / name
        for name in (
            f"iva2k_site_hosting-{version}-py3-none-any.whl",
            f"iva2k_site_hosting-{version}.tar.gz",
            "SHA256SUMS",
        )
    ]
    expected = {path.name: "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() for path in files}

    def assets():
        data = json.loads(gh("release", "view", tag, "--json", "assets,isDraft"))
        existing = {}
        for item in data["assets"]:
            name = item["name"]
            if name not in expected:
                continue
            if item["state"] == "starter" and item["size"] == 0 and data["isDraft"]:
                # GitHub can leave a zero-byte placeholder after an interrupted upload.
                gh("release", "delete-asset", tag, name, "--yes")
                continue
            if item["state"] != "uploaded" or item.get("digest") != expected[name]:
                raise ValueError(f"GitHub asset differs from the tested build: {name}")
            existing[name] = item["digest"]
        return existing

    existing = assets()
    missing = [str(path) for path in files if path.name not in existing]
    if missing:
        gh("release", "upload", tag, *missing)
        if assets() != expected:
            raise ValueError("Incomplete GitHub release assets")


if __name__ == "__main__":
    stage(sys.argv[1])
