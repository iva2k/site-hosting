"""A domain's place at its relay: whether the relay sends for it, and the DNS records that it asks for."""

import json

from . import mail_config, mail_relay
from .sites import Inventory, load


def _relay(inventory: Inventory, name: str) -> str:
    if name not in inventory.domains:
        raise ValueError(f"unknown domain: {name}")
    relay = inventory.domains[name].relay
    if not relay:
        raise ValueError(f"{name} sends no mail in the inventory, so it needs no relay: set mail: send-receive")
    if "api" not in inventory.relays[relay]:
        raise ValueError(f"{relay} has no api in the inventory, so do this on the relay's own site")
    return relay


def run(client: mail_relay.Smtp2go, action: str, name: str, limit: int | None) -> dict:
    """Do the action where it is needed, then report what the relay has. Safe to repeat."""
    found = client.domains()
    if action == "add" and name not in found:
        if limit is not None and len(found) >= limit:
            raise ValueError(f"all {limit} sender domains are in use: {', '.join(sorted(found))}")
        client.add(name)
        found = client.domains()
        if name not in found:
            raise ValueError(f"the relay took {name} but doesn't list it yet: run sender show in a minute")
    elif action == "verify":
        if name not in found:
            raise ValueError(f"the relay doesn't have {name}: run sender add first")
        if not (found[name].dkim and found[name].return_path):
            client.verify(name)
            found = client.domains()
    sender = found.get(name)
    records = [sender.dkim_record, sender.return_path_record] if sender else []
    return {
        "domain": name,
        "added": sender is not None,
        "verified": {"dkim": bool(sender and sender.dkim), "return_path": bool(sender and sender.return_path)},
        "records": [{"name": at, "type": "CNAME", "value": target} for at, target in records],
        "sender_domains": {"used": len(found), "limit": limit},
    }


def manage(options) -> int:
    """Exit code 1: the relay doesn't send for the domain yet."""
    inventory = load(options.config)
    domain = options.domain.lower()
    name = _relay(inventory, domain)
    relay = inventory.relays[name]
    key = mail_config.read_secrets(options.secrets, [relay["api_secret"]])[relay["api_secret"]]
    try:
        report = run(mail_relay.CLIENTS[relay["api"]](key), options.do, domain, relay.get("max_domains"))
    except mail_relay.RelayError as error:
        raise ValueError(f"{name}: {error}") from None
    print(json.dumps({"relay": name, **report}, indent=2))
    return int(not all(report["verified"].values()))
