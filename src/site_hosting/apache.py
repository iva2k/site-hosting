"""Manage Apache's port, neutral default vhost and status policy."""

import hashlib
import http.client
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import resource
from .checks import APACHE, answer, expected
from .files import digest, replaced, show_diff, write_whole
from .sites import DEFAULT, DOMAIN, PAGE_NAME, load

PARK = APACHE / "sites-available/000-parking.conf"
LINK = APACHE / "sites-enabled/000-parking.conf"
PAGE = Path("/var/www/site-hosting-parking/index.html")
PORTS = APACHE / "ports.conf"
STATUS = APACHE / "mods-available/status.conf"
SHARED = APACHE / "site-hosting/static-site.conf"
PARKING_LOG = Path("/var/log/apache2/parking.log")
RECORD = APACHE / "site-hosting.json"
# Only on a server whose edge is another one: Apache's address for it, and nobody else let in.
EDGE = APACHE / "conf-enabled/site-hosting-edge.conf"
LISTENER_PREFIX = "# Added by site-hosting\nListen 127.0.0.1:"
# What 1.0.0 and 1.1.0 wrote before the parking record. Never update these with a template.
OLD_PAGE = "<!doctype html><title>Site pending</title><p>Site pending</p>\n"
OLD_VHOST = """<VirtualHost *:{port}>
    ServerName parking.invalid
    DocumentRoot {root}
    <Directory {root}>
        Options None
        AllowOverride None
        Require all granted
    </Directory>
    Header always set X-Site-Hosting-Parking "1"
    Header always set Cache-Control "no-store"
    Header always set X-Robots-Tag "noindex, nofollow"
</VirtualHost>
"""
OLD_VHOST_1_1 = """<VirtualHost *:{port}>
    ServerName parking.invalid
    DocumentRoot {root}
    <IfModule alias_module>
        AliasMatch "^/(?!robots[.]txt$).*" "{page}"
    </IfModule>
    <Directory {root}>
        Options None
        AllowOverride None
        Require all granted
    </Directory>
    Header always set X-Site-Hosting-Parking "1"
    Header always set Cache-Control "no-store"
    Header always set X-Robots-Tag "noindex, nofollow"
    CustomLog ${{APACHE_LOG_DIR}}/parking.log "%t %{{Host}}i"
</VirtualHost>
"""
OLD_HASHES = {
    "index.html": "dae33da9c1519fec9b6761daa92b2f2d582f5d0d78cf1ef5062a7a0392bbc7b5",  # 1.1.0's page
    "status.conf": "e4dddc8215c7e2e87c2817303f8393ec98ce61e5520886c6d8cfd18bf53ed9ac",
    "robots.txt": "331ea9090db0c9f6f597bd9840fd5b171830f6e0b3ba1cb24dfa91f0c95aedc1",
}
# apply-conf --shared left no record. These are the two copies shipped through 1.5.0.
OLD_SHARED = {
    "b1815634436d3b944c90c5f8a0c998dddddae0711c832344ffc972e005a78ca9",
    "c32f95db61c9fdf98308f1b09e6c3b0f8e7db54700adc1113388625027042c75",
}
KEPT = 3  # exit code: nothing to do except files the operator changed, which stay


def apache2ctl(*args):
    """Its command line. Debian leaves /usr/sbin out of the PATH of a user who isn't root."""
    return [shutil.which("apache2ctl") or "/usr/sbin/apache2ctl", *args]


def stock(path):
    """Whether a file is still the one its Debian package installed."""
    if not shutil.which("dpkg-query"):
        return False
    listed = subprocess.run(
        ["dpkg-query", "-W", "-f=${Conffiles}\n", "apache2"], capture_output=True, text=True
    ).stdout
    return f"{path} {hashlib.md5(path.read_bytes()).hexdigest()}" in (line.strip() for line in listed.splitlines())


def listens(port, ports):
    """Every Listen on this port, in the text of ports.conf and in the enabled files."""
    enabled = [*APACHE.glob("conf-enabled/*.conf"), *APACHE.glob("sites-enabled/*")]
    enabled = [path for path in enabled if path != EDGE]
    texts = [ports, *(path.read_text("utf-8", "replace") for path in enabled if path.is_file())]
    return re.findall(rf"(?im)^\s*Listen\s+((?:\S+:)?{port})(?:\s|$)", "\n".join(texts))


