# Architecture

Status: decided on 2026-12-29 ([#097]). [#103] to [#105] bring in the core, the parts edge and web, and the inventory
with several servers. [#098] brings in the mail part, and [#106] its certificates. [#100] lets the edge send each
domain to the server that has its website.

A domain usually needs a website and mail, often on different servers. The package has three parts, and each server
installs only the ones it needs and holds only their secrets.

| Part | What it does | Code |
| --- | --- | --- |
| **edge** | Traefik: website certificates, and a route to the server that has each site | `edge_*.py`, `edge/` |
| **web** | Apache, site deploys, parking pages, the checks of a site | `apache.py`, `operations.py`, `checks.py`, `agents.py`, `web_server.py`, `scripts/` |
| **mail** | A docker-mailserver hub: mailboxes, relays, a certificate per domain | `mail_*.py`, `mail/` |
| **core** | What the parts share | below |

## Rules

1. A part imports the core, never another part. The core imports no part. Only `cli.py` knows them all.
2. One inventory describes the servers, their parts, and each domain's web and mail. It comes from the client on each
   run and is never stored on a server for later.
3. A part says what it needs from outside, and the client provides it: DNS records, open ports and secrets. The package
   never changes DNS or a firewall.
4. Every part can be installed, shows what an install would change without changing it, and can be checked.
5. A command shows a change and asks before it makes it. A file that the operator changed stays, unless they name it.

## The core

Only what two parts really use. The rest of the working edge and Apache code stays where it is.

| Shared piece | Module | Used by |
| --- | --- | --- |
| Inventory | `sites.py` | all |
| SSH: tools, key login, a script in one session | `ssh.py`, `session.py`, `login.py`, `remote.py` | the server step of every part |
| Questions on the terminal | `ask.py` | all |
| The server step: packages, and the checkout in `/opt/site-hosting`. A part adds its own setup with a `Step` | `server.py` | all |
| Show a diff, write a file or a record in one step. Web also uses the rollback | `files.py` | web, mail |

The edge keeps its own way to compare and push files (`edge_diff.py`, `edge_upload.py`) and its list of deployed servers
(`edge_records.py`): it works over SSH from the workstation, and nothing else does it like that. Apache's record keeps
its format and place, `/etc/apache2/site-hosting.json`.

## The inventory

Today's form stays valid, with the same meaning: one `server`, with edge and web.

With several servers, `servers` takes the place of `server`:

```yaml
servers:
  router:
    host: example.com # where GitHub or the operator reaches it by SSH, as today
    ssh: router
    parts: [edge]
    address: 192.0.2.1 # where its requests to the other servers come from
  web1:
    host: web1.example.com
    parts: [web]
    address: 192.0.2.10 # where the edge reaches Apache; not needed when edge and web share a server
    port: 880 # the default
  mail1:
    host: mail1.example.com
    parts: [mail]

domains:
  - name: example.com
    tls_mode: http-01
    web: web1 # only needed when several servers have the part; the same for edge
    site: { name: Example, repo: example/site }
    mail: send-receive # or receive-only, or none; without it the mail part leaves the domain alone
  - name: example.net
    alias_of: example.com
    mail: receive-only # an alias receives into its primary domain's mailbox

mail:
  server: mail1
  host: mail.example.com # the MX of every domain
  relay: relay1 # a domain can name another one
  warn_to: you@example.org # gets a mail when messages are stuck or a certificate runs out
  acme: { email: you@example.org, port: 881 } # the edge forwards checks to a port reserved for root
  accounts:
    - { address: alerts@example.com, relay: relay1 } # logins that aren't a domain's mailboxes, such as a server's alerts

relays:
  relay1:
    host: smtp.example.org
    port: 587
    user: hub
    secret: relay1-password # the secret's name, never its value
    max_domains: 5
    spf: include:spf.example.org # optional: what the relay wants in the SPF record
    api: smtp2go # optional: check the domain at the relay
    api_secret: relay1-api
```

- `web` and `edge` sit on the domain, not in `site`, because a parked domain needs a server too. An alias has its
  primary domain's servers.
- `address` is a server's IPv4 address on the network between the edge and the web servers. A web server with one needs an
  edge with one too. On a server that has both parts, Apache stays on loopback, for its own edge alone, and `apache.url`
  in the edge config names its port.
- The edge talks plain HTTP to a web server, so that network must be private: a LAN, a provider's private network or a
  VPN such as WireGuard. Never use a public address.
- A relay can have a `sender`, the only address that it sends as. The hub then rewrites the sender, so only `accounts`
  can use it. [mail-setup.md](mail-setup.md) explains every field.
- `certificate` instead of `acme` shows one certificate from the store of an edge on the same server, as hubs did before.
- There is one mail hub. A second one would be a new field on the domain, which breaks nothing.
- Refused, with the line number: `server` next to `servers`, an unknown server or relay, a server without the part that
  a domain needs, a domain that doesn't say which of several servers it uses, and more domains on a relay than it allows.
- Routes to other machines on the LAN and the ACME settings stay in the edge config.

## What a part needs from the client

`site-hosting needs --config FILE` prints JSON and connects to nothing. Fields may be added later, never changed.

```json
{
  "version": 1,
  "servers": {
    "mail1": {
      "host": "mail1.example.com",
      "ports": [{ "port": 993, "protocol": "tcp", "from": "any", "part": "mail" }],
      "secrets": ["relay1-password", "relay1-api"]
    }
  },
  "dns": [
    { "name": "example.com", "type": "A", "server": "router", "part": "edge" },
    { "name": "example.com", "type": "MX", "value": "10 mail.example.com", "part": "mail" }
  ]
}
```

- An address record names a server, since the package doesn't know public addresses. `A` stands for `AAAA` too, where the
  server has IPv6. In an inventory with a single `server`, its name is `server`.
- `from` is `any`, or `edge` for a port that only the edge's server needs to reach. Apache on a server without an edge
  refuses everyone else too.
- Port 22 stands for the server's SSH port, which GitHub uses to deploy sites.
- The DKIM and return-path records come from the relay, which makes them up. `mail check` reads them from its API and
  shows them; without an API the operator copies them.

**Secrets:** the inventory holds their names. A command that needs values takes `--secrets FILE`, a private file of
`name: value` lines on the server where it runs. It reads only the names it needs, and never prints a value, puts one
on a command line or sends one over SSH. The edge keeps `--env-file`.

## Commands

No command is renamed, and none gets a second name.

| | Install | Show changes | Check |
| --- | --- | --- | --- |
| Server | `server install NAME` (new) | asks before each change | `server status` |
| edge | `edge deploy`, `edge certs prune` | `edge diff` | `check --only cert,names`, `edge certs` |
| web | `apache install` | `apache status` | `apache test`, `check` |
| mail | `mail install` | `mail status` | `mail check` |

- `server install NAME --config FILE` runs from the workstation. It installs the packages and the checkout for the parts
  that the inventory gives that server. On a server with web it installs Apache's settings too.
- `edge deploy` still does the server step first on a server that has both edge and web, so a deploy there stays one
  command. On a server without web it leaves Apache alone. The edge sends each domain to the Apache on its own server, or
  to the `address` of the server that has the website. Without an `address`, `apache.url` in the edge config can name
  one other server for all domains.
- The mail commands run on the mail server with sudo, as `apache` does. Beside those above: `mail certs`,
  `mail mailbox` and `mail alias`.

## On the mail server

| Path | What |
| --- | --- |
| `/srv/mail` (or `mail.directory`) | mail, accounts, relay files and certificates; root only |
| `/etc/site-hosting/mail.json` | the record of the files that the package wrote |
| `site-hosting-mail-*.timer` | warn about stuck mail, and renew certificates |

A hub that exists already is taken over in place: the same folder, accounts and passwords.

## What stays with the client

The domain list and the secrets' values, DNS changes, firewalls, a server's own outgoing alerts, backups, and workflows
that combine these, such as moving a domain's mail.
