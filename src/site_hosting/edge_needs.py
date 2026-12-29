"""What the edge needs from outside."""

from .sites import Inventory


def needs(inventory: Inventory) -> tuple[dict[str, list], list]:
    """The open ports of each server, and the DNS records."""
    ports = {
        name: [{"port": port, "protocol": "tcp", "from": "any", "part": "edge"} for port in (80, 443)]
        for name in inventory.servers
        if inventory.has(name, "edge")
    }
    dns = [
        {"name": name, "type": "A", "server": domain.edge_server, "part": "edge"}
        for domain in inventory.domains.values()
        if domain.edge_server
        for name in domain.names
    ]
    return ports, dns
