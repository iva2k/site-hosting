from __future__ import annotations

import getpass
import pydoc
import secrets
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from . import package_version
from .ask import ask_yes
from .session import Session
from .ssh import repair_console_output, run_streaming_ssh

# ---- the server step --------------------------------------------------------
#
# What every server needs (docs/server-setup.md, "Once per server"): packages
# and this repo in /opt/site-hosting, whose scripts run as root. A part adds
# its own packages and setup with a Step. "inspect"
# runs as the login user and changes nothing. "review" (git fetch and the
# incoming diff) and "apply" run as root, through sudo. Every step checks
# first, so a run on a server that is set up changes nothing.

SITE_HOSTING_DIR = "/opt/site-hosting"
SITE_HOSTING_REPO = "https://github.com/iva2k/site-hosting.git"
PACKAGES = "git python3 python3-yaml ca-certificates"
DECLINED = 3


@dataclass(frozen=True)
class Step:
    """What a part adds to the server step.

    ``script`` holds bash functions whose names start with ``name``:
    _inspect and _installed print what the part would change, before and with
    the installed command. An optional _review shows file differences from the
    fetched target without running its code. _prepare runs before the checkout changes and
    _install after it, both as root. They print the same status lines as the
    script below.
    """

    name: str
    title: str
    packages: str
    script: str


SERVER_SCRIPT_BODY = r"""
g() { git -c safe.directory="$DIR" -C "$DIR" "$@"; }

missing_packages() {
  local p out=""
  for p in $PACKAGES; do
    # shellcheck disable=SC2016
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q ' installed$' || out="$out $p"
  done
  echo "${out# }"
}

inspect() {
  local uid missing part
  uid=$(id -u)
  echo "set: uid=$uid"
  if [ "$uid" != 0 ]; then
    # Probe the shell used by review and apply. true alone may be exempt.
    if ! command -v sudo >/dev/null; then
      echo "error: you aren't root and sudo isn't installed: log in as root, or install sudo"
    elif sudo -n -H -- bash -c : 2>/dev/null; then
      echo "set: sudo=nopass"
    fi
  fi
  if ! command -v apt-get >/dev/null || ! command -v dpkg-query >/dev/null; then
    echo "error: no apt-get: this step knows Debian and Ubuntu only. Set the server up by hand (docs/server-setup.md)"
    return
  fi
  missing=$(missing_packages)
  if [ -n "$missing" ]; then echo "plan: install packages: $missing"; else echo "ok: packages: $PACKAGES"; fi
  for part in $PARTS; do "${part}_inspect"; done
  inspect_repo
  if [ "$(readlink /usr/local/bin/site-hosting)" != "$DIR/bin/site-hosting" ]; then
    echo "plan: link /usr/local/bin/site-hosting to $DIR/bin/site-hosting"
  fi
}

inspect_repo() {
  local owner mode head url up part
  if [ ! -e "$DIR" ]; then
    echo "plan: clone $REPO at $REF into $DIR"
    return
  fi
  if [ ! -d "$DIR/.git" ]; then
    echo "error: $DIR exists but isn't a git clone: move it away, then run this again"
    return
  fi
  read -r owner mode < <(stat -c '%U %a' -- "$DIR")
  if [ "$owner" != root ] || (( (8#$mode & 8#022) != 0 )); then
    echo "error: $DIR belongs to $owner with mode $mode, but its scripts run as root, so only root may change it: sudo chown -R root:root $DIR && sudo chmod -R go-w $DIR"
    return
  fi
  if ! command -v git >/dev/null; then
    echo "warn: git is missing, so $DIR wasn't checked for updates: run this again after the install"
    return
  fi
  if ! head=$(g rev-parse HEAD 2>/dev/null); then
    echo "error: git can't read $DIR"
    return
  fi
  if ! url=$(g remote get-url origin); then
    echo "error: $DIR has no origin"
    return
  fi
  if [ -n "$(g status --porcelain --untracked-files=no 2>/dev/null)" ]; then
    echo "error: $DIR has local changes (git -C $DIR status): commit or drop them, then run this again"
    return
  fi
  up=$(git ls-remote -- "$url" "refs/tags/$REF" "refs/heads/$REF" 2>/dev/null | cut -f1)
  if [[ $REF =~ ^[0-9a-f]{40}$ ]]; then up=$REF; fi
  if [[ $up == *$'\n'* ]]; then
    echo "error: ambiguous server ref $REF"
    return
  fi
  if [ -z "$up" ]; then
    echo "error: cannot resolve $REF at $url"
  elif [ "$ALLOW_BACK" = 0 ] && [ "$up" != "$head" ] && g merge-base --is-ancestor "$up" HEAD 2>/dev/null; then
    echo "warn: $DIR is ahead of $REF. Leaving it alone"
  elif [ "$up" = "$head" ]; then
    echo "ok: $DIR at ${head:0:12}, the same as $url"
  else
    echo "plan: update $DIR from ${head:0:12} to ${up:0:12}, after you read the diff"
    echo "set: upstream=$up"
    TARGET=$up
  fi
  if [ -x "$DIR/bin/site-hosting" ]; then
    for part in $PARTS; do "${part}_installed"; done
  fi
}

# Show the exact tree change, including a requested downgrade.
review() {
  local part
  exec </dev/null
  g fetch --quiet origin "$TARGET" || return 1
  if ! g merge-base --is-ancestor HEAD "$TARGET" && [ "$ALLOW_BACK" != 1 ]; then
    echo "error: server is ahead or diverged. Review and select --server-ref explicitly"
    return 1
  fi
  echo "set: count=$(g rev-list --count "HEAD...$TARGET")"
  echo "diff:"
  g --no-pager log --oneline --left-right "HEAD...$TARGET" &&
    g --no-pager diff HEAD "$TARGET" || return 1
  for part in $PARTS; do
    if declare -F "${part}_review" >/dev/null; then "${part}_review" || return 1; fi
  done
}

apply() {
  local missing pkgs part
  exec </dev/null
  umask 022
  export DEBIAN_FRONTEND=noninteractive
  missing=$(missing_packages)
  if [ -n "$missing" ]; then
    echo "== installing $missing"
    read -r -a pkgs <<< "$missing"
    if ! apt-get update -q || ! apt-get install -y -q "${pkgs[@]}"; then
      echo "error: apt-get failed"
      return 1
    fi
  fi
  for part in $PARTS; do "${part}_prepare" || return 1; done
  if [ ! -e "$DIR" ]; then
    git clone --no-checkout --quiet -- "$REPO" "$DIR" || return 1
    g checkout --detach --quiet "$REF" || g checkout --detach --quiet "origin/$REF" || return 1
    echo "  cloned $REPO into $DIR"
  elif [ -n "$TARGET" ]; then
    g checkout --detach --quiet "$TARGET" || { echo "error: checkout in $DIR failed"; return 1; }
    echo "  updated $DIR"
  fi
  for part in $PARTS; do "${part}_install" || return 1; done
  echo "  $DIR at $(g log -1 --format='%h %s')"
  if [ "$(readlink /usr/local/bin/site-hosting)" != "$DIR/bin/site-hosting" ]; then
    ln -sT "$DIR/bin/site-hosting" /usr/local/bin/site-hosting || return 1
  fi
  return 0
}
"""


