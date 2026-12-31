"""Run the mail hub's container: install it, watch its queue, and manage its mailboxes and aliases."""

import getpass
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import CHECKOUT, INSTALLED, interactive, mail_certs, mail_check, mail_config, resource
from .ask import confirm
from .files import digest, show_diff, write_whole
from .mail_config import CONTAINER, GENERIC, PORTS, PROJECT, SASL
from .sites import ADDRESS, DOMAIN, Inventory, load

RECORD = Path("/etc/site-hosting/mail.json")
UNITS = Path("/etc/systemd/system")
WATCH, CERTS = "site-hosting-mail-watch", "site-hosting-mail-certs"
STATE = Path("/var/lib/site-hosting-mail")  # a file per warning: when it was last sent; gone once all is well
KEPT = 3
# In the container
ACCOUNTS = "/tmp/docker-mailserver/postfix-accounts.cf"
ALIASES = "/tmp/docker-mailserver/postfix-virtual.cf"
ROUTES = "/etc/postfix/relayhost_map"  # what Postfix uses, made from postfix-relaymap.cf


@dataclass
class Record:
    """What the last install wrote. It holds no secret."""

    directory: str
    warn_to: str
    routes: dict[str, str]
    files: dict[str, str] = field(default_factory=dict)
    certs: dict[str, list[str]] = field(default_factory=dict)  # names per certificate, the hub's own first
    acme: dict | None = None  # without it the hub shows the edge's certificate

    def save(self) -> None:
        RECORD.parent.mkdir(parents=True, exist_ok=True)
        write_whole(RECORD, (json.dumps({"version": 1, **asdict(self)}, indent=2) + "\n").encode())


