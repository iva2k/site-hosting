"""Compare each domain's mail with the inventory: at the hub, in public DNS and at its relay. Changes nothing.

It prints names only. Exit code 1: something differs, 2: something wasn't checked."""

import re
import subprocess
from dataclasses import dataclass, field

from . import mail_config, mail_relay
from .mail_certs import Shown
from .sites import Domain, Inventory

RESOLVER = "1.1.1.1"  # a public one, to see what the world gets


class LookupFailed(Exception):
    pass


@dataclass
class Live:
    """What the hub has now."""

    mailboxes: set[str]
    aliases: dict[str, list[str]]  # alias or @domain -> addresses
    routes: dict[str, str]  # sender or @domain -> relay
    certificates: dict[str, Shown] = field(default_factory=dict)  # name -> what an app gets for it


@dataclass
class Relay:
    domains: dict[str, mail_relay.Sender] | None = None  # None: not checked
    usage: mail_relay.Usage | None = None
    reason: str = ""


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    differs: bool = False
    unchecked: bool = False

    def ok(self, text: str) -> None:
        self.lines.append(f"  ok    {text}")

    def note(self, text: str) -> None:
        self.lines.append(f"  note  {text}")

    def bad(self, text: str) -> None:
        self.differs = True
        self.lines.append(f"  DIFF  {text}")

    def skip(self, text: str) -> None:
        self.unchecked = True
        self.lines.append(f"  ????  {text}")

    @property
    def code(self) -> int:
        return 2 if self.unchecked else int(self.differs)


def read_live(text: str) -> Live:
    """The hub's lists, each after its "== <name>" line, then "== end", which shows that nothing was cut off."""
    parts: dict[str, list[list[str]]] = {}
    part = None
    for line in text.splitlines():
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        if words[0] == "==":
            part = parts.setdefault(words[1], [])
        elif part is None:
            raise ValueError("unexpected text from the hub")
        else:
            part.append(words)
    if set(parts) != {"mailboxes", "aliases", "routes", "end"}:
        raise ValueError("the hub didn't give its mailboxes, aliases and routes")
    aliases: dict[str, list[str]] = {}
    for alias, *targets in parts["aliases"]:
        aliases.setdefault(alias.lower(), []).extend(" ".join(targets).lower().replace(",", " ").split())
    return Live(
        {words[0].lower() for words in parts["mailboxes"]},
        aliases,
        {words[0].lower(): " ".join(words[1:]) for words in parts["routes"]},
    )


def dig(kind: str, name: str, resolver: str = RESOLVER) -> list[str]:
    """The values of a record. An answer that isn't one, such as a timeout, is an error and not "no record"."""
    command = ["dig", "+time=3", "+tries=2", "+noall", "+answer", "+comments", kind, name + ".", "@" + resolver]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        raise LookupFailed("dig isn't installed: sudo apt install bind9-dnsutils") from None
    except subprocess.TimeoutExpired:
        raise LookupFailed(f"no answer from {resolver}") from None
    status = re.search(r"->>HEADER<<-.*\bstatus: ([A-Z]+)", done.stdout)
    if done.returncode or not status:
        raise LookupFailed(f"no answer from {resolver}")
    if status[1] not in ("NOERROR", "NXDOMAIN"):
        raise LookupFailed(f"{resolver} answered {status[1]}")
    values = []
    for line in done.stdout.splitlines():
        row = line.split(None, 4)
        if line.startswith(";") or len(row) != 5 or row[3] != kind:
            continue
        value = row[4]
        if kind == "TXT":
            value = "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', value)).replace("\\", "")
        values.append(value if kind == "TXT" else value.rstrip(".").lower())
    return values


def ask_relays(inventory: Inventory, names: list[str], secrets: dict[str, str] | None) -> dict[str, Relay]:
    found = {}
    for name in names:
        relay, answer, reasons = inventory.relays[name], Relay(), []
        if "api" not in relay:
            pass  # nothing to ask, so that isn't a gap in this check
        elif secrets is None:
            answer.reason = "that needs --secrets"
        else:
            client = mail_relay.CLIENTS[relay["api"]](secrets[relay["api_secret"]])
            try:
                answer.domains = client.domains()
            except mail_relay.RelayError as error:
                reasons.append(str(error))
            try:
                answer.usage = client.usage()
            except mail_relay.RelayError as error:
                reasons.append(str(error))
            answer.reason = "; ".join(reasons)
        found[name] = answer
    return found


def local_domains(mailboxes: set[str], aliases: dict[str, list[str]]) -> set[str]:
    """Domains where the hub accepts mail. An alias destination alone doesn't make a domain local."""
    return {address.rpartition("@")[2].lower() for address in mailboxes | aliases.keys()}


