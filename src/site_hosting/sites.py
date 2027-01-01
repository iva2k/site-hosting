"""Parse a non-secret site inventory with source locations."""

from __future__ import annotations

import ipaddress
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT = "/etc/site-hosting/sites.yaml"
DOMAIN = r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
PAGE_NAME = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
SSH_NAME = r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*"
SERVER_NAME = r"[a-z0-9][a-z0-9-]*"
PARTS = ("edge", "web", "mail")
MAIL = ("send-receive", "receive-only", "none")
LETS_ENCRYPT = "https://acme-v02.api.letsencrypt.org/directory"
RELAY_APIS = ("smtp2go",)
ADDRESS = r"[a-z0-9._%+-]+@" + DOMAIN
SECRET_NAME = r"[a-z0-9][a-z0-9_.-]*"
NOT_TEXT = "domains server servers parts site www mail relays accounts certificate acme port max_domains".split()
APACHE_PORT = 880  # below 1024, so that only root can take it while Apache is stopped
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
            if key not in NOT_TEXT and (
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
    mail: str | None = None
    relay: str | None = None  # where its mail goes out, for send-receive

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
    mail: dict | None = None  # the hub: its server, host, accounts and so on
    relays: dict[str, dict] = field(default_factory=dict)
    all_servers: dict[str, dict] = field(default_factory=dict)  # also after narrow

    @property
    def server(self) -> dict:
        if len(self.servers) != 1:
            raise ValueError("the inventory has several servers")
        return next(iter(self.servers.values()))

    def has(self, name: str, part: str) -> bool:
        if part == "mail":
            return self.mail is not None and self.mail["server"] == name
        return self.single or part in self.servers[name]["parts"]

    def listen(self, name: str) -> tuple[str, int] | None:
        """Where a server's Apache answers the edges on other servers. None: only an edge of its own."""
        server = self.all_servers[name]
        if self.single or "address" not in server or "edge" in server["parts"]:
            return None
        return server["address"], server["port"]

    def edges(self) -> list[str]:
        """The addresses from which edges send requests to the Apache of another server."""
        servers = self.all_servers.values()
        return sorted(s["address"] for s in servers if "address" in s and "edge" in s["parts"])

    def edge_host(self, domain: Domain) -> str:
        """The host that a domain's names must lead to."""
        return self.all_servers[domain.edge_server]["host"] if domain.edge_server else self.server["host"]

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
        return Inventory({key: self.servers[key]}, domains, self.raw, single=False, all_servers=self.all_servers)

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


def parse_address(server: Fields, parts) -> None:
    """Where the edge and the Apache of another server meet, on the network between the two."""
    if "address" in server:
        if not {"edge", "web"} & set(parts):
            server.fail("address", "only for a server with edge or web")
        try:
            address = ipaddress.IPv4Address(server["address"])
        except ValueError:
            address = None
        if not address or address.is_loopback or address.is_unspecified or address.is_multicast:
            server.fail("address", "expected the IPv4 address where the other server reaches this one")
    if "port" in server:
        if "address" not in server or "edge" in parts:
            server.fail("port", "only for a server with web and an address, and without edge")
        if type(server["port"]) is not int or not 0 < server["port"] <= 65535:
            server.fail("port", "expected a number")
    elif "address" in server and "edge" not in parts:
        server["port"] = APACHE_PORT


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
        server.validate(fields + " parts address port", "host parts")
        parts = server["parts"]
        if (
            not isinstance(parts, list)
            or not parts
            or any(part not in PARTS for part in parts)
            or len(set(parts)) != len(parts)
        ):
            server.fail("parts", f"expected a list of {', '.join(PARTS)}")
        parse_server(server, parts)
        parse_address(server, parts)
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


def parse_relays(relays: Fields) -> dict[str, Fields]:
    for name, relay in relays.items():
        if not re.fullmatch(SERVER_NAME, name):
            relays.fail(name, "malformed relay name")
        if not isinstance(relay, Fields):
            relays.fail(name, "expected a mapping")
        relay.validate("host port user secret sender spf max_domains api api_secret", "host port user secret")
        for key, pattern in (
            ("host", DOMAIN),
            ("user", r"[!-9;-~]+"),  # no colon, which ends the user name in Postfix's file
            ("secret", SECRET_NAME),
            ("api_secret", SECRET_NAME),
            ("sender", ADDRESS),
            ("spf", r"[a-z0-9]+:[a-z0-9._/:-]+( [a-z0-9]+:[a-z0-9._/:-]+)*"),
        ):
            if key in relay and not re.fullmatch(pattern, relay[key]):
                relay.fail(key)
        for key, most in (("port", 65535), ("max_domains", 1000000)):
            if key in relay and (type(relay[key]) is not int or not 0 < relay[key] <= most):
                relay.fail(key, "expected a number")
        if relay.get("api", RELAY_APIS[0]) not in RELAY_APIS:
            relay.fail("api", f"expected {' or '.join(RELAY_APIS)}")
        if ("api" in relay) != ("api_secret" in relay):
            relay.fail("api" if "api" in relay else "api_secret", "api and api_secret go together")
    return dict(relays)


def parse_mail(data: Fields, servers: dict[str, dict]) -> tuple[Fields | None, dict[str, Fields]]:
    """The mail hub and its relays."""
    if "mail" not in data:
        if "relays" in data:
            data.fail("relays", "only with mail")
        for server in servers.values():
            if "mail" in server.get("parts", ()):
                data.fail("servers", "a server with mail needs the section mail")
        return None, {}
    mail = data["mail"]
    if not isinstance(mail, Fields):
        data.fail("mail", "expected a mapping")
    if not isinstance(data.get("relays", mail), Fields):
        data.fail("relays", "expected a mapping from names to relays")
    mail.validate("server host relay accounts directory warn_to certificate acme", "host warn_to")
    relays = parse_relays(data["relays"]) if "relays" in data else {}
    having = [name for name, server in servers.items() if "mail" in server.get("parts", ())]
    if "servers" not in data:
        if "server" in mail:
            mail.fail("server", "only with servers")
        mail["server"] = ONLY
    elif "server" not in mail:
        if len(having) != 1:
            mail.fail("server", f"required: {', '.join(having) or 'no server'} has the part mail")
        mail["server"] = having[0]
    elif mail["server"] not in having:
        mail.fail("server", f"no server {mail['server']} with the part mail")
    if not re.fullmatch(DOMAIN, mail["host"]):
        mail.fail("host")
    if not re.fullmatch(ADDRESS, mail["warn_to"].lower()):
        mail.fail("warn_to", "expected a mail address")
    mail.setdefault("directory", "/srv/mail")
    if not re.fullmatch(r"(/[a-zA-Z0-9_][a-zA-Z0-9._-]*){2,}", mail["directory"]):
        mail.fail("directory", "expected an absolute path with at least two parts")
    if "relay" in mail and mail["relay"] not in relays:
        mail.fail("relay", f"unknown relay {mail['relay']}")
    if "certificate" in mail:
        certificate = mail["certificate"]
        if not isinstance(certificate, Fields):
            mail.fail("certificate", "expected a mapping")
        certificate.validate("volume file domain", "volume file domain")
        for key, pattern in (("volume", PAGE_NAME), ("file", r"[a-zA-Z0-9_][\w.-]*"), ("domain", DOMAIN)):
            if not re.fullmatch(pattern, certificate[key], re.ASCII):
                certificate.fail(key)
    if ("certificate" in mail) == ("acme" in mail):
        mail.fail("acme", "needs either acme, for certificates of the hub's own, or certificate, for the edge's")
    if "acme" in mail:
        acme = mail["acme"]
        if not isinstance(acme, Fields):
            mail.fail("acme", "expected a mapping")
        acme.validate("email port server", "email")
        if not re.fullmatch(ADDRESS, acme["email"].lower()):
            acme.fail("email", "expected a mail address")
        port = acme.setdefault("port", 80)
        if type(port) is not int or not 0 < port < 1024:
            acme.fail("port", "expected a number from 1 to 1023 (a port reserved for root)")
        if not re.fullmatch(r"https://[\w.:/-]+", acme.setdefault("server", LETS_ENCRYPT), re.ASCII):
            acme.fail("server", "expected an https URL")
    accounts = mail.setdefault("accounts", [])
    if not isinstance(accounts, list):
        mail.fail("accounts", "expected a list")
    seen = set()
    for account in accounts:
        if not isinstance(account, Fields):
            mail.fail("accounts", "expected a mapping per account")
        account.validate("address relay", "address")
        if not re.fullmatch(ADDRESS, account["address"]) or account["address"] in seen:
            account.fail("address", "expected a mail address in lower case, once")
        seen.add(account["address"])
        account.setdefault("relay", mail.get("relay"))
        if account["relay"] not in relays:
            account.fail("relay", f"unknown relay {account['relay']}" if account["relay"] else "required")
    return mail, relays


def pick_relay(row: Fields, mail: Fields | None, relays: dict[str, Fields]) -> str | None:
    """The relay that sends a domain's mail."""
    if "mail" in row and row["mail"] not in MAIL:
        row.fail("mail", f"expected {', '.join(MAIL)}")
    if row.get("mail") in MAIL[:2] and not mail:
        row.fail("mail", "needs the section mail")
    if row.get("mail") != "send-receive" or not mail:
        if "relay" in row:
            row.fail("relay", "only for a domain with mail: send-receive")
        return None
    name = str(row.get("relay", mail.get("relay", "")))
    if name not in relays:
        row.fail("relay", f"unknown relay {name}" if name else "required: mail names no relay for all domains")
    if "sender" in relays[name]:
        row.fail("relay", f"{name} sends only as {relays[name]['sender']}")
    return name


def check_limits(domains: dict[str, Domain], relays: dict[str, Fields]) -> None:
    for name, relay in relays.items():
        using = [domain.name for domain in domains.values() if domain.relay == name]
        if len(using) > relay.get("max_domains", len(using)):
            relay.fail("max_domains", f"{len(using)} domains send through {name}: {', '.join(using)}")


def parse(raw: str) -> Inventory:
    try:
        data = yaml.load(raw, Loader=Loader)
    except yaml.YAMLError as error:
        raise ValueError(str(error)) from error
    if not isinstance(data, Fields):
        raise ValueError("line 1: expected server and domains")
    data.validate("server servers domains mail relays", "domains" if "servers" in data else "server domains")
    servers = parse_servers(data)
    mail, relays = parse_mail(data, servers)
    if not isinstance(data["domains"], list) or not data["domains"]:
        data.fail("domains", "expected a nonempty list")
    domains: dict[str, Domain] = {}
    used: set[str] = set()
    for row in data["domains"]:
        if not isinstance(row, Fields):
            data.fail("domains", "expected a mapping per domain")
        row.validate("name www site tls_mode dns_provider alias_of parking web edge mail relay", "name")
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
            row.get("mail"),
            pick_relay(row, mail, relays),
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
    check_limits(domains, relays)
    inventory = Inventory(servers, domains, raw, "server" in data, mail, dict(relays), servers)
    for domain in domains.values():
        web, edge = domain.web_server, domain.edge_server
        if web and edge and inventory.listen(web) and "address" not in servers[edge]:
            data["servers"].fail(edge, f"needs an address too: {web} answers only the edges it knows by address")
    return inventory


def load(path: str) -> Inventory:
    return parse(sys.stdin.read() if path == "-" else Path(path).read_text("utf-8"))
