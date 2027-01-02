"""Locate the production run for main and optionally retry a failed or cancelled release."""

import argparse
import subprocess
import sys

from . import release_status as release


def select_run(retry):
    state = release.release_state()
    run, blocker = release.current_run(state)
    if blocker:
        if retry:
            raise RuntimeError(blocker)
        # Keep stdout reserved for the ID consumed by watch-release.sh.
        print(blocker, file=sys.stderr)
    if not run:
        raise RuntimeError("No production CI run found for main. Check Actions before retrying.")
    if retry:
        args = [str(run["id"])]
        if run.get("conclusion") == "failure":
            args.append("--failed")
        elif run.get("conclusion") == "cancelled":
            # A full rerun would skip an existing tag. Resume from the approved
            # publication job and its dependents, or just finish if v1 already moved.
            if state.unfinished_tag:
                name = "Publish GitHub release and v1" if state.tags.get("v1") == state.fixed else "Publish"
                jobs = release.github(f"actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
                job = next((j for j in jobs if j["name"] == name), None)
                if not job:
                    raise RuntimeError(f"Cannot find {name} in {run['html_url']}")
                args = ["--job", str(job["id"])]
        else:
            raise RuntimeError(f"Expected a failed or cancelled run. Check {run['html_url']}")
        repo = release.REPO.removeprefix("repos/")
        subprocess.run(["gh", "run", "rerun", *args, "--repo", repo], check=True)
        print(run["html_url"])
    else:
        print(run["id"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retry", action="store_true")
    try:
        select_run(parser.parse_args().retry)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"Cannot select release: {error}")
