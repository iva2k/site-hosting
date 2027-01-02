"""What a server with the web part needs: Apache, its modules and its port behind the edge."""

import shlex
from collections.abc import Sequence

from .server import Step
from .sites import Inventory

# Without a listen address: the port installed before, else 880.
INSTALLED_LISTEN = r"""
LISTEN=127.0.0.1:$(sed -nE 's/^ *"port": ([0-9]+),?$/\1/p' /etc/apache2/site-hosting.json 2>/dev/null)
if [ "$LISTEN" = 127.0.0.1: ]; then LISTEN=127.0.0.1:880; fi
"""

# Only where there is something to end: an older checkout, before its update, doesn't know --address.
RECORDED_ACCESS = r"""
ACCESS=()
if grep -Eq '^ *"address": "' /etc/apache2/site-hosting.json 2>/dev/null; then ACCESS=(--address 127.0.0.1); fi
"""

SCRIPT = r"""
MODULES="headers rewrite remoteip deflate expires"
PORTS=/etc/apache2/ports.conf
# A Listen on port 80 (with or without a protocol), which the edge (Traefik) takes.
LISTEN80='^[[:space:]]*Listen[[:space:]]+([^[:space:]]*:)?80([[:space:]]+[[:alnum:]]+)?[[:space:]]*$'
web_restart=0

modules_off() {
  local m out=""
  for m in $MODULES; do
    [ -e "/etc/apache2/mods-enabled/$m.load" ] || out="$out $m"
  done
  echo "${out# }"
}

# The address of every Listen on $LISTEN's port in the files Apache reads.
listens_on_port() {
  cat -- "$PORTS" /etc/apache2/conf-enabled/*.conf /etc/apache2/sites-enabled/* 2>/dev/null |
    sed -nE 's/^[[:space:]]*Listen[[:space:]]+([^[:space:]]+).*/\1/p' | grep -E "(^|:)${LISTEN##*:}\$"
}

web_inspect() {
  local off onport files
  if [ ! -e "$DIR" ]; then echo "plan: install Apache's shared static-site.conf (keep local edits)"; fi
  if [ "${ACCESS[*]}" = "--address 127.0.0.1" ]; then echo "plan: answer only an edge on this server, not at the recorded address"; fi
  if [ ! -f "$PORTS" ]; then
    echo "plan: once apache2 is in: enable modules $MODULES, and Listen $LISTEN in ports.conf instead of Listen 80"
    [ ${#ACCESS[@]} = 0 ] || echo "plan: let the edge in: site-hosting apache install ${ACCESS[*]}"
  else
    off=$(modules_off)
    if [ -n "$off" ]; then echo "plan: enable Apache modules: $off"; else echo "ok: Apache modules: $MODULES"; fi
    onport=$(listens_on_port | tr '\n' ' ')
    if [ -z "$onport" ]; then
      echo "plan: ports.conf: add Listen $LISTEN, where the edge sends requests"
    elif ! listens_on_port | grep -qxF "$LISTEN"; then
      echo "warn: Apache listens on ${onport% }, which other hosts may reach; the edge needs only $LISTEN"
    else
      echo "ok: Apache listens on $LISTEN"
    fi
    if grep -qsE "$LISTEN80" "$PORTS"; then
      echo "plan: ports.conf: comment out Listen 80, so the edge (Traefik) can take :80; vhosts on *:80 stop answering"
    fi
    files=$(grep -lsE "$LISTEN80" /etc/apache2/conf-enabled/*.conf /etc/apache2/sites-enabled/* | tr '\n' ' ')
    [ -z "$files" ] || echo "warn: Listen 80 in ${files% }, which the edge needs: remove it by hand"
    [ ! -e /etc/apache2/mods-enabled/ssl.load ] ||
      echo "warn: mod_ssl is enabled, so Apache may hold :443, which the edge needs: sudo a2dismod ssl, if no site uses it"
  fi
}

web_review() {
  local file=/etc/apache2/site-hosting/static-site.conf old rc source
  # Only read data from the new commit until the operator has approved it.
  if [ -n "${TARGET:-}" ]; then
    g cat-file -e "$TARGET:apache/static-site.conf" 2>/dev/null || return 0
    source=(g show "$TARGET:apache/static-site.conf")
  else
    [ -f "$DIR/apache/static-site.conf" ] || return 0
    source=(cat "$DIR/apache/static-site.conf")
  fi
  if [ -L "$file" ]; then echo "Refusing a symlink at $file"; return 1; fi
  old=$file
  if [ ! -e "$old" ]; then old=/dev/null; fi
  "${source[@]}" |
    diff -u --label "$file" --label "proposed (local edits are kept)" "$old" -
  rc=("${PIPESTATUS[@]}")
  [[ ${rc[0]} == 0 && ${rc[1]} -le 1 ]]
}

web_installed() {
  local rc=0
  # Only Apache's plan knows if a kept vhost prevents the port change.
  "$DIR/bin/site-hosting" apache status --port "${LISTEN##*:}" "${ACCESS[@]}" |
    sed -nE 's/^Keeping (Listen 127[.]0[.]0[.]1:[0-9]+[.].*--remove-listen [0-9]+)$/warn: keeping \1/p'
  rc=${PIPESTATUS[0]}
  if [ -z "${TARGET:-}" ] && [ "$rc" != 0 ]; then
    web_review | sed 's/^/detail: /'
    if [ "${PIPESTATUS[0]}" != 0 ]; then echo "error: cannot compare the shared Apache settings"; fi
  fi
  case $rc in
    0) ;;
    3) echo "warn: changed Apache settings stay as they are: review them with $DIR/bin/site-hosting apache status --port ${LISTEN##*:}${ACCESS[*]:+ ${ACCESS[*]}}" ;;
    *) echo "plan: install missing Apache settings" ;;
  esac
}

web_prepare() {
  local m
  if [ ! -f "$PORTS" ]; then
    echo "error: $PORTS is missing: is apache2 installed?"
    return 1
  fi
  for m in $(modules_off); do
    a2enmod -q "$m" >/dev/null || { echo "error: a2enmod $m failed"; return 1; }
    echo "  enabled Apache module $m"
    web_restart=1
  done
}

web_install() {
  local extra=() rc=0
  if [ "$web_restart" = 1 ]; then extra+=(--restart); fi
  "$DIR/bin/site-hosting" apache install --port "${LISTEN##*:}" "${ACCESS[@]}" "${extra[@]}" || rc=$?
  case $rc in
    0) ;;
    3) echo "warn: changed Apache settings were kept. Review individual files with $DIR/bin/site-hosting apache status --port ${LISTEN##*:}${ACCESS[*]:+ ${ACCESS[*]}}" ;;
    *) echo "error: installing the Apache settings failed"; return 1 ;;
  esac
  [ -x /usr/bin/rrsync ] ||
    echo "warn: /usr/bin/rrsync is missing, so every deploy key's gate refuses uploads: rsync 3.2.4 or newer ships it"
}
"""


