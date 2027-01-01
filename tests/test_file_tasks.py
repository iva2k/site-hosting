import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from devtools import file_tasks, hooks
from devtools.file_tasks import git, insert, parse

ROOT = Path(__file__).resolve().parents[1]
BACKLOG = """# Tasks

## Todo

### [Sprint5 2026-1220] [TO_REVIEW 003] Test

### [Bugs]

* [ ] 009 | P5 | _next_id: duplicate this line for a new task and bump this id |
"""
ROWS = """* [ ] @one | P2 | [BUG] Fix the issue. #### Check it. |

* [ ] @two | P3 | [DOCS] Explain the fix. #### Document [#@one]. | @one, 003
"""


class Rows(unittest.TestCase):
    def test_cross_repo_references(self):
        row = (
            "* [ ] @one | P2 | [BUG] Follow owner/repo#123. #### "
            "Check example.com#012 and [#003]. | owner/repo#123, example.com#012, 003"
        )
        result, _ = insert(BACKLOG, parse(row), "Bugs")
        self.assertIn(row.replace("@one", "009"), result)

    def test_bare_references(self):
        for text in ("#123", "See #123", "(#123)", "See owner/repo#123 and #123"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, r"Use \[#123\]"):
                parse(f"* [ ] @one | P2 | [BUG] {text}. #### Check it. |")

    def test_section(self):
        result, ids = insert(BACKLOG, parse(ROWS), "Sprint5")
        self.assertEqual(ids, {"@one": "009", "@two": "010"})
        self.assertIn("Document [#009]. | 009, 003\n\n### [Bugs]\n\n* [ ] 011", result)

    def test_invalid(self):
        for bad in (
            "",
            "invalid",
            ROWS * 2,
            ROWS.replace("P2", "P7"),
            ROWS + " | bad",
            ROWS.replace("[#@one]", "#2"),
            ROWS.replace("@one,", "@absent,"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                insert(BACKLOG, parse(bad), "Bugs")

    def test_pr_warning(self):
        with (
            patch("subprocess.check_output", return_value="#42 feature\n"),
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            file_tasks.warn_pull_requests()
            self.assertIn("origin/main", output.getvalue())
            self.assertIn("#42 feature", output.getvalue())


class TemporaryRemote(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)
        env = patch.dict(
            os.environ, GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull
        )
        env.start()
        self.addCleanup(env.stop)
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            os.environ.pop(key, None)
        git("init", "-q", "--bare", "-b", "main", "remote")
        git("init", "-q", "-b", "main", "work")
        os.chdir("work")
        git("config", "user.email", "test@example.test")
        git("config", "user.name", "Test")
        git("config", "core.autocrlf", "false")
        git("remote", "add", "origin", "../remote")
        Path("TASKS.md").write_text(BACKLOG, newline="\n")
        for path in (Path(".githooks/pre-push"), Path(".github/scripts/backlog-only.sh")):
            path.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / path, path)
            path.chmod(0o755)
        git("add", "--", "TASKS.md", ".githooks", ".github")
        git("commit", "-qm", "Initial")
        git("push", "-q", "origin", "main")
        git("switch", "-qc", "feature")

    def test_race_with_dirty_checkout(self):
        hooks.install()
        self.assertEqual(git("config", "core.hooksPath"), ".githooks")
        rival, _ = insert(BACKLOG, parse(ROWS.splitlines()[0]), "Bugs")
        Path("TASKS.md").write_text(rival, newline="\n")
        git("commit", "-qm", "Rival", "--", "TASKS.md")
        git("push", "-q", "origin", "HEAD:refs/heads/rival")
        Path("TASKS.md").write_text("staged")
        git("add", "--", "TASKS.md")
        Path("TASKS.md").write_text("unstaged")
        Path("untracked").touch()
        before = git("status", "--porcelain"), git("rev-parse", "HEAD"), git("worktree", "list")
        index = Path(".git/index").read_bytes()

        def race(*args):
            git("--git-dir=../remote", "update-ref", "refs/heads/main", "refs/heads/rival")
            return insert(*args)

        with patch.object(file_tasks, "insert", side_effect=race) as render:
            ids = file_tasks.file_tasks(parse(ROWS), "Bugs")
            self.assertEqual(render.call_count, 2)
        self.assertEqual(ids, {"@one": "010", "@two": "011"})
        self.assertEqual(Path(".git/index").read_bytes(), index)
        self.assertEqual(Path("TASKS.md").read_text(), "unstaged")
        self.assertEqual(git("show", ":TASKS.md"), "staged")
        self.assertEqual(before, (git("status", "--porcelain"), git("rev-parse", "HEAD"), git("worktree", "list")))
        actual = git("--git-dir=../remote", "show", "main:TASKS.md")
        self.assertIn("Document [#010]. | 010, 003\n\n* [ ] 012", actual)
        self.assertIn("* [ ] 009 | P2", actual)

    def test_hook_checks_every_commit_and_only_main(self):
        hooks.install()
        Path("nested").mkdir()
        Path("nested/TASKS.md").touch()
        git("add", "--", "nested/TASKS.md")
        git("commit", "-qm", "Wrong file")
        git("revert", "--no-edit", "HEAD")
        git("push", "-q", "origin", "feature")
        rejected = subprocess.run(["git", "push", "origin", "HEAD:main"], capture_output=True, text=True)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("nested/TASKS.md", rejected.stderr)
        self.assertEqual(git("--git-dir=../remote", "rev-parse", "main"), git("rev-parse", "main"))

    def test_preserve_existing_hooks(self):
        Path(".git/hooks").mkdir(exist_ok=True)
        Path(".git/hooks/pre-commit").touch()
        hooks.install()
        self.assertEqual(git("rev-parse", "--git-path", "hooks"), ".git/hooks")
        git("config", "core.hooksPath", "custom")
        hooks.install()
        self.assertEqual(git("config", "core.hooksPath"), "custom")

    def test_invalid_section_leaves_no_worktree(self):
        before = git("worktree", "list")
        with self.assertRaisesRegex(ValueError, "section"):
            file_tasks.file_tasks(parse(ROWS), "Absent")
        self.assertEqual(git("worktree", "list"), before)
        self.assertEqual(git("--git-dir=../remote", "rev-parse", "main"), git("rev-parse", "main"))