def build_server_script(
    mode: str,
    *,
    target: str = "",
    sudo_password: str | None = None,
    steps: Sequence[Step] = (),
    server_ref: str | None = None,
    directory: str = SITE_HOSTING_DIR,
) -> str:
    """The server step's bash script for ``mode``: inspect, review or apply.

    inspect runs as the login user. review and apply hand the same functions
    to ``sudo bash -c``, with the password on sudo's stdin when sudo asks for
    one, or run them directly when the login user is root. ``target`` is the
    release commit the operator was shown: apply checks it out and goes no
    further. ``steps`` are the parts that this server runs.
    """
    packages = " ".join(dict.fromkeys(" ".join([*(step.packages for step in steps), PACKAGES]).split()))
    body = "\n".join(
        [
            "set -u",
            f"PACKAGES={shlex.quote(packages)}",
            f"PARTS={shlex.quote(' '.join(step.name for step in steps))}",
            f"DIR={shlex.quote(directory)}",
            f"REPO={shlex.quote(SITE_HOSTING_REPO)}",
            f"TARGET={shlex.quote(target)}",
            f"REF={shlex.quote(server_ref or 'v' + package_version())}",
            f"ALLOW_BACK={int(bool(server_ref))}",
            *(step.script for step in steps),
            SERVER_SCRIPT_BODY,
            mode,
        ]
    )
    if mode == "inspect":
        return body + "\n"
    eof = f"SERVER_EOF_{secrets.token_hex(8)}"
    return (
        "\n".join(
            [
                "set -u",
                f"PASSWORD={shlex.quote(sudo_password or '')}",
                f"root_script=$(cat <<'{eof}'",
                body,
                eof,
                ")",
                'if [ "$(id -u)" = 0 ]; then bash -c "$root_script"',
                'elif [ -n "$PASSWORD" ]; then printf \'%s\\n\' "$PASSWORD" | sudo -S -H -p \'\' -- bash -c "$root_script"',
                'else sudo -n -H -- bash -c "$root_script"',
                "fi",
            ]
        )
        + "\n"
    )


@dataclass
class ServerReport:
    """What a server-step script printed: ``set:`` values, status lines, and the rest."""

    values: dict[str, str]
    lines: list[tuple[str, str]]  # (ok | plan | warn | error, message)
    other: list[str]  # lines that are none of these (ssh / sudo chatter, failures)
    diff: str | None  # what follows a "diff:" line