def web_step(listen: str | None = None, address: str | None = None, edges: Sequence[str] = ()) -> Step:
    """Apache's setup. ``listen`` (127.0.0.1:<port>) is where the edge sends the sites' requests.

    With an edge on another server it sends them to ``address``, and only ``edges`` may. 127.0.0.1 ends that on a server
    where an install before allowed it; without an address, that install's stays."""
    start = f"LISTEN={shlex.quote(listen)}" if listen else INSTALLED_LISTEN
    if address == "127.0.0.1":
        start += RECORDED_ACCESS
    else:
        access = shlex.join(["--address", address, "--edge", *edges]) if address else ""
        start += f"\nACCESS=({access})\n"
    return Step("web", "Apache's port and shared settings", "apache2 git rsync", start + SCRIPT)


def needs(inventory: Inventory) -> tuple[dict[str, list], list]:
    """The open ports of each server, and the DNS records. GitHub deploys the sites over SSH."""
    used = {domain.web_server for domain in inventory.domains.values() if domain.site}
    ports: dict[str, list] = {}
    for name in inventory.servers:
        if name in used:
            ports[name] = [{"port": 22, "protocol": "tcp", "from": "any", "part": "web"}]
        listen = inventory.listen(name)
        if listen:
            ports.setdefault(name, []).append(
                {"port": listen[1], "protocol": "tcp", "from": "edge", "part": "web"}
            )
    return ports, []
