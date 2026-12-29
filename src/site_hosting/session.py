from __future__ import annotations

import getpass
import os
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .ask import ask_yes
from .ssh import (
    DEFAULT_SSH_OPTS,
    WIN_DIRECT_SLAVE_UNRELIABLE,
    SshTools,
    can_connect_without_password,
    close_ssh_master,
    find_app,
    find_tools,
    make_master_socket_path,
    open_ssh_master,
    repair_console_output,
    ssh_args,
    ssh_supports_multiplex,
    to_msys_path,
    verify_ssh_password,
)

# Append the public key on stdin to ~/.ssh/authorized_keys unless that exact line is there already.
ADD_KEY_COMMAND = (
    'umask 077 && mkdir -p ~/.ssh && f=~/.ssh/authorized_keys && touch "$f" && k=$(cat) && '
    'if grep -qxF -- "$k" "$f"; then echo "the key was already in $f"; '
    'else { [ ! -s "$f" ] || [ -z "$(tail -c1 "$f")" ] || echo; printf "%s\\n" "$k"; } >> "$f" '
    '&& echo "key added to $f"; fi'
)


def key_has_passphrase(keygen: str, key: Path) -> bool:
    """True if ``key`` can't be read with an empty passphrase."""
    result = subprocess.run(
        [keygen, "-y", "-P", "", "-f", to_msys_path(str(key))],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    return result.returncode != 0


def setup_key_login(
    tools: SshTools, ssh_target: str, identity: str | None, port: int | None
) -> tuple[str, str | None] | None:
    """Make key login to ``ssh_target`` work: the first step for a server from zero.

    The key is ``identity``, or ``~/.ssh/id_ed25519``; ssh-keygen makes it when
    it doesn't exist. Its public half goes into the server's
    ``~/.ssh/authorized_keys`` over one password login. Returns the key's path
    and, when sshpass took the password, the password (sudo's, most likely);
    None when key login still doesn't work.
    """
    key = Path(identity).expanduser() if identity else Path.home() / ".ssh" / "id_ed25519"
    # A key in Python's home that ssh doesn't look at by itself (an MSYS2 ssh
    # can have another home) may already be authorized.
    if key.exists() and can_connect_without_password(tools.ssh, ssh_target, str(key), port):
        print(f"  Key login works with {key}.\n")
        return str(key), None
    keygen = find_app("ssh-keygen", Path(tools.ssh).parent)
    if not keygen:
        print("  ssh-keygen not found next to ssh: make a key with it and pass it with -i.", file=sys.stderr)
        return None
    if not key.exists():
        key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        print(f"  Making a new key, {key}. ssh-keygen asks for a passphrase: Enter for none.")
        comment = f"{getpass.getuser()}@{socket.gethostname()} site-hosting"
        made = subprocess.run([keygen, "-t", "ed25519", "-f", to_msys_path(str(key)), "-C", comment], check=False)
        repair_console_output()
        if made.returncode != 0 or not key.exists():
            print("  ssh-keygen failed.", file=sys.stderr)
            return None
    pub_path = Path(f"{key}.pub")
    if not pub_path.exists():
        print(f"  {pub_path} is missing. Write it with: ssh-keygen -y -f {key} > {pub_path}", file=sys.stderr)
        return None
    pub = pub_path.read_text(encoding="utf-8").strip()

    print(f"  Adding {pub_path.name} to ~/.ssh/authorized_keys on {ssh_target}, over one password login.")
    opts = [*DEFAULT_SSH_OPTS, "-o", "PubkeyAuthentication=no", *ssh_args(None, port)]
    prefix: list[str] = []
    password: str | None = None
    pwd_file: str | None = None
    if tools.sshpass:
        verified = verify_ssh_password(tools.sshpass, tools.ssh, ssh_target, opts)
        if verified is None:
            return None
        password, pwd_file = verified
        prefix = [tools.sshpass, "-f", to_msys_path(pwd_file)]
    try:
        # ssh reads a password from the terminal, not from stdin, which
        # carries the key; its errors go straight to the console.
        added = subprocess.run(
            [*prefix, tools.ssh, *opts, ssh_target, ADD_KEY_COMMAND],
            input=(pub + "\n").encode("utf-8"),
            stdout=subprocess.PIPE,
            check=False,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        print("  The server didn't answer in time.", file=sys.stderr)
        return None
    finally:
        repair_console_output()
        if pwd_file is not None:
            try:
                os.unlink(pwd_file)
            except OSError:
                pass
    if added.returncode != 0:
        print(
            f"  Adding the key failed (ssh exit {added.returncode}). If the server takes no passwords,\n"
            "  add this line to ~/.ssh/authorized_keys there some other way, then run this again:\n"
            f"    {pub}",
            file=sys.stderr,
        )
        return None
    print(f"  {added.stdout.decode('utf-8', errors='replace').strip()}")
    if can_connect_without_password(tools.ssh, ssh_target, str(key), port):
        print("  Key login works.\n")
        return str(key), password
    if key_has_passphrase(keygen, key):
        print(
            f"  The key has a passphrase: add it to your agent (ssh-add {key}), then run this again.",
            file=sys.stderr,
        )
    else:
        print(
            "  The server still refuses the key. Check sshd's PubkeyAuthentication and AllowUsers there,\n"
            "  and that only you can write your home directory and ~/.ssh.",
            file=sys.stderr,
        )
    return None


@dataclass
class Session:
    """How to reach a server: ``[*prefix, tools.ssh, *options, target, ...]``."""

    target: str
    tools: SshTools
    prefix: list[str]
    options: list[str]
    identity: str | None
    sudo_password: str | None = None


@contextmanager
def session(
    ssh_target: str,
    identity: str | None = None,
    port: int | None = None,
    *,
    multiplex: bool = True,
    force_multiplex: bool = False,
) -> Iterator[Session]:
    """Log in with as few prompts as possible, offering to set up key login. Ends with SystemExit if that fails."""
    tools = find_tools()
    print("  Discovered toolchain:")
    print(f"    ssh:     {tools.ssh}")
    print(f"    sshpass: {tools.sshpass or '(not found)'}")
    print()

    # Probe whether key / agent auth works. If it does, no prompts at all.
    # If not, prefer sshpass (one prompt total, password fed to every ssh /
    # scp / rsync invocation), falling back to ssh-multiplex (one prompt
    # for the master, then re-prompts on Windows MSYS2 since the slave
    # attach there is broken - see WIN_DIRECT_SLAVE_UNRELIABLE).
    print("  Probing SSH authentication mode (≤15s)…")
    needs_password = not can_connect_without_password(tools.ssh, ssh_target, identity, port)

    ssh_prefix: list[str] = []
    password_file: str | None = None
    sudo_password: str | None = None
    use_master = False

    # Key login first: every later step, and every later run, then needs no
    # SSH password. Declining keeps the password paths below.
    if needs_password and ask_yes(f"  Key login to {ssh_target} doesn't work yet. Set it up now?", default=True):
        key_login = setup_key_login(tools, ssh_target, identity, port)
        if key_login is None:
            raise SystemExit(1)
        identity, sudo_password = key_login
        needs_password = False

    if not needs_password:
        print("  Key / agent auth works - no password prompts expected.\n")
    elif tools.sshpass:
        print(f"  Password auth needed for {ssh_target}; sshpass available.")
        print("  Enter the password ONCE; it'll be auto-fed to every ssh / scp / rsync call.")
        # Verify the password with a test ssh before committing to the full
        # deploy; on sshpass exit 5 (rejected) the helper re-prompts, up to
        # 3 attempts. Saves users from wading through a half-broken deploy
        # caused by a typo'd password.
        verify_sshopts = DEFAULT_SSH_OPTS + ssh_args(identity, port)
        result = verify_ssh_password(tools.sshpass, tools.ssh, ssh_target, verify_sshopts)
        if result is None:
            raise SystemExit(1)
        sudo_password, password_file = result
        # password_file stays in native form for the os.unlink() at exit;
        # the path inside the ssh_prefix arg list goes through to_msys_path
        # so MSYS sshpass gets a path it parses cleanly (and so the same
        # ssh_prefix is safe to splice into rsync's `-e` shell argument).
        ssh_prefix = [tools.sshpass, "-f", to_msys_path(password_file)]
        # Keep the password in scope so the remote pre-flight can pipe it
        # to `sudo -S` (matches upload.sh's "we already have the password,
        # feed it" pattern) for definitive port-listener detection without
        # re-prompting. Released when the session ends.
    else:
        print(
            "  Password auth needed but sshpass is not installed. Falling back to\n"
            "  the ssh multiplex master - one prompt for the master, but on Windows\n"
            "  MSYS2 each direct ssh exec will still re-prompt due to the AF_UNIX\n"
            "  slave-attach bug.\n"
            "\n"
            "  For a single-prompt deploy, install sshpass on this machine:\n"
            "    MSYS2 / Git Bash:  pacman -S sshpass\n"
            "    Debian / Ubuntu:   sudo apt-get install sshpass\n"
            "    macOS / Homebrew:  brew install hudochenkov/sshpass/sshpass\n"
            "\n"
            "  Or set up key auth:  ssh-copy-id " + ssh_target + "\n",
            file=sys.stderr,
        )
        use_master = multiplex
        if use_master and not force_multiplex and not ssh_supports_multiplex(tools.ssh):
            print(
                "  Note: local ssh is Windows native OpenSSH; multiplex disabled too.\n"
                "        Use --force-multiplex to override, or run from Git Bash / WSL.\n"
            )
            use_master = False

    mux_socket: str | None = None
    if use_master:
        mux_socket = make_master_socket_path(ssh_target, port)
        if open_ssh_master(tools.ssh, ssh_target, identity, port, mux_socket):
            print("  SSH master established.\n")
        else:
            print("  SSH master setup failed; falling back to per-command authentication.\n", file=sys.stderr)
            try:
                Path(mux_socket).unlink(missing_ok=True)
            except OSError:
                pass
            mux_socket = None

    # Direct ssh / scp slave commands: only attach to master where it
    # actually helps. With sshpass, master is unnecessary (sshpass already
    # eliminates prompts). On Windows MSYS2 the slave attach is broken
    # for direct exec even when there's a master.
    # mux_socket is kept in native (Windows) form for Python file ops
    # like Path(...).unlink(); convert to MSYS form on the way out to
    # ssh, which on MSYS prefers the /c/... layout for socket paths.
    direct_mux_opts: list[str] = []
    if mux_socket and not WIN_DIRECT_SLAVE_UNRELIABLE:
        direct_mux_opts = ["-o", f"ControlPath={to_msys_path(mux_socket)}"]

    sshopts = DEFAULT_SSH_OPTS + direct_mux_opts + ssh_args(identity, port)

    try:
        yield Session(ssh_target, tools, ssh_prefix, sshopts, identity, sudo_password)
    finally:
        if mux_socket is not None:
            close_ssh_master(tools.ssh, ssh_target, mux_socket)
            try:
                Path(mux_socket).unlink(missing_ok=True)
            except OSError:
                pass
        if password_file is not None:
            try:
                os.unlink(password_file)
            except OSError:
                pass
