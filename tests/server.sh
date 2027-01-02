#!/usr/bin/env bash
set -euo pipefail

ssh-keygen -A
scripts/site-setup.sh example.test --ssh-host server > /run/setup
sed -n '/^-----BEGIN OPENSSH PRIVATE KEY-----$/,/^-----END OPENSSH PRIVATE KEY-----$/p' /run/setup > /credentials/key
grep '^server ssh-' /run/setup > /credentials/known_hosts
chmod 600 /credentials/key
rm /run/setup

python3 edge/deploy.py server --config tests/edge.yaml --render-only /edge
# Keep the rendered routes intact. No ACME resolver runs in this stack.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc -days 1 \
  -addext 'keyUsage=critical,keyCertSign,cRLSign' \
  -subj '/CN=Test CA' -keyout /run/ca.key -out /credentials/ca.pem
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
  -subj '/CN=example.test' -keyout /edge/test.key -out /run/test.csr
openssl x509 -req -days 45 -in /run/test.csr -CA /credentials/ca.pem -CAkey /run/ca.key \
  -extfile <(echo 'subjectAltName=DNS:example.test,DNS:www.example.test') -out /edge/test.crt
cat > /edge/dynamic/test.yml <<EOF
tls:
  certificates:
    - certFile: /edge/test.crt
      keyFile: /edge/test.key
EOF

apache2ctl start
# Without mod_alias the page still answers /, as in 1.0.0.
a2dismod -q -f alias
bin/site-hosting apache install
sleep 1
curl -fsS -H 'Host: reserved.test' http://127.0.0.1:880/ | cmp apache/parking.html -
a2enmod -q alias
apache2ctl graceful
sleep 1
bin/site-hosting apache status
for path in / /some/deep/path /assets/ /favicon.ico; do
  curl -fsS -D /tmp/headers -H 'Host: reserved.test' "http://127.0.0.1:880$path" >/tmp/parked
  cmp apache/parking.html /tmp/parked
  grep -qi '^X-Site-Hosting-Parking: 1' /tmp/headers
  grep -qi '^Content-Type: text/html' /tmp/headers
done
curl -fsS -H 'Host: reserved.test' http://127.0.0.1:880/robots.txt | grep -Fx 'Disallow: /'
grep -E '^\[[^]]+\] reserved\.test$' /var/log/apache2/parking.log

curl -fsS -H 'Host: counted.test' http://127.0.0.1:880/ >/dev/null
curl -fsS -H 'Host: counted.test' http://127.0.0.1:880/ >/dev/null
bin/site-hosting apache status >/tmp/plan
grep -Fx "    2  'counted.test'" /tmp/plan

# The test takes its names from an inventory, also on stdin, and stops without one.
code=0
bin/site-hosting apache test 2>/tmp/apache-test || code=$?
[[ $code == 2 ]]
grep -F 'sites.EXAMPLE.yaml' /tmp/apache-test
parked=/tmp/parked.yaml
printf 'server: {host: server}\ndomains:\n - {name: reserved.test}\n' >"$parked"
bin/site-hosting apache test --config - <"$parked" >/tmp/apache-test
for name in unassigned.invalid reserved.test www.reserved.test; do
  grep -Fx "$name ok" /tmp/apache-test
done

# An operator's default vhost uses a different directory and omits the marker.
parking=/etc/apache2/sites-available/000-parking.conf
root=/var/www/site-hosting-parking
status=/etc/apache2/mods-available/status.conf
mv "$root" /var/www/operator
sed -i -e 's/site-hosting-parking/operator/g' -e '/X-Site-Hosting-Parking/d' "$parking"
cp "$parking" /tmp/operator.conf
apache2ctl graceful
sleep 1
code=0
bin/site-hosting apache status >/tmp/plan || code=$?
[[ $code == 3 ]]
grep -F 'Warning: an unknown name gets HTTP 200 on port 880, expected HTTP 200 (parked)' /tmp/plan
echo '# locally changed' >>"$status"
code=0
bin/site-hosting apache install --reinstall status.conf >/tmp/plan || code=$?
[[ $code == 3 && ! -e $root ]]
cmp "$parking" /tmp/operator.conf
if grep -Fq 'locally changed' "$status"; then exit 1; fi
bin/site-hosting apache install --reinstall 000-parking.conf
sleep 1
bin/site-hosting apache status
bin/site-hosting apache test --config "$parked"

