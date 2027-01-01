"""List the certificates that Traefik keeps, and remove those that no route uses any more.

Traefik never deletes a certificate: a name taken off the edge stays in its store, and Traefik goes on trying to
renew it. The private keys stay on the server: what comes back from there are the names, the dates and a checksum.
"""

from __future__ import annotations

import argparse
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
    # A folder or a file that can't be read could hold a route, so it ends the command. Path.rglob would skip the folder.
    found = {}
    def read(folder):
        with os.scandir(folder) as items:
            for item in sorted(items, key=lambda each: each.name):
                if item.is_dir(follow_symlinks=False):  # as Traefik, which doesn't follow a link to a folder
                    read(item.path)
                elif Path(item.name).suffix.lower() in (".yml", ".yaml", ".toml"):  # as Traefik: extra.YML too
                    path = Path(item.path)
                    try:
                        found[path.as_posix()] = path.read_text("utf-8")
                    except UnicodeDecodeError:
                        sys.exit(f"{root}/{path} isn't UTF-8, so it can't be told which certificates its routes use")
    try:
        read("dynamic")
    except OSError as error:
        sys.exit(f"can't read {root}/{error.filename} ({error.strerror}), so it can't be told which certificates its "
                 "routes use")
    return found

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

# What this command understands. It is what site-hosting writes, and a rule with plain host names: such a router can't
# take a name that isn't in it. Whatever else is in the files, Traefik may read in a way that this code doesn't know, so
# nothing is removed then. Don't extend this to interpret more of Traefik's rules: see [#128].
GENERATED = "dynamic/routes.yml"
NAME = r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+"
HOST = rf"Host\(`{NAME}`\)"
HOSTS = re.compile(rf"{HOST}(?:\s*\|\|\s*{HOST})*|{HOST}(?:\s*&&\s*!?[A-Za-z]+\(`[^`]*`\))*")
CATCH_ALL = re.compile(r"HostRegexp\(`(?:\.\+|\^\.\+\$|\^\(\.\+\\\.\)\?[^`]+\$)`\)")
ENVIRONMENT = re.compile(r"""'\{\{ env "\w+" \}\}'""")  # a whole value, such as the dashboard's users


class Unclear(ValueError):
    """Traefik may use a certificate here in a way that this command can't tell."""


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
    names: set[str]


def only(what: str, data: object, *allowed: str) -> dict:
    """A mapping with no other keys. Traefik ignores their case, so TLS is one that this code would miss."""
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise Unclear(f"{what} isn't a mapping")
    for key in data:
        if key not in allowed:
            raise Unclear(f"{what} has {key}")
    return data


def domain_names(what: str, domains: object) -> set[str]:
    names: list[object] = []
    for entry in domains if isinstance(domains, list) else [domains]:
        entry = only(f"{what}'s domains", entry, "main", "sans")
        sans = entry.get("sans") or []
        names += [entry.get("main"), *(sans if isinstance(sans, list) else [None])]
    for name in names:
        if not isinstance(name, str) or not re.fullmatch(rf"(?:\*\.)?{NAME}", name):
            raise Unclear(f"{what}'s domains have {name}")
    return {str(name).lower() for name in names}


def read_router(path: str, name: str, data: object, resolvers: Iterable[str]) -> Router | None:
    """One router, or None when it needs no certificate."""
    what = f"{path}: the router {name}"
    router = only(what, data, "rule", "entryPoints", "service", "middlewares", "priority", "tls")
    if "tls" not in router:
        return None
    if not isinstance(router["tls"], dict):
        raise Unclear(f"{what} has tls: {router['tls']}")
    tls = only(f"{what}'s tls", router["tls"], "certResolver", "domains")
    resolver = tls.get("certResolver")
    if resolver is not None and str(resolver).lower() not in resolvers:
        raise Unclear(f"{what} has the resolver {resolver}, which isn't in Traefik's settings")
    domains = domain_names(what, tls["domains"]) if tls.get("domains") else set()
    rule = str(router.get("rule")).strip()
    if HOSTS.fullmatch(rule):
        hosts = {host.lower() for host in re.findall(rf"Host\(`({NAME})`\)", rule)}
    elif path == GENERATED and resolver and domains and CATCH_ALL.fullmatch(rule):
        hosts = set()  # our own catch-all: its domains are the names that it is for, whatever its pattern matches
    else:
        raise Unclear(f"{what} has the rule {rule if len(rule) < 80 else rule[:77] + '...'}")
    return Router(name, resolver, (domains or hosts) if resolver else set(), hosts | domains)


