#!/usr/bin/env bash
# Only in the disposable server, after the deploy tests.
set -euo pipefail
export SSL_CERT_FILE=/credentials/ca.pem
PYTHONPATH=src python3 tests/server_ref.py
cli=bin/site-hosting
conf=/var/www/example.test/example.test.conf
installed=/etc/apache2/sites-available/example.test.conf
config=tests/sites.yaml
# A direct HTTP request must redirect unless it represents HTTPS behind the edge.
sed -i "/DocumentRoot/i\\    <If \"%{HTTP:X-Forwarded-Proto} != 'https'\">\n        Redirect permanent / https://www.example.test/\n    </If>" "$installed"
apache2ctl configtest && apache2ctl graceful
sleep 1
[[ $(curl -s -o /dev/null -w '%{http_code}' -H 'Host: www.example.test' http://127.0.0.1:880/) == 301 ]]
"$cli" apache test --config "$config"
"$cli" apache test --config - <"$config" >/tmp/apache-test
grep -Fx 'www.example.test ok' /tmp/apache-test
grep -Fx 'example.test ok' /tmp/apache-test
sed -i '/DocumentRoot/i\    <Location /server-status>\n        SetHandler server-status\n    </Location>' "$installed"
apache2ctl configtest && apache2ctl graceful
sleep 1
code=0
"$cli" apache test --config "$config" >/tmp/apache-test || code=$?
[[ $code == 1 ]]
grep -F 'www.example.test FAILED exposed Apache /server-status' /tmp/apache-test
cp "$conf" "$installed"
apache2ctl configtest && apache2ctl graceful
sleep 1
"$cli" check --config "$config"
expect_diff() {
  local code=0
  "$cli" check "$@" --json >/tmp/report || code=$?
  [[ $code == 1 ]]
  jq -e 'any(.[]; .code==1)' /tmp/report
}
echo '# differs' >> "$conf"
expect_diff --only vhost --config "$config"
cp "$installed" "$conf"
cp "$config" /tmp/missing
printf '  - name: missing.invalid\n    alias_of: example.test\n' >> /tmp/missing
expect_diff --config /tmp/missing --only names
sed 's/name: Example,/canonical: apex, name: Example,/' "$config" >/tmp/wrong
expect_diff --config /tmp/wrong --only names
sed -i '/Include /a\    Header always unset Referrer-Policy' "$installed"
apache2ctl configtest && apache2ctl graceful
sleep 1
expect_diff --config "$config" --only headers
cp "$conf" "$installed"
apache2ctl configtest && apache2ctl graceful
code=0
runuser -u nobody -- "$cli" check --config "$config" --only vhost --json >/tmp/report || code=$?
[[ $code == 2 ]]
grep -q skipped /tmp/report

# Other sites keep the runner's own key untouched.
setup=scripts/site-setup.sh
keys=/home/deploy-rotate-test/.ssh/authorized_keys
for k in old new; do ssh-keygen -q -t ed25519 -N '' -f /tmp/"$k"; done

# Discover the deploy account from the directory, even before the first upload.
custom=/var/www/custom.test/custom.test.conf
sed 's/example\.test/custom.test/g' "$config" >/tmp/custom.yaml
apply=("$cli" apply-conf --config /tmp/custom.yaml)
check=("$cli" check --config /tmp/custom.yaml --only vhost --json)
"${apply[@]}" >/tmp/report
grep -Fq 'no conf deployed yet' /tmp/report
"$setup" custom.test --user publisher --public-key /tmp/old.pub >/dev/null
"${apply[@]}" >/tmp/report
grep -Fq 'no conf deployed yet' /tmp/report
runuser -u publisher -- mkdir /var/www/custom.test/html
sed 's/example\.test/custom.test/g' "$installed" | runuser -u publisher -- tee "$custom" >/dev/null
printf 'y\n' | script -qec 'bin/site-hosting apply-conf --config /tmp/custom.yaml' /dev/null
"${apply[@]}"
"${check[@]}" >/tmp/report
jq -e '.[0].code == 0' /tmp/report

# Even when the operator is root, only the deploy user may read the file.
chmod 000 "$custom"
code=0
"${apply[@]}" >/tmp/report 2>&1 || code=$?
[[ $code == 2 ]]
grep -Fq 'Permission denied' /tmp/report
code=0
"${check[@]}" >/tmp/report || code=$?
[[ $code == 2 ]]
jq -e '.[0] | .code == 2 and (.message | contains("Permission denied")) and .fix != "sudo -v"' /tmp/report
chmod 640 "$custom"

# Rotation must not adopt another login, even when it owns the directory.
reject_user() {
  if "$setup" "$1" --user "$2" --keep-user --public-key /tmp/new.pub >/dev/null; then exit 1; fi
}
cp /home/publisher/.ssh/authorized_keys /tmp/publisher-keys
reject_user custom.test testoperator
ln -s /var/www/custom.test /var/www/link.test
reject_user link.test publisher
mkdir /var/www/wrong.test
reject_user wrong.test root
chown publisher /var/www/wrong.test
reject_user wrong.test publisher
chown root /var/www/custom.test
if "$setup" custom.test --user publisher --keep-user --only-key /tmp/old.pub >/dev/null; then exit 1; fi
[[ $(stat -c %U /var/www/custom.test) == root ]]
chown publisher /var/www/custom.test
cmp /home/publisher/.ssh/authorized_keys /tmp/publisher-keys

# a-b.test and a.b.test share a default login. Never recommend reassigning it.
"$setup" a-b.test --public-key /tmp/old.pub >/dev/null
collision=/home/deploy-a-b-test/.ssh/authorized_keys
cp "$collision" /tmp/collision-keys
mkdir /var/www/a.b.test
if message=$("$setup" a.b.test --user root --keep-user --public-key /tmp/new.pub 2>&1); then exit 1; fi
[[ $message == *"deploy-a-b-test already exists"* && $message != *"run: sudo"* ]]
cmp "$collision" /tmp/collision-keys
[[ $(stat -c %U /var/www/a.b.test) == root ]]

# Every setup mode must refuse before changing even the destination's modes.
reject_reuse() {
  local auth=$1 original=$2 target=$3 mode message before
  shift 3
  local cmd=("$setup" "$@")
  cp "$auth" /tmp/before-keys
  before=$(stat -c '%u:%g:%a' "$original" "$target")
  for mode in plain --new-key --public-key --only-key --no-gate; do
    local args=()
    case $mode in
      plain) ;;
      --public-key|--only-key) args=("$mode" /tmp/new.pub) ;;
      *) args=("$mode") ;;
    esac
    if message=$("${cmd[@]}" "${args[@]}" 2>&1 >/dev/null); then exit 1; fi
    [[ $message == *"$original"* && $message == *"dedicated --user"* ]]
    cmp "$auth" /tmp/before-keys
    [[ $(stat -c '%u:%g:%a' "$original" "$target") == "$before" ]]
  done
}
reject_reuse "$collision" /var/www/a-b.test /var/www/a.b.test a.b.test