@dataclass
class Record:
    port: int | None  # apply-conf --shared can run before Apache's port is configured
    hashes: dict[str, str] = field(default_factory=dict)
    parking: dict[str, str] = field(default_factory=dict)
    address: str | None = None  # where the edges on other servers reach Apache
    edges: list[str] = field(default_factory=list)

    def save(self):
        data = vars(self).copy()
        if not self.address:  # as releases before 1.5.0 read it
            del data["address"], data["edges"]
        if self.port is None:
            data = {"hashes": self.hashes}
        write_whole(RECORD, (json.dumps(data, sort_keys=True, indent=2) + "\n").encode())


def read_record():
    try:
        data = json.loads(RECORD.read_bytes())
        if not isinstance(data, dict):
            return None
        hashes = data.get("hashes")
        if not isinstance(hashes, dict) or not all(
            isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h) for h in hashes.values()
        ):
            return None
        if set(data) == {"hashes"} and set(hashes) == {SHARED.name}:
            return Record(None, hashes)
        address, edges = data.pop("address", None), data.pop("edges", [])
        if set(data) != {"port", "hashes", "parking"} or not isinstance(edges, list):
            return None
        for each in [*([address] if address else []), *edges]:
            ipaddress.IPv4Address(each)
        port = data["port"]
        if type(port) is not int or not 1 <= port <= 65535:
            return None
        parking = data["parking"]
        if not isinstance(parking, dict) or not all(
            (host == "*" or re.fullmatch(DOMAIN, host.removeprefix("www.")) or re.fullmatch(DOMAIN, host))
            and isinstance(page, str)
            and re.fullmatch(PAGE_NAME, page)
            for host, page in parking.items()
        ):
            return None
        return Record(port, hashes, parking, address, edges)
    except (FileNotFoundError, ValueError):
        pass
    return None


def record_shared(snapshot: Path, *, reloaded: bool) -> None:
    """Remember only the reviewed copy, including on a repeat of apply-conf --shared."""
    data = snapshot.read_bytes()
    if SHARED.is_symlink() or SHARED.read_bytes() != data:
        raise ValueError(f"{SHARED} changed during apply-conf. Review it again.")
    record = read_record()
    if record is None:
        if RECORD.exists():
            raise ValueError(f"Cannot update damaged {RECORD}. Review apache status first.")
        record = Record(None)
    checksum = hashlib.sha256(data).hexdigest()
    if record.hashes.get(SHARED.name) == checksum:
        return
    if not reloaded:
        subprocess.run(apache2ctl("configtest"), check=True)
    record.hashes[SHARED.name] = checksum
    record.save()


def vhost_ports(text):
    for addresses in re.findall(r"(?im)^\s*<VirtualHost\s+([^>]+)>", text):
        yield from map(int, re.findall(r":(\d+)(?=\s|$)", addresses))


def owned(record, path, old):
    """A partial record can sit next to untouched files from 1.0.0 or 1.1.0."""
    if record and record.hashes.get(path.name) == digest(old):
        return True
    if path == SHARED:
        return (not record or path.name not in record.hashes) and digest(old) in OLD_SHARED
    if path == PARK:
        return any(
            old == vhost.format(port=port, root=PAGE.parent, page=PAGE)
            for vhost in (OLD_VHOST, OLD_VHOST_1_1)
            for port in vhost_ports(old)
        )
    return path == PAGE and old == OLD_PAGE or OLD_HASHES.get(path.name) == digest(old)


def listener(port):
    return f"{LISTENER_PREFIX}{port}\n"


def marker(page):
    return f"page={page}" if page else "1"


def page_paths(parking):
    return {
        page: PAGE if page == parking.get("*") else PAGE.with_name(f"parking-{page}.html")
        for page in {parking.get("*"), *parking.values()}
    }


