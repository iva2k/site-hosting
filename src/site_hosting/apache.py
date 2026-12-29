"""Manage Apache's loopback port, neutral default vhost and status policy."""

import difflib
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import resource
from .checks import APACHE, answer, expected
from .sites import DEFAULT, load

PARK = APACHE / "sites-available/000-parking.conf"
LINK = APACHE / "sites-enabled/000-parking.conf"
PAGE = Path("/var/www/site-hosting-parking/index.html")
PORTS = APACHE / "ports.conf"
STATUS = APACHE / "mods-available/status.conf"
RECORD = APACHE / "site-hosting.json"
# Only this pre-record release needs migration by content.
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
    texts = [ports, *(path.read_text("utf-8", "replace") for path in enabled if path.is_file())]
    return re.findall(rf"(?im)^\s*Listen\s+((?:\S+:)?{port})(?:\s|$)", "\n".join(texts))


@dataclass
class Record:
    port: int
    hashes: dict[str, str] = field(default_factory=dict)

    def save(self):
        # The Apache config directory belongs to root. Readers must see either complete record.
        with tempfile.NamedTemporaryFile(dir=RECORD.parent, delete=False) as out:
            tmp = Path(out.name)
        try:
            tmp.write_bytes((json.dumps(vars(self), sort_keys=True, indent=2) + "\n").encode())
            tmp.chmod(0o644)
            tmp.replace(RECORD)
        finally:
            tmp.unlink(missing_ok=True)


def read_record():
    try:
        data = json.loads(RECORD.read_bytes())
        if not isinstance(data, dict) or set(data) != {"port", "hashes"}:
            return None
        port, hashes = data["port"], data["hashes"]
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(hashes, dict):
            return None
        if all(isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h) for h in hashes.values()):
            return Record(port, hashes)
    except (FileNotFoundError, ValueError):
        pass
    return None


def vhost_ports(text):
    for addresses in re.findall(r"(?im)^\s*<VirtualHost\s+([^>]+)>", text):
        yield from map(int, re.findall(r":(\d+)(?=\s|$)", addresses))


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def owned(record, path, old):
    if record:
        return record.hashes.get(path.name) == digest(old)
    if path == PAGE:
        return old == OLD_PAGE
    if path == PARK:
        return any(old == OLD_VHOST.format(port=p, root=PAGE.parent) for p in vhost_ports(old))
    return False


def listener(port):
    return f"# Added by site-hosting\nListen 127.0.0.1:{port}\n"


def settings(port, page, record=None):
    ports = PORTS.read_text()
    ports = re.sub(r"(?im)^(\s*Listen\s+(?:\S+:)?80(?:\s+http)?[ \t]*)$", r"# \1", ports)
    if record and port != record.port:
        # Preserve every pre-existing or edited listener, even on the old port.
        ports = re.sub("^" + re.escape(listener(record.port)), "", ports, count=1, flags=re.M)
    # A second Listen on the same port fails, so look in every file that may hold one.
    found = listens(port, ports)
    if not found:
        ports += ("" if ports.endswith("\n\n") else "\n") + listener(port)
    elif f"127.0.0.1:{port}" not in found:
        print(f"Keeping Listen {', '.join(found)}, which other hosts may reach. The edge needs 127.0.0.1:{port}")
    return {
        PORTS: ports,
        STATUS: "# Keep mod_status available without a public handler.\nExtendedStatus On\n",
        PARK: f"""<VirtualHost *:{port}>
    ServerName parking.invalid
    DocumentRoot {PAGE.parent}
    <IfModule alias_module>
        AliasMatch "^/(?!robots[.]txt$).*" "{PAGE}"
    </IfModule>
    <Directory {PAGE.parent}>
        Options None
        AllowOverride None
        Require all granted
    </Directory>
    Header always set X-Site-Hosting-Parking "1"
    Header always set Cache-Control "no-store"
    Header always set X-Robots-Tag "noindex, nofollow"
    CustomLog ${{APACHE_LOG_DIR}}/parking.log "%t %{{Host}}i"
</VirtualHost>
""",
        PAGE: (page or resource("apache/parking.html")).read_bytes().decode(),
        PAGE.with_name("robots.txt"): "User-agent: *\nDisallow: /\n",
    }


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


def replacing(options, *paths):
    page = ["--page", str(options.page)] if options.page and PAGE in paths else []
    args = ["--port", str(options.port), *page, "--reinstall", *(path.name for path in paths)]
    return "sudo site-hosting apache install " + shlex.join(args)


