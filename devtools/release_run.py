"""Locate the production run for main, optionally retrying its failed jobs."""

import argparse
import subprocess
import sys

from . import release_status as release


def select_run(retry):
    run = release.current_run(release.github("commits/main")["sha"])
    if not run:
        raise RuntimeError("No production CI run found for main. Check Actions before retrying.")
    if retry:
        if run.get("conclusion") != "failure":
            raise RuntimeError(f"Expected a failed run. Check {run['html_url']}")
        repo = release.REPO.removeprefix("repos/")
        subprocess.run(["gh", "run", "rerun", str(run["id"]), "--failed", "--repo", repo], check=True)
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
