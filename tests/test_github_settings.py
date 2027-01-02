import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devtools import github_settings as settings

REPO = settings.REPO
RULE = {
    "name": "main",
    "target": "branch",
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
    "bypass_actors": [],
    "rules": [{"type": "pull_request", "parameters": {}}, {"type": "non_fast_forward"}],
}
POLICY = f"{REPO}/environments/pypi/deployment-branch-policies"


class Settings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "rulesets").mkdir()
        (root / "rulesets/sample.json").write_text(json.dumps(RULE))
        (root / "environments.json").write_text(
            json.dumps({"pypi": {"reviewers": ["admin"], "branches": ["main"]}})
        )
        self.env = {
            "name": "pypi",
            "deployment_branch_policy": settings.CUSTOM,
            "protection_rules": [
                {
                    "type": "required_reviewers",
                    "reviewers": [{"type": "User", "reviewer": {"login": "admin", "id": 7}}],
                }
            ],
        }
        self.remote = {
            REPO: {"permissions": {"admin": True}},
            f"{REPO}/rulesets?includes_parents=false": [[], [{"name": "main", "id": 23}]],
            f"{REPO}/rulesets/23": dict(RULE, id=23, rules=list(reversed(settings.ruleset_fields(RULE)["rules"]))),
            f"{REPO}/environments": [{"environments": [self.env]}],
            POLICY: [{"branch_policies": [{"type": "branch", "name": "main"}]}],
            "users/admin": {"id": 7},
        }
        self.writes = []
        self.output = io.StringIO()
        for p in [
            patch.object(settings, "CONFIG", root),
            patch.object(settings, "api", self.api),
            patch("sys.stdout", self.output),
        ]:
            p.start()
            self.addCleanup(p.stop)

    def api(self, path, method="GET", data=None, *, pages=False):
        if method == "GET":
            self.assertEqual(pages, isinstance(self.remote[path], list))
            return self.remote[path]
        self.writes.append((method, path, data))

    def test_matching_with_defaults_and_different_order(self):
        self.assertEqual(settings.reconcile(check=True), 0)
        self.assertEqual(self.writes, [])

    def test_check_and_refusal_never_write(self):
        self.remote[f"{REPO}/rulesets/23"]["enforcement"] = "disabled"
        with patch("builtins.input", return_value="") as ask:
            self.assertEqual(settings.reconcile(check=True), 1)
            ask.assert_not_called()
            self.assertIn("disabled", self.output.getvalue())
            self.assertEqual(settings.reconcile(check=False), 1)
            ask.assert_called_once()
            self.assertEqual(self.writes, [])

    def test_create_missing_and_verify(self):
        self.remote[f"{REPO}/rulesets?includes_parents=false"] = [[]]
        self.remote[f"{REPO}/environments"] = [{"environments": []}]

        def approve(prompt):
            self.remote[f"{REPO}/rulesets?includes_parents=false"] = [[{"name": "main", "id": 88}]]
            self.remote[f"{REPO}/rulesets/88"] = RULE
            self.remote[f"{REPO}/environments"] = [{"environments": [self.env]}]
            return "yes"

        with patch("builtins.input", side_effect=approve):
            self.assertEqual(settings.reconcile(check=False), 0)
        self.assertEqual(len(self.writes), 3)
        self.assertEqual(self.writes[0], ("POST", f"{REPO}/rulesets", RULE))
        method, path, payload = self.writes[1]
        self.assertEqual((method, path), ("PUT", f"{REPO}/environments/pypi"))
        self.assertEqual(payload["reviewers"], [{"type": "User", "id": 7}])
        self.assertEqual(payload["deployment_branch_policy"], settings.CUSTOM)
        self.assertEqual(self.writes[2], ("POST", POLICY, {"name": "main", "type": "branch"}))

    def test_update_named_ruleset_and_preserve_extras(self):
        self.remote[f"{REPO}/rulesets/23"]["bypass_actors"] = [{"actor_id": 55}]
        self.remote[f"{REPO}/rulesets?includes_parents=false"][0].append({"name": "other", "id": 11})
        self.remote[f"{REPO}/environments"].append({"environments": [{"name": "staging"}]})
        self.remote[POLICY][0]["branch_policies"].append({"name": "main", "type": "tag"})
        self.env["protection_rules"][0]["reviewers"] = [{"type": "User", "reviewer": {"login": "extra", "id": 4}}]
        with patch("builtins.input", return_value="y"):
            self.assertEqual(settings.reconcile(check=False), 1)
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(self.writes[0], ("PUT", f"{REPO}/rulesets/23", RULE))
        self.assertEqual(self.writes[1][2]["reviewers"], [{"type": "User", "id": 4}, {"type": "User", "id": 7}])
        for extra in ("other", "staging", "tag main", "reviewer extra"):
            self.assertIn(extra, self.output.getvalue())

    def test_remove_last_reviewer_and_verify(self):
        (settings.CONFIG / "environments.json").write_text(
            json.dumps({"pypi": {"reviewers": [], "branches": ["main"]}})
        )
        rules = self.env["protection_rules"]
        rules.append({"type": "wait_timer", "wait_timer": 15})

        def approve(prompt):
            self.assertIn("Remove pypi reviewer admin", self.output.getvalue())
            rules.pop(0)
            return "yes"

        with patch("builtins.input", side_effect=approve) as ask:
            self.assertEqual(settings.main(["--remove-extras"]), 0)
            ask.assert_called_once()
        self.assertIn("matches", self.output.getvalue())
        self.assertEqual(len(self.writes), 1)
        method, path, payload = self.writes[0]
        self.assertEqual((method, path), ("PUT", f"{REPO}/environments/pypi"))
        self.assertEqual(payload["reviewers"], [])
        self.assertEqual(payload["wait_timer"], 15)
        self.assertEqual(payload["deployment_branch_policy"], settings.CUSTOM)

    def test_preview_team_and_policies_but_keep_unlisted_objects(self):
        self.remote[f"{REPO}/environments"].append({"environments": [{"name": "outside"}]})
        self.remote[f"{REPO}/rulesets?includes_parents=false"][0].append({"name": "other", "id": 11})
        self.env["protection_rules"][0]["reviewers"].append({"type": "Team", "reviewer": {"slug": "ops", "id": 8}})
        self.remote[POLICY].append(
            {
                "branch_policies": [
                    {"id": 3, "type": "tag", "name": "main"},
                    {"id": 4, "type": "branch", "name": "dev"},
                ]
            }
        )
        with patch("builtins.input", return_value="n") as ask:
            self.assertEqual(settings.main([]), 1)
            ask.assert_not_called()
            self.assertEqual(settings.main(["--remove-extras"]), 1)
            ask.assert_called_once()
        self.assertEqual(self.writes, [])
        for label in (
            "Remove pypi team ops",
            "Remove pypi tag main",
            "Remove pypi branch dev",
            "(kept): environment outside",
            "(kept): ruleset other",
        ):
            self.assertIn(label, self.output.getvalue())
        with patch("builtins.input", return_value="y"):
            self.assertEqual(settings.main(["--remove-extras"]), 1)
        self.assertEqual(self.writes[0][2]["reviewers"], [{"type": "User", "id": 7}])
        self.assertEqual(self.writes[1:], [("DELETE", f"{POLICY}/3", None), ("DELETE", f"{POLICY}/4", None)])

    def test_check_rejects_remove_extras(self):
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as error:
            settings.main(["--remove-extras", "--check"])
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.writes, [])

    def test_requires_admin(self):
        self.remote[REPO]["permissions"]["admin"] = False
        with self.assertRaisesRegex(ValueError, "admin"):
            settings.reconcile(check=False)
        self.assertEqual(self.writes, [])
