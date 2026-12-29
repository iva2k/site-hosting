"""Questions on the terminal."""

from . import interactive


def ask_yes(label: str, *, default: bool) -> bool:
    """Ask a yes/no question; Enter gives ``default``, and no input at all (EOF) means no."""
    try:
        raw = input(f"{label} {'[Y/n]' if default else '[y/N]'} ").strip().lower()
    except EOFError:
        print()
        return False
    return default if not raw else raw in ("y", "yes")


def terminal():
    if not interactive():
        raise ValueError("a terminal is required for this step")


def confirm(question):
    """Stop unless someone at a terminal agrees."""
    terminal()
    if input(question + " [y/N] ").lower() not in ("y", "yes"):
        raise ValueError("declined")
