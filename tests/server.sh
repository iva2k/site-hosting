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
scripts/site-apply-conf.sh --shared --yes
# A disposable SSH account for the workstation path, separate from deploy keys.
useradd -m -s /bin/bash testoperator
ssh-keygen -q -t ed25519 -N '' -f /credentials/testoperator
install -d -o testoperator -m 700 /home/testoperator/.ssh
install -o testoperator -m 600 /credentials/testoperator.pub /home/testoperator/.ssh/authorized_keys
cp /credentials/ca.pem /usr/local/share/ca-certificates/edge.crt
update-ca-certificates >/dev/null
exec /usr/sbin/sshd -D -e