def parse_server_report(text: str) -> ServerReport:
    """Split a server-step script's output into its parts."""
    report = ServerReport(values={}, lines=[], other=[], diff=None)
    raw = text.splitlines(keepends=True)
    for i, line in enumerate(raw):
        stripped = line.rstrip("\r\n")
        if stripped == "diff:":
            report.diff = "".join(raw[i + 1 :])
            break
        kind, sep, msg = stripped.partition(": ")
        if sep and kind == "set":
            key, _, value = msg.partition("=")
            report.values[key] = value
        elif sep and kind in ("ok", "plan", "warn", "error", "detail"):
            report.lines.append((kind, msg))
        elif stripped:
            report.other.append(stripped)
    return report


def run_captured_ssh(cmd: list[str], script: str, timeout: int = 300) -> tuple[int, str]:
    """Run ``script`` through ``cmd`` (an ``ssh ... bash -s``) and return its exit code and output."""
    try:
        proc = subprocess.run(
            cmd,
            input=script.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 124, "error: the server didn't answer in time\n"
    finally:
        repair_console_output()
    return proc.returncode, proc.stdout.decode("utf-8", errors="replace")


def print_server_lines(report: ServerReport) -> None:
    """Print a report's status lines, one per line, with a short label."""
    labels = {"ok": "ok  ", "plan": "todo", "warn": "warn", "error": "FAIL", "detail": "    "}
    for kind, msg in report.lines:
        print(f"  {labels[kind]}  {msg}")


def server_step(
    login: Session,
    steps: Sequence[Step] = (),
    *,
    directory: str = SITE_HOSTING_DIR,
    server_ref: str | None = None,
    otherwise: str = "",
    exit_on_decline: bool = False,
) -> int:
    """Bring the server up to date for its parts; return the exit code.

    Inspects as the login user; with nothing to do, that's all, and no sudo
    password is asked. Otherwise it shows what it would change and, for an
    update of the checkout, the incoming commits with their diff, then
    applies everything as root once the operator says yes. Declining leaves
    the server as it is and returns 0 so the edge deploy goes on, or
    DECLINED when a caller asks to distinguish a refusal from success.
    ``otherwise`` is what the operator can do instead of a fix.
    """
    titles = ", ".join(["packages", *(step.title for step in steps), directory])
    print(f"\n=== Server: {titles} ===")
    cmd = [*login.prefix, login.tools.ssh, *login.options, login.target, "bash", "-s"]
    rc, out = run_captured_ssh(
        cmd,
        build_server_script("inspect", directory=directory, server_ref=server_ref, steps=steps),
        timeout=120,
    )
    report = parse_server_report(out)
    if "uid" not in report.values:
        print(f"  Couldn't inspect the server (exit {rc}):", file=sys.stderr)
        for line in report.other or out.splitlines():
            print(f"    {line}", file=sys.stderr)
        return 1
    print_server_lines(report)
    if any(kind == "error" for kind, _ in report.lines):
        print(f"\n  Fix the FAIL lines above{otherwise}.", file=sys.stderr)
        return 1
    todo = [msg for kind, msg in report.lines if kind == "plan"]
    if not todo:
        print("  Nothing to do.")
        return 0

    if report.values["uid"] != "0" and report.values.get("sudo") != "nopass" and not login.sudo_password:
        # getpass asks on the terminal itself, so stdin may hold the inventory (--sites -).
        try:
            login.sudo_password = getpass.getpass(f"\n  sudo password for {login.target}: ")
        except (EOFError, KeyboardInterrupt):
            login.sudo_password = None
        if not login.sudo_password:
            print("\n  No sudo password: server left as it is.", file=sys.stderr)
            return 1

    upstream = report.values.get("upstream", "")
    if upstream:
        rc, out = run_captured_ssh(
            cmd,
            build_server_script(
                "review",
                target=upstream,
                sudo_password=login.sudo_password,
                directory=directory,
                server_ref=server_ref,
                steps=steps,
            ),
        )
        review = parse_server_report(out)
        if rc != 0 or review.diff is None:
            print(f"  Couldn't fetch the update into {directory} (exit {rc}):", file=sys.stderr)
            for kind, msg in review.lines:
                print(f"    {kind}: {msg}", file=sys.stderr)
            for line in review.other:
                print(f"    {line}", file=sys.stderr)
            return 1
        count = review.values.get("count", "?")
        print(
            f"\n  The update brings {count} commit(s) to {directory}, whose scripts run as root."
            "\n  Read them before you say yes" + (" (q leaves the pager)." if sys.stdout.isatty() else ":")
        )
        if sys.stdout.isatty():
            pydoc.pager(review.diff)
        else:
            print(review.diff)
        print("\n  To do:")
        for msg in todo:
            print(f"    - {msg}")

    if not ask_yes(f"\nApply these changes on {login.target}?", default=False):
        print("  Server left as it is.")
        return DECLINED if exit_on_decline else 0
    print()
    rc = run_streaming_ssh(
        cmd,
        build_server_script(
            "apply",
            target=upstream,
            sudo_password=login.sudo_password,
            directory=directory,
            server_ref=server_ref,
            steps=steps,
        ),
    )
    if rc != 0:
        print(f"\n  The server step failed (exit {rc}): see the lines above.", file=sys.stderr)
        return 1
    print("  Server step done.")
    return 0