def _receiving(domain: Domain, live: Live, report: Report) -> None:
    """The domain's mail lands in a mailbox: its own, or its primary domain's when it only receives."""
    home = domain.alias_of if domain.mail == "receive-only" and domain.alias_of else domain.name
    boxes = sorted(a for a in live.mailboxes if a.endswith("@" + home))
    whose = "" if home == domain.name else " of its primary domain"
    if boxes:
        report.ok(f"mailboxes{whose}: {', '.join(boxes)}")
    else:
        report.bad(f"no mailbox at {home}: sudo site-hosting mail mailbox add mail@{home}")

    def lands(address: str) -> tuple[list[str], list[str]]:
        """The mailboxes that take mail to address, and the addresses on its way that nothing takes."""
        todo, seen, lost = [address], set(), []
        while todo:
            at = todo.pop()
            if at in seen:
                continue
            seen.add(at)
            targets = live.aliases.get(at)
            if targets is None and at not in live.mailboxes:
                targets = live.aliases.get("@" + at.rpartition("@")[2])
            if targets is None and at not in live.mailboxes:
                lost.append(at)
            todo += [target for target in targets or [] if target != at]
        return sorted(a for a in seen if a in live.mailboxes), lost

    catch_all = "@" + domain.name in live.aliases
    wanted = ["@" + domain.name] if catch_all else [f"{user}@{domain.name}" for user in ("dmarc", "postmaster")]
    for address in wanted:
        found, lost = lands(address)
        what = f"catch-all {address}" if catch_all else address
        if lost or not found:
            report.bad(
                f"{what} goes to no mailbox" + (f": {', '.join(lost)}" if lost not in ([], [address]) else "")
            )
        elif not set(found) & set(boxes):
            report.bad(f"{what} goes to {', '.join(found)}, not to a mailbox of {home}")
        else:
            report.ok(f"{what} goes to {', '.join(found)}")
    if not catch_all:
        report.note("no catch-all, so mail to other addresses is refused")


def _route(sender: str, found: str | None, wanted: str | None, report: Report) -> None:
    if found == wanted:
        report.ok(f"{sender} sends through {wanted}" if wanted else f"{sender} has no relay, so it can't send")
    else:
        report.bad(f"{sender} sends through {found or 'no relay'}, not {wanted or 'none'}: run mail install")


def _certificate(names: list[str], live: Live, report: Report) -> None:
    good = []
    for name in names:
        shown = live.certificates.get(name)
        if shown and not shown.problems:
            good.append((name, shown.left))
        for problem in shown.problems if shown else ["not checked"]:
            report.bad(f"certificate for {name}: {problem}. Try sudo site-hosting mail certs")
    if good:
        report.ok(f"certificate for {', '.join(n for n, _ in good)}: {min(d for _, d in good):.0f} days left")


def _hub_addresses(inventory: Inventory, resolver: str) -> set[str]:
    return set(dig("A", mail_config.hub(inventory)["host"], resolver))


def _dns(inventory: Inventory, domain: Domain, resolver: str, report: Report) -> None:
    mail = inventory.mail
    for record in mail_config.records(inventory, domain):
        kind, name, value = record["type"], record["name"], record.get("value", "the hub's address")
        try:
            found = dig(kind, name, resolver)
            hub = _hub_addresses(inventory, resolver) if kind == "A" else set()
        except LookupFailed as error:
            report.skip(f"DNS {name} {kind}: {error}")
            continue
        if kind == "A":
            good = bool(found) and set(found) == hub
        elif kind == "MX":
            hosts = [answer.split()[-1] for answer in found]
            good = hosts == [value.split()[-1]]
        else:
            version = value.partition(";")[0].split()[0]
            found = [text for text in found if re.match(re.escape(version) + r"($|[\s;])", text, re.I)]
            good = len(found) == 1
            if good and version == "v=spf1" and domain.mail == "send-receive":
                good = set(value.split()[1:-1]) <= set(
                    found[0].split()
                )  # the relay's part; the rest is the client's
        if good:
            report.ok(f"DNS {name} {kind} {'; '.join(found)}")
        else:
            report.bad(f"DNS {name} {kind}: {'; '.join(found) or 'none'}. Wanted: {value}")
    if domain.mail == "none" and mail:
        try:
            if mail["host"] in [answer.split()[-1] for answer in dig("MX", domain.name, resolver)]:
                report.bad(f"DNS {domain.name} MX names the hub, which takes no mail for it")
        except LookupFailed as error:
            report.skip(f"DNS {domain.name} MX: {error}")


def _at_relay(domain: Domain, answer: Relay, resolver: str, report: Report) -> None:
    if answer.domains is None:
        if answer.reason:
            report.skip(f"{domain.relay} wasn't asked about the domain: {answer.reason}")
        else:
            report.note(f"{domain.relay} has no api in the inventory, so check there that it verified the domain")
        return
    if domain.name not in answer.domains:
        report.bad(f"{domain.relay} doesn't have the domain: add it there")
        return
    sender = answer.domains[domain.name]
    for good, what, (name, target) in (
        (sender.dkim, "DKIM", sender.dkim_record),
        (sender.return_path, "return path", sender.return_path_record),
    ):
        if good:
            report.ok(f"{domain.relay} verified {what}")
            continue
        try:
            there = target.rstrip(".").lower() in dig("CNAME", name, resolver)
        except LookupFailed:
            there = False
        hint = "DNS has the record, so let the relay verify it" if there else f"DNS needs {name} CNAME {target}"
        report.bad(f"{domain.relay} hasn't verified {what}: {hint}")


