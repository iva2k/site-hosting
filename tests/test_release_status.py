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
        self.runs = [self.run]
        self.pending = [{"environment": {"name": "release"}}]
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
            return {"workflow_runs": [rehearsal, *self.runs]}
        if path == "commits/backlog":
            return {"parents": [{"sha": "tested"}], "files": [{"filename": "TASKS.md"}]}
        if path == "commits/new":
            return {"parents": [{"sha": "tested"}], "files": [{"filename": "src/change.py"}]}
        if path == "actions/runs/4/pending_deployments":
            return self.pending
        if path == "actions/runs/4/jobs?per_page=100":
            return {
                "jobs": [
                    dict(name="Publish", id=41, conclusion="failure"),
                    dict(name="Publish GitHub release and v1", id=42, conclusion="skipped"),
                ]
            }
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
        self.version = "1.11.0"
        with (
            patch.object(release, "github", self.github),
            patch.object(release.subprocess, "run") as rerun,
            patch("sys.stdout", io.StringIO()) as out,
        ):
            release_run.select_run(False)
            self.assertEqual(out.getvalue().strip(), "4")
            with self.assertRaisesRegex(RuntimeError, "Expected a failed or cancelled run"):
                release_run.select_run(True)
            rerun.assert_not_called()
            self.run.update(status="completed", conclusion="failure")
            release_run.select_run(True)
            rerun.assert_called_once_with(
                ["gh", "run", "rerun", "4", "--failed", "--repo", "iva2k/site-hosting"], check=True
            )
            rerun.reset_mock()
            self.run.update(conclusion="cancelled")
            release_run.select_run(True)
            rerun.assert_called_once_with(["gh", "run", "rerun", "4", "--repo", "iva2k/site-hosting"], check=True)

    def test_tagged_release_survives_newer_green_run(self):
        self.head = "new"
        self.tags["v1"] = "previous"
        self.run.update(status="completed", conclusion="failure")
        self.runs.insert(0, dict(self.run, id=5, head_sha="new", html_url="green", conclusion="success"))
        self.check(None, 0, "failed (Publish)", "run-link")
        with (
            patch.object(release, "github", side_effect=self.github) as github,
            patch.object(release.subprocess, "run") as rerun,
            patch("sys.stdout", io.StringIO()) as out,
        ):
            release_run.select_run(False)
            self.assertEqual(out.getvalue().strip(), "4")
            self.assertIn("head_sha=tested", github.call_args.args[0])
            release_run.select_run(True)
            rerun.assert_called_once_with(
                ["gh", "run", "rerun", "4", "--failed", "--repo", "iva2k/site-hosting"], check=True
            )
            self.run.update(conclusion="cancelled")
            published = self.public
            self.public = None
            for live, job in (("previous", "41"), ("tested", "42")):
                self.tags["v1"] = live
                rerun.reset_mock()
                release_run.select_run(True)
                rerun.assert_called_once_with(
                    ["gh", "run", "rerun", "--job", job, "--repo", "iva2k/site-hosting"], check=True
                )
            # After completion, follow main again.
            self.public = published
            with patch.object(release, "pypi", return_value=self.files):
                current, blocker = release.current_run(release.release_state())
                self.assertIsNone(blocker)
                self.assertEqual(current["id"], 5)

    def test_waiting_approval_blocks_new_main(self):
        self.tags = {}
        self.head = "new"
        self.runs.insert(0, dict(self.run, id=5, head_sha="new", status="pending", html_url="new-link"))
        self.check(None, 0, "Cancel run 4", "run-link", "run 5 is blocked")
        with (
            patch.object(release, "github", self.github),
            patch.object(release.subprocess, "run") as write,
            patch("sys.stdout", io.StringIO()) as out,
            patch("sys.stderr", io.StringIO()) as warning,
        ):
            release_run.select_run(False)
            self.assertIn("Cancel run 4", warning.getvalue())
            self.assertIn("run-link", warning.getvalue())
            self.assertEqual(out.getvalue().strip(), "5")
            with self.assertRaisesRegex(RuntimeError, "Cancel run 4"):
                release_run.select_run(True)
            write.assert_not_called()

    def test_pending_run_does_not_displace_valid_approval(self):
        self.tags = {}
        self.head = "backlog"
        self.runs.insert(
            0,
            dict(
                self.run,
                id=5,
                event="workflow_dispatch",
                head_sha="backlog",
                status="pending",
                html_url="new-link",
            ),
        )
        self.check(None, 0, "review deployments at run-link")
        self.head = "new"
        self.runs[0].update(head_sha="new")
        self.tags["v1.9.0"] = "tested"
        self.pending = [{"environment": {"name": "pypi"}}]
        self.check(None, 0, "review deployments at run-link")
        self.pending = []
        self.check(None, 0, "CI pending", "new-link")
        self.run.update(status="completed", conclusion="cancelled")
        self.check(None, 0, "CI pending", "new-link")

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
