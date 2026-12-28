"""Manage Apache's loopback port, neutral default vhost and status policy."""

import difflib
import hashlib
import http.client
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from . import resource
from .checks import APACHE
from .sites import DEFAULT, load

PARK = APACHE / "sites-available/000-parking.conf"
LINK = APACHE / "sites-enabled/000-parking.conf"
PAGE = Path("/var/www/site-hosting-parking/index.html")
PORTS = APACHE / "ports.conf"
STATUS = APACHE / "mods-available/status.conf"
# The page and vhost that 1.0.0 installed. If nobody edited them, say how to replace them.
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


def stock(path):
    """Whether a file is still the one its Debian package installed."""
    if not shutil.which("dpkg-query"):
        return False
    listed = subprocess.run(
        ["dpkg-query", "-W", "-f=${Conffiles}\n", "apache2"], capture_output=True, text=True
    ).stdout
    return f"{path} {hashlib.md5(path.read_bytes()).hexdigest()}" in (line.strip() for line in listed.splitlines())


def settings(port, page):
    ports = PORTS.read_text()
    ports = re.sub(r"(?im)^(\s*Listen\s+(?:\S+:)?80(?:\s+http)?[ \t]*)$", r"# \1", ports)
    # A second Listen on the same port fails, so look in every file that may hold one.
    enabled = [*APACHE.glob("conf-enabled/*.conf"), *APACHE.glob("sites-enabled/*")]
    texts = [ports, *(path.read_text("utf-8", "replace") for path in enabled if path.is_file())]
    found = re.findall(rf"(?im)^\s*Listen\s+((?:\S+:)?{port})(?:\s|$)", "\n".join(texts))
    if not found:
        ports += f"\nListen 127.0.0.1:{port}\n"
    elif f"127.0.0.1:{port}" not in found:
        print(f"Keeping Listen {', '.join(found)}, which other hosts may reach. The edge needs 127.0.0.1:{port}")
    return {
        PORTS: ports,
        STATUS: "# Keep mod_status available without a public handler.\nExtendedStatus On\n",
        PARK: f"""<VirtualHost *:{port}>
    ServerName parking.invalid
    DocumentRoot {PAGE.parent}
    AliasMatch "^/(?!robots[.]txt$).*" "{PAGE}"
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
        PAGE: (page or resource("apache/parking.html")).read_text("utf-8"),
        PAGE.with_name("robots.txt"): "User-agent: *\nDisallow: /\n",
    }


def check_parking_header(port):
    try:
        status, headers, _ = probe(port, "unassigned.invalid", "/")
    except (OSError, http.client.HTTPException) as error:
        print(f"Warning: cannot check the parking response on port {port}: {error}")
        return
    if "X-Site-Hosting-Parking" not in headers:
        print(f"Warning: HTTP {status} without X-Site-Hosting-Parking on port {port}. Check the first vhost.")


def hint_old_page():
    if PAGE.is_file() and PAGE.read_bytes() == OLD_PAGE.encode():
        print(f"{PAGE} is the page of release 1.0.0. Use --reinstall {PARK.name} {PAGE.name} for the new one.")


def install(options):
    desired = settings(options.port, options.page)
    selected = options.reinstall or ()
    replace_all = options.reinstall == []  # bare --reinstall
    changed = {}
    skipped = False
    custom_vhost = False
    for path, text in desired.items():
        # Decide the vhost first. A retained vhost owns its entire document root, except for files named.
        if custom_vhost and path.parent == PAGE.parent and path.name not in selected:
            if path == PAGE and options.page:
                print(f"Ignoring --page: {PARK} is kept. Use --reinstall {PAGE.name} to write {PAGE} anyway.")
            elif path == PAGE and PARK.read_text("utf-8") == OLD_VHOST.format(port=options.port, root=PAGE.parent):
                hint_old_page()  # not for an operator's own vhost, which the hint would replace
            continue
        if path.is_symlink():
            raise ValueError(f"refusing to replace symlink {path}")
        old = path.read_text("utf-8") if path.exists() else None
        if old == text:
            continue
        if path == PAGE and old is not None and not options.page and path.name not in selected:
            hint_old_page()
            continue  # the operator's own parking page
        print(
            "".join(
                difflib.unified_diff((old or "").splitlines(True), text.splitlines(True), str(path), "proposed")
            )
        )
        if (
            old is None
            or replace_all
            or path.name in selected
            or (not selected and (path == PORTS or stock(path)))
        ):
            changed[path] = text
        else:
            print(f"Keeping {path}. Review and use --reinstall {path.name} to replace.")
            skipped = True
            if path == PARK:
                custom_vhost = True
    link = LINK.resolve() != PARK
    if link and (LINK.exists() or LINK.is_symlink()):
        raise ValueError("unexpected parking link: " + str(LINK))
    if link:
        print("Enable", PARK)
    if options.action == "status":
        if custom_vhost:
            check_parking_header(options.port)
        return 1 if link or changed else KEPT * skipped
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
        if link or changed or options.restart or disabled:
            subprocess.run(["apache2ctl", "configtest"], check=True)
            restarted = True
            subprocess.run(
                ["systemctl", "restart" if options.restart or PORTS in changed else "reload", "apache2"],
                check=True,
            )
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


def vhosts(output, port):
    """Read the concrete names that 127.0.0.1 reaches on this port. Apache lists the default vhost first."""
    blocks: dict[tuple[str, str], dict[str, str | None]] = {}
    hosts: dict[str, str | None] | None = None
    parking = False
    for line in output.splitlines():
        header = re.match(r"\s*(\S+):(\d+|\*)\s+(\S+)", line)
        named = re.match(r"\s*port (?:\d+|\*) namevhost (\S+)", line)
        alias = re.match(r"\s*alias (\S+)", line)
        if header:
            hosts = blocks.setdefault((header[1], header[2]), {}) if header[2] in (str(port), "*") else None
            if header[3] == "is":  # *:880 is a NameVirtualHost
                continue
        match = header or named or alias
        if hosts is None or not match:
            continue
        if not alias:
            parking = not hosts
        name = match[3] if header else match[1]
        hosts[name.lower()] = None if parking else ""  # no canonical name known
    # Apache prefers the exact address to *, then the exact port to *, and uses only the first match.
    order = (("127.0.0.1", str(port)), ("127.0.0.1", "*"), ("*", str(port)), ("*", "*"))
    found = [blocks[key] for key in order if blocks.get(key)]
    if found:
        # Names in the other blocks get the wrong vhost here: test them, to show it.
        hidden = {name: "" for block in found[1:] for name in block if name not in found[0]}
        return {**found[0], **hidden}
    raise ValueError(f"apache2ctl -S listed no vhosts for 127.0.0.1:{port}")


def test_hosts(options, output):
    try:
        inventory = load(options.config or DEFAULT)
    except FileNotFoundError:
        if options.config is not None:
            raise
        hosts = vhosts(output, options.port)
    else:
        hosts = {}
        for domain in inventory.domains.values():
            main = inventory.primary(domain.name)
            for name in domain.names:
                hosts[name] = main.canonical if main.site else None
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


def redirect_name(name, location):
    """Name the site whose https://<name>/ a redirect leads to, if any. The edge sends http://<name>/ there too."""
    target = urlsplit(urljoin(f"https://{name}/", location))
    port = target.port  # raises ValueError if invalid, as urljoin does for a bad host
    if (target.scheme, port) not in (("https", None), ("https", 443), ("http", None), ("http", 80)):
        return None
    if target.path not in ("", "/") or target.query or target.fragment:
        return None
    return target.hostname


def loops(name, targets):
    """Tell whether the redirects between names lead from this one back to it."""
    seen = set()
    step = targets.get(name)
    while step and step != name and step not in seen:
        seen.add(step)
        step = targets.get(step)
    return step == name


def test(options):
    subprocess.run(["apache2ctl", "configtest"], check=True)
    output = subprocess.check_output(["apache2ctl", "-S"], text=True, stderr=subprocess.STDOUT)
    failed = False
    hosts = test_hosts(options, output)
    found: dict[str, list[str]] = {name: [] for name in hosts}
    answers = {}
    targets = {}
    # Ask every name first: a redirect loop can run through several.
    for name in hosts:
        try:
            status, headers, _ = probe(options.port, name, "/")
        except (OSError, http.client.HTTPException) as error:
            found[name].append(f"/ {error}")
            continue
        location = headers.get("Location")
        if 300 <= status < 400 and location:
            try:
                targets[name] = redirect_name(name, location)
            except ValueError:
                found[name].append(f"/ HTTP {status} with an invalid Location {location!a}")
                continue
        answers[name] = status, "X-Site-Hosting-Parking" in headers, location
    for name, canonical in hosts.items():
        problems = found[name]
        if name in answers:
            status, parked, location = answers[name]
            if canonical is None:
                ok = parked and status == 200
            elif not canonical:
                # Without an inventory, a redirect or a protected site is legitimate.
                ok = not parked and (200 <= status < 400 or status in (401, 403))
            elif name == canonical:
                ok = not parked and status == 200
            else:
                ok = not parked and status == 301 and location == f"https://{canonical}/"
            if loops(name, targets):
                where = "to itself" if targets[name] == name else f"in a loop through {targets[name]}"
                problems.append(f"/ HTTP {status} redirects {where}")
            elif not ok:
                problems.append(f"/ HTTP {status}" + (" (parked)" if parked else ""))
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
    for port in set(re.findall(r"(?:\*:|port )(\d+)\b", output)):
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=2):
                pass
        except OSError:
            print("no listener on " + port)
            failed = True
    return int(failed)


def manage(options):
    if not 1 <= options.port <= 65535:
        raise ValueError("invalid Apache port")
    return test(options) if options.action == "test" else install(options)
