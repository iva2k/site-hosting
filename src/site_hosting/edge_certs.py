"""List the certificates that Traefik keeps, and remove those that no route uses any more.

Traefik never deletes a certificate: a name taken off the edge stays in its store, and Traefik goes on trying to
renew it. The private keys stay on the server: what comes back from there are the names, the dates and a checksum.
"""

from __future__ import annotations

import argparse
import ast
import itertools
import json
import re
import shlex
import ssl
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

from .ask import confirm
from .edge_records import DEFAULT_REMOTE_DIR, SERVERS_FILE, load_servers
from .sites import load
from .ssh import DEFAULT_SSH_OPTS, find_tools, ssh_args

# Runs on the server, with its own Python and docker. `docker cp` reaches the stores also while Traefik is stopped.
COMMON = r"""
import hashlib, io, json, os, signal, subprocess, sys, tarfile, time
from pathlib import Path

root = Path(sys.argv[1]).expanduser()
if not root.is_dir():
    sys.exit(f"no directory {root} on the server")
os.chdir(root)

def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], stdout=subprocess.PIPE, check=True, **kwargs).stdout

def container():
    ids = docker("compose", "ps", "-aq", "traefik").decode().split()
    if len(ids) != 1:
        sys.exit(f"no Traefik container of {root}")
    return json.loads(docker("inspect", ids[0]))[0]

def routes():
    if not Path("dynamic").is_dir():
        sys.exit(f"no {root}/dynamic")
    return {
        str(path): path.read_text("utf-8")
        for path in sorted(Path("dynamic").rglob("*"))
        if path.suffix in (".yml", ".yaml", ".toml") and path.is_file()
    }

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

def stores(name):
    # {file: (its tar header, its content)}
    found = {}
    with tarfile.open(fileobj=io.BytesIO(docker("cp", name + ":/letsencrypt/.", "-"))) as tar:
        for member in tar:
            file = member.name[2:] if member.name.startswith("./") else member.name
            if member.isfile() and "/" not in file and file.endswith(".json"):
                text = tar.extractfile(member).read().decode()
                found[file] = (member, json.loads(text) if text.strip() else {})
    return found

def state(traefik, files, keys):
    # All that decides which certificates are in use: the routes, Traefik's settings and every certificate.
    return digest([files, traefik["Args"], keys])

def certificates(found):
    for file, (_, content) in sorted(found.items()):
        for resolver, body in content.items():
            for item in (body or {}).get("Certificates") or []:
                domain = item["domain"]
                yield [file, resolver, domain["main"], domain.get("sans") or [], digest(item["certificate"])], item
"""

READ = (
    COMMON
    + r"""
import base64
traefik = container()
files = routes()
found = []
for key, item in certificates(stores(traefik["Id"])):
    dates = subprocess.run(["openssl", "x509", "-noout", "-dates"], input=base64.b64decode(item["certificate"]),
                           stdout=subprocess.PIPE, check=True).stdout.decode()
    found.append({"key": key, **dict(line.split("=", 1) for line in dates.splitlines())})
mark = state(traefik, files, [each["key"] for each in found])
print(json.dumps({"files": files, "state": mark, "args": traefik["Args"], "certificates": found}))
"""
)

PRUNE = (
    COMMON
    + r"""
wanted = json.loads(sys.argv[2])
traefik = container()
name, running = traefik["Id"], traefik["State"]["Running"]
signal.signal(signal.SIGHUP, signal.SIG_IGN)  # a lost connection must not leave Traefik stopped

def current():
    found = stores(name)
    keys = [key for key, _ in certificates(found)]
    if state(container(), routes(), keys) != wanted["state"]:
        raise SystemExit("The routes, Traefik's settings or the certificates have changed since the list was made. "
                         "Nothing was removed: run it again.")
    return found

def put(entries):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as tar:
        for file, header, content in entries:
            info = tarfile.TarInfo(file)
            info.mode, info.uid, info.gid, info.mtime = 0o600, header.uid, header.gid, int(time.time())
            text = json.dumps(content, indent=2).encode()
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
    docker("cp", "-", name + ":/letsencrypt", input=data.getvalue())

current()
problem = None
try:
    if running:
        docker("compose", "stop", "traefik")
    found = current()  # Traefik may have written its stores until now
    stamp = time.strftime("%Y%m%d-%H%M%S")
    changed = sorted({key[0] for key in wanted["remove"]})
    put([(f"{file}.bak-{stamp}", *found[file]) for file in changed])
    kept = [key for key, _ in certificates(found) if key not in wanted["remove"]]
    entries = []
    for file in changed:
        header, content = found[file]
        for resolver, body in content.items():
            if body and body.get("Certificates"):
                body["Certificates"] = [
                    item for key, item in certificates({file: (header, {resolver: body})}) if key not in wanted["remove"]
                ]
        entries.append((file, header, content))
    put(entries)
    if [key for key, _ in certificates(stores(name))] != kept:
        problem = "The stores don't hold what they should."
    print(f"Removed {len(wanted['remove'])}. The stores as they were: "
          + ", ".join(f"/letsencrypt/{file}.bak-{stamp}" for file in changed) + " in the container")
finally:
    if running:
        docker("compose", "start", "traefik")
if running:
    time.sleep(3)
    state = container()
    if not state["State"]["Running"] or state["RestartCount"] != traefik["RestartCount"]:
        problem = (problem or "") + " Traefik doesn't stay up: see docker compose logs traefik."
    else:
        print("Traefik is running again.")
if problem:
    sys.exit(problem.strip())
"""
)

