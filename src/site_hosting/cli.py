"""Manage static sites and their edge."""

import argparse
import json
import os
import re
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

from . import (
    agents,
    apache,
    edge_certs,
    edge_needs,
    login,
    mail_config,
    mail_hub,
    mail_sender,
    operations,
    version_label,
    web_server,
)
from .checks import check
from .edge_deploy import main as deploy_edge
from .remote import remote
from .server import server_step
from .session import session
from .sites import DEFAULT, load
from .web_server import web_step


def main() -> int:
    try:
        return run()
    except (OSError, ValueError, subprocess.CalledProcessError, EOFError) as error:
        print(error, file=sys.stderr)
        return 2


def edge(diff_only: bool = False) -> int:
    """edge deploy and edge diff, also for edge/deploy.py. The edge and the web part meet only here."""
    return deploy_edge(diff_only, web_step)


def install(options) -> int:
    """The server step for the parts that the inventory gives a server."""
    if options.server_ref and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/-]*", options.server_ref):
        raise ValueError("invalid server ref")
    inventory = load(options.config)
    if options.name is None:
        server = inventory.server
    else:
        server = inventory.servers[inventory.named(options.name)]
        if inventory.single and options.name not in (server["host"], server["ssh"]):
            raise ValueError(f"no server {options.name} in the inventory. It has {server['ssh']}")
    name = next(key for key, value in inventory.servers.items() if value is server)
    listen = inventory.listen(name)
    if listen:
        steps = [web_step(f"127.0.0.1:{listen[1]}", listen[0], inventory.edges())]
    else:
        steps = [web_step(address="127.0.0.1")] if inventory.has(name, "web") else []
    if inventory.has(name, "mail"):
        steps.append(mail_config.mail_step())
    with session(server["ssh"], options.identity, options.port) as login:
        return server_step(
            login,
            steps,
            directory=server["directory"],
            server_ref=options.server_ref,
            exit_on_decline=options.exit_on_decline,
        )


def needs(inventory) -> dict:
    servers: dict[str, dict] = {
        name: {"host": server["host"], "ports": []} for name, server in inventory.servers.items()
    }
    dns = []
    for part in (edge_needs, web_server, mail_config):
        ports, records = part.needs(inventory)
        for name, wanted in ports.items():
            servers[name]["ports"] += wanted
        dns += records
    if inventory.mail:
        servers[inventory.mail["server"]]["secrets"] = mail_config.secret_names(inventory)
    return {"version": 1, "servers": servers, "dns": dns}


def named(parser):
    parser.add_argument(
        "--as",
        dest="server_name",
        metavar="NAME",
        help="this server's name in an inventory where several servers have the part web",
    )


