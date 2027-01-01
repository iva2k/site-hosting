"""File task rows on origin/main without using the current branch or index."""

import argparse
from pathlib import Path
import re
import subprocess
import sys
import tempfile

NAME = r"@[a-zA-Z][a-zA-Z0-9_-]*"
EXTERNAL = r"[\w./-]+#\d{3,}"
ROW = re.compile(rf"\* \[ \] ({NAME}) \| (P[1-5]) \| (\[[A-Z]+\] [^|]+? #### [^|]+) \|(?: (.+))?")
MARKER = re.compile(r"^\* \[ \] (\d{3,}) \| P5 \| _next_id: [^|\n]+ \|$", re.M)
MAIN = "refs/remotes/origin/main"


def parse(text):
    rows = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        match = ROW.fullmatch(line.rstrip())
        if not match:
            raise ValueError(f"Invalid task row on line {number}. See ./poe file-tasks --help")
        name, priority, details, blockers = match.groups()
        if name in rows:
            raise ValueError(f"Duplicate placeholder {name}")
        # Exclude cross-repo references only while checking local reference syntax.
        local = re.sub(rf"{EXTERNAL}\b", " ", details)
        if re.search(r"(?<!\[)#\d+|\[#(?!\d{3,}\]|" + NAME + r"\])", local):
            raise ValueError(f"Use [#123], [#@name] or owner/repo#123 in {name}")
        dependencies = [s.strip() for s in blockers.split(",")] if blockers else []
        for dep in dependencies:
            if not re.fullmatch(rf"{NAME}|{EXTERNAL}|\d{{3,}}", dep):
                raise ValueError(f"Invalid blocker {dep!r} in {name}")
        rows[name] = priority, details, dependencies
    if not rows:
        raise ValueError("No task rows supplied")
    return rows


def insert(backlog, rows, section):
    markers = list(MARKER.finditer(backlog))
    if len(markers) != 1 or backlog[markers[0].end() :].strip():
        raise ValueError("Expected one final _next_id row")
    marker = markers[0]
    first = int(marker[1])
    ids = {name: f"{first + i:03d}" for i, name in enumerate(rows)}
    if any(int(n) >= first for n in re.findall(r"^\* \[[ x]\] (\d+) \|", backlog[: marker.start()], re.M)):
        raise ValueError("_next_id is already in use or out of date")

    def resolve(name):
        if name not in ids:
            raise ValueError(f"Unknown placeholder {name}")
        return ids[name]

    lines = []
    for name, (priority, details, dependencies) in rows.items():
        details = re.sub(rf"\[#({NAME})\]", lambda m: f"[#{resolve(m[1])}]", details)
        deps = ", ".join(resolve(dep) if dep.startswith("@") else dep for dep in dependencies)
        lines.append(f"* [ ] {ids[name]} | {priority} | {details} |" + (f" {deps}" if deps else ""))

    pre, todo, body = backlog[: marker.start()].partition("## Todo\n")
    headers = list(re.finditer(rf"^### \[{re.escape(section)}(?:\]| )", body, re.M))
    if not todo or len(headers) != 1:
        raise ValueError(f"Expected one [{section}] section under Todo")
    end = body.find("\n### ", headers[0].end())
    end = len(body) if end == -1 else end + 1
    updated = pre + todo + body[:end].rstrip() + "\n\n" + "\n\n".join(lines) + "\n\n" + body[end:]
    return updated + backlog[marker.start() :].replace(marker[1], f"{first + len(ids):03d}", 1), ids


def git(*args, cwd=None):
    return subprocess.check_output(["git", *args], cwd=cwd, encoding="utf8").strip()


def fetch():
    git("fetch", "--no-tags", "origin", f"refs/heads/main:{MAIN}")
    return git("rev-parse", MAIN)


def file_tasks(rows, section):
    base = fetch()
    for attempt in range(3):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tasks"
            git("worktree", "add", "--quiet", "--detach", tree, base)
            try:
                path = tree / "TASKS.md"
                updated, ids = insert(path.read_text("utf8"), rows, section)
                path.write_text(updated, encoding="utf8", newline="\n")
                message = "File tasks " + " ".join(f"[#{n}]" for n in ids.values())
                git("commit", "-qm", message, "--", "TASKS.md", cwd=tree)
                commit = git("rev-parse", "HEAD", cwd=tree)
                # Resolve relative remote URLs in the same checkout that fetched main.
                push = subprocess.run(
                    ["git", "push", "--porcelain", "--no-follow-tags", "origin", f"{commit}:refs/heads/main"],
                    capture_output=True,
                    encoding="utf8",
                )
                if push.returncode == 0:
                    return ids
                latest = fetch()
                if subprocess.run(["git", "merge-base", "--is-ancestor", commit, latest]).returncode == 0:
                    return ids
                # A pre-push hook can see an unknown remote tip before Git reports a rejection.
                if latest == base or attempt == 2:
                    raise ValueError(f"Push failed:\n{push.stdout}{push.stderr}")
                print("main moved. Retrying with fresh task IDs.", file=sys.stderr)
                base = latest
            finally:
                git("worktree", "remove", "--force", tree)


def warn_pull_requests():
    try:
        prs = subprocess.check_output(
            [
                "gh",
                "pr",
                "list",
                "--base",
                "main",
                "--json",
                "number,headRefName",
                "--jq",
                r'.[] | "#\(.number) \(.headRefName)"',
            ],
            encoding="utf8",
        )
    except (OSError, subprocess.CalledProcessError):
        print("Could not list pull requests. Merge origin/main into open PR branches.", file=sys.stderr)
    else:
        if prs.strip():
            print("Merge origin/main into these open PR branches:\n" + prs.strip())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Example input:
* [ ] @one | P2 | [BUG] Fix the first issue. #### Check it. |
* [ ] @two | P3 | [DOCS] Explain the fix. #### Document [#@one]. | @one
""",
    )
    parser.add_argument("file", nargs="?", default="-", help="UTF-8 task rows (default: stdin)")
    parser.add_argument("--section", default="Bugs", help="Existing Todo section, e.g. Sprint21 (default: Bugs)")
    args = parser.parse_args()
    try:
        data = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
        assigned = file_tasks(parse(data.decode("utf-8-sig")), args.section)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
    for placeholder, task in assigned.items():
        print(f"{placeholder} -> [#{task}]")
    warn_pull_requests()
