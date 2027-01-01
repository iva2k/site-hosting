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
- Port 80 for the hub's certificates: its own, or passed on by the [edge](../edge/README.md) (see
  [Certificates](#certificates)).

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
  acme: { email: you@example.org, port: 881 }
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
| `acme` | How the hub gets its certificates: `email` for the account at Let's Encrypt, and `port` (default 80) where it answers the check. By setting it you accept Let's Encrypt's terms. `server` names another ACME server |
| `certificate` | Instead of `acme`: show one certificate of the edge on the same server. See [Certificates](#certificates) |
| `accounts` | Logins that send through a relay of their own, such as a server's alerts |
| `directory` | Default `/srv/mail` |

| On a relay | |
| --- | --- |
| `host`, `port`, `user`, `secret` | How to log in. `secret` is the password's name, never the password |
| `sender` | The relay sends only as this address, so the hub rewrites the sender. Only for `accounts` |
| `spf` | What the relay wants in a domain's SPF record |
| `max_domains` | How many domains the plan allows. More are refused |
| `api`, `api_secret` | Lets `mail check` and `mail sender` ask the relay. Only SMTP2GO (`smtp2go`) is supported |

Two relays can use different logins on the same host and port. The hub then selects the login by sender.
An address listed in `mail.accounts` takes precedence over its domain.

Then list what to do outside:

```bash
site-hosting needs --config sites.yaml
```

It prints the ports to open and the records to create, as JSON. The DKIM and return-path records come from the relay: see
[Add a domain at the relay](#add-a-domain-at-the-relay). The SPF and DMARC values are a start: tighten
DMARC once its reports show only your own mail.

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

1. Run `mail status` first. A file is taken over when the new one has all its settings. Any other file stays.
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
sudo site-hosting mail alias add server@example.com you@example.com    # a copy, when server@ is a mailbox
sudo site-hosting mail alias list
```

- `add` and `password` ask for the password. A script can pipe it in as one line.
- **The catch-all** takes mail to every address of a domain that nothing else takes. `mail@` becomes it when the domain
  has none. `--catch-all` gives it to another mailbox, and `--no-catch-all` leaves the domain without one.
- A receive-only alias needs its catch-all by hand, as `@example.net` above.
- An alias can deliver only to a domain where the hub already has a mailbox or alias. Forwarding outside the hub
  keeps the original sender, who has no relay here. `mail check` lists existing aliases with outside targets.
- **A copy of a mailbox's mail:** when the alias is a mailbox, it keeps its mail and the other one gets a copy. Use it for
  a mailbox that only a program logs in to, so that someone reads the bounces. `mail alias delete` (or `del`) ends the copies, and
  so does deleting either mailbox. An alias that would lead back to itself is refused.
  That counts tags too: mail to `server+tag@` goes to a line of its own if there is one, else to the targets of
  `server@` with the tag added. No change may stop mail that arrives today:
  a copy or a deletion after which it would go round without end is refused as well.
- A login sends only as its own address and its aliases, not as every address of the catch-all. A mailbox that gets
  copies counts as an alias here: its login can also send as the mailbox that it gets them from.

**Mail apps:** IMAP `imap.example.com` port 993 with SSL/TLS. SMTP `smtp.example.com` port 465 with SSL/TLS, or 587 with
STARTTLS. The user name is the whole address. Most apps guess these names from the address. `mail.example.com` works for
both. With `certificate` instead of `acme`, use the name in `mail.host` everywhere.

## Add a domain at the relay

A relay sends only for domains that it has verified. For a relay with `api`, any machine with the inventory and the API key
can do it:

```bash
site-hosting mail sender add example.com --config sites.yaml --secrets secrets.yaml      # takes a sender domain of the plan
site-hosting mail sender verify example.com --config sites.yaml --secrets secrets.yaml   # once its records are in DNS
site-hosting mail sender show example.com --config sites.yaml --secrets secrets.yaml     # changes nothing
```

1. Give the domain `mail: send-receive` in the inventory.
2. Run `add`, and create the two CNAME records that it prints. It refuses when all `max_domains` are in use.
3. Run `verify` once public DNS has them. Wait for exit code 0 before you send from the domain.

Each prints JSON: `relay`, `domain`, `added`, `verified` (`dkim`, `return_path`), `records` and `sender_domains` (`used`,
`limit`). The exit code is 0 once the relay verified both records, 1 until then, and 2 after an error. `add` and `verify`
are safe to repeat. SMTP2GO's third record, for tracking links and opens, isn't needed to send and isn't listed. The API
key needs `/domain/view`, `/domain/add` and `/domain/verify`. No command removes a domain from the relay.

## Certificates

Mail apps connect to `imap.` and `smtp.` of the address's own domain, and refuse a certificate without that name. So the
hub has one certificate for each domain with mailboxes, for `mail.`, `imap.` and `smtp.`, and one for its own name. It
shows the one that an app asks for. Other mail servers use only the MX, so that stays `mail.host` for every domain.

The hub gets them itself with certbot, in a container that runs only for that moment, and keeps them in
`/srv/mail/certs`. Let's Encrypt checks each name over port 80, so:

1. Create the address records that `site-hosting needs` lists.
2. **When the mail server has port 80 to itself,** leave out `port`, and open port 80.
   **When an edge has port 80,** set `mail.acme.port` to a free port below 1024 that the server reserves
   for root. Otherwise another local account could answer while certbot is idle and obtain certificates for your
   names. Forward the checks to the same port on the mail server:

   ```yaml
   acme_passthrough:
     - url: http://127.0.0.1:881 # or the mail server's address on a private network
       labels: [mail, imap, smtp]
   ```

   Deploy the edge before you install the hub.
   [More about this setting](../edge/README.md#certificates-that-another-service-gets-itself).
3. Run `mail install`. It gets what is missing, and deletes the certificates of domains that left the inventory. When one
   domain fails, the others go on, and it exits 1.

To try it without using up Let's Encrypt's limits, first set `server:
https://acme-staging-v02.api.letsencrypt.org/directory`. Apps don't trust those certificates. Take the line out and run
`mail install` again to replace them all.

`site-hosting-mail-certs.timer` renews twice a day, which does nothing until a certificate is in its last third. Then it
looks at what the hub really shows on ports 993 and 465. It mails `warn_to`, at most once a day, when a renewal failed or a
certificate has under 21 days left. That mail starts inside the hub, so it goes out even when a certificate has expired.
Run it by hand with `sudo site-hosting mail certs`.

**The edge's certificate instead:** a hub on the edge's server can show one certificate from the edge's store, for one
name or a wildcard. Apps must then use that name:

```yaml
mail:
  certificate: { volume: site-edge_traefik-letsencrypt, file: acme-le-dns-cloudflare.json, domain: example.com }
```

To change to `acme` later, replace the line and run `mail install`. The hub keeps the old certificate until it has one for
its own name.

## 5. Check

```bash
site-hosting mail check --config sites.yaml --secrets secrets.yaml [domain ...]
```

It changes nothing, and needs no sudo for a user in the group `docker`. For each domain it compares the mailboxes, the
catch-all and the relay route with the inventory. It looks at the certificates that the hub shows. It asks public DNS for the addresses and the
MX, SPF and DMARC records, and the relay for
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
| `/srv/mail` | The hub, for root only: `config` (password hashes, aliases, relay logins), `mail-data`, `mail-state` (the queue), `mail-logs`, `certs` (certificates and their keys), and `compose.yaml` |
| `/etc/site-hosting/mail.json` | What the last install wrote, without secrets |
| `/etc/systemd/system/site-hosting-mail-*` | The timers: stuck mail, and certificates |

Back up `config` and `mail-data`. To stop the hub: `sudo docker compose -f /srv/mail/compose.yaml stop`.