# Only the exact answer passes. The sites here redirect in circles, to a bad address, or not at all.
wrong=/etc/apache2/sites-enabled/wrong.conf
cp "$parked" /tmp/wrong.yaml
site() {
    printf '<VirtualHost *:880>\n    ServerName %s\n    %b\n</VirtualHost>\n' "$1" "$2" >>"$wrong"
    printf ' - {name: %s, www: false, site: {name: Test, repo: test/site}}\n' "$1" >>/tmp/wrong.yaml
}
site path.test 'Redirect permanent / https://path.test/en/'
site dot.test 'Redirect permanent / https://dot.test./'
site loop.test 'Redirect permanent / https://loop.test/'
site http-loop.test 'Redirect permanent / http://http-loop.test/'
site one.test 'Redirect permanent / https://two.test/'
site two.test 'Redirect permanent / https://one.test/'
site bad.test 'Header always set Location "http://[bad/"\n    Redirect permanent / https://bad.test/'
# Apache prefers *:880, the parking vhost, to a vhost for every port.
printf '<VirtualHost *>\n    ServerName any-port.test\n</VirtualHost>\n' >>"$wrong"
printf ' - {name: any-port.test, www: false, site: {name: Test, repo: test/site}}\n' >>/tmp/wrong.yaml
# A vhost outside the inventory still needs its exact listener.
echo 'Listen 127.0.0.2:880' >>"$wrong"
printf '<VirtualHost 127.0.0.2:880>\n    ServerName internal.test\n</VirtualHost>\n' >>"$wrong"
apache2ctl configtest
apache2ctl graceful
sleep 1
code=0
bin/site-hosting apache test --config /tmp/wrong.yaml >/tmp/apache-test || code=$?
cat /tmp/apache-test
[[ $code == 1 ]]
for answer in "path.test:301 to 'https://path.test/en/'" "dot.test:301 to 'https://dot.test./'" \
  "loop.test:301 to 'https://loop.test/'" "http-loop.test:301 to 'http://http-loop.test/'" \
  "one.test:301 to 'https://two.test/'" "two.test:301 to 'https://one.test/'" \
  "bad.test:301 to 'http://[bad/'" 'any-port.test:200 (parked)'; do
  grep -Fx "${answer%%:*} FAILED / HTTP ${answer#*:}, expected HTTP 200" /tmp/apache-test
done
grep -Fx 'reserved.test ok' /tmp/apache-test
bin/site-hosting apache test --config "$parked" >/tmp/apache-test
grep -Fx 'Warning: Apache has a vhost for internal.test, which is not in the inventory' /tmp/apache-test

# A single vhost on a different address and port. No inventory entry is needed.
printf 'Listen 127.0.0.1:8081\n<VirtualHost 127.0.0.1:8081>\n    ServerName alone.test\n</VirtualHost>\n' >"$wrong"
apache2ctl restart
sleep 1
bin/site-hosting apache test --config "$parked"
sed -i '/^Listen /d' "$wrong"
apache2ctl restart
sleep 1
code=0
bin/site-hosting apache test --config "$parked" >/tmp/apache-test || code=$?
[[ $code == 1 ]]
grep -Fx 'no listener on 127.0.0.1:8081' /tmp/apache-test

# A site on the exact address hides every vhost on *, parking included. The unknown name shows it.
printf '<VirtualHost 127.0.0.1:880>\n    ServerName local.test\n    DocumentRoot /var/www/html\n</VirtualHost>\n' >"$wrong"
printf '<VirtualHost *:880>\n    ServerName hidden.test\n</VirtualHost>\n' >>"$wrong"
cp "$parked" /tmp/wrong.yaml
printf ' - {name: hidden.test, site: {name: Test, repo: test/site}}\n' >>/tmp/wrong.yaml
mkdir -p /var/www/html
echo local >/var/www/html/index.html
apache2ctl configtest
apache2ctl graceful
sleep 1
code=0
bin/site-hosting apache test --config /tmp/wrong.yaml >/tmp/apache-test || code=$?
cat /tmp/apache-test
[[ $code == 1 ]]
grep -Fx 'unassigned.invalid FAILED / HTTP 200, expected HTTP 200 (parked)' /tmp/apache-test
grep -Fx "hidden.test FAILED / HTTP 200, expected HTTP 301 to 'https://www.hidden.test/'" /tmp/apache-test
rm "$wrong"
apache2ctl graceful
sleep 1

# The original release has no record. Adopt its vhost and restore its missing page.
record=/etc/apache2/site-hosting.json
ports=/etc/apache2/ports.conf
rm "$record"
PYTHONPATH=src python3 -c 'from site_hosting.apache import *; PARK.write_text(OLD_VHOST.format(port=880, root=PAGE.parent))'
rm "$root/index.html"
code=0
bin/site-hosting apache status >/tmp/plan || code=$?
[[ $code == 1 && ! -e $record ]]
bin/site-hosting apache install
sleep 1
cmp apache/parking.html "$root/index.html"
grep -F 'CustomLog' "$parking"
[[ $(stat -c %u:%a "$record") == 0:644 ]]
bin/site-hosting apache test --config "$parked"

