# Mail setup

The mail part runs one [docker-mailserver](https://docker-mailserver.github.io/docker-mailserver/latest/) container, the
hub: Postfix, Dovecot, rspamd and fail2ban. It receives mail for all your domains and holds their mailboxes. It sends
through relays, since most home and cloud networks can't deliver mail themselves. The design is in
[architecture.md](architecture.md).

The package never changes DNS, a firewall or a relay's account. It tells you what they need.

## What you need

- A server with Debian or Ubuntu, and Docker 26 or newer with its compose plugin. Ports 25, 143, 465, 587 and 993 must be
  free.
- An account at a relay that takes STARTTLS, usually on port 587. docker-mailserver supports no other kind.
- A certificate for the hub's name in the store of the [edge](../edge/README.md) on the same server, for example a
  wildcard one.

## 1. Describe it in the inventory

Add to the [site inventory](../README.md#site-inventory):

```yaml
domains:
  - name: example.com
    mail: send-receive
  - name: example.net
    alias_of: example.com
    mail: receive-only
  - name: example.org
    mail: none

mail:
  host: mail.example.com
  relay: relay1
  warn_to: you@example.org
  certificate: { volume: site-edge_traefik-letsencrypt, file: acme-le-dns-cloudflare.json, domain: example.com }
  accounts:
    - { address: alerts@example.com, relay: relay2 }

relays:
  relay1:
    host: smtp.example.org
    port: 587
    user: hub
    secret: relay1-password
    spf: include:spf.example.org
    max_domains: 5
    api: smtp2go
    api_secret: relay1-api
  relay2: { host: smtp.example.net, port: 587, user: me@example.net, secret: relay2-password, sender: me@example.net }
```

| On a domain | |
| --- | --- |
| `mail: send-receive` | It has mailboxes, and sends through its relay: `relay: NAME`, or the one under `mail` |
| `mail: receive-only` | It never sends. An alias receives into its primary domain's mailboxes |
| `mail: none` | It has no mail. Its DNS records say so, so that nobody can forge its addresses |
| no `mail` | The mail part leaves the domain alone |

| Under `mail` | |
| --- | --- |
| `server` | With several servers: the one with the part `mail`. Not needed when only one has it |
| `host` | The hub's name, which is the MX of every domain |
| `relay` | The relay of the domains that name none |
| `warn_to` | Gets a mail when messages are stuck. Use an address outside this hub |
| `certificate` | The Docker volume and file of the edge's certificate store, and the domain of the certificate in it |
| `accounts` | Logins that send through a relay of their own, such as a server's alerts |
| `directory` | Default `/srv/mail` |

| On a relay | |
| --- | --- |
| `host`, `port`, `user`, `secret` | How to log in. `secret` is the password's name, never the password |
| `sender` | The relay sends only as this address, so the hub rewrites the sender. Only for `accounts` |
| `spf` | What the relay wants in a domain's SPF record |
| `max_domains` | How many domains the plan allows. More are refused |
| `api`, `api_secret` | Lets `mail check` ask the relay. Only SMTP2GO (`smtp2go`) is supported |

Then list what to do outside:

```bash
site-hosting needs --config sites.yaml
```

It prints the ports to open and the records to create, as JSON. The DKIM and return-path records come from the relay when
you add the domain there. The SPF and DMARC values are a start: tighten DMARC once its reports show only your own mail.

## 2. Write the secrets

On the mail server, in a file that only its owner can read (`chmod 600`):

```yaml
relay1-password: "..."
relay1-api: "..."
relay2-password: "..."
```

The commands read only the names they need. They never print a value or put one on a command line.

## 3. Install

`site-hosting server install NAME --config sites.yaml` from your workstation installs the packages and this repo. The
rest runs on the mail server. `-` reads the inventory from stdin.

```bash
sudo site-hosting mail status --config sites.yaml --secrets secrets.yaml
sudo site-hosting mail install --config sites.yaml --secrets secrets.yaml
```

`status` shows what `install` would change, and the hub's state. It exits 0 when everything matches, 1 when there is work
to do, and 3 when the only differences are files that you changed. `install` keeps those files, shows the difference, and
exits 3. To replace one, name it: `--reinstall postfix-main.cf`.

docker-mailserver doesn't start without a mailbox, so the first `install` of a new hub asks for one:

```bash
sudo site-hosting mail mailbox add mail@example.com
sudo site-hosting mail install --config sites.yaml --secrets secrets.yaml
```

Run `install` again after any change to the inventory or the secrets. It creates the container again only when it must.
That takes less than a minute, and other mail servers try again.

### Take over a hub that runs already

A docker-mailserver hub keeps its mail, mailboxes, aliases, passwords and queue when `mail.directory` names its folder
and the folder has this layout: `config`, `mail-data`, `mail-state` and `mail-logs`, mounted as in
[mail/compose.yaml](../mail/compose.yaml).

1. Run `mail status` first. Files that differ only in comments are taken over. It keeps any other file that differs.
   Compare it, and move your setting to the inventory or name the file in `--reinstall`.
2. Run `mail install`. It creates the container again, once.
3. Turn off your own timers and scripts for the hub.

A container `mailserver` that doesn't belong to the Docker Compose project `mail` is refused: remove the container
first. Its folders stay.

## 4. Mailboxes and aliases

```bash
sudo site-hosting mail mailbox add you@example.com
sudo site-hosting mail mailbox password you@example.com
sudo site-hosting mail mailbox delete you@example.com       # keeps its mail; --delete-mail deletes that too
sudo site-hosting mail mailbox list
sudo site-hosting mail alias add info@example.com you@example.com
sudo site-hosting mail alias add @example.net mail@example.com
sudo site-hosting mail alias list
```

- `add` and `password` ask for the password. A script can pipe it in as one line.
- **The catch-all** takes mail to every address of a domain that nothing else takes. `mail@` becomes it when the domain
  has none. `--catch-all` gives it to another mailbox, and `--no-catch-all` leaves the domain without one.
- A receive-only alias needs its catch-all by hand, as `@example.net` above.
- A login sends only as its own address and its aliases, not as every address of the catch-all.

**Mail apps:** IMAP `mail.host` port 993 with SSL/TLS. SMTP `mail.host` port 465 with SSL/TLS, or 587 with STARTTLS. The
user name is the whole address.

## 5. Check

```bash
site-hosting mail check --config sites.yaml --secrets secrets.yaml [domain ...]
```

It changes nothing, and needs no sudo for a user in the group `docker`. For each domain it compares the mailboxes, the
catch-all and the relay route with the inventory. It asks public DNS for the MX, SPF and DMARC records, and the relay for
DKIM, the return path and the month's usage. It names each record that is missing. It exits 1 when something differs, and 2
when something couldn't be checked.

## Stuck mail

Postfix takes a message and then tries the relay for 5 days, so a relay that refuses your mail shows nowhere else.
`site-hosting-mail-watch.timer` looks at the queue every 30 minutes. While a message waits for over an hour it mails
`warn_to`, at most once a day, and through a relay that works, if there is one. `journalctl -u site-hosting-mail-watch`
has every run.

## Files on the server

| Path | What |
| --- | --- |
| `/srv/mail` | The hub, for root only: `config` (password hashes, aliases, relay logins), `mail-data`, `mail-state` (the queue), `mail-logs`, and `compose.yaml` |
| `/etc/site-hosting/mail.json` | What the last install wrote, without secrets |
| `/etc/systemd/system/site-hosting-mail-watch.*` | The timer |

Back up `config` and `mail-data`. To stop the hub: `sudo docker compose -f /srv/mail/compose.yaml stop`.