QUOTED = r"""(`[^`]*`|"(?:\\.|[^"\\])*")"""


@dataclass
class Certificate:
    """One entry of a store. ``key`` is what the server knows it by."""

    key: list
    start: float
    end: float
    loaded: bool = True

    @property
    def store(self) -> str:
        return self.key[0]

    @property
    def resolver(self) -> str:
        return self.key[1]

    @property
    def names(self) -> list[str]:
        return list(dict.fromkeys(name.lower() for name in [self.key[2], *self.key[3]]))

    def covers(self, name: str) -> bool:
        return name in self.names or ("*." + name.partition(".")[2] in self.names and not name.startswith("*."))


@dataclass
class Router:
    """The names that a TLS router serves. ``asked`` are those that ``resolver`` gets certificates for."""

    name: str
    resolver: str | None
    asked: set[str]
    served: set[str]
    patterns: list[str]
    anyone: bool = False  # it also takes names that can't be told from its rule


def strings(rule: str, matcher: str) -> list[str]:
    """The arguments of every ``matcher(...)`` in a rule."""
    found = []
    for call in re.findall(rf"\b{matcher}\(\s*({QUOTED}(?:\s*,\s*{QUOTED})*)\s*\)", rule, re.I):
        for text in re.findall(QUOTED, call[0]):
            found.append(text[1:-1] if text[0] == "`" else json.loads(text))
    return found


def parse(path: str, text: str) -> dict:
    """One of Traefik's dynamic files. A file that can't be read for sure stops the command."""
    if any("{{" in line for line in text.splitlines() if not line.lstrip().startswith("#")):
        raise ValueError(f"{path} is a Go template, so its routes can't be read here")
    try:
        if path.endswith(".toml"):
            try:
                import tomllib  # type: ignore[import-not-found,unused-ignore]
            except ImportError:
                raise ValueError(f"{path}: TOML needs Python 3.11 or newer") from None
            data = tomllib.loads(text)
        else:
            data = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as error:
        raise ValueError(f"can't read {path}: {error}") from None
    if data is not None and not isinstance(data, dict):
        raise ValueError(f"can't read {path}: not a mapping")
    return data or {}


def wanted_names(domains: Iterable[dict]) -> set[str]:
    return {
        str(name).lower() for entry in domains for name in [entry.get("main"), *(entry.get("sans") or [])] if name
    }


def routers(files: dict[str, str], every: bool = False) -> list[Router]:
    """Every router that needs a certificate. ``every``: also those without ``tls``."""
    found = []
    for path, text in files.items():
        data = parse(path, text)
        for kind, host in (("http", "Host"), ("tcp", "HostSNI")):
            for name, router in ((data.get(kind) or {}).get("routers") or {}).items():
                tls = router.get("tls")
                if (tls is None or tls is False) and not every:
                    continue
                tls = tls if isinstance(tls, dict) else {}
                if tls.get("passthrough"):
                    continue
                rule = str(router.get("rule") or "")
                named = strings(rule, host)
                hosts = {text.lower() for text in named if text != "*"}
                domains = wanted_names(tls.get("domains") or [])
                resolver = tls.get("certResolver")
                found.append(
                    Router(
                        name,
                        resolver,
                        (domains or hosts) if resolver else set(),
                        hosts | domains,
                        # With domains, those are what the resolver gets certificates for, whatever the rule matches.
                        [] if resolver and domains else strings(rule, host + "Regexp"),
                        not (resolver and domains) and ("*" in named or any_host(rule, host)),
                    )
                )
        for name, store in ((data.get("tls") or {}).get("stores") or {}).items():
            generated = store.get("defaultGeneratedCert") or {}
            asked = wanted_names([generated.get("domain") or {}])
            if asked:
                found.append(Router(f"tls.stores.{name}", generated.get("resolver"), asked, asked, []))
    return found