# A template change updates the recorded page. A local edit stays.
# 1.1.0 wrote no record. Its files are the packaged ones, so the first install adopts them.
rm "$record"
bin/site-hosting apache install --port 880
cp apache/parking.html /tmp/template
echo newer >apache/parking.html
bin/site-hosting apache install
cmp apache/parking.html "$root/index.html"
echo edited >"$root/index.html"
mv /tmp/template apache/parking.html
bin/site-hosting apache install
grep -Fx edited "$root/index.html"

# An edited vhost whose page is gone sends the parking header with a 403.
PYTHONPATH=src python3 -c 'from site_hosting.apache import *; PARK.write_text(OLD_VHOST.format(port=880, root=PAGE.parent) + "# mine\n")'
rm "$root/index.html"
apache2ctl graceful
sleep 1
code=0
bin/site-hosting apache status >/tmp/plan || code=$?
[[ $code == 3 ]]
grep -F 'Warning: an unknown name gets HTTP 403 (parked)' /tmp/plan

# An old install on a custom port requires an explicit first choice, even on repeated attempts.
rm "$record"
sed -i 's/:880$/:8880/' "$ports"
PYTHONPATH=src python3 -c 'from site_hosting.apache import *; PARK.write_text(OLD_VHOST.format(port=8880, root=PAGE.parent)); PAGE.write_text(OLD_PAGE)'
for command in install install status test; do
  code=0
  bin/site-hosting apache "$command" --config "$parked" 2>/tmp/error || code=$?
  [[ $code == 2 ]]
  grep -F -- '--port' /tmp/error
done
if grep -q ':880$' "$ports"; then exit 1; fi
bin/site-hosting apache install --port 8880 --restart
sleep 1
cmp apache/parking.html "$root/index.html"
bin/site-hosting apache install
bin/site-hosting apache install
bin/site-hosting apache status
bin/site-hosting apache test --config "$parked"

# Latin-1 stdout must not limit the bytes installed from a UTF-8 page.
printf 'Here\342\200\231s a page\r\n' >/tmp/custom.html
code=0
PYTHONIOENCODING=latin-1:strict python3 bin/site-hosting apache status --page /tmp/custom.html >/tmp/plan || code=$?
[[ $code == 1 ]]
grep -F 'Here\u2019s a page' /tmp/plan
PYTHONIOENCODING=latin-1:strict python3 bin/site-hosting apache install --page /tmp/custom.html >/tmp/plan
grep -F 'Here\u2019s a page' /tmp/plan
cmp /tmp/custom.html "$root/index.html"
bin/site-hosting apache install --reinstall index.html

# A failed configtest restores the files and leaves the port record alone.
cp "$record" /tmp/record
cp "$ports" /tmp/ports
cp "$parking" /tmp/vhost
echo InvalidDirective >"$wrong"
code=0
bin/site-hosting apache install --port 880 || code=$?
[[ $code == 2 ]]
rm "$wrong"
cmp /tmp/record "$record"
cmp /tmp/ports "$ports"
cmp /tmp/vhost "$parking"

# Move a marked listener through the edge's server step. The edge may still need the old port.
echo '# no listeners' >"$ports"
bin/site-hosting apache install --port 880
git init -q -b main /tmp/edge-server
git -C /tmp/edge-server -c user.name=Test -c user.email=test@example.test commit -qm fixture --allow-empty
git -C /tmp/edge-server remote add origin /tmp/edge-server
ln -s /repo/bin /tmp/edge-server/bin
server_step() {
  PYTHONPATH=src python3 -c 'import sys
from site_hosting.server import build_server_script
from site_hosting.web_server import web_step
print(build_server_script(sys.argv[1], steps=[web_step("127.0.0.1:" + sys.argv[2])],
                          directory="/tmp/edge-server", server_ref="main"))' "$@" | bash
}
cp "$parking" /tmp/managed-parking.conf
echo '# local edit' >>"$parking"
server_step inspect 8880 >/tmp/plan
if grep -Fq -- '--remove-listen' /tmp/plan; then exit 1; fi
cp /tmp/managed-parking.conf "$parking"
server_step inspect 8880 >/tmp/plan
grep -F 'keeping Listen 127.0.0.1:880' /tmp/plan | grep -F -- '--remove-listen 880'
server_step apply 8880
sleep 1
for port in 880 8880; do
  curl -fsS -H 'Host: reserved.test' "http://127.0.0.1:$port/path" | cmp apache/parking.html -
done
bin/site-hosting apache install --remove-listen 880
sleep 1
if curl -s http://127.0.0.1:880/ >/dev/null; then exit 1; fi
bin/site-hosting apache test --config "$parked"
if grep -q ':880$' "$ports"; then exit 1; fi
bin/site-hosting apache install --port 880
bin/site-hosting apache install --remove-listen 8880
sleep 1
bin/site-hosting apache status
bin/site-hosting apache test --config "$parked"

