"""Replace files on a server: show the change, keep a backup, and undo everything if a later step fails."""

import difflib
import hashlib
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def show_diff(path: Path, old: str | None, new: str | None) -> None:
    """Print what would change. None stands for a file that doesn't exist or gets removed."""
    diff = "".join(
        difflib.unified_diff(
            (old or "").splitlines(True),
            (new or "").splitlines(True),
            str(path),
            "removed" if new is None else "proposed",
        )
    )
    encoding = sys.stdout.encoding or "utf-8"
    print(diff.encode(encoding, "backslashreplace").decode(encoding))


def write_whole(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Write a file, by default one that everyone may read. Readers see the old content or all of the new."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
    try:
        tmp.write_bytes(data)
        tmp.chmod(mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def replaced(files: dict[Path, str | None]):
    """Replace the files, or remove those with None. If the block fails, put them all back."""
    backups: dict[Path, Path | None] = {}
    try:
        for path, text in files.items():
            path.parent.mkdir(exist_ok=True)
            backup = None
            if path.exists():
                backup = path.with_name(path.name + ".bak-" + str(time.time_ns()))
                shutil.copy2(path, backup)
            backups[path] = backup
            if text is None:
                path.unlink()
            else:
                path.write_bytes(text.encode())
                path.chmod(0o644)
        yield
    except BaseException:
        for path, backup in backups.items():
            if backup:
                shutil.copy2(backup, path)
            else:
                path.unlink(missing_ok=True)
        raise