def takes(pattern: str, name: str) -> bool:
    """Whether a HostRegexp can match a host that a certificate's name stands for. In doubt it can.

    A wildcard stands for any label, and no test shows that a pattern matches none of them. Go's syntax isn't quite
    Python's: what Python reads differently, or can't read, counts as a match. So does the {name:pattern} of Traefik 2."""
    if name.startswith("*.") or "[[:" in pattern or re.search(r"\{\s*[A-Za-z]", pattern):
        return True
    try:
        return bool(re.search(pattern, name, re.I))
    except re.error:
        return True


def any_host(rule: str, host: str) -> bool:
    """Whether a rule can match a host that none of its Host matchers names, as PathPrefix(`/x`) or !Host(`x`) does."""
    logic = re.sub(
        rf"\b{host}(?:Regexp)?\(\s*@(?:\s*,\s*@)*\s*\)", " HOST ", re.sub(QUOTED, "@", rule), flags=re.I
    )
    logic = re.sub(r"\b\w+\([^()]*\)", " OTHER ", logic)
    logic = logic.replace("&&", " and ").replace("||", " or ").replace("!", " not ")

    def values(node: ast.expr) -> set[bool]:
        """What a part can be for a host that no matcher names."""
        if isinstance(node, ast.Name):
            return {"HOST": {False}, "OTHER": {False, True}}[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return {not value for value in values(node.operand)}
        if isinstance(node, ast.BoolOp):
            join = all if isinstance(node.op, ast.And) else any
            return {join(parts) for parts in itertools.product(*map(values, node.values))}
        raise ValueError

    try:
        return True in values(ast.parse(logic.strip(), mode="eval").body)
    except (SyntaxError, ValueError, KeyError):
        return True


def uses(certificates: list[Certificate], wanting: list[Router], now: float) -> list[list[str]]:
    """For each certificate, the routers that use it.

    A name with a resolver uses the certificates of that resolver. Without a valid one there, and for a router
    without a resolver, it can be any certificate that covers the name: Traefik serves whichever fits, and asks for
    no other as long as one does.
    """
    users: list[list[str]] = [[] for _ in certificates]
    for router in wanting:
        for name in sorted(router.asked | router.served):
            covering = [i for i, item in enumerate(certificates) if item.loaded and item.covers(name)]
            own = [i for i in covering if name in router.asked and certificates[i].resolver == router.resolver]
            for i in own if any(certificates[i].end > now for i in own) else covering:
                users[i].append(router.name)
        for i, item in enumerate(certificates):
            if item.loaded and (
                router.anyone or any(takes(pattern, name) for pattern in router.patterns for name in item.names)
            ):
                users[i].append(router.name)
    return [list(dict.fromkeys(names)) for names in users]


def judge(found: dict, now: float) -> tuple[list[tuple[Certificate, list[str]]], list[str]]:
    """The certificates, each with the routers that use it, and what a person must know before a removal."""
    flags = [str(arg) for arg in found["args"]]
    loaded = {
        (match[1].lower(), match[2])
        for flag in flags
        if (
            match := re.fullmatch(r"--certificatesresolvers\.([^.]+)\.acme\.storage=/letsencrypt/(.+)", flag, re.I)
        )
    }
    certificates = [
        Certificate(
            item["key"],
            ssl.cert_time_to_seconds(item["notBefore"]),
            ssl.cert_time_to_seconds(item["notAfter"]),
            # No resolver reads the store any more. Without a flag that says so, count it as read.
            not loaded or (item["key"][1].lower(), item["key"][0]) in loaded,
        )
        for item in found["certificates"]
    ]
    every = any(re.match(r"--entrypoints\.[^.]+\.http\.tls", flag, re.I) for flag in flags)
    wanting = routers(found["files"], every)
    notes = [
        f"The rule of the router {router.name} doesn't say which names it takes, so every certificate counts as used."
        for router in wanting
        if router.anyone
    ]
    others = {match[1] for flag in flags if (match := re.match(r"--providers\.([^.=]+)", flag, re.I))} - {"file"}
    if others:
        notes.append(f"Traefik also takes routes from {', '.join(sorted(others))}, which this command can't see.")
    return list(zip(certificates, uses(certificates, wanting, now), strict=True)), notes


def report(rows: list[tuple[Certificate, list[str]]], now: float) -> None:
    store = None
    for item, users in rows:
        if store != (item.store, item.resolver):
            store = (item.store, item.resolver)
            print(
                f"{item.store}, resolver {item.resolver}"
                + ("" if item.loaded else ": no longer in Traefik's settings")
            )
        days = int((item.end - now) // 86400)
        dates = " to ".join(time.strftime("%Y-%m-%d", time.gmtime(when)) for when in (item.start, item.end))
        print(f"  {' '.join(item.names)}")
        print(
            f"    {dates}, {f'{days} days left' if item.end > now else 'EXPIRED'}; "
            + (f"used by {', '.join(users)}" if users else "unused")
        )


def remote(command: list[str], script: str, *args: str) -> str:
    """Run a script on the server. The scripts are ours, and their errors go to the terminal."""
    line = shlex.join(["python3", "-c", script, *args])
    done = subprocess.run([*command, line], stdout=subprocess.PIPE, check=False, encoding="utf-8")
    if done.returncode:
        print(done.stdout, end="")
        raise ValueError(f"failed on the server (exit {done.returncode})")
    return done.stdout


def target(args: argparse.Namespace) -> tuple[list[str], str]:
    """The ssh command and the edge's directory, from the flags, the inventory or the records of ``edge deploy``."""
    record: dict = {}
    if args.sites is not None:
        inventory = load(args.sites).narrow("edge", args.ssh_target)
        if not inventory.single or not args.ssh_target:
            args.ssh_target = inventory.server["ssh"]
        record = {"remote_dir": inventory.server["edge_dir"]}
    else:
        records = load_servers(args.servers) if args.servers else load_servers()
        if not args.ssh_target and len(records) == 1:
            args.ssh_target = records[0]["target"]
        match = next((item for item in records if item["target"] == args.ssh_target), None)
        if args.servers and args.ssh_target and not match:
            raise ValueError(f"{args.ssh_target} isn't in the caller's server records")
        record = match or {}
    if not args.ssh_target:
        source = "the caller's server records don't" if args.servers else f"{SERVERS_FILE.name} doesn't"
        raise ValueError(f"name a server, or pass --sites: {source} hold exactly one")
    if args.ssh_target.startswith("-"):
        raise ValueError("invalid SSH target")
    options = ssh_args(args.identity or record.get("identity"), args.port or record.get("port"))
    command = [find_tools().ssh, *DEFAULT_SSH_OPTS, "-o", "BatchMode=yes", *options, args.ssh_target]
    return command, args.remote_dir or record.get("remote_dir") or DEFAULT_REMOTE_DIR


def main(argv: list[str]) -> int:
    prune = argv[:1] == ["prune"]
    parser = argparse.ArgumentParser(
        prog="site-hosting edge certs" + (" prune" if prune else ""),
        description="Remove the certificates that no route uses, after a question. The sites are down for some seconds."
        if prune
        else "List the edge's certificates and the routes that use them. `prune` removes the unused ones.",
    )
    parser.add_argument(
        "ssh_target", nargs="?", help="SSH destination (default: the only server deployed from here)"
    )
    parser.add_argument("--sites", help="take the server and its directory from a site inventory (or -)")
    parser.add_argument("--servers", type=Path, help="read caller-supplied server records from JSON or -")
    parser.add_argument("--remote-dir", help=f"the edge's directory on the server (default: {DEFAULT_REMOTE_DIR})")
    parser.add_argument("-i", "--identity", help="SSH private key file")
    parser.add_argument("-p", "--port", type=int, help="SSH port")
    args = parser.parse_args(argv[1:] if prune else argv)
    if args.sites is not None and args.servers:
        parser.error("--sites excludes --servers")
    command, directory = target(args)
    found = json.loads(remote(command, READ, directory))
    now = time.time()
    rows, notes = judge(found, now)
    unused = [(item, users) for item, users in rows if not users]
    report(unused if prune else rows, now)
    for note in notes:
        print("Note:", note)
    if not prune:
        print(f"{len(rows)} certificates, {len(unused)} unused")
        return 0
    if not unused:
        print("No unused certificates")
        return 0
    print(
        "\nA certificate removed by mistake has to be requested again, and Let's Encrypt limits how often.\n"
        "Traefik stops for the removal, so every site is down for some seconds."
    )
    confirm(f"Remove {'this certificate' if len(unused) == 1 else f'these {len(unused)} certificates'}?")
    order = {"state": found["state"], "remove": [item.key for item, _ in unused]}
    try:
        print(remote(command, PRUNE, directory, json.dumps(order)), end="")
    except ValueError as error:
        print(f"{error}. Check that Traefik runs: docker compose ps", file=sys.stderr)
        return 1
    return 0
