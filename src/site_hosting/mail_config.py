"""The mail hub's settings, from the inventory: routes, files, and what it needs from outside. Touches nothing."""

import hashlib
import os
import re
from pathlib import Path

import yaml

from . import resource
from .server import Step
from .sites import Inventory

CONTAINER = "mailserver"
PROJECT = "mail"
PORTS = (25, 465, 587, 143, 993)
RELAYMAP, SASL, GENERIC = "postfix-relaymap.cf", "postfix-sasl-password.cf", "postfix-generic.cf"
STATIC = ("dovecot.cf", "fail2ban-jail.cf", "postfix-main.cf", "rspamd/override.d/worker-controller.inc")
HEADER = '# Written by "site-hosting mail install" from the inventory. Change that, then run it again.\n'
HIDDEN = "(hidden)"

SCRIPT = r"""
mail_inspect() {
  docker compose version >/dev/null 2>&1 ||
    echo "warn: the mail hub needs Docker with its compose plugin: install them before site-hosting mail install"
}
mail_installed() { :; }
mail_prepare() { :; }
mail_install() { :; }
"""


def mail_step() -> Step:
    """Only a package: the hub itself needs the inventory and secrets, so mail install runs on the server."""
    return Step("mail", "the mail hub's tools", "bind9-dnsutils openssl", SCRIPT)


def hub(inventory: Inventory) -> dict:
    if not inventory.mail:
        raise ValueError("the inventory has no section mail")
    return inventory.mail


def routes(inventory: Inventory) -> dict[str, str]:
    """Who sends through which relay: an account's address, or @domain. Nothing else leaves the hub."""
    found = {account["address"]: account["relay"] for account in hub(inventory)["accounts"]}
    for domain in sorted(inventory.domains.values(), key=lambda d: d.name):
        if domain.relay:
            found["@" + domain.name] = domain.relay
    return found


def nexthop(relay: dict) -> str:
    return f"[{relay['host']}]:{relay['port']}"


def relay_files(inventory: Inventory, secrets: dict[str, str] | None) -> dict[str, str]:
    """Postfix's relay files, as docker-mailserver reads them. Without secrets the passwords are hidden.

    docker-mailserver supports only relays with STARTTLS: its files can't ask for TLS from the start."""
    wanted = routes(inventory)
    relaymap = [HEADER, "# <sender> <relay>\n"]
    relaymap += [f"{sender} {nexthop(inventory.relays[name])}\n" for sender, name in wanted.items()]
    # Keep existing files when each relay has its own endpoint. If two share it, key *all* logins by
    # sender. Otherwise an @domain login would take precedence over an account's separate endpoint.
    used = sorted(set(wanted.values()))
    by_host = {nexthop(inventory.relays[name]): name for name in used}
    shared = len(by_host) < len(used)
    sasl = [HEADER, "# <sender> <user>:<password>\n" if shared else "# <relay> <user>:<password>\n"]
    for key, name in (wanted if shared else by_host).items():
        relay = inventory.relays[name]
        password = HIDDEN if secrets is None else secrets[relay["secret"]]
        sasl.append(f"{key} {relay['user']}:{password}\n")
    generic = [
        HEADER,
        "# <account> <the only sender its relay takes>: Postfix rewrites the envelope and the headers\n",
    ]
    for account in hub(inventory)["accounts"]:
        sender = inventory.relays[account["relay"]].get("sender")
        if sender and sender != account["address"]:
            generic.append(f"{account['address']} {sender}\n")
    return {RELAYMAP: "".join(relaymap), SASL: "".join(sasl), GENERIC: "".join(generic)}


def redact(text: str) -> str:
    """The file with logins, without its passwords."""
    return re.sub(r"(?m)^([^#\s]\S*\s+[^:\s]+:).*$", r"\1" + HIDDEN, text)


def effective(text: str) -> list[str]:
    """What a program reads: no comment lines, no empty lines."""
    return [line.rstrip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def static_files() -> dict[str, str]:
    return {name: resource("mail/config/" + name).read_bytes().decode() for name in STATIC}


def compose_file(inventory: Inventory, interface: str, static: list[str]) -> str:
    """The container's settings. ``static`` holds the texts of the files that it reads only when it is created."""
    mail = hub(inventory)
    lines = [line for text in static for line in effective(text)]
    values = {
        "DIGEST": hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16],
        "HOST": mail["host"],
        "INTERFACE": interface,
        "DIRECTORY": mail["directory"],
        "CERTIFICATE_DOMAIN": mail["host"],
    }
    if "certificate" in mail:
        values |= {"CERTIFICATE_" + key.upper(): value for key, value in mail["certificate"].items()}
    body = resource("mail/compose.yaml").read_bytes().decode().partition("\n\n")[2]
    other = "acme" if "certificate" in mail else "edge"
    body = re.sub(rf"(?ms)^ *#\[{other}\]\n.*?^ *#\[end\]\n", "", body)
    body = re.sub(r"(?m)^ *#\[\w+\]\n", "", body)
    return HEADER + re.sub(r"__([A-Z_]+?)__", lambda match: values[match[1]], body)


