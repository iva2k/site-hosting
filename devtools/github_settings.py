"""Compare and reconcile the repository's GitHub settings through the admin's gh login."""

import argparse
import difflib
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import quote

CONFIG = Path(__file__).resolve().parents[1] / ".github"
REPO = "repos/iva2k/site-hosting"
CUSTOM = {"protected_branches": False, "custom_branch_policies": True}


def api(path, method="GET", data=None, *, pages=False):
    args = ["gh", "api", "--method", method, path]
    if pages:
        args.extend(["--paginate", "--slurp"])
    if data is not None:
        args.extend(["--input", "-"])
    result = subprocess.run(
        args,
        input=json.dumps(data) if data is not None else None,
        capture_output=True,
        encoding="utf8",
        check=True,
    )
    return json.loads(result.stdout) if result.stdout else None


def items(path, key=None):
    for page in api(f"{REPO}/{path}", pages=True):
        yield from page[key] if key else page


def ordered(value):
    """GitHub can return checks, rules and actors in any order."""
    if isinstance(value, list):
        return sorted(map(ordered, value), key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, dict):
        return {k: ordered(v) for k, v in value.items()}
    return value


def differs(name, actual, desired):
    def lines(value):
        return json.dumps(ordered(value), sort_keys=True, indent=2).splitlines()

    diff = list(
        difflib.unified_diff(lines(actual), lines(desired), f"GitHub {name}", f"local {name}", lineterm="")
    )
    if diff:
        print(*diff, sep="\n")
    return bool(diff)


def ruleset_fields(record):
    # Ignore response metadata. Make GitHub's implicit defaults explicit on both sides.
    fields = {k: record[k] for k in ("name", "target", "enforcement", "conditions", "bypass_actors", "rules")}
    defaults = {
        "pull_request": {
            "allowed_merge_methods": ["merge", "squash", "rebase"],
            "required_reviewers": [],
            "require_extra_approval_for_unattributed_changes": True,
        },
        "required_status_checks": {"do_not_enforce_on_create": False},
    }
    return {
        **fields,
        "rules": [
            {**rule, "parameters": {**defaults[rule["type"]], **rule["parameters"]}}
            if rule["type"] in defaults
            else rule
            for rule in fields["rules"]
        ],
    }


def plan_rulesets(changes, extras):
    remote = {}
    for ruleset in items("rulesets?includes_parents=false"):
        name = ruleset["name"]
        if name in remote:
            raise ValueError(f"Ambiguous ruleset name: {name}")
        remote[name] = ruleset["id"]
    names = set()
    for path in sorted((CONFIG / "rulesets").glob("*.json")):
        desired = json.loads(path.read_text("utf8"))
        name = desired["name"]
        if name in names:
            raise ValueError(f"Duplicate ruleset in files: {name}")
        names.add(name)
        endpoint = f"{REPO}/rulesets"
        if name not in remote:
            differs(name, None, desired)
            changes.append((endpoint, "POST", desired))
            continue
        endpoint += f"/{remote.pop(name)}"
        current = ruleset_fields(api(endpoint))
        if differs(name, current, ruleset_fields(desired)):
            changes.append((endpoint, "PUT", desired))
    extras.extend(f"ruleset {name}" for name in remote)


def plan_environments(changes, extras, remove_extras):
    remote = {env["name"]: env for env in items("environments", "environments")}
    for name, desired in json.loads((CONFIG / "environments.json").read_text("utf8")).items():
        path = f"environments/{quote(name, safe='')}"
        policies = path + "/deployment-branch-policies"
        env = remote.pop(name, {})
        rules = {rule["type"]: rule for rule in env.get("protection_rules", [])}
        approval = rules.get("required_reviewers", {})
        reviewers = approval.get("reviewers", [])
        users = {r["reviewer"]["login"] for r in reviewers if r["type"] == "User"}
        wanted = set(desired["reviewers"])
        missing = wanted - users
        keep = []
        for r in reviewers:
            reviewer = r["reviewer"]
            if r["type"] == "Team" or reviewer["login"] not in wanted:
                label = "team " + reviewer["slug"] if r["type"] == "Team" else "reviewer " + reviewer["login"]
                if remove_extras:
                    print(f"Remove {name} {label}")
                    continue
                extras.append(f"{name} {label}")
            keep.append({"type": r["type"], "id": reviewer["id"]})
        custom = env.get("deployment_branch_policy") == CUSTOM
        branches = set()
        removals = []
        if custom:
            for policy in items(policies, "branch_policies"):
                if policy["type"] == "branch" and policy["name"] in desired["branches"]:
                    branches.add(policy["name"])
                elif remove_extras and policy["type"] in ("branch", "tag"):
                    print(f"Remove {name} {policy['type']} {policy['name']}")
                    removals.append((f"{REPO}/{policies}/{policy['id']}", "DELETE", None))
                else:
                    extras.append(f"{name} {policy['type']} {policy['name']}")
        if not custom or missing or len(keep) != len(reviewers):
            if not custom or missing:
                print(f"Set {name} to selected branches, add reviewers {sorted(missing)}")
            # PUT replaces the reviewer list. Preserve the other protection settings.
            add = [{"type": "User", "id": api(f"users/{quote(u, safe='')}")["id"]} for u in sorted(missing)]
            payload = {
                "reviewers": keep + add,
                "deployment_branch_policy": CUSTOM,
                "prevent_self_review": approval.get("prevent_self_review", False),
                "wait_timer": rules.get("wait_timer", {}).get("wait_timer", 0),
            }
            changes.append((f"{REPO}/{path}", "PUT", payload))
        for branch in sorted(set(desired["branches"]) - branches):
            print(f"Allow {name} deployments from branch {branch}")
            changes.append((f"{REPO}/{policies}", "POST", {"type": "branch", "name": branch}))
        changes.extend(removals)
    extras.extend(f"environment {name}" for name in remote)


def reconcile(check, remove_extras=False):
    if not api(REPO)["permissions"]["admin"]:
        raise ValueError(f"Sign in to gh as an admin of {REPO}.")
    changes, extras = [], []
    plan_rulesets(changes, extras)
    plan_environments(changes, extras, remove_extras)
    for extra in extras:
        print(f"Extra on GitHub (kept): {extra}")
    if not changes and not extras:
        print(f"{REPO} matches .github settings.")
        return 0
    if (
        check
        or not changes
        or input(f"Apply {len(changes)} changes to {REPO}? [y/N] ").lower() not in ("y", "yes")
    ):
        return 1
    for path, method, data in changes:
        print(method, path)
        api(path, method, data)
    return reconcile(check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Only compare, exit nonzero for differences")
    mode.add_argument(
        "--remove-extras",
        action="store_true",
        help="Remove unlisted reviewers and deployment policies in configured environments",
    )
    return reconcile(**vars(parser.parse_args(argv)))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as error:
        sys.exit(error.stderr or str(error))
    except (EOFError, KeyError, OSError, ValueError) as error:
        sys.exit(f"Cannot reconcile GitHub settings: {error}")