def read_record() -> Record | None:
    try:
        data = json.loads(RECORD.read_text("utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        raise ValueError(f"{RECORD} is damaged: move it away and run mail install again") from None
    if not isinstance(data, dict) or data.pop("version", None) != 1:
        raise ValueError(f"{RECORD} comes from another release of site-hosting")
    return Record(**data)


def installed() -> Record:
    record = read_record()
    if not record:
        raise ValueError(f"no {RECORD}: run site-hosting mail install first")
    return record


def docker(*args: str, text: str | None = None, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], input=text, stdout=subprocess.PIPE, encoding="utf-8")
    if check and done.returncode:
        raise ValueError(f"docker {args[0]} failed")
    return done.stdout


def inspect(template: str) -> str:
    """A fact about the container, or nothing when there is no container."""
    command = ["docker", "container", "inspect", "-f", template, CONTAINER]
    done = subprocess.run(command, capture_output=True, encoding="utf-8")
    if done.returncode and "No such container" not in done.stderr:
        raise ValueError(f"docker: {done.stderr.strip()}")
    return done.stdout.strip()


def state() -> str:
    return inspect("{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}") or "no container"


def running() -> bool:
    return state().startswith("running")


def image() -> str:
    """The pinned image, from the packaged file."""
    found = re.search(r"(?m)^    image: (\S+)$", resource("mail/compose.yaml").read_text("utf-8"))
    assert found
    return found[1]


def compose(directory: str, *args: str) -> None:
    file = f"{directory}/compose.yaml"
    subprocess.run(["docker", "compose", "-p", PROJECT, "-f", file, *args], check=True)


def in_hub(directory: str, *args: str, text: str = "") -> tuple[int, str]:
    """Run a command in the container, or in one of its own on the same config folder while the hub is down."""
    if running():
        command = ["docker", "exec", "-i", CONTAINER, *args]
    else:
        volume = f"{directory}/config:/tmp/docker-mailserver"
        command = ["docker", "run", "--rm", "-i", "--network", "none", "-v", volume, image(), *args]
    done = subprocess.run(command, input=text, stdout=subprocess.PIPE, encoding="utf-8")
    return done.returncode, done.stdout


def shell(directory: str, script: str, *args: str) -> str:
    code, out = in_hub(directory, "sh", "-c", script, "sh", *args)
    if code:
        raise ValueError("reading or changing the hub's lists failed")
    return out


# ---- install and status -----------------------------------------------------


@dataclass
class File:
    text: str
    mode: int = 0o644
    secret: bool = False
    unit: bool = False

    def shown(self, text: str) -> str:
        return mail_config.redact(text) if self.secret else text


def command() -> str:
    if not INSTALLED:
        return str(CHECKOUT / "bin/site-hosting")
    found = shutil.which("site-hosting")
    if not found:
        raise ValueError("site-hosting isn't on the PATH, and the timer needs it")
    return found


def interface() -> str:
    """The network interface of the default route."""
    routes = subprocess.run(["ip", "-j", "route", "show", "default"], stdout=subprocess.PIPE, encoding="utf-8")
    try:
        return re.fullmatch(r"[\w.@-]+", json.loads(routes.stdout)[0]["dev"])[0]  # type: ignore[index]
    except (ValueError, LookupError, TypeError):
        raise ValueError("this server has no default route") from None


def changed_by_operator(path: Path, file: File, record: Record | None, options) -> bool:
    """Whether an existing file stays: the operator changed it since the last install, and didn't name it.

    A file from before the first install stays only if it has a setting that the new one lacks."""
    if not path.exists() or options.reinstall == [] or path.name in (options.reinstall or ()):
        return False
    old = file.shown(path.read_bytes().decode())
    known = record.files.get(str(path)) if record else None
    now, new = mail_config.effective(old), mail_config.effective(file.shown(file.text))
    if not known:
        return not set(now) <= set(new)
    return known != digest(old) and now != new


def wanted_files(
    inventory: Inventory, secrets: dict[str, str] | None, record: Record | None, options
) -> dict[Path, File]:
    directory = Path(mail_config.hub(inventory)["directory"])
    files, static = {}, []
    for name, text in mail_config.static_files().items():
        path, file = directory / "config" / name, File(text)
        files[path] = file
        static.append(path.read_bytes().decode() if changed_by_operator(path, file, record, options) else text)
    files[directory / "compose.yaml"] = File(mail_config.compose_file(inventory, interface(), static))
    for name, text in mail_config.relay_files(inventory, secrets).items():
        files[directory / "config" / name] = File(text, 0o600, secret=name == SASL)
    for unit in (f"{name}.{kind}" for name in (WATCH, CERTS) for kind in ("service", "timer")):
        text = resource(f"mail/{unit}").read_bytes().decode()
        text = text.replace("__COMMAND__", command()).replace("__DIRECTORY__", str(directory))
        files[UNITS / unit] = File(text, unit=True)
    return files


def plan(files: dict[Path, File], record: Record | None, options) -> tuple[list[Path], list[Path]]:
    """Show what differs. Returns the files to write, and those that the operator changed, which stay."""
    write, kept = [], []
    selected = options.reinstall or ()
    for name in selected:
        if name not in [path.name for path in files]:
            raise ValueError(f"--reinstall: no file {name}. There are {', '.join(p.name for p in files)}")
    for path, file in files.items():
        if path.is_symlink():
            raise ValueError(f"refusing to replace symlink {path}")
        old = path.read_bytes().decode() if path.exists() else None
        if old is not None and options.secrets is None:
            old = file.shown(old)
        if old == file.text:
            continue
        new, shown = file.shown(file.text), None if old is None else file.shown(old)
        if shown is not None and mail_config.effective(shown) == mail_config.effective(new):
            print(f"{path}: {'a password changed' if shown == new else 'only comments change'}")
        else:
            show_diff(path, shown, new)
            if changed_by_operator(path, file, record, options):
                print(f"Keeping {path}, which wasn't written by site-hosting or was changed since.")
                print(f"To replace it after a review: --reinstall {path.name}")
                kept.append(path)
                continue
        write.append(path)
    return write, kept


def write_files(files: dict[Path, File], write: list[Path], record: Record | None) -> None:
    for path in write:
        file = files[path]
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not file.secret:
            old = path.read_bytes().decode()
            known = record.files.get(str(path)) if record else None
            if known != digest(old) and mail_config.effective(old) != mail_config.effective(file.text):
                backup = path.with_name(f"{path.name}.bak-{time.time_ns()}")
                shutil.copy2(path, backup)
                print(f"Kept the old one as {backup}")
        write_whole(path, file.text.encode(), file.mode)
        print(f"Wrote {path}")


def make_directories(directory: Path) -> None:
    """Only root reaches in: config holds password hashes and the relays' passwords, mail-data the mailboxes."""
    for path in (
        directory,
        *(directory / name for name in ("config", "mail-data", "mail-state", "mail-logs", "certs")),
    ):
        if not path.exists():
            path.mkdir(mode=0o700, parents=True)
            print(f"Created {path}")
    if directory.stat().st_mode & 0o077:
        directory.chmod(0o700)
        print(f"Closed {directory} to everyone but root")


def check_host(mail: dict) -> None:
    """Refuse before anything changes."""
    if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        raise ValueError("the mail hub needs Docker with its compose plugin")
    volume = mail["certificate"]["volume"] if "certificate" in mail else None
    if volume and subprocess.run(["docker", "volume", "inspect", volume], capture_output=True).returncode:
        raise ValueError(f"no Docker volume {volume}, which holds the hub's certificate: deploy the edge first")
    project = inspect('{{index .Config.Labels "com.docker.compose.project"}}')
    if state() != "no container" and project != PROJECT:
        raise ValueError(
            f"a container {CONTAINER} exists that Docker Compose project {PROJECT} doesn't own. Its mail stays in its "
            f"folders when you remove it: docker stop {CONTAINER} && docker rm {CONTAINER}"
        )
    if running():
        return
    for port in PORTS:
        for family, address in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
            try:
                with socket.socket(family, socket.SOCK_STREAM) as probe:
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    if family == socket.AF_INET6:
                        probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    probe.bind((address, port))
            except OSError as error:
                if error.errno == 98:  # in use. Anything else, such as no IPv6, isn't about the port.
                    raise ValueError(f"port {port} is in use: see sudo ss -ltnp 'sport = :{port}'") from None


def wait_healthy(seconds: int = 180) -> None:
    for attempt in range(seconds // 3):
        now = state()
        if now == "running healthy":
            return
        if not attempt:
            print("Waiting for the hub to be ready")
        if not now.startswith("running"):
            break
        time.sleep(3)
    raise ValueError(f"the hub isn't healthy but {state()}. See: docker logs --tail 50 {CONTAINER}")


def reload(program: str) -> None:
    done = subprocess.run(["docker", "exec", CONTAINER, program, "reload"], capture_output=True, encoding="utf-8")
    if done.returncode:
        raise ValueError(f"{program} didn't reload: {(done.stderr or done.stdout).strip()[-500:]}")


def reload_certificates() -> None:
    """Postfix and Dovecot read the certificates and the lists of names again. Logins and transfers go on."""
    for program in ("postfix", "dovecot"):
        reload(program)


def certificates_to_do(directory: Path, acme: dict, wanted: dict[str, list[str]]) -> bool:
    """Show the hub's certificates, and what install would get or delete."""
    folder, todo = directory / "certs", False
    for name, names in wanted.items():
        found = mail_certs.read(folder, name)
        if found and found.names == set(names) and found.server == acme["server"]:
            print(f"Certificate {name}: {', '.join(names)}, {found.left:.0f} days left")
        else:
            print(f"Certificate {name}: to {'replace' if found else 'get'}, for {', '.join(names)}")
            todo = True
    for name in mail_certs.existing(folder):
        if name not in wanted:
            print(f"Certificate {name}: to delete")
            todo = True
    return todo


def proposed_record(
    inventory: Inventory, files: dict[Path, File], kept: list[Path], record: Record | None
) -> Record:
    """The record install will save, including the old digests of files kept for review."""
    mail = mail_config.hub(inventory)
    certs = mail_config.certificates(inventory)
    acme = dict(mail["acme"]) if "acme" in mail else None
    proposed = Record(mail["directory"], mail["warn_to"], mail_config.routes(inventory), certs=certs, acme=acme)
    for path, file in files.items():
        old = record.files.get(str(path)) if record else None
        if path not in kept:
            proposed.files[str(path)] = digest(file.shown(file.text))
        elif old:
            proposed.files[str(path)] = old
    return proposed


def show_record_changes(record: Record | None, proposed: Record) -> None:
    if not record:
        print(f"Create {RECORD}")
        return
    old = asdict(record)
    for key, value in asdict(proposed).items():
        if value == old[key]:
            continue
        if key == "directory":
            print(f"{RECORD}: directory: {record.directory} -> {value}. Move the hub before installing.")
        elif isinstance(value, dict) or isinstance(old[key], dict):
            before, after = old[key] or {}, value or {}
            for name in sorted(before.keys() | after.keys()):
                if before.get(name) != after.get(name):
                    field = f"{key}.{name}"
                    if key == "files":
                        print(f"{RECORD}: update recorded digest for {name}")
                    else:
                        print(f"{RECORD}: {field}: {before.get(name, '-')} -> {after.get(name, '-')}")
        else:
            print(f"{RECORD}: {key}: {old[key]} -> {value}")


def install(options) -> int:
    if os.geteuid():  # type: ignore[attr-defined]
        raise ValueError("run this with sudo")
    inventory = load(options.config)
    mail = mail_config.hub(inventory)
    if options.secrets is None:
        raise ValueError("mail install needs --secrets FILE")
    secrets = mail_config.read_secrets(options.secrets, mail_config.secret_names(inventory))
    check_host(mail)
    record = read_record()
    files = wanted_files(inventory, secrets, record, options)
    directory = Path(mail["directory"])
    if record and record.directory != mail["directory"]:
        raise ValueError(
            f"the hub is in {record.directory}. To move it: stop it, move the folder, delete {RECORD}"
        )
    if not record and (directory / "config/postfix-accounts.cf").exists():
        print(f"Taking over the hub in {directory}: its mail, mailboxes, aliases and passwords stay as they are")
    write, kept = plan(files, record, options)
    make_directories(directory)
    proposed = proposed_record(inventory, files, kept, record)
    folder, certs, acme = directory / "certs", proposed.certs, proposed.acme
    new_certs, failed = mail_certs.obtain_all(folder, acme, certs, renew=False) if acme else (False, {})
    if acme and not mail_certs.read(folder, mail["host"]):
        raise ValueError(f"the hub needs a certificate for {mail['host']} first. Nothing else was changed")
    write_files(files, write, record)
    config = directory / "config"
    if not acme or not (config / mail_certs.POSTFIX).exists():
        mail_certs.write_lists(
            config, folder, {}
        )  # the programs don't start with a list of files that aren't there
    if proposed != record:
        proposed.save()
    if subprocess.run(["docker", "image", "inspect", image()], capture_output=True).returncode:
        docker("pull", image())
    if not mailboxes(mail["directory"]):
        # docker-mailserver stops when it has no account two minutes after its start.
        print("The hub needs a mailbox before it can start. Add one, then run mail install again:")
        for account in mail["accounts"] or [{"address": "ADDRESS"}]:
            print(f"  sudo site-hosting mail mailbox add {account['address']}")
        return 1
    before = inspect("{{.Id}}") if running() else ""
    compose(mail["directory"], "up", "-d", "--no-build")
    if directory / "config" / GENERIC in write and inspect("{{.Id}}") == before:
        reload("postfix")  # it applies the other relay files itself
    wait_healthy()
    if acme:
        # Only now: the container that ran before may not have the certificates' folder.
        if mail_certs.write_lists(config, folder, certs) or (new_certs and inspect("{{.Id}}") == before):
            reload_certificates()
        mail_certs.delete_others(folder, certs)
    for address in mailboxes(mail["directory"]):
        self_alias(mail["directory"], address)
    if any(files[path].unit for path in write):
        subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", f"{WATCH}.timer", f"{CERTS}.timer"], check=True)
    missing = [a["address"] for a in mail["accounts"] if a["address"] not in mailboxes(mail["directory"])]
    for address in missing:
        print(f"No mailbox for the account {address} yet: sudo site-hosting mail mailbox add {address}")
    print("The mail hub runs. Next: site-hosting mail check")
    if failed:
        print(
            f"Certificates missing or old: {', '.join(failed)}. The timer tries again twice a day, or run mail install"
        )
        return 1
    return KEPT if kept else 0


def status(options) -> int:
    inventory = load(options.config)
    mail = mail_config.hub(inventory)
    secrets = None
    if options.secrets is not None:
        secrets = mail_config.read_secrets(options.secrets, mail_config.secret_names(inventory))
    record = read_record()
    try:
        files = wanted_files(inventory, secrets, record, options)
        write, kept = plan(files, record, options)
        proposed = proposed_record(inventory, files, kept, record)
        show_record_changes(record, proposed)
        acme, wanted = proposed.acme, proposed.certs
        todo = certificates_to_do(Path(mail["directory"]), acme, wanted) if acme else False
    except PermissionError:
        raise ValueError("run this with sudo: only root can read the hub's files") from None
    if secrets is None:
        print("The relays' passwords weren't compared: that needs --secrets")
    print("Container:", state())
    if running():
        lists = read_lists()
        print(f"Mailboxes: {len(lists.mailboxes)}")
        for alias, targets in lists.aliases.items():
            if alias.startswith("@"):
                print(f"Catch-all: {alias} -> {', '.join(targets)}")
        print("Queue:", docker("exec", CONTAINER, "postqueue", "-p").strip().splitlines()[-1])
        timer = subprocess.run(["systemctl", "is-active", f"{WATCH}.timer"], capture_output=True, encoding="utf-8")
        print("Watch for stuck mail:", timer.stdout.strip() or "unknown")
    imap, smtp = ("imap.DOMAIN", "smtp.DOMAIN") if acme else (mail["host"], mail["host"])
    print(f"Mail apps: IMAP {imap} port 993 (SSL/TLS), SMTP {smtp} port 465 (SSL/TLS) or 587 (STARTTLS)")
    print("           The user name is the whole address.")
    if write or todo or proposed != record or not running():
        return 1
    return KEPT if kept else 0


# ---- mailboxes and aliases --------------------------------------------------


def read_lists() -> mail_check.Live:
    """The hub's lists as names only: the password hashes stay in the container."""
    if not running():
        raise ValueError(f"the hub isn't running: {state()}")
    script = """
      echo "== mailboxes"; if [ -f "$1" ]; then awk -F'|' 'NF && !/^#/ { print $1 }' "$1" || exit 1; fi
      echo "== aliases"; if [ -f "$2" ]; then cat "$2" || exit 1; fi; echo
      echo "== routes"; if [ -f "$3" ]; then cat "$3" || exit 1; fi; echo
      echo "== end" """
    return mail_check.read_live(docker("exec", CONTAINER, "sh", "-c", script, "sh", ACCOUNTS, ALIASES, ROUTES))


def mailboxes(directory: str) -> list[str]:
    script = "[ ! -f \"$1\" ] || awk -F'|' 'NF && !/^#/ { print $1 }' \"$1\""
    return shell(directory, script, ACCOUNTS).split()


def aliases(directory: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for line in shell(directory, '[ ! -f "$1" ] || cat "$1"', ALIASES).splitlines():
        words = line.replace(",", " ").split()
        if words and not words[0].startswith("#"):
            found.setdefault(words[0].lower(), []).extend(words[1:])
    return found


def self_alias(directory: str, address: str) -> None:
    """Add the line "ADDRESS ADDRESS" when the alias file has none for it.

    Postfix sends a domain's catch-all every address without a line of its own, mailboxes included, so this line keeps
    a mailbox's mail its own. docker-mailserver's setup refuses an alias named like a mailbox."""
    script = """
      touch "$2" || exit 2
      awk -v k="$1" '$1 == k { found = 1 } END { exit !found }' "$2" && exit 0
      [ -s "$2" ] && [ -n "$(tail -c 1 "$2")" ] && echo >> "$2"
      echo "$1 $1" >> "$2" && echo added"""
    if shell(directory, script, address, ALIASES):
        print(f"Added {address}'s own line to the aliases, which keeps its mail out of a catch-all")


def add_copy(directory: str, address: str, target: str) -> None:
    """Add a target to a mailbox's own line, and keep the mailbox in it. docker-mailserver's setup refuses that."""
    script = """
      umask 077; new=$3.new
      awk -v k="$1" -v t="$2" 'tolower($1) == k && !done {
        done = 1; key = $1; $1 = ""; n = split($0, old, /[ ,\\t]+/); line = k
        for (i = 1; i <= n; i++) if (old[i] != "" && tolower(old[i]) != k) line = line "," old[i]
        $0 = key " " line "," t
      } { print } END { exit !done }' "$3" > "$new" && cat "$new" > "$3" && rm -f "$new" """
    self_alias(directory, address)
    shell(directory, script, address, target, ALIASES)


def setup(directory: str, *args: str) -> None:
    """docker-mailserver's own command."""
    code, out = in_hub(directory, "setup", *args)
    if code:
        raise ValueError(out.strip() or "docker-mailserver's setup failed")


def new_password(address: str) -> str:
    """Ask twice at a terminal, or read one line, so that a script can pipe it in."""
    if interactive():
        password = getpass.getpass(f"New password for {address}: ")
        if getpass.getpass("Again: ") != password:
            raise ValueError("the passwords differ")
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    if len(password) < 10 or not password.isprintable() or password != password.strip():
        raise ValueError("a password needs at least 10 characters, and no blank at its ends")
    return password


def set_password(directory: str, address: str, password: str) -> None:
    """Write the login's line, new or changed. docker-mailserver's setup would show the password in the process list."""
    script = """
      umask 077; new=$2.new
      hash=$(openssl passwd -6 -stdin) && [ -n "$hash" ] && touch "$2" || exit 1
      awk -F'|' -v u="$1" '$1 != u' "$2" > "$new" && echo "$1|{SHA512-CRYPT}$hash" >> "$new" &&
      cat "$new" > "$2" && rm -f "$new" """
    code, _ = in_hub(directory, "sh", "-c", script, "sh", address, ACCOUNTS, text=password + "\n")
    if code:
        raise ValueError(f"writing {address}'s password failed")


def wait_for_password(address: str) -> None:
    """The hub applies a password a few seconds later, and until then a login with it fails."""
    if not running():
        return
    # Compared in the container, so that no hash leaves it.
    script = """
      h=$(awk -F'|' -v u="$1" '$1 == u { print $2; exit }' "$2") && [ -n "$h" ] &&
      awk -F: -v u="$1" -v h="$h" '$1 == u && $2 == h { f = 1 } END { exit !f }' /etc/dovecot/userdb"""
    command = ["docker", "exec", CONTAINER, "sh", "-c", script, "sh", address, ACCOUNTS]
    for _ in range(30):
        if not subprocess.run(command, capture_output=True).returncode:
            return
        time.sleep(2)
    raise ValueError(
        f"after a minute the hub doesn't use {address}'s new password yet: see docker logs {CONTAINER}"
    )


def add_mailbox(directory: str, address: str, catch_all: bool | None) -> None:
    if address in aliases(directory) and address not in mailboxes(directory):
        raise ValueError(f"{address} is an alias: delete it first")
    if address in mailboxes(directory):
        raise ValueError(f"{address} exists already. A new password: mail mailbox password {address}")
    password = new_password(address)
    set_password(directory, address, password)
    self_alias(directory, address)
    domain = "@" + address.partition("@")[2]
    current = aliases(directory).get(domain, [])
    if catch_all or (catch_all is None and address.startswith("mail@") and not current):
        for old in current:
            if old != address:
                setup(directory, "alias", "del", domain, old)
        if address not in current:
            setup(directory, "alias", "add", domain, address)
        current = [address]
    wait_for_password(address)
    print(f"Added the mailbox {address}")
    print(f"Mail to other addresses {domain}: " + (f"goes to {', '.join(current)}" if current else "is refused"))


def refuse_loops(boxes: set[str], lines: dict[str, list[str]], changed: dict, gone: str | None = None) -> None:
    """The one check for each change to copies and aliases. ``changed`` has the new targets of the lines that change, and
    ``gone`` is a mailbox that goes. No mail may stop arriving. And no added target may lead back to its own line, even
    where Postfix could leave that circle. A removal can't add one, unless mail falls to another line. It may do that,
    since it could be part of a cleanup."""
    before = {name: [target.lower() for target in targets] for name, targets in lines.items()}
    after = {name: targets for name, targets in {**before, **changed}.items() if targets}
    failures = mail_check.new_failures((boxes, before), (boxes - {gone}, after))
    if failures:
        raise ValueError(
            f"after this, mail to {', '.join(sorted(failures))} would go round in a loop and not arrive. "
            "First delete the alias or the copy that leads back (mail alias list)"
        )
    for name, targets in changed.items():
        for target in set(targets) - {name, *before.get(name, ())}:
            if source := mail_check.leads_back(name, target, boxes, after):
                raise ValueError(f"mail to {source} would go round in a loop, since {target} leads back to it")


def delete_mailbox(directory: str, address: str, delete_mail: bool) -> None:
    if address not in mailboxes(directory):
        raise ValueError(f"no mailbox {address}")
    domain = "@" + address.partition("@")[2]
    existing = aliases(directory)
    ends = existing.get(domain) == [address]
    copies = [target for target in existing.get(address, []) if target != address]
    changed = {name: [to.lower() for to in targets if to.lower() != address] for name, targets in existing.items()}
    refuse_loops(set(mailboxes(directory)), existing, {**changed, address: []}, gone=address)
    print(f"This removes the login {address} and takes it out of every alias.")
    if ends:
        print(f"It is the catch-all of {domain}, so mail to other addresses there will be refused.")
    if copies:
        print(f"New mail to it no longer goes to {', '.join(copies)} either.")
    print("Its mail is DELETED too, for good." if delete_mail else "Its mail stays on the disk.")
    confirm("Remove it?")
    if delete_mail and not running():
        raise ValueError("the hub must run to delete mail")
    for target in copies:  # else the line would stay, as an alias of these
        setup(directory, "alias", "del", address, target)
    setup(directory, "email", "del", "-y" if delete_mail else "-n", address)
    print(f"Removed {address}")


def mailbox(options) -> int:
    directory = installed().directory
    if options.do == "list":
        catch_alls = {alias: to for alias, to in aliases(directory).items() if alias.startswith("@")}
        for address in sorted(mailboxes(directory)):
            also = [alias for alias, to in catch_alls.items() if address in to]
            print(address, *([f"(catch-all of {', '.join(also)})"] if also else []))
        return 0
    address = options.address.lower()
    if not re.fullmatch(ADDRESS, address):
        raise ValueError(f"{address} isn't a mail address")
    if options.do == "add":
        add_mailbox(directory, address, options.catch_all)
    elif options.do == "delete":
        delete_mailbox(directory, address, options.delete_mail)
    else:
        if address not in mailboxes(directory):
            raise ValueError(f"no mailbox {address}")
        password = new_password(address)
        set_password(directory, address, password)
        wait_for_password(address)
        print(f"{address} has a new password")
    return 0


def alias(options) -> int:
    directory = installed().directory
    if options.do == "list":
        for name, targets in sorted(aliases(directory).items()):
            if targets != [name]:  # a mailbox's own line
                print(name, "->", ", ".join(targets))
        return 0
    name, target = options.alias.lower(), options.address.lower()
    if not re.fullmatch(ADDRESS, name) and not re.fullmatch("@" + DOMAIN, name):
        raise ValueError(f"{name} is neither a mail address nor @domain")
    if not re.fullmatch(ADDRESS, target):
        raise ValueError(f"{target} isn't a mail address")
    existing = aliases(directory)
    current = existing.get(name, [])
    if options.do == "add":
        boxes = set(mailboxes(directory))
        if name == target:
            raise ValueError(f"{name} can't be an alias of itself")
        if target.rpartition("@")[2] not in mail_check.local_domains(boxes, existing):
            raise ValueError(f"{target}: the hub can't forward mail outside its domains")
        if target in current:
            raise ValueError(f"{name} goes to {target} already")
        own = [name] if name in boxes else []
        refuse_loops(boxes, existing, {name: [*([old.lower() for old in current] or own), target]})
        if name in boxes:
            add_copy(directory, name, target)
            current = [name, *(old for old in current if old != name)]
            print(f"{name} keeps its mail, and {target} gets a copy. {target} can now send as {name} too")
        else:
            setup(directory, "alias", "add", name, target)
        current.append(target)
    else:
        if target not in current:
            raise ValueError(f"{name} doesn't go to {target}")
        if name == target:
            raise ValueError(f"{name} is a mailbox, and this line keeps its mail out of a catch-all")
        refuse_loops(
            set(mailboxes(directory)), existing, {name: [old.lower() for old in current if old != target]}
        )
        setup(directory, "alias", "del", name, target)
        current.remove(target)
    print(name, "->", ", ".join(current) or "nothing")
    return 0


# ---- stuck mail -------------------------------------------------------------


def stuck_mail(record: Record, queue: str, now: float) -> tuple[str, str]:
    """The sender and text of a warning about messages that wait for over an hour, or two empty strings.

    The sender is one whose relay has no stuck mail, if there is one: the warning goes through a relay too."""
    old = [m for m in map(json.loads, filter(str.strip, queue.splitlines())) if now - m["arrival_time"] > 3600]
    if not old:
        return "", ""
    old.sort(key=lambda m: m["arrival_time"])

    def relay_for(address: str) -> str | None:
        # Postfix looks for the whole address before the @domain.
        address = address.lower()
        return record.routes.get(address) or record.routes.get("@" + address.rpartition("@")[2])

    stuck = {relay_for(m["sender"]) for m in old}
    senders = ["mail" + name if name.startswith("@") else name for name in record.routes]
    sender = next((name for name in senders if relay_for(name) not in stuck), senders[0] if senders else "")

    def clean(text: str) -> str:
        return "".join(c if " " <= c <= "~" else "?" for c in text)

    server = socket.gethostname()
    count = f"{len(old)} message{'s wait' if len(old) > 1 else ' waits'}"
    text = [
        f"From: {sender}",
        f"To: {record.warn_to}",
        f"Subject: [{server}] {count} in the mail hub's queue",
        "Auto-Submitted: auto-generated",
        "",
        f"{count} in the mail hub's queue for over an hour. Postfix retries for 5 days, then returns a message to its",
        "sender.",
        "",
    ]
    for m in old[:20]:
        text.append(f"{m['queue_id']}, {int(now - m['arrival_time']) // 3600} h, from {clean(m['sender'])}")
        for r in m["recipients"][:5]:
            text.append(clean(f"  to {r['address']}: {r.get('delay_reason', 'no attempt yet')}")[:600])
    if len(old) > 20:
        text.append(f"... and {len(old) - 20} more")
    text += ["", f"Try again now, on {server}: sudo docker exec {CONTAINER} postqueue -f", ""]
    return sender, "\n".join(text)


def warn(record: Record, name: str, sender: str, message: str) -> None:
    """Send a warning from inside the container, which needs no login and no certificate. At most once a day."""
    stamp = STATE / name
    if stamp.exists() and time.time() - stamp.stat().st_mtime < 86100:
        print(f"Warned {record.warn_to} less than a day ago")
        return
    docker("exec", "-i", CONTAINER, "sendmail", "-i", "-f", sender, "--", record.warn_to, text=message)
    print(f"Warned {record.warn_to} as {sender}")
    STATE.mkdir(parents=True, exist_ok=True)
    stamp.touch()


def watch() -> int:
    """Warn by mail while mail is stuck, at most once a day. A relay that refuses mail shows nowhere else."""
    record = installed()
    if not running():
        raise ValueError(f"the hub isn't running: {state()}")
    sender, message = stuck_mail(record, docker("exec", CONTAINER, "postqueue", "-j"), time.time())
    if not message:
        print("Nothing waits in the hub's queue for over an hour")
        (STATE / "warned").unlink(missing_ok=True)
        return 0
    print(message.partition("\n\n")[2])
    warn(record, "warned", sender, message)
    return 0


# ---- certificates -----------------------------------------------------------


def shown_certificates(wanted: dict[str, list[str]], own: bool) -> dict[str, mail_certs.Shown]:
    """What an app gets for each name. Needs no root."""
    names = [name for each in wanted.values() for name in each]
    return mail_certs.read_shown(
        docker("exec", CONTAINER, "bash", "-c", mail_certs.PROBE, "sh", *names), wanted, own
    )


def certificate_warning(record: Record, problems: list[str]) -> tuple[str, str]:
    server = socket.gethostname()
    senders = ["mail" + name if name.startswith("@") else name for name in record.routes]
    text = [
        f"From: {senders[0] if senders else ''}",
        f"To: {record.warn_to}",
        f"Subject: [{server}] The mail hub's certificates need attention",
        "Auto-Submitted: auto-generated",
        "",
        "Mail apps refuse to connect once a certificate has expired. Mail still arrives and waits in the mailboxes.",
        "",
        *("".join(c if " " <= c <= "~" else "?" for c in problem) for problem in problems[:40]),
        "",
        f"Try again now, on {server}: sudo site-hosting mail certs",
        "",
    ]
    return senders[0] if senders else "", "\n".join(text)


def probe_certificates(record: Record, *, before_reload: bool) -> dict[str, mail_certs.Shown]:
    """Allow time for a reload or a slow start, but return a stale certificate for repair right away."""
    for attempt in range(20):
        if attempt:
            time.sleep(3)
        shown = shown_certificates(record.certs, bool(record.acme))
        if before_reload and any(each.stale for each in shown.values()):
            break
        problems = [problem for each in shown.values() for problem in each.problems]
        if not problems or (attempt >= 4 and not any("no certificate" in text for text in problems)):
            break
    return shown


def certs(options) -> int:
    """Get, renew and delete certificates as the last install wanted them, then look at what the hub shows."""
    record = installed()
    if os.geteuid():  # type: ignore[attr-defined]
        raise ValueError("run this with sudo")
    problems, directory = [], Path(record.directory)
    changed = False
    if record.acme:
        folder = directory / "certs"
        changed, failed = mail_certs.obtain_all(folder, record.acme, record.certs, renew=True)
        problems = [f"{name} wasn't renewed: {reason}" for name, reason in failed.items()]
        changed |= mail_certs.write_lists(directory / "config", folder, record.certs)
    if not running():
        raise ValueError(f"the hub isn't running: {state()}")
    wait_healthy()
    # A previous run may have written the new certificate but stopped before the reload.
    shown = {} if changed else probe_certificates(record, before_reload=True)
    reload_failed = False
    if changed or any(each.stale for each in shown.values()):
        try:
            reload_certificates()
        except (ValueError, OSError) as error:
            reload_failed = True
            problems.append(f"certificate reload failed: {error}")
            print(problems[-1])
        shown = probe_certificates(record, before_reload=False)
    if record.acme and not reload_failed:
        mail_certs.delete_others(folder, record.certs)
    for name, each in shown.items():
        print(f"{name}: " + ("; ".join(each.problems) or f"{each.left:.0f} days left"))
        problems += [f"{name}: {problem}" for problem in each.problems]
    if not problems:
        (STATE / "certs-warned").unlink(missing_ok=True)
    elif options.warn:
        warn(record, "certs-warned", *certificate_warning(record, problems))
    return int(bool(problems))


def check(options) -> int:
    inventory = load(options.config)
    mail = mail_config.hub(inventory)
    secrets = None
    if options.secrets is not None:
        used = (inventory.relays[name] for name in mail_check.relay_names(inventory, options.domains))
        names = [relay["api_secret"] for relay in used if "api_secret" in relay]
        secrets = mail_config.read_secrets(options.secrets, names) if names else {}
    live = read_lists()
    live.certificates = shown_certificates(mail_config.certificates(inventory), "acme" in mail)
    reports = mail_check.check(inventory, live, options.domains, secrets, options.resolver)
    for report in reports:
        print("\n".join(report.lines))
    return max(report.code for report in reports)


def manage(options) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)  # keep the order with what Docker prints
    if options.action == "mailbox":
        return mailbox(options)
    if options.action == "alias":
        return alias(options)
    if options.action == "watch":
        return watch()
    if options.action == "certs":
        return certs(options)
    return {"install": install, "status": status, "check": check}[options.action](options)