def parking_vhost(addresses, names, page, path):
    # Apache chooses the vhost. No part of the request is interpolated into a filename.
    aliases = "".join(f"    ServerAlias {host}\n" for host in names[1:])
    index = ""
    if path != PAGE:
        index = f"""    <IfModule dir_module>
        DirectoryIndex disabled
        DirectoryIndex {path.name}
    </IfModule>
"""
    return f"""<VirtualHost {addresses}>
    ServerName {names[0]}
{aliases}{index}    DocumentRoot {PAGE.parent}
    <IfModule alias_module>
        AliasMatch "^/(?!robots[.]txt$).*" "{path}"
    </IfModule>
    <Directory {PAGE.parent}>
        Options None
        AllowOverride None
        Require all granted
    </Directory>
    Header always set X-Site-Hosting-Parking "{marker(page)}"
    Header always set Cache-Control "no-store"
    Header always set X-Robots-Tag "noindex, nofollow"
    CustomLog ${{APACHE_LOG_DIR}}/parking.log "%t %{{Host}}i"
</VirtualHost>
"""


def parking_config(ports, parking):
    groups = {parking.get("*"): ["parking.invalid"]}
    for name, page in sorted(parking.items()):
        if name != "*":
            groups.setdefault(page, []).append(name)
    paths = page_paths(parking)
    addresses = " ".join(f"*:{port}" for port in ports)
    return "".join(parking_vhost(addresses, names, page, paths[page]) for page, names in groups.items())


def parking_choices(options, previous):
    if options.config is None:
        if options.pages:
            raise ValueError("--pages requires --config")
        if previous and options.page:
            raise ValueError("--page cannot override inventory parking. Use --config and --pages")
        return previous
    if options.page:
        raise ValueError("--page cannot be used with --config. Use --pages DIR")
    parking = options.inventory.parking()
    if parking and not options.pages:
        raise ValueError("parking pages need --pages DIR with a NAME.html for each choice")
    return parking


def parking_files(options, previous, parking):
    files = {}
    for page, path in sorted(page_paths(parking).items(), key=lambda item: item[1]):
        if page is None:
            source = options.page or resource("apache/parking.html")
        elif options.config is None:
            if not path.is_file() or path.is_symlink():
                raise ValueError(f"missing recorded parking page {path}. Supply --config and --pages")
            continue  # Installed copies stay in place, also on an edge deploy.
        else:
            source = options.pages / f"{page}.html"
        files[path] = source.read_bytes().decode()
    for path in sorted(set(page_paths(previous).values()) - set(page_paths(parking).values())):
        files[path] = None
    return files


def old_listeners(port, ports):
    marked = re.findall("^" + re.escape(LISTENER_PREFIX) + r"(\d+)\n", ports, re.M)
    return [int(old) for old in marked if int(old) != port]


def edge_config(port, ports, address, edges):
    """Let the edges on other servers in, and no other machine.

    An If section comes after every other one, so no site can open itself to others, and for the edges each site's own
    rules stay as they are. Require ip wouldn't do: it sees the visitor's address, which mod_remoteip puts there."""
    lines = []
    for each in [port, *old_listeners(port, ports)]:
        if not {str(each), *(f"{host}:{each}" for host in ("*", "0.0.0.0", "[::]", address))} & {
            *listens(each, ports)
        }:
            lines.append(f"Listen {address}:{each}\n")
    allowed = ", ".join(f"'{each}'" for each in dict.fromkeys([*edges, address, "127.0.0.1"]))
    return f"""# Written by site-hosting apache install, for the edge on another server.
{"".join(lines)}# static-site.conf takes the visitor's address from these.
Define SITE_HOSTING_EDGES "{" ".join(edges)}"
<If "! %{{CONN_REMOTE_ADDR}} in {{ {allowed} }}">
    Require all denied
</If>
"""


