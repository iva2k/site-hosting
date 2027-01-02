# Server setup

This assumes Debian or Ubuntu with Apache 2.4 (the `/etc/apache2` layout and `a2ensite`). Apache listens on `127.0.0.1:880`, and Traefik in front terminates TLS. The port is below 1024, so only root may bind
it: on a higher one any local account could listen while Apache is stopped, and the edge would hand it every site's
requests.

## Once per server

From your machine, `python edge/deploy.py user@host --server-only` does steps 1 to 3 below over SSH. It also sets up key login first if you don't have it yet. It lists what it would change and asks before it changes anything. Run it again whenever you like: on a server that is set up it changes nothing, and when this repo has new commits it shows them, with their diff, before it updates `/opt/site-hosting`. Without `--server-only` it goes on to deploy the edge ([edge/README.md](../edge/README.md)), which needs Docker and its compose plugin on the server. Install them first: they are the one thing `deploy.py` doesn't set up (the edge's [Prerequisites](../edge/README.md#prerequisites) say how). It logs in as a user who can sudo, or as root. By hand:

With several servers in the inventory, `site-hosting server install NAME --config FILE` does the same for one of them, and
only for its parts: a server without `web` gets no Apache, and one without `edge` needs no Docker. It doesn't deploy the
edge. Run it from your workstation. `site-hosting needs --config FILE` lists the ports to open on each server and the
DNS records to create, as JSON. It changes nothing and connects to nothing.

For scripts, add `--exit-on-decline` to `site-hosting server install` or `site-hosting edge deploy --server-only`.
Exit 0 means the plan was empty or the changes succeeded. Exit 3 means you declined (including Enter or EOF at
confirmation). For a batch, a failed or skipped server takes precedence over a refusal and returns 1.
By default declining a server plan returns 0 and a normal edge deploy continues. Check the exit code even if
the checkout already shows the requested version. An earlier run may have stopped before configuring Apache.

### 1. Apache modules and port

After installing the checkout and enabling headers, review `site-hosting apache status`.
Run `sudo site-hosting apache install` to configure the loopback port, disable the default :80
vhost and install missing settings. It updates `ports.conf` and replaces the distribution's original
`mods-available/status.conf`. It keeps a `Listen` on the port in another Apache file.
When the only differences are files you changed and the command keeps, `status` exits 3.
It exits 1 when there is work to do and 0 when everything matches. An install that keeps changes
exits 3 even if it updated other files.

To replace specific changed files, review the diff and use the same names for both commands.

```bash
site-hosting apache status --reinstall ports.conf status.conf
sudo site-hosting apache install --reinstall ports.conf status.conf
```

Missing settings still get installed. The default :80 vhost stays while a `ports.conf` that needs
changes is kept. Each replacement leaves a backup next to the original.
Bare `--reinstall` replaces all changed settings, including a custom vhost. It keeps an existing
page unless you supply `--page FILE` or the installed page still matches its recorded hash.

After Apache accepts the changes, the installer saves the port and SHA-256 hashes of the files it manages
in `/etc/apache2/site-hosting.json` (root-owned, readable by everyone). It updates unchanged files on later
installs. With a missing or damaged record it keeps unknown files. Releases 1.0.0 and 1.1.0 wrote no record.
The installer recognizes exact copies of their files even if a later install recorded only some of them.

`install`, `status` and `test` use `--port`, then the recorded port, then 880. With no valid record and a
parking vhost on a different port, pass `--port` explicitly. Changing the port keeps the old listener.
The managed parking vhost answers on the new port and on every marked loopback listener until you
[remove the old listener](#change-the-apache-port).

#### An edge on another server

When the inventory gives a web server an `address` ([Websites on other servers](../edge/README.md#websites-on-other-servers)),
`site-hosting server install NAME --config FILE` makes Apache listen there too, and lets in only the edges, by their
`address`. On the server itself:

```bash
sudo site-hosting apache install --config sites.yaml
sudo site-hosting apache install --address 192.0.2.10 --edge 192.0.2.1   # the same without an inventory
sudo site-hosting apache install --address 127.0.0.1                     # back to an edge on this server
```

When the inventory puts the edge on the web server itself, `server install NAME --config FILE` and
`edge deploy --sites FILE` end the access from elsewhere too.

It writes `/etc/apache2/conf-enabled/site-hosting-edge.conf` and records both addresses, so later installs keep them.
Loopback stays open for `apache test`.

- Any other machine gets 403, whatever a site's vhost allows. For the edge, the sites' own rules stay as they are. A vhost
  that only redirects still answers with its redirect.
- Open the port in the firewall for the edge alone, as `site-hosting needs` lists it: that also stops the
  connection itself. Keep the port below 1024. A site that `add` creates gets it in its
  vhosts (`<VirtualHost *:880>`); change it yourself in the vhosts of sites that exist already.
- Apache takes the visitor's address from the edges alone. The server step updates the
  [shared settings](#shared-settings) that implement this, including on upgrades from before 1.5.0.
- The address must exist when Apache starts, or Apache doesn't start. If it belongs to a VPN, order the services: for
  WireGuard, `sudo systemctl edit apache2` with `[Unit]`, `After=wg-quick@wg0.service` and
  `Wants=wg-quick@wg0.service`.
- After you add or move an edge, or change an address, run the install again on each web server before you deploy the edge.

`plan`, `add`, `apply-conf`, `new-key` and `check` run on the web server, where the files are. GitHub deploys to its `host`.
DNS leads to the edge's `host`, so `plan` expects that one, and `check` sees the edge's certificate.

#### Parking pages

The packaged parking vhost serves the reserved name on every path except `/robots.txt`, which
disallows crawling. (Without Apache's `alias` module, which Debian enables, only `/` shows it.) Its `parking.log` records the time and Host header only.
`apache status` counts the Host values in the last 1000 requests, most frequent first. Run it as root
if the log is unreadable. This summary does not change the exit code.

To use your own HTML,
pass `--page FILE` at installation. The page answers every path, so put its styles, scripts and
images inside the file: a separate `logo.png` or `style.css` next to it is not served. To change an existing page, add `--reinstall index.html`.
Later runs keep that page. Use `--page` on its own, without `--config` or `--pages`. If the server has named
pages, change or clear those choices with an inventory first.

To choose pages by name, supply an inventory explicitly. In [sites.EXAMPLE.yaml](../sites.EXAMPLE.yaml),
uncomment `server.parking: welcome` to use `welcome.html` for unknown names and all parked names by default.
Set `parking: soon` on a primary domain without a site to use `soon.html` for that domain, its `www` name
if enabled, and all its aliases. Page names start with a letter or digit and contain up to 64 ASCII letters,
digits, underscores or hyphens. Leave off the extension.

```bash
site-hosting apache status --config sites.yaml --pages ./pages
sudo site-hosting apache install --config sites.yaml --pages ./pages
site-hosting apache test --config sites.yaml
```

Supply every named HTML file in that directory. A missing file stops the install before anything changes.
Apache selects a vhost with a fixed file for each group of names. When a choice changes, the installer removes
unused managed pages. Review local edits first. With `--config`, `--reinstall index.html` allows replacing
the set of parking pages, including edited ones.

An explicit inventory without any `parking` fields restores the packaged page. Omitting `--config` from
`install` or `status` reuses the recorded choices and installed pages, even if a default inventory exists.
This is how the edge's server step keeps the pages. If a named copy is lost, supply the inventory and
source directory again.

You can keep your own `sites-available/000-parking.conf` and document root. While that vhost is
kept, the installer skips `index.html` and `robots.txt` unless you name them in `--reinstall`. It does
not require recorded pages on disk. An explicit inventory without parking fields clears the saved
choices and leaves your vhost and files alone. Reinstalling the managed vhost requires any pages
still named in the record. Load the vhost first on the edge's
Apache port (check `apache2ctl -S`) so unknown names reach it. Give it a `ServerName` that no site uses, such as
`parking.invalid`: without one, Apache gives it the server's own hostname, and it hides a site of that name. Return HTTP 200 and include
`Header always set X-Site-Hosting-Parking "1"`. Both `check` and `apache test` use this header
to identify parking. `status` warns if the running fallback vhost omits it or answers anything but 200.

#### Test Apache

Run `site-hosting apache test --config sites.yaml` to compare what Apache answers on loopback, with the edge's
HTTPS header, with the [site inventory](../README.md#site-inventory). It asks each name for `/` and passes when

- a site's main name answers 200,
- its other names, aliases included, answer 301 to exactly `https://<main name>/`,
- a name without a site and a name that nobody has get 200 with `X-Site-Hosting-Parking` set to
  `page=NAME` for their inventory choice, or `1` for the unnamed page. The separate `check` command
  only requires the header to be present,
- no name serves Apache's status page, and every distinct vhost address and numeric port accepts
  a connection, including exact IPv4 and IPv6 addresses. Wildcard addresses use IPv4 loopback.
  This listener check also covers vhosts outside the inventory.

Any other answer fails and is shown next to the expected one. The exit code is 1 then, and 2 without an inventory.
A vhost on the port that the inventory lacks gives a warning and leaves the exit code alone.
The test doesn't follow redirects or compare pages, so it can't tell two sites apart that both answer 200.
`site-hosting check --only deploy` compares the page.

`--config -` reads the inventory from stdin, so a client that keeps its list elsewhere can send it over SSH:
`ssh server site-hosting apache test --config - < sites.yaml`.

```bash
sudo a2enmod rewrite remoteip deflate expires
```

In `/etc/apache2/ports.conf`, set `Listen 127.0.0.1:880`. Remove `Listen 80` if nothing else needs it. Then run `sudo systemctl restart apache2`.

#### Change the Apache port

For example, to move from 8080 to 880, first update the server checkout to a release with
`--remove-listen`. Older installers can remove a marked listener during the move.

1. Deploy every site's vhost with both ports (`<VirtualHost *:8080 *:880>`). Do the same for a custom
   parking vhost. If the old listener is unmarked, arrange parking on that port yourself.
2. Set the edge config's `apache.url` to `http://127.0.0.1:880`. Run the server step with `--server-only`
   or run `sudo site-hosting apache install --port 880` on the server. Check both ports before switching.
3. Deploy the edge and verify that it serves the sites through port 880. If the deploy fails, keep both
   ports until the edge has switched.
4. Remove 8080 from the site vhosts and any custom parking vhost. For a listener marked
   `# Added by site-hosting`, preview the removal and then apply it on the server.

   ```bash
   site-hosting apache status --remove-listen 8080
   sudo site-hosting apache install --remove-listen 8080
   ```

   This requires a valid record and refuses to remove the installed port. For an unmarked or edited
   listener, review and remove it by hand, then run `sudo apache2ctl configtest && sudo systemctl restart apache2`.

### 2. Put the scripts on the server

The repo is public, so a plain clone works:

```bash
sudo git clone https://github.com/iva2k/site-hosting.git /opt/site-hosting
```

Keep the clone root-owned, because the scripts run as root. To update it, read the release diff before switching (or let `edge/deploy.py` show you):

```bash
sudo git -C /opt/site-hosting fetch
sudo git -C /opt/site-hosting diff HEAD v1.0.0
sudo git -C /opt/site-hosting checkout --detach v1.0.0
```

### 3. rsync and rrsync

Deploys need rsync on the server, and each deploy key's gate needs `/usr/bin/rrsync`, rsync's restricted wrapper, which rsync 3.2.4 and newer install. It is a Python script:

```bash
sudo apt install rsync python3
ls -l /usr/bin/rrsync
```

## Check a site

`site-hosting check example.com` checks the site and its aliases. Omit the name to check them all.
TLS checks use the system trust store and flag certificates with less than 14 days left.
Names must give 200 or redirect directly with 301 to the canonical HTTPS URL.
Header checks report custom CSP settings. The vhost and deploy checks compare the enabled conf,
DEPLOY.json and the served page with deployed files. They never prompt for sudo. If sudo requires
a password, run `sudo -v` in the same server terminal before checking.
Use `--only cert,names,headers` for a workstation or `--json` for an array of results.
Exit 0 means healthy, 1 a difference, 2 an incomplete check (including a skipped privileged area).
Requests on the server use its own DNS and routes. The outside view comes from check-site.yml.

`check` and `apply-conf` read deployed files as the owner of `/var/www/<domain>`, including an
account chosen with `site-setup.sh --user`. When scanning all sites, `apply-conf` skips a missing
site directory or conf. If the owner cannot read the conf, it stops with exit code 2. Check the
owner and permissions on the file and its parent directories.

## Add a site

Run `site-hosting plan example.com`, then `site-hosting add example.com` as the operator on the server.
Omit the domain to select a pending site. Bring up DNS and edge certificates first, using the parking vhost.
Install a recent GitHub CLI from GitHub's apt repository (check `gh variable --help`), configure a GitHub
SSH push key, git user.name and user.email, and use a login session with XDG_RUNTIME_DIR on tmpfs.
Use an account with repository creation, workflow and environment administration rights. Sign out of gh
first and unset token variables. The command uses browser device login and deletes the temporary login
and deploy key directories on exit. Review the file list before publishing and read the Apache diff.
Repositories default to private. Use --public only without --server-notes. Existing site files stay in place.
Run `add`, `new-key` and `apply-conf` in a terminal so sudo can prompt when a command needs it.
With `--server`, SSH provides the server terminal. For an interrupted launch repeat the command
with the same options, even if it already created an empty repository. Use `site-hosting apply-conf`
to review changed vhosts. A site with conf_command prints its own installer for you to run.

`plan`, `add` and `apply-conf` stop if the enabled parking vhost still names the site or an alias.
Apache loads that vhost first, so it would hide the site even after you clear the recorded choices.
Replace `parking` with `site` in the inventory and run
`sudo site-hosting apache install --config sites.yaml --pages ./pages` (omit `--pages ./pages` if no choices remain).
If the installer keeps an edited vhost, remove those names by hand and reload Apache, or review the diff
and repeat the command with `--reinstall 000-parking.conf`. Running `site-apply-conf.sh` by hand skips this check.

### Manual setup

The examples below use `example.com`. Replace it with the site name everywhere.

### 1. Create the deploy user and directory

```bash
sudo /opt/site-hosting/scripts/site-setup.sh example.com --ssh-host <host>
```

`--ssh-host` is the name GitHub connects to, the same value you'll put in `SSH_HOST`. It defaults to the site name. The script:

- creates the user `deploy-example-com`. It can log in with a key only, has no sudo, and isn't in `www-data`.
- creates `/var/www/example.com`, owned by that user with group `www-data`. Directories get mode `2750` and files `0640`.
- generates an SSH key and authorizes it with `restrict`, which turns off forwarding and terminals, and with `site-deploy-gate.sh` as its forced command, so the key can upload into `/var/www/example.com` and do nothing else (see [What a deploy key can do](#what-a-deploy-key-can-do)). It prints the private key once and doesn't store it.
- prints the server's host keys as `known_hosts` lines.

Use one deploy account per site directory. For example, `a-b.test` and `a.b.test` both default to
`deploy-a-b-test`. Give the second site a dedicated account with `--user NAME`. Setup checks
the account's authorized keys before changing ownership, permissions or keys. If a gate names
another directory, setup reports that path and stops. This applies to every mode, including
`--public-key`, even though it only adds a key. A key from before the gate names no directory, so
setup won't gate or replace it while the account owns another directory beside the site's.

If `site-hosting add` stops for this reason, run `site-setup.sh` for the new site with `--user NAME`,
then repeat `add`: it uses the owner of the site's directory.

Running setup again for the same directory resets ownership and modes. Plain setup keeps the
keys, adds the gate to older `restrict` keys and updates the path if the gate script moved.
Changing `--root` changes the destination. To move a site, prepare the new directory with a
separate deploy account and key, update `deploy_path`, `SSH_USER` and `SSH_KEY`, then verify a
deploy to the new directory before retiring the old account. Setup never retargets a gated
key to a different directory.

### 2. Add the secrets in GitHub

In the site repo, open **Settings → Environments → New environment**, name it `production`, and add these secrets from the script's output:

| Secret | Value |
| --- | --- |
| `SSH_HOST` | as passed to `--ssh-host` |
| `SSH_USER` | `deploy-example-com` |
| `SSH_KEY` | the private key, `BEGIN` and `END` lines included |
| `SSH_KNOWN_HOSTS` | the host key lines |
| `SSH_PORT` | only if not 22 |

The site's deploy key belongs in this secret and nowhere else: not in your `~/.ssh`, and not in any other GitHub setting. It is separate from the key you use to push to GitHub and from your own login to the server.

A private repo calling this public workflow needs the default **Settings → Actions → General** setting, which allows all actions and reusable workflows. If you've restricted it, allow `iva2k/site-hosting`.

### 3. Add the workflow and vhost conf to the site repo

A new site: run [`examples/starter/new-site.py`](../examples/starter/README.md), which writes the workflow, the vhost conf
`example.com.conf`, the page, the README with the site's values, and [`examples/AGENTS.md`](../examples/AGENTS.md)
with a `CLAUDE.md`. An existing site: take the files it lacks from the starter's template and fill in its values.

### 4. Deploy

Push to `main`. The Deploy run uploads the site and warns that the vhost conf isn't installed yet.

### 5. Install the vhost conf

```bash
sudo /opt/site-hosting/scripts/site-apply-conf.sh example.com
```

The script:

1. Reads the deployed conf as the site's deploy user.
2. Shows the whole file the first time, and a diff against the installed copy after that.
3. Flags directives that can reach beyond the site.
4. Asks before installing.
5. Installs a root-owned copy in `sites-available`, enables the site, runs `apache2ctl configtest` and reloads Apache. If configtest fails, it puts the previous conf back.

### 6. Route the site in Traefik

Route `example.com` and `www.example.com` to `http://127.0.0.1:880`: add the domain to `apache.domains` in the edge config and deploy it with [`edge/deploy.py`](../edge/README.md). Its certificate comes from the domain's `tls_mode`.

## A second tree for a site

A site repo can deploy a second tree with its own deploy user, such as a private app's code that a service reads through group `www-data`, or pages that another site's vhost serves. Prepare it under a name of its own, with `--no-vhost`:

```bash
sudo /opt/site-hosting/scripts/site-setup.sh example.com-app --ssh-host <host> --no-vhost
```

This makes the user `deploy-example-com-app`, the directory `/var/www/example.com-app` and a gated key, as for a site, and skips the vhost step, since the tree has no conf of its own. In the site repo, put that user's secrets in a second environment, such as `app`, and add a second job to the caller workflow. The job names that environment and leaves out `vhost_conf`:

```yaml
  deploy-app:
    uses: iva2k/site-hosting/.github/workflows/deploy-rsync.yml@v1
    with:
      deploy_path: /var/www/example.com-app
      source: app
      environment: app
    secrets:
      SSH_HOST: ${{ secrets.SSH_HOST }}
      SSH_USER: ${{ secrets.SSH_USER }}
      SSH_KEY: ${{ secrets.SSH_KEY }}
      SSH_PORT: ${{ secrets.SSH_PORT }}
      SSH_KNOWN_HOSTS: ${{ secrets.SSH_KNOWN_HOSTS }}
```

## Shared settings

On web servers, `server install` and the server step of `edge deploy` include the shared settings
in the same review as the checkout. After checkout, `apache install` installs missing settings and
updates unedited copies. It keeps local edits. To replace an edited copy, review
`site-hosting apache status --reinstall static-site.conf` and run
`sudo site-hosting apache install --reinstall static-site.conf`.
You can still review and apply just the shared file with `site-hosting apply-conf --shared`.
After a successful reload this records the file's SHA-256 in `/etc/apache2/site-hosting.json`.
If the file already matches, the command checks Apache's configuration before repairing a missing or stale hash.
Before the first `apache install`, the record can contain just this hash. Use `--port` on that first install
if the parking vhost uses a port other than 880.
The installed copy at /etc/apache2/site-hosting/static-site.conf affects every vhost that includes it.
Put site-specific header overrides after Include and raise HSTS only after a successful renewal.
The installer tests the complete Apache configuration and restores the previous copy on failure.

## Change a vhost conf

Edit the conf in the site repo and push. The deploy run warns **Vhost conf not applied**. Then repeat step 5. Content and `.htaccess` changes don't need this step.

## Rotate a deploy key

Run `site-hosting new-key example.com` with the same login prerequisites as add. It authorizes the
new public key alongside the old one and removes the others only after a successful deploy of main.
After an interruption run `new-key` again to complete rotation.

`new-key` and a resumed `add` use the owner of `/var/www/example.com` for both key changes and the
`SSH_USER` secret. A new site defaults to `deploy-example-com`. Before each key change, the CLI
uses `site-setup.sh --keep-user` to verify ownership and check the account's authorized keys.
A custom account needs an existing key gated to this site. Rotation stops if any key uses a
different gate or has none, since retiring old keys replaces the entire authorized keys file.
If root owns the directory, rotation suggests a setup command only when the default account
name is valid and unused. Verify the site's dedicated account before choosing `--user`.
Recovery commands preserve a custom `--root` directory.
After correcting the account or gate, repeat `new-key` or `add`.

For manual rotation with an external ed25519 key, use `site-setup.sh --public-key FILE`, then
`--only-key FILE` after proving the new key. Include the same `--user NAME` on every manual
command if you chose a custom account. The following command replaces the keys immediately
and generates a new one for the default account.

```bash
sudo /opt/site-hosting/scripts/site-setup.sh example.com --ssh-host <host> --new-key
```

Put the new private key in `SSH_KEY`.

## What a deploy key can do

A site's deploy key is stored in GitHub, so plan for it to leak. `site-setup.sh` authorizes it like this:

```text
restrict,command="/opt/site-hosting/scripts/site-deploy-gate.sh /var/www/example.com" ssh-ed25519 AAAA... github-actions deploy example.com
```

`restrict` turns off forwarding and terminals. `command=` makes sshd run the gate, as the deploy user, whatever command the client asks for. The gate reads the request and lets through only the two commands the deploy workflow runs:

- an rsync upload into `/var/www/example.com` or a directory under it. It runs through `rrsync -wo`, rsync's own restricted wrapper, which allows writing only, inside that directory. Its `-munge` option disables uploaded symlinks (see below).
- `cmp -s -- <file under /var/www/example.com> /etc/apache2/sites-available/<same name>`, the workflow's vhost check.

Everything else is refused with a message (`site-deploy-gate: refused: ...`) and a line in the journal. That includes a shell, any other command, `scp` and `sftp`, a download, and a path outside the site directory. To see the refusals:

```bash
sudo journalctl -t site-deploy-gate
```

Without the gate, a key with `restrict` alone can run any command as the deploy user. Then whoever holds the key can reach whatever every local account can: services on loopback, files every account can read, and the next local privilege escalation.

- **Symlinks don't work in a deployed tree:** otherwise one could make Apache serve any file it can read, other sites' included. The gate stores each uploaded link with `/rsyncd-munged/` before its target, so it leads nowhere. The first deploy through a gate that does this also changes the links already there. The starter's vhost conf follows no symlink either (`Options -FollowSymLinks`, on the site directory as well as on `html/`), which also covers a key without the gate; give an older site's conf the same lines, after two checks. Rewrite rules inside `<Directory>` or in `.htaccess` need symlinks on, and without them Apache answers 403 for everything there: move those rules to the `<VirtualHost>` level first, where they work either way. And `AllowOverride All` or `Options` lets an uploaded `.htaccess` turn symlinks back on: leave `Options` out of `AllowOverride`, and take any `Options` line out of `.htaccess`, or the site answers 500. Commit a copy of the file instead of a link. This applies to a second tree too.
- **Keys made before the gate:** run `site-setup.sh` again. It puts the gate on a key that has `restrict` alone and keeps the key itself, so `SSH_KEY` stays as it is. It leaves lines with other options alone and warns about them. A second run changes nothing.
- **`--no-gate`:** leaves an existing key as it is, and gives a new key `restrict` alone. Use it only for a key that must do more than deploy.
- **A key that may have leaked:** the gate can't undo what the key did before it had one. Rotate the key (`--new-key`), and look over the deploy user's home directory (`~/.ssh`, `~/.bashrc`, `~/.profile`), which a key without the gate could change.
- **A change to the workflow** that runs other commands on the server needs the same change in the gate, or the gate refuses those commands.
- **The deploy user's home** must lie outside the site directory, or an upload could rewrite its `~/.ssh` and get past the gate. A user `site-setup.sh` creates has its home in `/home`; for an existing account given with `--user`, the script checks this and stops.

## Remove a site

```bash
sudo a2dissite example.com && sudo systemctl reload apache2
sudo rm /etc/apache2/sites-available/example.com.conf
sudo userdel -r deploy-example-com
sudo rm -rf /var/www/example.com
```

Then remove the Traefik route and delete the repo's `production` environment.

## Troubleshooting

**`Permission denied (publickey)`.** Check these, then look at `sudo journalctl -u ssh -n 50` on the server for the reason sshd gives:

- `SSH_USER` must be the site's deploy user.
- `SSH_KEY` must hold the whole private key.
- If sshd uses `AllowUsers` or `AllowGroups`, the user must be listed.

**`Host key verification failed`.** The host in `SSH_KNOWN_HOSTS` must match `SSH_HOST` exactly. If the port isn't 22, the lines must start with `[host]:port`. To print them again, rerun `site-setup.sh` with the right `--ssh-host` and `--ssh-port`. If you use `ssh-keyscan` instead, check that it printed key lines and not only `#` comments: the old copy in Windows (`C:\Windows\System32\OpenSSH`) can fail against a recent server with `choose_kex: unsupported KEX method` and print no keys. Use the one in Git Bash or WSL.

**`site-deploy-gate: refused: ...` in a deploy run.** The deploy key asked for something other than the workflow's upload or vhost check. Usually `deploy_path` isn't the directory `site-setup.sh` was run for (`/var/www/<name>`) or a directory under it. `sudo journalctl -t site-deploy-gate` shows what was asked. `refused: /usr/bin/rrsync is missing` means the server needs rsync 3.2.4 or newer (see [rsync and rrsync](#3-rsync-and-rrsync)).

**`Connection timed out`.** See [below](#connection-timed-out).

**rsync `Permission denied`, or Apache returns 403 after a deploy.** Something in the site directory has the wrong owner, group or mode, for example after copying files as root by hand. Rerun `site-setup.sh` to fix it.

**A symlink in the site repo gives 403 or 404, or points to `/rsyncd-munged/...` on the server.** Deploys disable symlinks on purpose (see [What a deploy key can do](#what-a-deploy-key-can-do)). Commit a copy of the file instead.

**A deployed file doesn't change on the site.** Check the rsync output in the run. Files matched by `exclude` aren't uploaded, and server copies of excluded files aren't deleted either.

### Connection timed out

`ssh: connect to host ... port ...: Connection timed out` in the **Connect** step means that packets were dropped before any login. The key and `SSH_KNOWN_HOSTS` aren't involved: a bad key fails at once with `Permission denied`, and a wrong host key with `Host key verification failed`. `Connection refused` is different too: the server answered, but nothing listens on that port.

The workflow already works around the usual causes:

- **One connection for the whole job.** Rate limiters such as `ufw limit ssh`, fail2ban and iptables' `recent` module drop an address that opens several connections in a short time, which shows as a timeout on the second or third one. The **Connect** step opens one connection (OpenSSH's `ControlMaster`), and the upload and the vhost check reuse it. Keepalives every 30 seconds hold it open.
- **Three attempts**, with a 15-second timeout each and 10 seconds between them. GitHub's runners change addresses, and now and then one meets a network drop or a limiter.
- **`SSH_KNOWN_HOSTS` avoids more connections.** Without it, the job runs `ssh-keyscan`, which opens about five of its own. Set the secret.

A firewall rule of your own should count new connections, not traffic: the job is a single connection however much it uploads.

If all three attempts fail, something is blocking the runner. Check in this order:

1. **From your own machine**, is the port reachable at all? If this hangs too, the cause is the server or its network, not GitHub:

   ```bash
   nc -vz <host> <port>
   ssh -v -o ConnectTimeout=10 <you>@<host> true
   ```

2. **The provider's firewall.** If your address connects and the runner's doesn't, look for a cloud firewall or security group that allows only some addresses. It is set in the provider's console, and no command on the server shows it. GitHub publishes its runners' ranges:

   ```bash
   curl -s https://api.github.com/meta | jq -r '.actions[]'
   ```

3. **fail2ban.** It writes firewall rules of its own, even when `ufw status` says `inactive`, and a ban that drops packets looks like a timeout. In its default `normal` mode the `sshd` jail counts only failed logins, which a working deploy doesn't have. In `aggressive`, `ddos` or `extra` mode it also counts connections closed before login, such as those of `ssh-keyscan`, and can ban a runner. Bans often last only 10 minutes, so the list may be empty by the time you look; check the mode too:

   ```bash
   sudo fail2ban-client status sshd
   sudo grep -rE 'mode|maxretry|bantime|findtime' /etc/fail2ban/jail.local /etc/fail2ban/jail.d/
   ```

   Set the jail back to `normal`, or add GitHub's ranges to `ignoreip`. `normal` is the cleaner fix.

4. **What sshd saw** when the job ran:

   ```bash
   sudo journalctl -u ssh --since '2 hours ago' | tail -40
   ```

   `Accepted publickey for deploy-...` means that the connection arrived, and the cause is elsewhere. No line from an unknown address at that time means that it was dropped on the way: go back to 2 and 3.

For more detail, set the variable `DEPLOY_SSH_DEBUG` to `1` in the site repo, or rerun the job with debug logging. The step **Connect, upload and check the vhost conf** then shows the expected and live host key fingerprints and a verbose log of the last attempt. It runs `ssh-keyscan`, whose extra connections can themselves trip a rate limiter or an `aggressive` fail2ban jail, so unset the variable when you're done.