def check_domain(
    inventory: Inventory, domain: Domain, live: Live, relays: dict[str, Relay], resolver: str
) -> Report:
    report = Report([f"{domain.name}: {domain.mail or 'no mail in the inventory'}"])
    if domain.mail in ("send-receive", "receive-only"):
        _receiving(domain, live, report)
    elif domain.mail == "none":
        left = sorted(a for a in live.mailboxes | set(live.aliases) if a.endswith("@" + domain.name))
        if left:
            report.bad(f"has no mail, but the hub has {', '.join(left)}")
        else:
            report.ok("no mailbox or alias at the hub")
    if domain.mail:
        wanted = mail_config.nexthop(inventory.relays[domain.relay]) if domain.relay else None
        _route("@" + domain.name, live.routes.get("@" + domain.name), wanted, report)
        _dns(inventory, domain, resolver, report)
        names = mail_config.certificates(inventory).get(domain.name)
        if names and domain.name != mail_config.hub(inventory)["host"]:
            _certificate(names, live, report)
    if domain.relay:
        _at_relay(domain, relays[domain.relay], resolver, report)
    else:
        for name, answer in relays.items():
            if domain.name in (answer.domains or {}):
                report.note(f"holds a sender slot at {name}")
    return report


def check_relay(name: str, relay: dict, answer: Relay) -> Report:
    """A relay's sender slots and the month's usage."""
    report, limit = Report([f"relay {name}"]), relay.get("max_domains")
    if answer.reason:
        report.skip(f"not asked: {answer.reason}")
    if answer.domains is not None:
        used = f"{len(answer.domains)}{f' of {limit}' if limit else ''} sender domains in use"
        used += f": {', '.join(sorted(answer.domains))}" if answer.domains else ""
        (report.bad if limit and len(answer.domains) > limit else report.ok)(used)
    if answer.usage:
        usage = answer.usage
        text = f"{usage.used} of {usage.limit} messages used, until {usage.end}"
        (report.bad if usage.used >= usage.limit else report.ok)(text)
    return report


def relay_names(inventory: Inventory, names: list[str]) -> list[str]:
    """The full check includes account routes. A domain check asks just those domains' relays."""
    if not names:
        return sorted(set(mail_config.routes(inventory).values()))
    for name in names:
        if name not in inventory.domains:
            raise ValueError(f"unknown domain: {name}")
    return sorted({relay for name in names if (relay := inventory.domains[name].relay)})


def check(
    inventory: Inventory, live: Live, names: list[str], secrets: dict[str, str] | None, resolver: str = RESOLVER
) -> list[Report]:
    """Reports for the named domains, or for all, and for their relays."""
    mail = mail_config.hub(inventory)
    relays = ask_relays(inventory, relay_names(inventory, names), secrets)
    domains = [inventory.domains[name] for name in names or sorted(inventory.domains)]
    reports = []
    for domain in domains:
        if names or domain.mail or any(domain.name in (answer.domains or {}) for answer in relays.values()):
            reports.append(check_domain(inventory, domain, live, relays, resolver))
    local = local_domains(live.mailboxes, live.aliases)
    outside = Report(["aliases outside the hub"])
    for alias, targets in sorted(live.aliases.items()):
        if names and alias.rpartition("@")[2] not in names:
            continue
        for target in targets:
            if target.rpartition("@")[2] not in local:
                outside.bad(f"{alias} -> {target}: the hub can't forward mail outside its domains")
    if outside.differs:
        reports.append(outside)
    reports += [check_relay(n, inventory.relays[n], a) for n, a in relays.items() if "api" in inventory.relays[n]]
    if not names:
        report = Report(["the hub"])
        try:
            address = dig("A", mail["host"], resolver)
            (report.ok if address else report.bad)(f"DNS {mail['host']} A {', '.join(address) or 'none'}")
        except LookupFailed as error:
            report.skip(f"DNS {mail['host']} A: {error}")
        _certificate(mail_config.certificates(inventory)[mail["host"]], live, report)
        own = {"@" + domain.name for domain in domains if domain.mail}  # reported with their domains
        wanted = {
            sender: mail_config.nexthop(inventory.relays[r]) for sender, r in mail_config.routes(inventory).items()
        }
        for sender in sorted((wanted.keys() | live.routes.keys()) - own):
            _route(sender, live.routes.get(sender), wanted.get(sender), report)
        for account in mail["accounts"]:
            if account["address"] not in live.mailboxes:
                report.bad(
                    f"no mailbox {account['address']}: sudo site-hosting mail mailbox add {account['address']}"
                )
        reports.append(report)
    return reports
