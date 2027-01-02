import base64
import io
import unittest
from unittest.mock import patch

from devtools import release_run
from devtools import release_status as release


class ReleaseStatus(unittest.TestCase):
    def setUp(self):
        self.head = "tested"
        self.version = "1.10.0"
        self.tags = {"v1": self.head, "v1.10.0": self.head}
        self.run = dict(
            id=4, event="push", status="waiting", head_sha=self.head, html_url="run-link", display_title="CI"
        )
        names = ["iva2k_site_hosting-1.10.0-py3-none-any.whl", "iva2k_site_hosting-1.10.0.tar.gz"]
        self.files = [dict(filename=n, digests={"sha256": "abc"}, yanked=False) for n in names]
        self.public = dict(
            draft=False,
            prerelease=False,
            assets=[dict(name=n, state="uploaded", digest="sha256:abc") for n in [*names, "SHA256SUMS"]],
        )

    def github(self, path, **kwargs):
        if path == "commits/main":
            return {"sha": self.head}
        if path == f"contents/pyproject.toml?ref={self.head}":
            return {"content": base64.b64encode(f'version = "{self.version}"'.encode())}
        if path == "tags?per_page=100":
            return [[dict(name=k, commit={"sha": v})] for k, v in self.tags.items()]
        if path == "releases/tags/v1.10.0":
            return self.public
        if path.startswith("actions/workflows/"):
            rehearsal = dict(self.run, event="workflow_dispatch", display_title="TestPyPI", html_url="rehearsal")
            return {"workflow_runs": [rehearsal, self.run]}
        if path == "commits/backlog":
            return {"parents": [{"sha": "tested"}], "files": [{"filename": "TASKS.md"}]}
        if path == "actions/runs/4/jobs?per_page=100":
            return {"jobs": [dict(name="Publish", conclusion="failure")]}
        self.fail(path)

    def check(self, required, code, *messages):
        with (
            patch.object(release, "github", self.github),
            patch.object(release, "pypi", return_value=self.files),
            patch("sys.stdout", io.StringIO()) as out,
        ):
            self.assertEqual(release.status(release.number(required) if required else None), code)
            for message in messages:
                self.assertIn(message, out.getvalue())

    def test_release_and_unchanged_version(self):
        self.check("1.9.0", 0, "released")
        self.head = "new"
        self.check("1.10.0", 0, "nothing to release")
        self.check("1.11.0", 1, "Required release")

    def test_pending_after_backlog_push(self):
        self.version = "1.11.0"
        self.head = "backlog"
        self.check("1.10.0", 0, "waiting for approval", "run-link")
        self.check("1.11.0", 1, "waiting for approval")

    def test_failed_job_and_in_progress(self):
        self.tags["v1"] = "previous"
        self.run.update(status="completed", conclusion="failure")
        self.check("1.10.0", 1, "failed (Publish)", "run-link")
        self.run.update(status="in_progress")
        self.check(None, 0, "watch run-link")

    def test_find_and_retry_only_failed_production_jobs(self):
        self.head = "backlog"
        with (
            patch.object(release, "github", self.github),
            patch.object(release.subprocess, "run") as rerun,
            patch("sys.stdout", io.StringIO()) as out,
        ):
            release_run.select_run(False)
            self.assertEqual(out.getvalue().strip(), "4")
            with self.assertRaisesRegex(RuntimeError, "Expected a failed run"):
                release_run.select_run(True)
            rerun.assert_not_called()
            self.run.update(status="completed", conclusion="failure")
            release_run.select_run(True)
            rerun.assert_called_once_with(
                ["gh", "run", "rerun", "4", "--failed", "--repo", "iva2k/site-hosting"], check=True
            )

    def test_incomplete_publication(self):
        self.run.update(status="completed", conclusion="success")
        self.files[0]["yanked"] = True
        self.check("1.10.0", 1, "PyPI")
        self.files[0].update(yanked=False, digests={"sha256": "different"})
        self.check("1.10.0", 1, "different")
        self.public["assets"].pop()
        self.check("1.10.0", 1, "incomplete GitHub release")
        self.public = None
        self.check("1.10.0", 1, "missing public GitHub release")