# Fixed vhost names select the pages, including aliases. Test the edge server's install again
# without the client's files, then reset the choices and remove the unused page.
cat >/tmp/choices.yaml <<'YAML'
server: {host: server, parking: welcome}
domains:
  - {name: reserved.test}
  - {name: special.test, parking: soon}
  - {name: alias.test, alias_of: special.test}
YAML
mkdir /tmp/pages
echo welcome >/tmp/pages/welcome.html
code=0
bin/site-hosting apache install --config /tmp/choices.yaml --pages /tmp/pages || code=$?
[[ $code == 2 ]]
cmp apache/parking.html "$root/index.html"
echo soon >/tmp/pages/soon.html
bin/site-hosting apache install --config - --pages /tmp/pages </tmp/choices.yaml
mv /tmp/pages /tmp/client-pages
server_step apply 880
sleep 1
bin/site-hosting apache test --config /tmp/choices.yaml
for host in special.test www.special.test alias.test www.alias.test reserved.test unknown.test; do
  case $host in
    *special.test|*alias.test) page=soon ;;
    *) page=welcome ;;
  esac
  curl -fsS -H "Host: $host" -D /tmp/headers http://127.0.0.1:880/path >/tmp/answer
  cmp "/tmp/client-pages/$page.html" /tmp/answer
  grep -qi "^X-Site-Hosting-Parking: page=$page" /tmp/headers
  grep -qi '^Cache-Control: no-store' /tmp/headers
  grep -qi '^X-Robots-Tag: noindex' /tmp/headers
done
curl -sS -H 'Host: ../x' http://127.0.0.1:880/ >/tmp/answer
if grep -Fxq soon /tmp/answer; then exit 1; fi
code=0
bin/site-hosting apache test --config "$parked" >/tmp/plan || code=$?
[[ $code == 1 ]]
grep -F "parking header 'page=welcome', expected '1'" /tmp/plan
# A launch stops while the parking vhost still claims the name.
sed 's|{name: special.test, parking: soon}|{name: special.test, site: {name: Special, repo: test/special}}|' \
  /tmp/choices.yaml >/tmp/launch.yaml
code=0
bin/site-hosting apply-conf special.test --config /tmp/launch.yaml 2>/tmp/error || code=$?
[[ $code == 2 ]]
grep -F 'still shows a parking page for special.test' /tmp/error
bin/site-hosting apache install --config "$parked"
sleep 1
[[ ! -e $root/parking-soon.html ]]
cmp apache/parking.html "$root/index.html"
bin/site-hosting apache test --config "$parked"

# The first install after 1.1.0 may already change its files: the pages, the port or both.
for options in '--config /tmp/choices.yaml --pages /tmp/client-pages' '--port 8880' \
  '--port 8880 --config /tmp/choices.yaml --pages /tmp/client-pages'; do
  rm "$record"
  PYTHONPATH=src python3 -c 'from site_hosting.apache import *; PARK.write_text(OLD_VHOST_1_1.format(port=880, root=PAGE.parent, page=PAGE))'
  read -ra args <<<"$options"
  bin/site-hosting apache install "${args[@]}"
  sleep 1
  list=$parked
  if [[ $options == *choices* ]]; then list=/tmp/choices.yaml; fi
  bin/site-hosting apache status
  bin/site-hosting apache test --config "$list"
  bin/site-hosting apache install --port 880 --config "$parked"
  if [[ $options == *8880* ]]; then bin/site-hosting apache install --remove-listen 8880; fi
  sleep 1
done
bin/site-hosting apache test --config "$parked"

# Keeping an unconverted ports.conf keeps the default vhost.
default=/etc/apache2/sites-enabled/000-default.conf
cp "$ports" /tmp/ports.conf
echo 'Listen 80' >"$ports"
ln -s ../sites-available/000-default.conf "$default"
echo '# locally changed' >>"$status"
code=0
bin/site-hosting apache install --reinstall status.conf >/tmp/plan || code=$?
[[ $code == 3 && -L $default ]]
cp /tmp/ports.conf "$ports"
bin/site-hosting apache install
[[ ! -e $default ]]
sleep 1
bin/site-hosting apache status
cmp apache/static-site.conf /etc/apache2/site-hosting/static-site.conf
# A disposable SSH account for the workstation path, separate from deploy keys.
useradd -m -s /bin/bash testoperator
ssh-keygen -q -t ed25519 -N '' -f /credentials/testoperator
install -d -o testoperator -m 700 /home/testoperator/.ssh
install -o testoperator -m 600 /credentials/testoperator.pub /home/testoperator/.ssh/authorized_keys
cp /credentials/ca.pem /usr/local/share/ca-certificates/edge.crt
update-ca-certificates >/dev/null
exec /usr/sbin/sshd -D -e
