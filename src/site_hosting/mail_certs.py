"""The hub's certificates: one per mail domain and one for the hub's own name, from certbot in a container of its own.

They stay in the hub's folder: another server's edge never holds a mail certificate's key."""

import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .files import digest, write_whole

IMAGE = "certbot/certbot:v5.12.1"
LIVE = "/etc/letsencrypt/live"  # in the hub's container
POSTFIX, DOVECOT = "postfix-sni.cf", "dovecot-sni.cf"
HEADER = '# Written by "site-hosting mail certs": which certificate the hub shows for a name. Any other name gets its own.\n'


@dataclass
class Certificate:
    names: set[str]
    left: float  # days
    lifetime: float
    digest: str
    server: str

    @property
    def due(self) -> bool:
        return self.left < self.lifetime / 3


def late(left: float, lifetime: float) -> bool:
    """Under 21 days for a certificate of 90 days, and the same share of a shorter one."""
    return left < lifetime * 7 / 30


def moment(text: str) -> datetime:
    return datetime.strptime(text.strip(), "%b %d %H:%M:%S %Y GMT").replace(tzinfo=timezone.utc)


def read(folder: Path, name: str) -> Certificate | None:
    """The certificate that certbot keeps under this name."""
    file = folder / "live" / name / "fullchain.pem"
    if not file.exists():
        return None
    command = ["openssl", "x509", "-in", str(file), "-noout", "-startdate", "-enddate", "-ext", "subjectAltName"]
    done = subprocess.run(
        command, capture_output=True, encoding="utf-8", env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}
    )
    dates = dict(re.findall(r"(?m)^(notBefore|notAfter)=(.*)$", done.stdout))
    if done.returncode or len(dates) != 2:
        raise ValueError(f"{file} isn't a certificate")
    start, end = moment(dates["notBefore"]), moment(dates["notAfter"])
    settings = folder / "renewal" / f"{name}.conf"
    server = re.search(r"(?m)^server = (\S+)$", settings.read_text("utf-8")) if settings.exists() else None
    return Certificate(
        set(re.findall(r"DNS:([^\s,]+)", done.stdout)),
        (end - datetime.now(timezone.utc)).total_seconds() / 86400,
        (end - start).total_seconds() / 86400,
        digest(file.read_text("utf-8")),
        server[1] if server else "",
    )


def existing(folder: Path) -> list[str]:
    live = folder / "live"
    return sorted(path.name for path in live.iterdir() if path.is_dir()) if live.is_dir() else []


def certbot(folder: Path, *args: str) -> str:
    """Run certbot. Returns why it failed, or nothing."""
    command = ["docker", "run", "--rm", "--network", "host", "-v", f"{folder}:/etc/letsencrypt", IMAGE, *args]
    command += ["--non-interactive", "--logs-dir", "/etc/letsencrypt/logs", "--work-dir", "/etc/letsencrypt/work"]
    done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
    if not done.returncode:
        return ""
    lines = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    details = [line for line in lines if re.match(r"(Domain|Detail):", line)]
    reason = "; ".join(details) or next(
        (line for line in reversed(lines) if "log" not in line.lower()), "no message"
    )
    return f"{reason[:900]} (log: {folder}/logs/letsencrypt.log)"


def obtain(folder: Path, acme: dict, name: str, names: list[str], renew: bool) -> str:
    """Get or renew one certificate when it needs that. A failure leaves the old one in place. Returns the reason."""
    # The timer can still have an older install's port, without going through inventory validation.
    if not 0 < acme["port"] < 1024:
        return "set mail.acme.port to a port from 1 to 1023, update the edge and run mail install"
    old = read(folder, name)
    same_server = not old or old.server == acme["server"]
    if old and old.names == set(names) and same_server and not renew and not old.due:
        return ""
    command = ["certonly", "--standalone", "--http-01-port", str(acme["port"]), "--server", acme["server"]]
    command += [
        "--agree-tos",
        "--no-eff-email",
        "-m",
        acme["email"],
        "--cert-name",
        name,
        "--renew-with-new-domains",
    ]
    # certbot asks the server when to renew, and renews without that in the last third.
    command.append("--keep-until-expiring" if same_server else "--force-renewal")
    for each in names:
        command += ["-d", each]
    return certbot(folder, *command)


def obtain_all(folder: Path, acme: dict, wanted: dict[str, list[str]], renew: bool) -> tuple[bool, dict[str, str]]:
    """Each on its own, so that one failure doesn't keep back the others. Returns whether any changed, and failures."""
    changed, failed = False, {}
    for name, names in wanted.items():
        before = read(folder, name)
        reason = obtain(folder, acme, name, names, renew)
        after = read(folder, name)
        if reason:
            failed[name] = reason
            print(f"FAILED certificate {name} ({', '.join(names)}): {reason}")
        elif after and (not before or before.digest != after.digest):
            changed = True
            print(f"New certificate {name} ({', '.join(names)}), {after.left:.0f} days")
    return changed, failed