def spf(inventory: Inventory, domain) -> str:
    if domain.mail != "send-receive":
        return "v=spf1 -all"
    allowed = inventory.relays[domain.relay].get("spf")
    return f"v=spf1 {allowed} ~all" if allowed else "v=spf1 ~all"


def certificates(inventory: Inventory) -> dict[str, list[str]]:
    """The names in each certificate: the hub's own, and with acme those that mail apps guess for each domain.

    A domain without mailboxes of its own gets none: nobody logs in there. The hub's name is in its own only."""
    mail = hub(inventory)
    found = {mail["host"]: [mail["host"]]}
    if "acme" in mail:
        for domain in inventory.domains.values():
            if domain.mail == "send-receive" or (domain.mail == "receive-only" and not domain.alias_of):
                names = [f"{label}.{domain.name}" for label in ("mail", "imap", "smtp")]
                names = [name for name in names if name != mail["host"]]
                found[domain.name] = sorted({*found.get(domain.name, []), *names})
    return found


def records(inventory: Inventory, domain) -> list[dict]:
    """The DNS records of a domain's mail, without those that its relay makes up."""
    if not domain.mail:
        return []
    policy = "p=reject" if domain.mail == "none" else f"p=none; rua=mailto:dmarc@{domain.name}"
    found = [
        {"name": domain.name, "type": "TXT", "value": spf(inventory, domain), "part": "mail"},
        {"name": "_dmarc." + domain.name, "type": "TXT", "value": "v=DMARC1; " + policy, "part": "mail"},
    ]
    if domain.mail != "none":
        value = f"10 {hub(inventory)['host']}"
        found.insert(0, {"name": domain.name, "type": "MX", "value": value, "part": "mail"})
        server, host = hub(inventory)["server"], hub(inventory)["host"]
        for name in certificates(inventory).get(domain.name, []):
            if name != host:
                found.append({"name": name, "type": "A", "server": server, "part": "mail"})
    return found


def needs(inventory: Inventory) -> tuple[dict[str, list], list]:
    """The open ports of the mail server, and the DNS records."""
    dns = [record for domain in inventory.domains.values() for record in records(inventory, domain)]
    mail = inventory.mail
    if not mail:
        return {}, dns
    dns.insert(0, {"name": mail["host"], "type": "A", "server": mail["server"], "part": "mail"})
    ports = [{"port": port, "protocol": "tcp", "from": "any", "part": "mail"} for port in (25, 465, 587, 993)]
    if "acme" in mail:
        port = mail["acme"]["port"]
        # Let's Encrypt asks on port 80. With another port the edge has that one, and passes the question on.
        ports.append({"port": port, "protocol": "tcp", "from": "any" if port == 80 else "edge", "part": "mail"})
    return {mail["server"]: ports}, dns


def secret_names(inventory: Inventory) -> list[str]:
    """The secrets of the relays that are in use."""
    used = [inventory.relays[name] for name in sorted(set(routes(inventory).values()))]
    return [relay[key] for relay in used for key in ("secret", "api_secret") if key in relay]


def read_secrets(path: str, names: list[str]) -> dict[str, str]:
    """The named values of a file with "name: value" lines. An error never shows a value."""
    source = Path(path)
    if os.name == "posix" and source.stat().st_mode & 0o077:
        raise ValueError(f"{path} must be private: chmod 600 {path}")
    try:
        data = yaml.safe_load(source.read_text("utf-8"))
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        raise ValueError(f"{path} isn't valid YAML" + (f" near line {mark.line + 1}" if mark else "")) from None
    except UnicodeDecodeError:
        raise ValueError(f"{path} isn't UTF-8") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected name: value lines")
    found = {}
    for name in names:
        value = data.get(name)
        if not isinstance(value, str) or not value:
            raise ValueError(f"{path}: {name} is missing, empty or not text (quote a number)")
        if not re.fullmatch(r"[!-~]+", value):
            raise ValueError(f"{path}: {name} has a blank or a character that Postfix can't take")
        found[name] = value
    return found
