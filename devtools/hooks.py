"""Enable the checkout's hooks without shadowing existing ones."""

from pathlib import Path
import subprocess
import sys


def install():
    if not Path(".git").exists():
        return
    setting = subprocess.run(["git", "config", "--get", "core.hooksPath"], capture_output=True, text=True)
    if setting.returncode == 0:
        if setting.stdout.strip() != ".githooks":
            print(
                "Keeping existing core.hooksPath. Run .githooks/pre-push from your pre-push hook.", file=sys.stderr
            )
        return
    if setting.returncode != 1:
        setting.check_returncode()
    hooks = Path(subprocess.check_output(["git", "rev-parse", "--git-path", "hooks"], text=True).strip())
    if any(hook for hook in hooks.glob("*") if not hook.name.endswith(".sample")):
        print("Keeping existing Git hooks. Run .githooks/pre-push from your pre-push hook.", file=sys.stderr)
        return
    subprocess.run(["git", "config", "--local", "core.hooksPath", ".githooks"], check=True)
