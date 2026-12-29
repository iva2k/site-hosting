"""Parse a non-secret site inventory with source locations."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

DEFAULT = "/etc/site-hosting/sites.yaml"
DOMAIN = r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
PAGE_NAME = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
SSH_NAME = r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*"
SERVER_NAME = r"[a-z0-9][a-z0-9-]*"
PARTS = ("edge", "web")
ONLY = "server"  # the name of the server in an inventory with a single server


class Fields(dict):
    def __init__(self, loader, node):
        super().__init__()
        self.line = node.start_mark.line + 1
        self.lines = {}
        for key, value in node.value:
            name = loader.construct_object(key)
            if not isinstance(name, str) or name in self:
                raise ValueError(f"line {key.start_mark.line + 1}: invalid or repeated field {name!r}")
            self.lines[name] = key.start_mark.line + 1
            self[name] = loader.construct_object(value, deep=True)

    def fail(self, key, why="invalid value"):
        raise ValueError(f"line {self.lines.get(key, self.line)}: {key}: {why}")

    def validate(self, allowed, required=""):
        for key in self:
            if key not in allowed.split():
                self.fail(key, "unknown field")
            if key not in ("domains", "server", "servers", "parts", "site", "www") and (
                not isinstance(self[key], str) or not self[key].strip() or not self[key].isprintable()
            ):
                self.fail(key)
        for key in required.split():
            if key not in self:
                self.fail(key, "required")


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor("tag:yaml.org,2002:map", lambda loader, node: Fields(loader, node))


@dataclass
class Domain:
    name: str
    www: bool
    site: dict
    alias_of: str | None
    tls_mode: str | None
    dns_provider: str | None
    parking: str | None = None
    web_server: str | None = None
    edge_server: str | None = None

    @property
    def names(self):
        return [self.name, "www." + self.name] if self.www else [self.name]

    @property
    def canonical(self):
        return self.names[-1] if self.site.get("canonical", "www") == "www" else self.name

    def edge(self):
        return dict(main=self.name, sans=self.names[1:], tls_mode=self.tls_mode, dns_provider=self.dns_provider)


@dataclass
class Inventory:
    servers: dict[str, dict]
    domains: dict[str, Domain]
    raw: str
    single: bool = True  # written with one "server", which has every part and any SSH name

    @property
    def server(self) -> dict:
        if len(self.servers) != 1:
            raise ValueError("the inventory has several servers")
        return next(iter(self.servers.values()))

    def has(self, name: str, part: str) -> bool:
        return self.single or part in self.servers[name]["parts"]

    def named(self, name: str) -> str:
        """The server with this name or SSH alias."""
        if self.single:
            return ONLY
        for key, server in self.servers.items():
            if name in (key, server["ssh"]):
                return key
        raise ValueError(f"no server {name} in the inventory. It has {', '.join(self.servers)}")

    def narrow(self, part: str, name: str | None = None) -> Inventory:
        """The inventory of one server: its settings, and the domains whose part it runs."""
        if self.single:
            return self
        having = [key for key, server in self.servers.items() if part in server["parts"]]
        if name is not None:
            key = self.named(name)
            if key not in having:
                raise ValueError(f"server {key} does not have the part {part}")
        elif len(having) == 1:
            key = having[0]
        elif having:
            raise ValueError(f"several servers have the part {part}: {', '.join(having)}. Name one of them")
        else:
            raise ValueError(f"no server in the inventory has the part {part}")
        domains = {
            name: domain
            for name, domain in self.domains.items()
            if (domain.web_server if part == "web" else domain.edge_server) == key
        }
        return Inventory({key: self.servers[key]}, domains, self.raw, single=False)

    def primary(self, name):
        if name not in self.domains:
            raise ValueError(f"unknown domain: {name}")
        return self.domains[self.domains[name].alias_of or name]

    def group(self, domain):
        return [domain] + [d for d in self.domains.values() if d.alias_of == domain.name]

    def parking(self) -> dict[str, str]:
        """The fallback (*) and only the names that override it, including aliases."""
        default = self.server.get("parking")
        pages = {"*": default} if default else {}
        for domain in self.domains.values():
            page = self.primary(domain.name).parking
            if page and page != default:
                pages.update(dict.fromkeys(domain.names, page))
        return pages

    def selected(self, names):
        seen = set()
        for name in names or self.domains:
            domain = self.primary(name)
            if domain.name not in seen:
                yield domain
                seen.add(domain.name)


def parse_server(server: Fields, parts=PARTS):
    if "parking" in server and ("web" not in parts or not re.fullmatch(PAGE_NAME, server["parking"])):
        server.fail("parking", "expected a plain page name" if "web" in parts else "only for a server with web")
    if "edge_dir" in server and "edge" not in parts:
        server.fail("edge_dir", "only for a server with edge")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", server["host"]):
        server.fail("host")
    server.setdefault("ssh", server["host"])
    if not re.fullmatch(SSH_NAME, server["ssh"]):
        server.fail("ssh")
    server.setdefault("directory", "/opt/site-hosting")
    if "edge" in parts:
        server.setdefault("edge_dir", "~/site-edge")
    if not re.fullmatch(r"(/[a-zA-Z0-9._-]+)+", server["directory"]) or ".." in server["directory"].split("/"):
        server.fail("directory")


def parse_servers(data: Fields) -> dict[str, dict]:
    fields = "host ssh directory edge_dir parking"
    if "servers" not in data:
        server = data["server"]
        if not isinstance(server, Fields):
            data.fail("server")
        server.validate(fields, "host")
        parse_server(server)
        return {ONLY: server}
    servers = data["servers"]
    if "server" in data:
        data.fail("servers", "use either server or servers")
    if not isinstance(servers, Fields) or not servers:
        data.fail("servers", "expected a mapping from names to servers")
    aliases: set[str] = set()
    for name, server in servers.items():
        if not re.fullmatch(SERVER_NAME, name):
            servers.fail(name, "malformed server name")
        if not isinstance(server, Fields):
            servers.fail(name, "expected a mapping")
        server.validate(fields + " parts", "host parts")
        parts = server["parts"]
        if (
            not isinstance(parts, list)
            or not parts
            or any(part not in PARTS for part in parts)
            or len(set(parts)) != len(parts)
        ):
            server.fail("parts", f"expected a list of {', '.join(PARTS)}")
        parse_server(server, parts)
        if aliases.intersection((name, server["ssh"])):
            servers.fail(name, "another server has this name or ssh")
        aliases.update((name, server["ssh"]))
    return dict(servers)


def pick_server(row: Fields, part: str, data: Fields, servers: dict[str, dict]) -> str | None:
    """The server that runs a part for a primary domain. It needs no name when only one has the part."""
    if "servers" not in data:
        if part in row:
            row.fail(part, "only with servers")
        return ONLY
    having = [name for name, server in servers.items() if part in server["parts"]]
    if part in row:
        if "alias_of" in row:
            row.fail(part, "an alias has the servers of its primary domain")
        if row[part] not in servers:
            row.fail(part, f"unknown server {row[part]}")
        if row[part] not in having:
            row.fail(part, f"server {row[part]} does not have the part {part}")
        return row[part]
    if "alias_of" in row:
        return None  # filled in from the primary domain
    if len(having) > 1:
        row.fail(part, f"required: {', '.join(having)} have this part")
    if not having and part == "web" and "site" in row:
        row.fail("site", "no server has the part web")
    return having[0] if having else None


def parse(raw: str) -> Inventory:
    try:
        data = yaml.load(raw, Loader=Loader)
    except yaml.YAMLError as error:
        raise ValueError(str(error)) from error
    if not isinstance(data, Fields):
        raise ValueError("line 1: expected server and domains")
    data.validate("server servers domains", "domains" if "servers" in data else "server domains")
    servers = parse_servers(data)
    if not isinstance(data["domains"], list) or not data["domains"]:
        data.fail("domains", "expected a nonempty list")
    domains: dict[str, Domain] = {}
    used: set[str] = set()
    for row in data["domains"]:
        if not isinstance(row, Fields):
            data.fail("domains", "expected a mapping per domain")
        row.validate("name www site tls_mode dns_provider alias_of parking web edge", "name")
        if "parking" in row:
            if "site" in row or "alias_of" in row:
                row.fail("parking", "only a primary domain without a site can choose a page")
            if not re.fullmatch(PAGE_NAME, row["parking"]):
                row.fail("parking", "expected a plain page name")
        if not re.fullmatch(DOMAIN, row["name"]):
            row.fail("name", "malformed domain")
        if not isinstance(row.get("www", True), bool):
            row.fail("www")
        if row.get("tls_mode", "http-01") not in ("http-01", "dns-01-wildcard"):
            row.fail("tls_mode")
        if not re.fullmatch(r"[a-z0-9_-]+", row.get("dns_provider", "default")):
            row.fail("dns_provider")
        if "site" in row:
            site = row["site"]
            if not isinstance(site, Fields) or "alias_of" in row:
                row.fail("site", "expected a site on a primary domain")
            site.validate("name repo path canonical conf_command", "name repo")
            if not re.fullmatch(r"[\w-]+/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", site["repo"], re.ASCII):
                site.fail("repo", "expected owner/repo")
            path = site.setdefault("path", ".")
            if path != "." and not re.fullmatch(r"[\w-][\w.-]*(/[\w-][\w.-]*)*", path, re.ASCII):
                site.fail("path")
            if site.setdefault("canonical", "www" if row.get("www", True) else "apex") not in ("www", "apex") or (
                not row.get("www", True) and site["canonical"] != "apex"
            ):
                site.fail("canonical")
        d = Domain(
            row["name"],
            row.get("www", True),
            row.get("site", {}),
            row.get("alias_of"),
            row.get("tls_mode"),
            row.get("dns_provider"),
            row.get("parking"),
            pick_server(row, "web", data, servers),
            pick_server(row, "edge", data, servers),
        )
        if used.intersection(d.names):
            row.fail("name", "duplicate hostname")
        domains[d.name] = d
        used.update(d.names)
    for row in data["domains"]:
        alias = row.get("alias_of")
        if alias and (alias not in domains or domains[alias].alias_of):
            row.fail("alias_of", "expected a primary domain in this list")
        if alias:
            domains[row["name"]].web_server = domains[alias].web_server
            domains[row["name"]].edge_server = domains[alias].edge_server
    return Inventory(servers, domains, raw, single="server" in data)


def load(path: str) -> Inventory:
    return parse(sys.stdin.read() if path == "-" else Path(path).read_text("utf-8"))