def settings(port, parking, remove_listen=None, address=None, edges=()):
    ports = PORTS.read_text()
    ports = re.sub(r"(?im)^([ \t]*Listen[ \t]+(?:\S+:)?80(?:[ \t]+http)?[ \t]*)$", r"# \1", ports)
    if remove_listen is not None:
        ports, removed = re.subn("^" + re.escape(listener(remove_listen)), "", ports, count=1, flags=re.M)
        if not removed:
            raise ValueError(f"no unedited site-hosting listener on port {remove_listen} in {PORTS}")
    # A second Listen on the same port fails, so look in every file that may hold one.
    found = listens(port, ports)
    if not found:
        ports += ("" if ports.endswith("\n\n") else "\n") + listener(port)
    elif f"127.0.0.1:{port}" not in found:
        print(f"Keeping Listen {', '.join(found)}, which other hosts may reach. The edge needs 127.0.0.1:{port}")
    # Keep unknown names off real sites on the old port until the edge has switched.
    return {
        PARK: parking_config([port, *old_listeners(port, ports)], parking or {}),
        PORTS: ports,
        EDGE: edge_config(port, ports, address, edges) if address else None,
        STATUS: "# Keep mod_status available without a public handler.\nExtendedStatus On\n",
        SHARED: resource("apache/static-site.conf").read_bytes().decode(),
        PAGE.with_name("robots.txt"): "User-agent: *\nDisallow: /\n",
    }


def parking_requests():
    """Read only the end of the log. The Host value is untrusted, including its encoding."""
    try:
        with PARKING_LOG.open("rb") as log:
            offset = log.seek(0, os.SEEK_END)
            chunks = []
            lines = 0
            while offset and lines <= 1000:
                size = min(offset, 65536)
                offset -= size
                log.seek(offset)
                chunk = log.read(size)
                chunks.append(chunk)
                lines += chunk.count(b"\n")
    except OSError:
        print(f"Cannot read {PARKING_LOG}. Run apache status as root to see parking requests.")
        return
    requests = b"".join(reversed(chunks)).removesuffix(b"\n").split(b"\n")[-1000:]
    counts = Counter(line.partition(b"] ")[2] for line in requests if line.startswith(b"[") and b"] " in line)
    print(f"Parking requests by Host (last {sum(counts.values())}):")
    for name, count in counts.most_common():
        print(f"{count:5}  {name.decode('utf-8', 'backslashreplace')!a}")


def check_parking(port):
    name = "unassigned.invalid"
    try:
        status, headers, _ = probe(port, name, "/")
    except (OSError, http.client.HTTPException) as error:
        print(f"Warning: cannot check the parking response on port {port}: {error}")
        return
    # Apache sends the parking header with its errors too, so compare the whole answer.
    got, want = answer(status, headers), expected(None, name)
    if got != want:
        print(f"Warning: an unknown name gets {got} on port {port}, expected {want}. Check the first vhost.")


def refuse_parked(names):
    """Stop a launch while the parking vhost, which Apache loads first, still claims the site's names."""
    if not LINK.is_file():
        return
    # A kept vhost can still claim names after the inventory has cleared the record.
    config = LINK.read_text("utf-8", "replace").replace("\\\n", "")
    directives = re.findall(r"(?im)^[ \t]*Server(?:Name|Alias)[ \t]+(.+)$", config)
    claimed = {host.strip("'\"").lower() for line in directives for host in line.partition("#")[0].split()}
    hidden = [name for name in names if name.lower() in claimed]
    if hidden:
        raise ValueError(
            f"{LINK} still shows a parking page for {', '.join(hidden)}, which would hide the site. "
            "First install the parking choices of the inventory that has the site: "
            "sudo site-hosting apache install --config FILE --pages DIR "
            "(omit --pages if it has no parking fields). If the vhost is kept, remove the names by hand "
            "and reload Apache, or review the diff and repeat the command with --reinstall 000-parking.conf"
        )


def replacing(options, *paths):
    args = ["--port", str(options.port)]
    if options.config is not None:
        args += ["--config", options.config]
        if getattr(options, "server_name", None):
            args += ["--as", options.server_name]
        if options.pages:
            args += ["--pages", str(options.pages)]
    elif options.address:
        args += ["--address", options.address, *(["--edge", *options.edge] if options.edge else [])]
    if options.page and (PAGE in paths or PARK in paths):
        args += ["--page", str(options.page)]
    # Repeat the names given: a kept vhost and a kept page can only be replaced together.
    args += ["--reinstall", *dict.fromkeys([*(options.reinstall or ()), *(path.name for path in paths)])]
    return "sudo site-hosting apache install " + shlex.join(args)


