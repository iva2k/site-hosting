"""Report the release of origin/main without changing the checkout or starting CI."""

import argparse
import base64
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request

REPO = "repos/iva2k/site-hosting"
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
BACKLOG = {"TASKS.md", "DONE_TASKS.md", "CHANGELOG.md"}


def number(value):
    if not re.fullmatch(VERSION, value):
        raise argparse.ArgumentTypeError("expected X.Y.Z")
    return tuple(map(int, value.split(".")))


def github(path, *, optional=False, pages=False):
    args = ["gh", "api", f"{REPO}/{path}"]
    if pages:
        args.extend(["--paginate", "--slurp"])
    result = subprocess.run(args, capture_output=True, encoding="utf8")
    if result.returncode:
        if optional and "HTTP 404" in result.stderr:
            return None
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)


def pypi(version):
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/iva2k-site-hosting/{version}/json", timeout=15) as r:
            return json.load(r)["urls"]
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        return []


def publication(version):
    release = github(f"releases/tags/v{version}", optional=True)
    if not release or release["draft"] or release["prerelease"]:
        return "missing public GitHub release"
    assets = {item["name"]: item.get("digest") for item in release["assets"] if item["state"] == "uploaded"}
    names = {f"iva2k_site_hosting-{version}-py3-none-any.whl", f"iva2k_site_hosting-{version}.tar.gz"}
    if not names.union({"SHA256SUMS"}) <= assets.keys():
        return "incomplete GitHub release"
    files = {f["filename"]: "sha256:" + f["digests"]["sha256"] for f in pypi(version) if not f["yanked"]}
    if files != {name: assets[name] for name in names}:
        return "PyPI files missing, yanked or different from GitHub"
    return None


def current_run(head):
    runs = github("actions/workflows/ci.yml/runs?branch=main&per_page=100")["workflow_runs"]
    # Backlog pushes skip CI. Follow only those commits to find the tested revision.
    while True:
        for run in runs:
            if run["head_sha"] != head or run["event"] not in ("push", "workflow_dispatch"):
                continue
            if run["event"] == "push" or "testpypi" not in run["display_title"].lower():
                return run
        commit = github(f"commits/{head}")
        if len(commit["parents"]) != 1 or any(f["filename"] not in BACKLOG for f in commit["files"]):
            return None
        head = commit["parents"][0]["sha"]


def progress(head, problem):
    run = current_run(head)
    if run:
        url = run["html_url"]
        if run["status"] == "waiting":
            return f"waiting for approval - review deployments at {url}"
        if run["status"] != "completed":
            return f"CI {run['status']} - watch {url}"
        if run["conclusion"] != "success":
            jobs = github(f"actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
            failed = [j["name"] for j in jobs if j["conclusion"] in ("failure", "timed_out", "action_required")]
            return f"failed ({', '.join(failed) or run['conclusion']}) - review and rerun failed jobs at {url}"
    return f"incomplete ({problem}) - inspect CI on main"


def status(required=None):
    head = github("commits/main")["sha"]
    project = github(f"contents/pyproject.toml?ref={head}")
    match = re.search(rf'^version = "({VERSION})"$', base64.b64decode(project["content"]).decode(), re.M)
    if not match:
        raise ValueError("Invalid version on origin/main")
    version = match[1]
    tags = {t["name"]: t["commit"]["sha"] for page in github("tags?per_page=100", pages=True) for t in page}
    fixed = tags.get(f"v{version}")
    live = tags.get("v1")
    released = None
    problem = "version tag missing"
    if fixed:
        problem = "v1 differs from the version tag" if live != fixed else publication(version)
    if not problem:
        released = version
        message = "released" if fixed == head else "nothing to release (already released)"
    else:
        message = progress(head, problem)
        # A pending upgrade need not block a client of the previous complete release.
        for tag, sha in tags.items():
            if sha == live and tag != f"v{version}" and re.fullmatch("v" + VERSION, tag):
                if not publication(tag[1:]):
                    released = tag[1:]
                    break
    print(f"origin/main {version} - {message}")
    if released:
        print(f"v1 matches v{released}, GitHub and PyPI")
    if required and (not released or number(released) < required):
        print("Required release not available:", ".".join(map(str, required)))
        return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require", type=number, metavar="X.Y.Z", help="Require this complete release or newer")
    try:
        sys.exit(status(parser.parse_args().require))
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        sys.exit(f"Cannot check release: {error}")