def install(options, record=None):
    desired = settings(options.port, options.page, record)
    proposed = Record(options.port, record.hashes.copy() if record else {})
    selected = options.reinstall or ()
    replace_all = options.reinstall == []  # bare --reinstall
    changed = {}
    skipped = False
    custom_vhost = False
    keep_port = False
    # Decide the vhost before moving its listener or touching its document root.
    for path in (PARK, PORTS, STATUS, PAGE, PAGE.with_name("robots.txt")):
        text = desired[path]
        if custom_vhost and path.parent == PAGE.parent and path.name not in selected:
            if path == PAGE and options.page:
                print(f"Ignoring --page: {PARK} is kept. To write {PAGE} anyway: {replacing(options, PAGE)}")
            continue
        if path == PORTS and keep_port:
            continue
        if path.is_symlink():
            raise ValueError(f"refusing to replace symlink {path}")
        old = path.read_bytes().decode() if path.exists() else None
        managed = old is not None and owned(record, path, old)
        if old == text:
            if path == PAGE and options.page:
                proposed.hashes.pop(path.name, None)
            elif path.name in selected:
                proposed.hashes[path.name] = digest(text)
            continue
        if path == PAGE and old is not None and not managed and not options.page and path.name not in selected:
            continue  # the operator's own parking page
        diff = "".join(
            difflib.unified_diff((old or "").splitlines(True), text.splitlines(True), str(path), "proposed")
        )
        encoding = sys.stdout.encoding or "utf-8"
        print(diff.encode(encoding, "backslashreplace").decode(encoding))
        if (
            old is None
            or replace_all
            or path.name in selected
            or (path == PORTS and (not selected or PARK in changed))
            or (path != PORTS and (managed or (not selected and stock(path))))
        ):
            changed[path] = text
            if path == PAGE and options.page:
                proposed.hashes.pop(path.name, None)
            else:
                proposed.hashes[path.name] = digest(text)
        else:
            print(f"Keeping {path}. To replace it after a review: {replacing(options, path)}")
            skipped = True
            if path == PARK:
                custom_vhost = True
                keep_port = options.port not in set(vhost_ports(old))
                if keep_port and record:
                    proposed.port = record.port
    link = LINK.resolve() != PARK
    if link and (LINK.exists() or LINK.is_symlink()):
        raise ValueError("unexpected parking link: " + str(LINK))
    if link:
        print("Enable", PARK)
    save_record = proposed != record and (record is not None or not keep_port)
    if options.action == "status":
        if custom_vhost:
            check_parking(options.port)
        return 1 if link or changed or (save_record and not skipped) else KEPT * skipped
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise ValueError("run sudo site-hosting apache install")
    backups: dict[Path, Path | None] = {}
    default = APACHE / "sites-enabled/000-default.conf"
    disabled = None
    restarted = False
    # A kept ports.conf may still listen on 80 only, so its default vhost stays too.
    converted = PORTS in changed or PORTS.read_text("utf-8") == desired[PORTS]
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
        for path, text in changed.items():
            path.parent.mkdir(exist_ok=True)
            backup = None
            if path.exists():
                backup = path.with_name(path.name + ".bak-" + str(time.time_ns()))
                shutil.copy2(path, backup)
            backups[path] = backup
            path.write_bytes(text.encode())
            path.chmod(0o644)
        if link:
            LINK.symlink_to(PARK)
        reload = link or changed or options.restart or disabled
        if reload or save_record:
            subprocess.run(apache2ctl("configtest"), check=True)
        if reload:
            restarted = True
            subprocess.run(
                ["systemctl", "restart" if options.restart or PORTS in changed else "reload", "apache2"],
                check=True,
            )
        if save_record:
            proposed.save()
    except BaseException:
        if disabled and not default.exists():
            default.symlink_to(disabled)
        if link and LINK.is_symlink():
            LINK.unlink()
        for path, backup in backups.items():
            if backup:
                shutil.copy2(backup, path)
            else:
                path.unlink(missing_ok=True)
        if restarted:  # a failed restart leaves Apache stopped
            subprocess.run(["systemctl", "restart", "apache2"])
        raise
    return KEPT * skipped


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


def names(options):
    """Every name of the inventory with its primary domain, after a name that nobody has."""
    try:
        inventory = load(options.config)
    except FileNotFoundError:
        if options.config != DEFAULT:
            raise
        raise ValueError(
            f"apache test needs the site inventory: pass --config FILE, or - for stdin, or save it as {DEFAULT}. "
            "sites.EXAMPLE.yaml shows the format"
        ) from None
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


def test(options):
    hosts = names(options)  # first: it may come from stdin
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
    for port in set(re.findall(r"(?:\*:|port )(\d+)\b", output)):
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=2):
                pass
        except OSError:
            print("no listener on " + port)
            failed = True
    return int(failed)


def manage(options):
    record = read_record()
    if options.port is None:
        if not record and PARK.is_file() and any(p != 880 for p in vhost_ports(PARK.read_text("utf-8"))):
            raise ValueError(f"{PARK} uses a non-default port and no valid record exists. Pass --port explicitly")
        options.port = record.port if record else 880
    if not 1 <= options.port <= 65535:
        raise ValueError("invalid Apache port")
    return test(options) if options.action == "test" else install(options, record)
