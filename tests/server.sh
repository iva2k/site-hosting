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
# A vhost that the inventory lacks is only worth a warning.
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

# The vhost of 1.0.0 is kept, and its missing page comes back.
PYTHONPATH=src python3 -c 'from site_hosting.apache import *; PARK.write_text(OLD_VHOST.format(port=880, root=PAGE.parent))'
cp "$parking" /tmp/old.conf
rm "$root/index.html"
apache2ctl graceful
sleep 1
code=0
bin/site-hosting apache status >/tmp/plan || code=$?
[[ $code == 1 ]]
code=0
bin/site-hosting apache install >/tmp/plan || code=$?
[[ $code == 3 ]]
cmp "$parking" /tmp/old.conf
cmp apache/parking.html "$root/index.html"
bin/site-hosting apache test --config "$parked"
bin/site-hosting apache install --reinstall 000-parking.conf
sleep 1
bin/site-hosting apache status

# An edited vhost whose page is gone sends the parking header with a 403.
PYTHONPATH=src python3 -c 'from site_hosting.apache import *; PARK.write_text(OLD_VHOST.format(port=880, root=PAGE.parent) + "# mine\n")'
rm "$root/index.html"
apache2ctl graceful
sleep 1
code=0
bin/site-hosting apache status >/tmp/plan || code=$?
[[ $code == 3 ]]
grep -F 'Warning: an unknown name gets HTTP 403 (parked)' /tmp/plan

# The upgrade that status prints works as it stands, also on another port.
ports=/etc/apache2/ports.conf
sed -i.880 's/:880$/:8880/' "$ports"
PYTHONPATH=src python3 -c 'from site_hosting.apache import *; PARK.write_text(OLD_VHOST.format(port=8880, root=PAGE.parent)); PAGE.write_text(OLD_PAGE)'
apache2ctl restart
sleep 1
code=0
bin/site-hosting apache status --port 8880 >/tmp/plan || code=$?
[[ $code == 3 ]]
hint=$(sed -n 's/^.*For the new one: sudo site-hosting //p' /tmp/plan)
read -ra hint <<<"$hint"
bin/site-hosting "${hint[@]}"
sleep 1
bin/site-hosting apache status --port 8880
bin/site-hosting apache test --port 8880 --config "$parked"

# Without --port, status names the port in use, and its command moves the listener with the vhost.
code=0
bin/site-hosting apache status >/tmp/plan || code=$?
[[ $code == 1 ]]
grep -F 'is for port 8880, and Apache has no Listen for port 880' /tmp/plan
move=$(sed -n 's/^.*000-parking.conf. To replace it after a review: sudo site-hosting //p' /tmp/plan)
read -ra move <<<"$move"
bin/site-hosting "${move[@]}"
sleep 1
bin/site-hosting apache test --config "$parked"
mv "$ports.880" "$ports"
bin/site-hosting apache install --restart
sleep 1
bin/site-hosting apache status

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
scripts/site-apply-conf.sh --shared --yes
# A disposable SSH account for the workstation path, separate from deploy keys.
useradd -m -s /bin/bash testoperator
ssh-keygen -q -t ed25519 -N '' -f /credentials/testoperator
install -d -o testoperator -m 700 /home/testoperator/.ssh
install -o testoperator -m 600 /credentials/testoperator.pub /home/testoperator/.ssh/authorized_keys
cp /credentials/ca.pem /usr/local/share/ca-certificates/edge.crt
update-ca-certificates >/dev/null
exec /usr/sbin/sshd -D -e
