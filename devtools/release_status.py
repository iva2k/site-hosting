"""Report the release of origin/main without changing the checkout or starting CI."""

import argparse
import base64
from dataclasses import dataclass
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


@dataclass
class Release:
    head: str
    version: str
    tags: dict[str, str]
    problem: str | None

    @property
    def fixed(self):
        return self.tags.get(f"v{self.version}")

    @property
    def unfinished_tag(self):
        return self.fixed if self.problem else None


def backlog_parent(head):
    commit = github(f"commits/{head}")
    if len(commit["parents"]) != 1 or any(f["filename"] not in BACKLOG for f in commit["files"]):
        return None
    return commit["parents"][0]["sha"]


def queued_run(run, runs):
    waiting = next((r for r in runs if r["status"] == "waiting"), None)
    if not waiting:
        return run, None
    # Another manual run can queue behind a valid approval at the same commit
    # or across backlog-only changes. Follow that approval instead.
    head = run["head_sha"]
    while head and head != waiting["head_sha"]:
        head = backlog_parent(head)
    if head:
        return waiting, None
    # A PyPI approval during migration is after the tag and can still succeed.
    pending = github(f"actions/runs/{waiting['id']}/pending_deployments")
    if not any(item["environment"]["name"] == "release" for item in pending):
        return (waiting if pending else run), None
    return run, (
        f"Cancel run {waiting['id']} waiting for approval at {waiting['html_url']}. "
        f"Code changed on main. Approval would fail and run {run['id']} is blocked."
    )


def current_run(state):
    """Return the production run to follow and any action needed to unblock it."""
    head = state.unfinished_tag or state.head
    path = "actions/workflows/ci.yml/runs?branch=main&per_page=100"
    if state.unfinished_tag:
        # The newest green push can have skipped publication. Only retry the approved build.
        path += f"&head_sha={head}"
    runs = [
        run
        for run in github(path)["workflow_runs"]
        if run["event"] == "push"
        or (run["event"] == "workflow_dispatch" and "testpypi" not in run["display_title"].lower())
    ]
    # Backlog pushes skip CI. Follow only those commits to find the tested revision.
    while head:
        run = next((r for r in runs if r["head_sha"] == head), None)
        if run:
            if not state.unfinished_tag and run["status"] in ("pending", "queued", "requested"):
                return queued_run(run, runs)
            return run, None
        if state.unfinished_tag:
            break
        head = backlog_parent(head)
    return None, None


def progress(state):
    run, blocker = current_run(state)
    if blocker:
        return blocker
    if run:
        url = run["html_url"]
        if run["status"] == "waiting":
            return f"waiting for approval - review deployments at {url}"
        if run["status"] != "completed":
            return f"CI {run['status']} - watch {url}"
        if run["conclusion"] == "cancelled":
            return f"cancelled - review {url} and retry with ./poe release"
        if run["conclusion"] != "success":
            jobs = github(f"actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
            failed = [j["name"] for j in jobs if j["conclusion"] in ("failure", "timed_out", "action_required")]
            return f"failed ({', '.join(failed) or run['conclusion']}) - review and rerun failed jobs at {url}"
    return f"incomplete ({state.problem}) - inspect CI at {state.unfinished_tag or state.head}"


def release_state():
    head = github("commits/main")["sha"]
    project = github(f"contents/pyproject.toml?ref={head}")
    match = re.search(rf'^version = "({VERSION})"$', base64.b64decode(project["content"]).decode(), re.M)
    if not match:
        raise ValueError("Invalid version on origin/main")
    version = match[1]
    tags = {t["name"]: t["commit"]["sha"] for page in github("tags?per_page=100", pages=True) for t in page}
    fixed = tags.get(f"v{version}")
    live = tags.get("v1")
    problem = "version tag missing"
    if fixed:
        problem = "v1 differs from the version tag" if live != fixed else publication(version)
    return Release(head, version, tags, problem)


def status(required=None):
    state = release_state()
    version = state.version
    released = None
    if not state.problem:
        released = version
        message = "released" if state.fixed == state.head else "nothing to release (already released)"
    else:
        message = progress(state)
        # A pending upgrade need not block a client of the previous complete release.
        for tag, sha in state.tags.items():
            if sha == state.tags.get("v1") and tag != f"v{version}" and re.fullmatch("v" + VERSION, tag):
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