def lists(folder: Path, wanted: dict[str, list[str]]) -> dict[str, str]:
    """Postfix's and Dovecot's lists of names, only with certificates that exist and names that are in them."""
    postfix, dovecot = [HEADER], [HEADER]
    for name, names in wanted.items():
        found = read(folder, name)
        for each in names:
            if found and each in found.names:
                key, chain = f"{LIVE}/{name}/privkey.pem", f"{LIVE}/{name}/fullchain.pem"
                postfix.append(f"{each} {key} {chain}\n")
                dovecot.append(
                    f"local_name {each} {{\n  ssl_server_cert_file = {chain}\n  ssl_server_key_file = {key}\n}}\n"
                )
    return {POSTFIX: "".join(postfix), DOVECOT: "".join(dovecot)}


def write_lists(config: Path, folder: Path, wanted: dict[str, list[str]]) -> bool:
    """Whether a list changed."""
    changed = False
    for name, text in lists(folder, wanted).items():
        path = config / name
        if not path.exists() or path.read_bytes().decode() != text:
            write_whole(path, text.encode())
            changed = True
    return changed


def delete_others(folder: Path, wanted: dict[str, list[str]]) -> None:
    """The certificates of domains that left the inventory."""
    for name in existing(folder):
        if name not in wanted:
            reason = certbot(folder, "delete", "--cert-name", name)
            print(
                f"FAILED to delete the certificate {name}: {reason}"
                if reason
                else f"Deleted the certificate {name}"
            )


# ---- what the hub shows -------------------------------------------------------

# Runs in the container. Per name and port: whether the certificate has the name, its fingerprint and dates.
PROBE = r"""
print_facts() {
  openssl x509 -noout -fingerprint -sha256 -startdate -enddate | sed 's/^[^=]*=//' | paste -sd'|'
}
for f in /etc/letsencrypt/live/*/fullchain.pem; do
  [ -f "$f" ] && echo "file|$(basename "$(dirname "$f")")||$(print_facts < "$f")"
done
for name; do
  for port in 993 465; do
    c=$(echo | timeout 10 openssl s_client -connect 127.0.0.1:$port -servername "$name" 2>/dev/null | openssl x509 2>/dev/null)
    if [ -z "$c" ]; then echo "none|$name|$port"; continue; fi
    has=no; echo "$c" | openssl x509 -noout -checkhost "$name" | grep -q 'does match' && has=yes
    echo "$has|$name|$port|$(echo "$c" | print_facts)"
  done
done
echo end"""


@dataclass
class Shown:
    """What an app gets for one name."""

    problems: list[str]
    left: float = 0
    stale: bool = False  # a different certificate is available on disk


def read_shown(text: str, wanted: dict[str, list[str]], own: bool) -> dict[str, Shown]:
    """Judge PROBE's answer. ``own``: the certificates are certbot's, so the hub must show the files that it has."""
    rows = [line.split("|") for line in text.splitlines()]
    if not rows or rows[-1] != ["end"]:
        raise ValueError("the hub didn't say which certificates it shows")
    files = {row[1]: row[3] for row in rows if row[0] == "file"}
    found: dict[str, Shown] = {}
    for name, names in wanted.items():
        for each in names:
            shown = found.setdefault(each, Shown([], 1e9))
            for row in rows:
                if row[0] not in ("yes", "no", "none") or row[1] != each:
                    continue
                if row[0] == "none":
                    shown.problems.append(f"port {row[2]} shows no certificate")
                    continue
                fingerprint, start, end = row[3:6]
                left = (moment(end) - datetime.now(timezone.utc)).total_seconds() / 86400
                shown.left = min(shown.left, left)
                if own and name in files and files[name] != fingerprint:
                    shown.stale = True
                if row[0] == "no":
                    shown.problems.append(f"port {row[2]} shows a certificate without this name")
                elif own and files.get(name) != fingerprint:
                    shown.problems.append(
                        f"port {row[2]} shows another certificate than the one in the hub's folder"
                    )
                if late(left, (moment(end) - moment(start)).total_seconds() / 86400):
                    state = f"has {left:.0f} days left" if left > 0 else "has EXPIRED"
                    shown.problems.append(f"port {row[2]}'s certificate {state}")
            if shown.left == 1e9 and not shown.problems:
                shown.problems.append("not checked")
    return found
