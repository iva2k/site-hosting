"""Read-only HTTPS and server checks."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NamedTuple

from . import resource
from .sites import Domain, Inventory

AREAS = ("cert", "names", "headers", "vhost", "deploy")
SHARED = Path("/etc/apache2/site-hosting/static-site.conf")
APACHE = Path("/etc/apache2")


@dataclass
class Result:
    domain: str
    area: str
    code: int
    message: str
    fix: str = ""


def request(name):
    connection = http.client.HTTPSConnection(name, timeout=10, context=ssl.create_default_context())
    try:
        connection.connect()
        cert = connection.sock.getpeercert()
        remaining = (ssl.cert_time_to_seconds(str((cert or {})["notAfter"])) - time.time()) // 86400
        connection.request("GET", "/", headers={"Accept-Encoding": "identity"})
        response = connection.getresponse()
        return int(remaining), response.status, response.headers, response.read()
    finally:
        connection.close()


class Answer(NamedTuple):
    """What a name answers for /. Location counts only for a redirect."""

    status: int
    location: str | None = None
    parked: bool = False

    def __str__(self):
        # A Location comes from outside, so escape it.
        to = f" to {self.location!a}" if self.location is not None else ""
        return f"HTTP {self.status}{to}{' (parked)' if self.parked else ''}"


def answer(status, headers):
    location = headers.get("Location") if 300 <= status < 400 else None
    return Answer(status, location, "X-Site-Hosting-Parking" in headers)


def expected(main: Domain | None, name):
    """The right answer of a name whose primary domain is main, or of a name in no inventory."""
    if main is None or not main.site:
        return Answer(200, parked=True)
    if name == main.canonical:
        return Answer(200)
    return Answer(301, f"https://{main.canonical}/")


def network(domain: Domain, inventory: Inventory, areas):
    names = [name for member in inventory.group(domain) for name in member.names]
    for name in names:
        try:
            days, status, headers, body = request(name)
        except (OSError, http.client.HTTPException) as error:
            mismatch = isinstance(error, (ssl.SSLCertVerificationError, socket.gaierror))
            for area in areas:
                if area in ("cert", "names") or (area == "headers" and name == domain.canonical):
                    yield Result(
                        name, area, 1 if mismatch else 2, str(error), "check DNS and run site-hosting edge diff"
                    )
            continue
        if "cert" in areas:
            yield Result(
                name,
                "cert",
                int(days < 14),
                f"{days} days left",
                "docker compose logs traefik" if days < 14 else "",
            )
        if not {"names", "headers"}.intersection(areas):
            continue
        got = answer(status, headers)
        parked = got.parked
        canonical = name == domain.canonical
        if "names" in areas:
            missing = parked or not domain.site and status not in (200, 301)
            msg = "no site yet" if missing else f"{status} {headers.get('Location', '')}".strip()
            failed = bool(domain.site) and got != expected(domain, name)
            yield Result(
                name, "names", int(failed), msg, f"site-hosting apply-conf {domain.name}" if failed else ""
            )
        if "headers" in areas and canonical:
            if parked or not domain.site:
                yield Result(
                    name,
                    "headers",
                    int(bool(domain.site)),
                    "no site yet",
                    f"site-hosting add {domain.name}" if domain.site else "",
                )
                continue
            problems = []
            for field, value in (
                ("X-Content-Type-Options", "nosniff"),
                ("Referrer-Policy", "strict-origin-when-cross-origin"),
            ):
                if headers.get(field) != value:
                    problems.append(field)
            if not re.search(r"(?i)\bmax-age=[1-9]\d*", headers.get("Strict-Transport-Security", "")):
                problems.append("Strict-Transport-Security")
            if not re.search(r"(?i)\b(no-cache|no-store|max-age=0)\b", headers.get("Cache-Control", "")):
                problems.append("Cache-Control")
            csp = headers.get("Content-Security-Policy", "")
            if not csp:
                problems.append("Content-Security-Policy")
            msg = ", ".join(problems) or "OK"
            if csp and ("default-src 'none'" not in csp or "script-src" in csp or "unsafe-" in csp):
                msg += f" (custom CSP: {csp})"
            yield Result(
                name,
                "headers",
                int(bool(problems)),
                msg,
                f"site-hosting apply-conf {domain.name}" if problems else "",
            )


def privileged(*, interactive=False):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    if not shutil.which("sudo"):
        return None
    # Authorization is per command. Let sudo decide on the actual invocation.
    return ["sudo"] if interactive else ["sudo", "-n"]


class SudoError(PermissionError):
    """sudo could not start the reader."""


class SiteReadError(OSError):
    """The deploy account or its files could not be read."""


def site_owner(directory: Path) -> str:
    if sys.platform == "win32":
        raise SiteReadError("check deployed files on the server with --server")
    try:
        return directory.owner()
    except FileNotFoundError:
        raise
    except (KeyError, OSError) as error:
        raise SiteReadError(f"cannot determine the owner of {directory}: {error}") from error


def deployed(domain: Domain, relative: str, prefix):
    # site-setup.sh --user may have chosen a different account. Look up only
    # the directory here. The owner must follow any symlinks inside the site.
    directory = Path("/var/www") / domain.name
    user = site_owner(directory)
    path = directory / relative
    command = [*prefix, "runuser", "-u", user, "--", "env", "LC_ALL=C", "cat", "--", path]
    try:
        result = subprocess.run(command, capture_output=True)
    except OSError as error:
        # A missing executable is not a missing deployment.
        raise SiteReadError(f"cannot run {command[0]}: {error}") from error
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip() or f"reader exited {result.returncode}"
        # sudo can print a warning before the reader's diagnostic.
        if re.search(r"(?m)^cat: .*: No such file or directory$", message):
            raise FileNotFoundError(message)
        if prefix and message.splitlines()[-1].startswith(("sudo:", "sudo-rs:")):
            raise SudoError(message)
        raise SiteReadError(f"cannot read {path} as {user}: {message}")
    return result.stdout


def conf_current(domain, contents):
    name = domain.name + ".conf"
    installed = APACHE / "sites-available" / name
    enabled = APACHE / "sites-enabled" / name
    return (
        installed.is_file()
        and not installed.is_symlink()
        and enabled.resolve() == installed
        and installed.read_bytes() == contents
    )


def local(domain, area, prefix):
    if not domain.site:
        return Result(domain.name, area, 0, "no site yet")
    if prefix is None:
        return Result(domain.name, area, 2, "skipped (no sudo)", "sudo -v")
    fix = domain.site.get("conf_command") or f"site-hosting apply-conf {domain.name}"
    try:
        if area == "vhost":
            ok = conf_current(domain, deployed(domain, domain.name + ".conf", prefix))
            if (
                not SHARED.is_file()
                or SHARED.is_symlink()
                or SHARED.read_bytes() != resource("apache/static-site.conf").read_bytes()
            ):
                return Result(
                    domain.name, area, 1, "shared conf missing or different", "site-hosting apply-conf --shared"
                )
            return Result(
                domain.name, area, int(not ok), "OK" if ok else "different or disabled", "" if ok else fix
            )
        fix = f"gh workflow run deploy.yml -R {domain.site['repo']} --ref main"
        stamp = json.loads(deployed(domain, "DEPLOY.json", prefix))
        if not isinstance(stamp, dict) or not stamp.get("sha") or not stamp.get("time"):
            raise ValueError("invalid deploy stamp")
        _, status, headers, body = request(domain.canonical)
        ok = status == 200 and body == deployed(domain, "html/index.html", prefix)
        msg = f"{stamp['sha']} {stamp['time']}" + ("" if ok else " home page differs")
        return Result(domain.name, area, int(not ok), msg, "" if ok else fix)
    except SudoError as error:
        return Result(domain.name, area, 2, str(error), "sudo -v")
    except (SiteReadError, PermissionError) as error:
        return Result(domain.name, area, 2, str(error), "check the site's deploy account and file permissions")
    except (FileNotFoundError, ValueError) as error:
        return Result(domain.name, area, 1, str(error), fix)
    except (OSError, http.client.HTTPException) as error:
        return Result(domain.name, area, 2, str(error), fix)


def check(inventory, names, only=None, as_json=False):
    areas = only.split(",") if only else AREAS
    if set(areas) - set(AREAS):
        raise ValueError("choose from " + ",".join(AREAS))
    results = []
    local_areas = [a for a in areas if a in ("vhost", "deploy")]
    prefix = privileged() if local_areas else None
    for domain in inventory.selected(names):
        if len(local_areas) != len(areas):
            results.extend(network(domain, inventory, areas))
        for area in local_areas:
            results.append(local(domain, area, prefix))
    if as_json:
        print(json.dumps([asdict(r) for r in results]))
    else:
        for r in results:
            print(f"{r.domain} {r.area} {['ok', 'diff', 'error'][r.code]} {r.message} {r.fix}".rstrip())
    return max((r.code for r in results), default=0)
