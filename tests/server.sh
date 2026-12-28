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
bin/site-hosting apache install
bin/site-hosting apache status
for path in / /some/deep/path /assets/ /favicon.ico; do
  curl -fsS -D /tmp/headers -H 'Host: reserved.test' "http://127.0.0.1:880$path" >/tmp/parked
  cmp apache/parking.html /tmp/parked
  grep -qi '^X-Site-Hosting-Parking: 1' /tmp/headers
  grep -qi '^Content-Type: text/html' /tmp/headers
done
curl -fsS -H 'Host: reserved.test' http://127.0.0.1:880/robots.txt | grep -Fx 'Disallow: /'
grep -E '^\[[^]]+\] reserved\.test$' /var/log/apache2/parking.log
bin/site-hosting apache test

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
grep -F 'Warning: HTTP 200 without X-Site-Hosting-Parking' /tmp/plan
echo '# locally changed' >>"$status"
code=0
bin/site-hosting apache install --reinstall status.conf >/tmp/plan || code=$?
[[ $code == 3 && ! -e $root ]]
cmp "$parking" /tmp/operator.conf
if grep -Fq 'locally changed' "$status"; then exit 1; fi
bin/site-hosting apache install --reinstall 000-parking.conf
sleep 1
bin/site-hosting apache status
bin/site-hosting apache test

# A vhost on another address of the port is not the parking vhost.
other=/etc/apache2/sites-enabled/other-address.conf
printf '<VirtualHost 127.0.0.2:880>\n    ServerName internal.test\n</VirtualHost>\n' >"$other"
apache2ctl configtest
apache2ctl -S 2>&1 | grep -F '127.0.0.2:880'
bin/site-hosting apache test >/tmp/apache-test
grep -Fx 'parking.invalid ok' /tmp/apache-test
if grep -F 'internal.test' /tmp/apache-test; then exit 1; fi
rm "$other"

# Apache hides a vhost for every port behind the parking vhost, and the test says so.
any=/etc/apache2/sites-enabled/any-port.conf
printf '<VirtualHost *>\n    ServerName any-port.test\n</VirtualHost>\n' >"$any"
apache2ctl configtest
apache2ctl graceful
sleep 1
code=0
bin/site-hosting apache test >/tmp/apache-test || code=$?
test "$code" = 1
grep -Fx 'any-port.test FAILED / HTTP 200 (parked)' /tmp/apache-test
rm "$any"
apache2ctl graceful
sleep 1

# A vhost on the exact address hides those on every address, and the test says so.
exact=/etc/apache2/sites-enabled/exact-address.conf
sed -e 's/\*:880/127.0.0.1:880/' -e 's/parking\.invalid/exact.test/' "$parking" >"$exact"
printf '<VirtualHost *:880>\n    ServerName hidden.test\n</VirtualHost>\n' >>"$exact"
apache2ctl configtest
apache2ctl graceful
sleep 1
code=0
bin/site-hosting apache test >/tmp/apache-test || code=$?
test "$code" = 1
grep -Fx 'exact.test ok' /tmp/apache-test
grep -Fx 'hidden.test FAILED / HTTP 200 (parked)' /tmp/apache-test
rm "$exact"

# A site that redirects to its own address, or in a circle, never loads. The edge turns http into https.
loop=/etc/apache2/sites-enabled/loop.conf
{
    printf '<VirtualHost *:880>\n    ServerName loop.test\n    Redirect permanent / https://loop.test/\n</VirtualHost>\n'
    printf '<VirtualHost *:880>\n    ServerName http-loop.test\n    Redirect permanent / http://http-loop.test/\n</VirtualHost>\n'
    printf '<VirtualHost *:880>\n    ServerName one.test\n    Redirect permanent / https://two.test/\n</VirtualHost>\n'
    printf '<VirtualHost *:880>\n    ServerName two.test\n    Redirect permanent / https://one.test/\n</VirtualHost>\n'
    printf '<VirtualHost *:880>\n    ServerName bad.test\n    Header always set Location "http://[bad/"\n    Redirect permanent / https://bad.test/\n</VirtualHost>\n'
} >"$loop"
apache2ctl configtest
apache2ctl graceful
sleep 1
code=0
bin/site-hosting apache test >/tmp/apache-test || code=$?
test "$code" = 1
grep -Fx 'loop.test FAILED / HTTP 301 redirects to itself' /tmp/apache-test
grep -Fx 'http-loop.test FAILED / HTTP 301 redirects to itself' /tmp/apache-test
grep -Fx 'one.test FAILED / HTTP 301 redirects in a loop through two.test' /tmp/apache-test
grep -Fx 'two.test FAILED / HTTP 301 redirects in a loop through one.test' /tmp/apache-test
grep -F 'bad.test FAILED / HTTP 301 with an invalid Location ' /tmp/apache-test
grep -Fx 'parking.invalid ok' /tmp/apache-test
rm "$loop"
apache2ctl graceful
sleep 1

# Keeping an unconverted ports.conf keeps the default vhost.
ports=/etc/apache2/ports.conf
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