# Simulate a shared account from an older setup. The requested key is already
# authorized for shared.test, so --only-key would otherwise drop custom.test.
publisher=/home/publisher/.ssh/authorized_keys
mkdir /var/www/shared.test
printf 'restrict,command="/repo/scripts/site-deploy-gate.sh /var/www/shared.test" %s\n' "$(cat /tmp/new.pub)" > "$publisher"
cat /tmp/publisher-keys >> "$publisher"
reject_reuse "$publisher" /var/www/custom.test /var/www/shared.test shared.test --user publisher
cp /tmp/publisher-keys "$publisher"

# Both recovery hints must target the original site tree.
mkdir -p /srv/sites/rooted.test
if "$setup" a-b.test --root /srv/sites >/dev/null 2>&1; then exit 1; fi
test ! -e /srv/sites/a-b.test
cmp "$collision" /tmp/collision-keys
if message=$("$setup" rooted.test --root /srv/sites --user root --keep-user --public-key /tmp/new.pub 2>&1); then exit 1; fi
[[ $message == *"run: sudo /repo/scripts/site-setup.sh rooted.test --root /srv/sites" ]]
"$setup" legacy.test --root /srv/sites --user legacy --no-gate >/dev/null
legacy=("$setup" legacy.test --root /srv/sites --user legacy)
if message=$("${legacy[@]}" --keep-user --public-key /tmp/new.pub 2>&1); then exit 1; fi
[[ $message == *"run: sudo /repo/scripts/site-setup.sh legacy.test --root /srv/sites --user legacy" ]]
"${legacy[@]}" >/dev/null
"${legacy[@]}" --keep-user --public-key /tmp/new.pub >/dev/null
grep -Fq '/site-deploy-gate.sh /srv/sites/legacy.test"' /home/legacy/.ssh/authorized_keys
test ! -e /var/www/legacy.test

