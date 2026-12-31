"""Compare each domain's mail with the inventory: at the hub, in public DNS and at its relay. Changes nothing.

It prints names only. Exit code 1: something differs, 2: something wasn't checked."""

import re
import subprocess
from collections.abc import Iterable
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


LONGEST = 1000  # Postfix's virtual_alias_address_length_limit


def line_of(address: str, mailboxes: set[str], aliases: dict[str, list[str]]) -> tuple[str, str]:
    """The key that takes an address, in the order in which Postfix tries them, and the tag that goes on to each target.

    user+tag@domain can have a line of its own. Without one, the line of user@domain counts, and the tag goes on. The
    catch-all comes last, whether there is one or not."""
    local, _, domain = address.rpartition("@")
    user, plus, tag = local.partition("+")
    for key, passed in ((address, ""), (f"{user}@{domain}", plus + tag)):
        if key in aliases or key in mailboxes:
            return key, passed
    return "@" + domain, ""


def expand(address: str, mailboxes: set[str], aliases: dict[str, list[str]]) -> list[str] | None:
    """Where one lookup sends an address. None: nothing takes it."""
    key, passed = line_of(address, mailboxes, aliases)
    if key in aliases:
        return [target.replace("@", passed + "@") for target in aliases[key]]
    return [address] if key in mailboxes else None


@dataclass
class Way:
    """Where mail to an address goes."""

    seen: set[str] = field(default_factory=set)  # every address that it passes or reaches
    lost: list[str] = field(default_factory=list)  # those among them that nothing takes
    fails: bool = False  # it goes round without end, and Postfix gives up


def ring(nodes: Iterable[str], targets: dict[str, list[str]]) -> bool:
    """Whether some of the addresses lead round to themselves, passing only these."""
    left = set(nodes)
    while ends := {at for at in left if not left.intersection(targets[at])}:
        left -= ends
    return bool(left)


def follow(address: str, mailboxes: set[str], aliases: dict[str, list[str]]) -> Way:
    """Follow the lines as Postfix does. An address in its own line stays there, and isn't expanded a second time, so a
    circle through a mailbox's line ends. One without such a line doesn't, nor one that adds a tag on each round."""
    way = Way()
    todo = [address]
    onward: dict[str, list[str]] = {}
    stays = set()
    while todo:
        at = todo.pop()
        if at in way.seen:
            continue
        if len(at) > LONGEST:
            way.fails = True
            return way
        way.seen.add(at)
        targets = expand(at, mailboxes, aliases)
        if targets is None:
            way.lost.append(at)
        elif at in targets:
            stays.add(at)
        onward[at] = [target for target in targets or [] if target != at]
        todo += onward[at]
    way.fails = ring(onward.keys() - stays, onward)
    return way


Routes = tuple[set[str], dict[str, list[str]]]  # the mailboxes, and the aliases


def tags_of(names: Iterable[str]) -> tuple[set[str], str]:
    """The tags that can lead to a line of their own, and one that can't, which stands for all the others. A tag can grow
    into a listed one at its front, so the ends of those count too."""
    listed = {name.rpartition("@")[0].partition("+")[2] for name in names}
    other = "anything"
    while len(other) <= max(map(len, listed), default=0):
        other += "-else"
    ends = {"+".join(tag.split("+")[i:]) for tag in listed for i in range(tag.count("+") + 1)}
    return ends - {""}, other


def new_failures(before: Routes, after: Routes) -> set[str]:
    """The addresses whose mail Postfix would newly give up after a change.

    Any endless loop shows from one of these: each line's own address, before or after the change; the same with a tag
    that has no line, which goes on to every target; and an address that only the catch-all takes."""
    names = before[1].keys() | after[1].keys() | before[0] | after[0]
    other = tags_of(names)[1]
    while any(f"{other}@" in name for name in names):
        other += "-else"
    starts = set()
    for name in names:
        user, _, domain = name.rpartition("@")
        starts |= {name, f"{user.partition('+')[0]}+{other}@{domain}"} if user else {other + name}
    return {start for start in starts if follow(start, *after).fails and not follow(start, *before).fails}


def leads_back(name: str, target: str, mailboxes: set[str], aliases: dict[str, list[str]]) -> str | None:
    """Whether mail that the line of ``name`` sends to ``target`` comes back to the address that it was for: that
    address, or None. Other loops on the way don't count, whether they end or not."""
    tags, other = tags_of([*aliases, *mailboxes])

    def reached(todo: list[str]) -> set[str]:
        seen: set[str] = set()
        while todo:
            at = todo.pop()
            local, _, domain = at.rpartition("@")
            user, _, tag = local.partition("+")
            if len(tag) >= len(other):  # too long for any line, so it goes the same way as every such tag
                at = f"{user}+{other}@{domain}"
            if at not in seen:
                seen.add(at)
                todo += expand(at, mailboxes, aliases) or []
        return seen

    if name.startswith("@"):  # it sends every address the same way
        back = any(line_of(at, mailboxes, aliases)[0] == name for at in reached([target]))
        return name if back else None
    # The addresses that this line takes: with each kind of tag, and as other lines send them here.
    tagged = [name.replace("@", f"+{tag}@") for tag in (other, *tags)]
    known = reached([name, *tagged, *(to for targets in aliases.values() for to in targets)])
    for source in sorted(known, key=lambda at: (at != name, at)):
        key, passed = line_of(source, mailboxes, aliases)
        if key == name and source in reached([target.replace("@", passed + "@")]):
            return source
    return None


def _receiving(domain: Domain, live: Live, report: Report) -> None:
    """The domain's mail lands in a mailbox: its own, or its primary domain's when it only receives."""
    home = domain.alias_of if domain.mail == "receive-only" and domain.alias_of else domain.name
    boxes = sorted(a for a in live.mailboxes if a.endswith("@" + home))
    whose = "" if home == domain.name else " of its primary domain"
    if boxes:
        report.ok(f"mailboxes{whose}: {', '.join(boxes)}")
    else:
        report.bad(f"no mailbox at {home}: sudo site-hosting mail mailbox add mail@{home}")

    catch_all = "@" + domain.name in live.aliases
    wanted = ["@" + domain.name] if catch_all else [f"{user}@{domain.name}" for user in ("dmarc", "postmaster")]
    for address in wanted:
        way = follow(address, live.mailboxes, live.aliases)
        lost, found = way.lost, sorted(way.seen & live.mailboxes)
        what = f"catch-all {address}" if catch_all else address
        if way.fails:
            report.bad(f"{what} goes to no mailbox: an alias leads back to itself")
        elif lost or not found:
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
