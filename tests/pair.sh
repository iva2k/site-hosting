#!/usr/bin/env bash
# An edge and a web server apart, and the client as a third machine. run.py calls each phase on its server.
set -euo pipefail
trap 'echo "Pair check failed at line $LINENO of $1" >&2' ERR
site=apart.test
inventory=/pair/sites.yaml

address() { getent ahostsv4 "$1" | awk 'NR == 1 { print $1 }'; }
get() { curl -sS -o /dev/null -w '%{http_code}' "$@"; }

case $1 in
web-setup)
  cat > "$inventory" <<END
servers:
  router: {host: router, parts: [edge], address: $(address router)}
  web1: {host: web1, parts: [web], address: $(address web1), port: 888}
domains:
  - name: $site
    site: {name: Apart, repo: test/apart}
  - {name: parked.test, www: false}
END
  ssh-keygen -A
  scripts/site-setup.sh "$site" --ssh-host web1 > /run/setup
  sed -n '/^-----BEGIN OPENSSH PRIVATE KEY-----$/,/^-----END OPENSSH PRIVATE KEY-----$/p' /run/setup > /pair/key
  chmod 600 /pair/key
  grep '^web1 ssh-' /run/setup > /pair/known_hosts
  /usr/sbin/sshd
  apache2ctl start
  # The systemctl of the tests reloads gracefully, which opens the new listener too.
  bin/site-hosting apache install --config "$inventory"
  bin/site-hosting apache status
  cmp apache/static-site.conf /etc/apache2/site-hosting/static-site.conf
  ;;
edge)
  python3 edge/deploy.py --sites "$inventory" --config tests/edge.yaml --render-only /edge
  grep -F "url: \"http://$(address web1):888\"" /edge/dynamic/routes.yml
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc -days 45 -subj "/CN=$site" \
    -addext "subjectAltName=DNS:$site,DNS:www.$site,DNS:parked.test" -keyout /edge/test.key -out /edge/test.crt
  cp /edge/test.crt /pair/ca.pem
  printf 'tls:\n  certificates:\n    - {certFile: /edge/test.crt, keyFile: /edge/test.key}\n' > /edge/dynamic/test.yml
  ;;
deploy)
  export GIT_AUTHOR_NAME=Test GIT_AUTHOR_EMAIL=test@example.test GIT_COMMITTER_NAME=Test GIT_COMMITTER_EMAIL=test@example.test
  # As site-hosting add makes it, with the port of the inventory.
  PYTHONPATH=src python3 - "$inventory" "$site" <<'END'
import sys
from pathlib import Path
from site_hosting import operations
from site_hosting.sites import load
operations.confirm = lambda question: None
inventory = load(sys.argv[1]).narrow("web")
operations.starter(inventory, inventory.domains[sys.argv[2]], Path("/apart"), None)
END
  cd /apart
  [[ $(grep -c '^<VirtualHost \*:888>$' "$site.conf") == 2 ]]
  # GitHub reaches the web server by SSH, though the edge answers for the domain.
  export SSH_HOST=web1 SSH_USER=deploy-apart-test DEPLOY_PATH=/var/www/$site SOURCE_DIR=. VHOST_CONF=$site.conf
  export GITHUB_OUTPUT=/tmp/pair-outputs GITHUB_STEP_SUMMARY=/tmp/pair-summary EXTRA_EXCLUDE='' STAMP_FILE=DEPLOY.json
  export GITHUB_SERVER_URL=https://example.test GITHUB_REPOSITORY=test/apart GITHUB_RUN_ID=1 GITHUB_REF_NAME=main
  GITHUB_SHA=$(git rev-parse HEAD) SSH_KEY=$(cat /pair/key) SSH_KNOWN_HOSTS=$(cat /pair/known_hosts)
  export GITHUB_SHA SSH_KEY SSH_KNOWN_HOSTS
  bash /repo/.github/actions/deploy/configure.sh
  bash /repo/.github/actions/deploy/deploy.sh
  ;;
web-check)
  scripts/site-apply-conf.sh "$site" --yes
  sleep 1
  bin/site-hosting apache test --config "$inventory"
  # From here the names lead to the edge, so its certificate and routes are checked too.
  # Keep the report in the job log even when check fails and teardown removes the container.
  SSL_CERT_FILE=/pair/ca.pem bin/site-hosting check "$site" --config "$inventory" --json | tee /tmp/check
  jq -e 'length == 7 and all(.[]; .code == 0)' /tmp/check
  ;;
third)
  # The visitor's own address, as the edge passes it on. A forged one is dropped there.
  [[ $(get --cacert /pair/ca.pem -H 'X-Forwarded-For: 203.0.113.9' "https://www.$site/?visitor") == 200 ]]
  [[ $(get --cacert /pair/ca.pem https://parked.test/) == 200 ]]
  # Past the edge: every name is refused, and a forged address isn't believed.
  for name in "www.$site" parked.test unknown.test; do
    [[ $(get -H "Host: $name" -H 'X-Forwarded-For: 203.0.113.9' "http://web1:888/?direct") == 403 ]]
  done
  echo "Apache refused the third machine"
  ;;
web-log)
  third=$(address client)
  log=/var/log/apache2/${site}_access.log
  grep -E "^$third .*visitor.* 200 " "$log"
  grep -E "^$third .*direct.* 403 " "$log"
  if grep -F 203.0.113.9 "$log"; then exit 1; fi
  # The edge moves onto this server: what server install and edge deploy run then.
  step() {
    PYTHONPATH=src python3 -c 'from site_hosting.web_server import web_step; print(web_step(address="127.0.0.1").script)'
    printf 'set -u; DIR=%s\n%s\n' "$PWD" "$1"
  }
  step 'web_inspect; web_installed' | bash > /tmp/preview
  cat /tmp/preview
  grep -Fx 'plan: answer only an edge on this server, not at the recorded address' /tmp/preview
  grep -F '"address"' /etc/apache2/site-hosting.json
  step 'web_prepare; web_install' | bash
  if step 'web_inspect; web_installed' | bash | grep '^plan'; then exit 1; fi
  sleep 1
  if curl -s -o /dev/null "http://$(address web1):888/"; then exit 1; fi
  [[ $(get -H "Host: www.$site" http://127.0.0.1:888/) == 200 ]]
  ;;
esac