# A site from before the gate stops with the command that fixes it, which works.
# Another site's key gets no such advice: that command would redirect it.
"$setup" older.test --no-gate >/dev/null
older=/home/deploy-older-test/.ssh/authorized_keys
rotate_older() { { "$setup" older.test --keep-user --public-key /tmp/new.pub >/dev/null; } 2>&1; }
cp "$older" /tmp/older-keys
if message=$(rotate_older); then exit 1; fi
[[ $message == *"site-setup.sh older.test --user deploy-older-test"* ]]
cmp "$older" /tmp/older-keys
printf 'restrict,command="/x/site-deploy-gate.sh /var/www/other.test" %s\n' "$(cat /tmp/old.pub)" >> "$older"
if message=$(rotate_older); then exit 1; fi
[[ $message == *"/var/www/other.test"* && $message == *"--user"* && $message != *"run: sudo"* ]]
cp /tmp/older-keys "$older"
"$setup" older.test --user deploy-older-test >/dev/null
rotate_older

# A key from before the gate names no site, so the account's other directory decides.
"$setup" c-d.test --no-gate >/dev/null
pregate=/home/deploy-c-d-test/.ssh/authorized_keys
cp "$pregate" /tmp/pregate-keys
for mode in "" --new-key; do
  if message=$("$setup" c.d.test ${mode:+"$mode"} 2>&1 >/dev/null); then exit 1; fi
  [[ $message == *"also owns /var/www/c-d.test"* ]]
  cmp "$pregate" /tmp/pregate-keys
  test ! -e /var/www/c.d.test
done
"$setup" c-d.test >/dev/null
grep -Fq '/site-deploy-gate.sh /var/www/c-d.test"' "$pregate"

# Moving just the gate script repairs the command and preserves both keys.
echo '#restrict,command="/old/site-deploy-gate.sh /var/www/other.test" disabled' >> "$older"
cp "$older" /tmp/current-gates
sed 's|/repo/scripts/site-deploy-gate.sh|/old/site-deploy-gate.sh|g' /tmp/current-gates > "$older"
"$setup" older.test >/dev/null
cmp "$older" /tmp/current-gates

for bad in /tmp/new /dev/null; do
  if "$setup" rotate.test --public-key "$bad"; then exit 1; fi
  test ! -e /var/www/rotate.test
done
"$setup" rotate.test --public-key /tmp/old.pub >/dev/null
cp "$keys" /tmp/original-keys
if "$setup" rotate.test --only-key /tmp/new.pub; then exit 1; fi
if cat /tmp/{old,new}.pub | "$setup" rotate.test --public-key -; then exit 1; fi
if printf 'restrict %s\n' "$(cat /tmp/new.pub)" | "$setup" rotate.test --public-key -; then exit 1; fi
cmp "$keys" /tmp/original-keys
"$setup" rotate.test --public-key - </tmp/new.pub >/dev/null
"$setup" rotate.test --public-key /tmp/new.pub >/dev/null
[[ $(wc -l < "$keys") == 2 ]]
upload() {
  rsync -e "ssh -o BatchMode=yes -i /tmp/$1 -o UserKnownHostsFile=/credentials/known_hosts -o StrictHostKeyChecking=yes" \
    tests/sites.yaml deploy-rotate-test@server:/var/www/rotate.test/
}
upload old
upload new
"$setup" rotate.test --only-key /tmp/new.pub >/dev/null
if upload old 2>/dev/null; then exit 1; fi
upload new
PYTHONPATH=src python3 tests/launch.py

# The remaining client test runs as testoperator over SSH. Stand in for sudo
# without granting that account any privileges.
cat >/usr/local/bin/sudo <<'EOF'
#!/bin/bash
if [[ $* == '-n true' ]]; then exit 0; fi
[[ $1 == /repo/scripts/site-apply-conf.sh && $2 == example.test && -t 0 && -t 1 ]] || exit 1
echo "sudo has the server terminal"
EOF
chmod 755 /usr/local/bin/sudo