def access(options, record):
    """Apache's address for the edges on other servers, and theirs: from the inventory, the options or the record."""
    if options.inventory:
        if options.address or options.edge:
            raise ValueError("--address and --edge cannot be used with --config, which has them")
        listen, edges = options.inventory.listen(next(iter(options.inventory.servers))), options.inventory.edges()
        if listen and not edges:
            raise ValueError("no server with edge has an address in the inventory, so Apache would let nobody in")
        return (listen[0], edges) if listen else (None, [])
    if not options.address:
        if options.edge:
            raise ValueError("--edge needs --address")
        return (record.address, record.edges) if record else (None, [])
    if options.address == "127.0.0.1":
        if options.edge:
            raise ValueError("--address 127.0.0.1 is for an edge on this server, so it takes no --edge")
        return None, []
    for each in (options.address, *(options.edge or ())):
        ipaddress.IPv4Address(each)
    if not options.edge:
        raise ValueError("--address needs --edge with the address of each edge")
    return options.address, sorted(options.edge)


def install(options, record=None):
    previous = record.parking if record else {}
    parking = parking_choices(options, previous)
    if options.remove_listen is not None:
        if not record or record.port != options.port or options.remove_listen == options.port:
            raise ValueError("--remove-listen needs a valid record and cannot change or remove the installed port")
    address, edges = access(options, record)
    desired = settings(options.port, parking, options.remove_listen, address, edges)
    proposed = Record(options.port, record.hashes.copy() if record else {}, parking, address, edges)
    selected = options.reinstall or ()
    replace_all = options.reinstall == []  # bare --reinstall
    changed = {}
    skipped = False
    custom_vhost = False
    keep_port = False

    def targets():
        # Decide the vhost before looking for any files in its document root.
        yield from desired.items()
        if custom_vhost:
            if options.config is not None:
                return  # Choice changes and their vhost must be installed together.
            if PAGE.name not in selected:
                if options.page:
                    print(f"Ignoring --page: {PARK} is kept. To write {PAGE} anyway: {replacing(options, PAGE)}")
                return
            if "*" not in parking:
                yield PAGE, (options.page or resource("apache/parking.html")).read_bytes().decode()
            return
        yield from parking_files(options, previous, parking).items()

    for path, text in targets():
        is_page = path not in desired
        if custom_vhost and path == PAGE.with_name("robots.txt") and path.name not in selected:
            continue
        if path == EDGE and keep_port:
            proposed.address, proposed.edges = (record.address, record.edges) if record else (None, [])
            continue
        if path == PORTS and keep_port:
            if PORTS.read_text() != text:
                print(f"Keeping {PORTS}, since the kept {PARK.name} is on another port than {options.port}")
            continue
        if path.is_symlink():
            raise ValueError(f"refusing to replace symlink {path}")
        old = path.read_bytes().decode() if path.exists() else None
        managed = old is not None and owned(record, path, old)
        if old == text:
            if text is None or (path == PAGE and options.page):
                proposed.hashes.pop(path.name, None)
            # Older apply-conf --shared installed the exact file without updating the record.
            elif path == SHARED or managed or path.name in selected or (is_page and PAGE.name in selected):
                proposed.hashes[path.name] = digest(text)
            continue
        if (
            path == PAGE
            and old is not None
            and not managed
            and not options.page
            and options.config is None
            and path.name not in selected
        ):
            continue  # the operator's own parking page
        show_diff(path, old, text)
        if (
            old is None
            or (replace_all and (not is_page or options.page))
            or (is_page and PAGE.name in selected)
            or path.name in selected
            or (path == PORTS and (not selected or PARK in changed or options.remove_listen is not None))
            or (path != PORTS and (managed or (not selected and stock(path))))
        ):
            changed[path] = text
            if text is None or (path == PAGE and options.page):
                proposed.hashes.pop(path.name, None)
            else:
                proposed.hashes[path.name] = digest(text)
        else:
            replacements = [PAGE if is_page else path]
            if is_page and options.config is not None and PARK in changed:
                replacements.insert(0, PARK)
            print(f"Keeping {path}. To replace it after a review: {replacing(options, *replacements)}")
            if is_page and options.config is not None:
                print("Nothing was changed: the parking pages and their vhost are installed together")
                return KEPT  # Never advertise a page choice if we could not install its file.
            skipped = True
            if path == PARK:
                custom_vhost = True
                if parking:
                    proposed.parking = previous
                elif previous:
                    print("Clearing recorded parking choices. Keeping the vhost and its pages.")
                # The edge takes port 80, and a vhost without a number serves every port: neither says
                # that Apache belongs on another port than the one asked for.
                other = set(vhost_ports(old)) - {80}
                keep_port = bool(other) and options.port not in other and PORTS.name not in selected
                if keep_port and record:
                    proposed.port = record.port
    link = LINK.resolve() != PARK
    if link and (LINK.exists() or LINK.is_symlink()):
        raise ValueError("unexpected parking link: " + str(LINK))
    if link:
        print("Enable", PARK)
    save_record = proposed != record and (not keep_port or (record is not None and record.port is not None))
    converted = PORTS in changed or PORTS.read_text("utf-8") == desired[PORTS]
    result = KEPT * skipped
    if options.action == "status":
        if custom_vhost:
            check_parking(options.port)
        shared_hash = record.hashes.get(SHARED.name) if record else None
        record_work = save_record and (
            not skipped or proposed.parking != previous or proposed.hashes.get(SHARED.name) != shared_hash
        )
        if record_work and not (link or changed):
            print(f"{RECORD} is missing or out of date. Run apache install with the same options to write it")
        if link or changed or record_work:
            result = 1
    else:
        apply_changes(options, changed, link, converted, proposed if save_record else None)
    # The edge previews this plan with status. An install must succeed before giving cleanup advice.
    if converted and not keep_port:
        for old in old_listeners(options.port, desired[PORTS]):
            print(
                f"Keeping Listen 127.0.0.1:{old}. After the edge uses port {options.port}, run "
                f"sudo site-hosting apache install --remove-listen {old}"
            )
    return result