def read_routes(files: dict[str, str], resolvers: Iterable[str]) -> tuple[list[Router], list[str]]:
    """Every router that needs a certificate, and what couldn't be understood."""
    found, unclear = [], []
    for path, text in files.items():
        try:
            text = ENVIRONMENT.sub("'env'", text)
            if "{{" in text:
                raise Unclear(f"{path} is a Go template")
            if not path.lower().endswith((".yml", ".yaml")):
                raise Unclear(f"{path} isn't YAML")
            try:
                data = yaml.safe_load(text)
            except (yaml.YAMLError, ValueError):
                raise Unclear(f"{path} isn't valid YAML") from None
            data = only(path, data, "http", "tls")
            only(f"{path}: tls", data.get("tls"), "certificates", "options")
            http = only(
                f"{path}: http", data.get("http"), "routers", "services", "middlewares", "serversTransports"
            )
            routers = http.get("routers") or {}
            if not isinstance(routers, dict):
                raise Unclear(f"{path}: routers isn't a mapping")
            for name, router in routers.items():
                try:
                    known = read_router(path, name, router, resolvers)
                    found += [known] if known else []
                except Unclear as error:
                    unclear.append(str(error))
        except Unclear as error:
            unclear.append(str(error))
    return found, unclear


def read_settings(flags: list[str]) -> tuple[dict[str, str], list[str]]:
    """Each resolver's store from Traefik's command line, and what there can use certificates in other ways."""
    stores, unclear = {}, []
    names = dict.fromkeys(
        match[1].lower()
        for flag in flags
        if (match := re.match(r"--?certificatesresolvers\.([^.=]+)", flag, re.I))
    )
    for name in names:
        start = re.escape(f"certificatesresolvers.{name}.acme.storage=/letsencrypt/")
        files = [match[1] for flag in flags if (match := re.fullmatch(rf"--?{start}([^/]+)", flag, re.I))]
        if len(files) == 1:
            stores[name] = files[0]
        else:
            unclear.append(f"Traefik's settings don't name one store in /letsencrypt for the resolver {name}")
    if not names:
        unclear.append("Traefik's settings have no resolver")
    if "--providers.file.directory=/etc/traefik/dynamic" not in [flag.lower() for flag in flags]:
        unclear.append("Traefik's settings don't read the folder dynamic")
    providers = {match[1].lower() for flag in flags if (match := re.match(r"--?providers\.([^.=]+)", flag, re.I))}
    for provider in sorted(providers - {"file"}):
        unclear.append(f"Traefik also takes routes from {provider}")
    for flag in flags:
        if re.match(r"--?(entrypoints\.[^.]+\.http\.tls|configfile)", flag, re.I):
            unclear.append(f"Traefik's settings have {flag}")
    return stores, unclear


def uses(certificates: list[Certificate], wanting: list[Router], now: float) -> list[list[str]]:
    """For each certificate, the routers that use it.

    A name with a resolver uses the certificates of that resolver. Without a valid one there, and for a router
    without a resolver, it can be any certificate that covers the name: Traefik serves whichever fits, and asks for
    no other as long as one does.
    """
    users: list[list[str]] = [[] for _ in certificates]
    for router in wanting:
        for name in sorted(router.names):
            covering = [i for i, item in enumerate(certificates) if item.loaded and item.covers(name)]
            own = [
                i
                for i in covering
                if name in router.asked and certificates[i].resolver.lower() == str(router.resolver).lower()
            ]
            for i in own if any(certificates[i].end > now for i in own) else covering:
                users[i].append(router.name)
    return [list(dict.fromkeys(names)) for names in users]


def judge(found: dict, now: float) -> tuple[list[tuple[Certificate, list[str]]], list[str]]:
    """The certificates, each with the routers that are known to use it, and why there may be other uses."""
    stores, unclear = read_settings([str(arg) for arg in found["args"]])
    certificates = [
        Certificate(
            item["key"],
            ssl.cert_time_to_seconds(item["notBefore"]),
            ssl.cert_time_to_seconds(item["notAfter"]),
            stores.get(item["key"][1].lower()) == item["key"][0],
        )
        for item in found["certificates"]
    ]
    wanting, more = read_routes(found["files"], stores)
    return list(zip(certificates, uses(certificates, wanting, now), strict=True)), unclear + more


def report(rows: list[tuple[Certificate, list[str]]], now: float, sure: bool) -> None:
    nobody = "unused" if sure else "no use found"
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
            + (f"used by {', '.join(users)}" if users else nobody)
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
    rows, unclear = judge(found, now)
    unused = [(item, users) for item, users in rows if not users]
    report(unused if prune else rows, now, not unclear)
    if unclear:
        print("Other certificates may be in use too, which this command can't tell:")
        for reason in unclear:
            print(f"  {reason}")
    if not prune:
        print(f"{len(rows)} certificates, {len(unused)} " + ("without a known use" if unclear else "unused"))
        return 0
    if not unused:
        print("No unused certificates")
        return 0
    if unclear:
        print("So nothing is removed.", file=sys.stderr)
        return 1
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