def run() -> int:
    args = sys.argv[1:]
    if args[:2] in (["edge", "deploy"], ["edge", "diff"]):
        sys.argv = ["site-hosting edge " + args[1], *args[2:]]
        return edge(diff_only=args[1] == "diff")
    if args[:2] == ["edge", "certs"]:
        return edge_certs.main(args[2:])
    parser = argparse.ArgumentParser(prog="site-hosting", description=__doc__)
    parser.add_argument("--version", action="version", version=version_label())
    commands = parser.add_subparsers(required=True, dest="command")
    traefik = commands.add_parser("edge", help="Operate Traefik")
    sub = traefik.add_subparsers(required=True)
    sub.add_parser("diff", help="Compare rendered files with the live edge")
    sub.add_parser("deploy", help="Render or deploy the edge")
    sub.add_parser("certs", help="List the edge's certificates, or remove unused ones (certs prune)")
    sites = commands.add_parser("sites", help="List sites and aliases")
    sites.add_argument("--config", default=DEFAULT, help="inventory file or - for stdin")
    health = commands.add_parser("check", help="Check HTTPS, Apache and deployed content")
    health.add_argument("--config", default=DEFAULT, help="inventory file or -")
    health.add_argument("domains", nargs="*")
    health.add_argument("--only", help="comma-separated cert,names,headers,vhost,deploy")
    health.add_argument("--server", help="run on this SSH host")
    health.add_argument("--json", action="store_true")
    named(health)
    wants = commands.add_parser("needs", help="List the ports and DNS records that the parts need, as JSON")
    wants.add_argument("--config", default=DEFAULT, help="inventory file or -")
    notes = commands.add_parser("agents", help="Refresh AGENTS.md with operator notes")
    notes.add_argument("root", type=Path)
    notes.add_argument("--server-notes", required=True, type=Path)
    notes.add_argument("--set", action="append", default=[], metavar="NAME=VALUE")
    notes.add_argument("--check", action="store_true")
    for name, help_text in (
        ("plan", "Check launch prerequisites"),
        ("add", "Launch a site"),
        ("new-key", "Rotate the deploy key"),
        ("apply-conf", "Review and install changed vhosts"),
    ):
        task = commands.add_parser(name, help=help_text)
        task.add_argument("--server", help="run on this SSH host")
        task.add_argument("--json", action="store_true", help="non-interactive JSON result")
        task.add_argument("--config", default=DEFAULT, help="inventory file or -")
        named(task)
        if name == "apply-conf":
            task.add_argument("domains", nargs="*")
            task.add_argument("--shared", action="store_true")
        else:
            task.add_argument("domain", nargs=None if name == "new-key" else "?")
            task.set_defaults(server_notes=None, public=False)
            if name == "add":
                task.add_argument("--server-notes", type=Path)
                task.add_argument("--public", action="store_true")
    web = commands.add_parser("apache", help="Manage Apache server settings")
    actions = web.add_subparsers(dest="action", required=True)
    for name in ("install", "status", "test"):
        action = actions.add_parser(name, help=name + " Apache settings")
        action.add_argument("--port", type=int, help="Apache port (default: installed port, else 880)")
        named(action)
        if name == "test":
            action.add_argument("--config", default=DEFAULT, help="inventory file or - (default: %(default)s)")
            continue
        action.add_argument("--config", help="apply parking choices from an inventory file or - for stdin")
        action.add_argument(
            "--remove-listen",
            type=int,
            metavar="OLD_PORT",
            help="remove a marked loopback listener after the edge has switched to the installed port",
        )
        pages = action.add_mutually_exclusive_group()
        pages.add_argument("--page", type=Path, help="one self-contained HTML file without an inventory")
        pages.add_argument("--pages", type=Path, metavar="DIR", help="directory of NAME.html files for --config")
        action.add_argument(
            "--reinstall",
            nargs="*",
            choices=(
                "ports.conf",
                "status.conf",
                "000-parking.conf",
                "index.html",
                "robots.txt",
                apache.EDGE.name,
            ),
            help="replace changed files by name (omit names for all settings, keeping a custom page)",
        )
        action.add_argument(
            "--address",
            metavar="IP",
            help="listen here too, for an edge on another server (127.0.0.1: no longer; --config has it)",
        )
        action.add_argument("--edge", nargs="+", metavar="IP", help="with --address: the only machines let in")
        action.add_argument("--restart", action="store_true", help=argparse.SUPPRESS)
    hub = commands.add_parser("mail", help="Run the mail hub, on the mail server")
    actions = hub.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("install", "Install or update the hub, or take over an existing one"),
        ("status", "Show what install would change, and the hub's state"),
        ("check", "Compare the domains' mail with the inventory, public DNS and the relays"),
    ):
        action = actions.add_parser(name, help=help_text)
        action.add_argument(
            "--config", default=DEFAULT, help="inventory file or - for stdin (default: %(default)s)"
        )
        action.add_argument("--secrets", metavar="FILE", help="private file with name: value lines")
        if name == "check":
            action.add_argument("domains", nargs="*")
            action.add_argument("--resolver", default="1.1.1.1", help="DNS server to ask (default: %(default)s)")
        else:
            action.add_argument(
                "--reinstall", nargs="*", metavar="NAME", help="replace changed files (all without a name)"
            )
    boxes = actions.add_parser("mailbox", help="Manage mailboxes").add_subparsers(dest="do", required=True)
    boxes.add_parser("list")
    for name in ("add", "password", "delete"):
        action = boxes.add_parser(name)
        action.add_argument("address")
        if name == "add":
            action.add_argument(
                "--catch-all",
                action=argparse.BooleanOptionalAction,
                help="take the domain's other addresses too (default: only mail@, when nothing else does)",
            )
        if name == "delete":
            action.add_argument("--delete-mail", action="store_true", help="delete its mail too")
    others = actions.add_parser("alias", help="Manage aliases").add_subparsers(dest="do", required=True)
    others.add_parser("list")
    for name in ("add", "delete"):
        action = others.add_parser(name, aliases=["del"] if name == "delete" else [])
        action.add_argument("alias", help="an address, or @domain for all its other addresses")
        action.add_argument("address", help="where the mail goes")
    senders = actions.add_parser(
        "sender", help="A domain at its relay, as JSON (exit 1 until the relay sends for it)"
    ).add_subparsers(dest="do", required=True)
    for name, help_text in (
        ("show", "show its DNS records and whether the relay verified them"),
        ("add", "add it to the relay, which takes one of the plan's sender domains"),
        ("verify", "let the relay look for the records now"),
    ):
        action = senders.add_parser(name, help=help_text)
        action.add_argument("domain")
        action.add_argument(
            "--config", default=DEFAULT, help="inventory file or - for stdin (default: %(default)s)"
        )
        action.add_argument("--secrets", metavar="FILE", required=True, help="private file with name: value lines")
    actions.add_parser("watch", help="Warn by mail about stuck mail (the timer runs this)")
    renew = actions.add_parser("certs", help="Get and renew the hub's certificates (the timer runs this)")
    renew.add_argument("--warn", action="store_true", help="mail a warning when something is wrong")
    machine = commands.add_parser("server", help="Manage SSH access and set servers up")
    access = machine.add_subparsers(dest="action", required=True)
    setup = access.add_parser("install", help="Install what a server's parts need, from this workstation")
    setup.add_argument("name", nargs="?", help="server in the inventory (default: its only one)")
    setup.add_argument("--config", default=DEFAULT, help="inventory file or -")
    setup.add_argument("--server-ref", help="release tag, branch or full commit (default: package release)")
    setup.add_argument("--exit-on-decline", action="store_true", help="exit 3 if the server plan is declined")
    setup.add_argument("-p", "--port", type=int, help="SSH port")
    setup.add_argument("-i", "--identity", help="SSH private key file")
    for name in ("init", "status"):
        task = access.add_parser(name, help="Set up SSH login" if name == "init" else "Test SSH login")
        task.add_argument("name", help="SSH host alias")
        task.add_argument("--host", required=name == "init")
        task.add_argument("--port", type=int)
        task.add_argument("--user")
        task.add_argument("-i", "--identity")
    options = parser.parse_args(args)
    if options.command == "server" and options.action == "install":
        return install(options)
    if options.command == "needs":
        print(json.dumps(needs(load(options.config)), indent=2))
        return 0
    if options.command == "server":
        return login.manage(options)
    if options.command == "apache":
        return apache.manage(options)
    if options.command == "mail" and options.action == "sender":
        return mail_sender.manage(options)
    if options.command == "mail":
        return mail_hub.manage(options)
    if options.command == "agents":
        return agents.update(options.root, options.server_notes, options.set, options.check)
    if getattr(options, "server", None):
        return remote(options, load(options.config))
    if getattr(options, "json", False) and options.command != "check":
        os.environ["SITE_HOSTING_BATCH"] = "1"
        with redirect_stdout(sys.stderr):
            try:
                code = local(options)
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                print(error)
                code = 2
        print(json.dumps({"command": options.command, "code": code}))
        return code
    return local(options)


def local(options):
    if options.command == "apply-conf" and options.shared:
        return operations.apply(None, options.domains, True)
    inventory = load(options.config)
    if options.command in ("apply-conf", "plan", "add", "new-key") or getattr(options, "server_name", None):
        inventory = inventory.narrow("web", options.server_name)
    if options.command == "apply-conf":
        return operations.apply(inventory, options.domains)
    if options.command in ("plan", "add", "new-key"):
        return operations.execute(inventory, options)
    if options.command == "check":
        return check(inventory, options.domains, options.only, options.json)
    for name, server in inventory.servers.items():
        print("Server", *([] if inventory.single else [name]), server)
    for d in inventory.domains.values():
        where = [] if inventory.single else [f"edge={d.edge_server} web={d.web_server}"]
        print(
            " ".join(d.names),
            d.tls_mode or "default",
            d.dns_provider or "",
            d.alias_of or d.site or "no site yet",
            *where,
        )
    return 0