def apply_changes(options, changed, link, converted, record):
    """Roll back the settings and page removals together if Apache or the record write fails."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise ValueError("run sudo site-hosting apache install")
    default = APACHE / "sites-enabled/000-default.conf"
    disabled = None
    restarted = False
    # A kept ports.conf may still listen on 80 only, so its default vhost stays too.
    try:
        if (
            converted
            and default.is_symlink()
            and default.resolve() == APACHE / "sites-available/000-default.conf"
            and "<VirtualHost *:80>" in default.read_text()
        ):
            disabled = os.readlink(default)
            print("Disabling the default port 80 vhost")
            default.unlink()
        with replaced(changed):
            if link:
                LINK.symlink_to(PARK)
            reload = link or changed or options.restart or disabled
            if reload or record:
                subprocess.run(apache2ctl("configtest"), check=True)
            if reload:
                restarted = True
                subprocess.run(
                    [
                        "systemctl",
                        "restart" if options.restart or {PORTS, EDGE} & changed.keys() else "reload",
                        "apache2",
                    ],
                    check=True,
                )
            if record:
                record.save()
    except BaseException:
        if disabled and not default.exists():
            default.symlink_to(disabled)
        if link and LINK.is_symlink():
            LINK.unlink()
        if restarted:  # a failed restart leaves Apache stopped
            subprocess.run(["systemctl", "restart", "apache2"])
        raise


def listed(output, port):
    """The names that apache2ctl -S lists on this port, on any address, without wildcards."""
    names = set()
    here = False
    for line in output.splitlines():
        header = re.match(r"\S+:(\d+|\*)\s+(\S+)", line)
        inner = re.match(r"\s+(?:port (?:\d+|\*) namevhost|alias) (\S+)", line)
        if header:
            here = header[1] in (str(port), "*")
        if here and inner:
            names.add(inner[1].lower())
        elif here and header and header[2] != "is":  # "*:880 is a NameVirtualHost" has no name
            names.add(header[2].lower())
    return names


def inventory_for_test(options):
    """Every name of the inventory with its primary domain, after a name that nobody has."""
    try:
        inventory = load(options.config).narrow("web", getattr(options, "server_name", None))
    except FileNotFoundError:
        if options.config != DEFAULT:
            raise
        raise ValueError(
            f"apache test needs the site inventory: pass --config FILE, or - for stdin, or save it as {DEFAULT}. "
            "sites.EXAMPLE.yaml shows the format"
        ) from None
    return inventory


def names(inventory):
    hosts = {name: inventory.primary(d.name) for d in inventory.domains.values() for name in d.names}
    unknown = "unassigned.invalid"
    while unknown in hosts:
        unknown = "x." + unknown
    return {unknown: None, **hosts}


def probe(port, name, url):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", url, headers={"Host": name, "X-Forwarded-Proto": "https"})
        response = conn.getresponse()
        body = response.read(8192) if url == "/server-status" else b""
        return response.status, response.headers, body
    finally:
        conn.close()


def listeners(output):
    """Addresses head single vhosts and groups alike. A wildcard port has no endpoint to probe."""
    endpoints = set()
    for host, port in re.findall(r"(?m)^[ \t]*(\*|[0-9.]+|\[[0-9a-fA-F:.%]+\]):(\d+)[ \t]+", output):
        address = "127.0.0.1" if host == "*" else host.strip("[]")
        endpoints.add((address, int(port)))
    return sorted(endpoints)


def test(options):
    inventory = inventory_for_test(options)  # first: it may come from stdin
    hosts = names(inventory)
    parking = inventory.parking()
    subprocess.run(apache2ctl("configtest"), check=True)
    output = subprocess.check_output(apache2ctl("-S"), text=True, stderr=subprocess.STDOUT)
    failed = False
    for name, main in hosts.items():
        problems = []
        try:
            status, headers, _ = probe(options.port, name, "/")
        except (OSError, http.client.HTTPException) as error:
            problems.append(f"/ {error}")
        else:
            got, want = answer(status, headers), expected(main, name)
            if got != want:
                problems.append(f"/ {got}, expected {want}")
            elif want.parked:
                actual = headers.get("X-Site-Hosting-Parking")
                wanted = marker(parking.get(name, parking.get("*")))
                if actual != wanted:
                    problems.append(f"/ parking header {actual!a}, expected {wanted!a}")
        try:
            _, _, body = probe(options.port, name, "/server-status")
        except (OSError, http.client.HTTPException) as error:
            problems.append(f"/server-status {error}")
        else:
            if re.search(
                rb"<title>Apache Status</title>|Apache Server Status for |^Total Accesses:", body, re.I | re.M
            ):
                problems.append("exposed Apache /server-status")
        print(name, "FAILED " + ", ".join(problems) if problems else "ok")
        failed |= bool(problems)
    # Nobody can own a .invalid name. The parking vhost has one.
    for name in sorted(listed(output, options.port) - hosts.keys()):
        if not name.endswith(".invalid"):
            print(f"Warning: Apache has a vhost for {name}, which is not in the inventory")
    endpoints = listeners(output)
    if getattr(options, "address", None):
        endpoints.append((options.address, options.port))
    for address, port in endpoints:
        try:
            with socket.create_connection((address, port), timeout=2):
                pass
        except OSError:
            host = f"[{address}]" if ":" in address else address
            print(f"no listener on {host}:{port}")
            failed = True
    return int(failed)


def manage(options):
    record = read_record()
    options.inventory = None
    if options.action == "test":
        options.address = record.address if record else None
    elif options.config is not None:
        options.inventory = load(options.config).narrow("web", getattr(options, "server_name", None))
        listen = options.inventory.listen(next(iter(options.inventory.servers)))
        if listen and options.port not in (None, listen[1]):
            raise ValueError(
                f"--port {options.port}: the inventory has port {listen[1]}, where the edge sends requests"
            )
        if listen:
            options.port = listen[1]
    if options.port is None:
        port = record.port if record else None
        if port is None and PARK.is_file() and any(p != 880 for p in vhost_ports(PARK.read_text("utf-8"))):
            raise ValueError(f"{PARK} uses a non-default port and no valid record exists. Pass --port explicitly")
        options.port = port if port is not None else 880
    if not 1 <= options.port <= 65535:
        raise ValueError("invalid Apache port")
    if options.action == "test":
        return test(options)
    result = install(options, record)
    if options.action == "status":
        parking_requests()
    return result
