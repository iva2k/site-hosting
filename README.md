# site-hosting

Shared hosting for domains: static sites and mail. The sites are static files that Apache serves from one server behind Traefik. Sites are published from GitHub Actions with rsync over SSH; Traefik terminates TLS and routes each domain to Apache. Each site repo keeps its own content and vhost conf. This repo holds the workflows they call, the server scripts they share, and the edge stack in front of them. Nothing server-specific lives here: the server's own edge config and secrets stay with whoever runs it.

## Install

On a workstation with Python 3.10 or newer and [pipx](https://pipx.pypa.io/stable/installation/), run

```bash
pipx install iva2k-site-hosting
site-hosting --version
site-hosting --help
```

To try a reviewed commit before release, use `pipx install git+https://github.com/iva2k/site-hosting@<commit>`.
The installed edge command looks for config.yaml, .env and servers.json under %APPDATA%/site-hosting
on Windows or $XDG_CONFIG_HOME/site-hosting (default ~/.config/site-hosting) on Unix.
A checkout keeps them under edge/. Try the renderer with
`site-hosting edge deploy server --config tests/edge.yaml --render-only out`.

On Debian and Ubuntu the server step installs python3-yaml and links /usr/local/bin/site-hosting
to the root-owned checkout's bin/site-hosting. No pip, virtual environment or development tools are needed there.

## Site inventory

Copy [sites.EXAMPLE.yaml](sites.EXAMPLE.yaml) to /etc/site-hosting/sites.yaml, or pass
`--config FILE` (use `-` for stdin) to `site-hosting sites`. Keep secrets out of this list.
The list belongs to whoever runs `site-hosting`: write it by hand, or generate it from your own data and pass it to
each command that needs it. A command never guesses names, so `site-hosting apache test` stops without a list.
`server.host` is the SSH host GitHub reaches. `ssh` selects a workstation alias.
With several servers, write `servers` instead of `server`: a name for each, with the same fields and its `parts`, `edge`
(Traefik), `web` (Apache) and `mail`. Where several servers have a part, a domain says which it uses with `web: NAME` or
`edge: NAME`. An alias has its primary domain's servers. [docs/architecture.md](docs/architecture.md#the-inventory)
shows an example. When the edge and a website are on different servers, give both an `address` on a private network
between them. A command that runs on one of several web servers takes `--as NAME`; `--server` passes it on.
`site-hosting server install NAME` sets up one server for its parts, and `site-hosting needs` lists the ports and DNS
records they need. See [Once per server](docs/server-setup.md#once-per-server).
Use `alias_of` for redirects and `www: false` for a single hostname.
For parked names, set `server.parking` for the fallback or `parking` on an individual primary domain
without a site. Aliases use their primary domain's choice. See [Parking pages](docs/server-setup.md#parking-pages)
for the HTML files and installation commands.
For the edge, keep `--config` for the edge settings and add `--sites FILE` to supply
Apache domains from the inventory. Without a list the edge still reads `apache.domains`.

Run `site-hosting check [domain ...]` for all five checks or select areas with
`--only cert,names,headers`. See [Check a site](docs/server-setup.md#check-a-site).

The server operator can run `site-hosting plan`, `add`, `apply-conf` and `new-key`.
See [Add a site](docs/server-setup.md#add-a-site) for login, permissions and manual setup.
Use `site-hosting agents web --server-notes notes.md --set HOST=example.com` to refresh
the shared instructions and expand `{{HOST}}` in local notes. Add `--check` for a read-only comparison.

Pass `--server SSH-NAME` to `check`, `add`, `new-key` or `apply-conf` to run the server checkout.
The local inventory travels in the SSH command. Notes paths are on the server. A terminal allows
interactive review. With `--json` or redirected input the command uses batch mode and exits 2
when it would need a prompt. For example, run
`site-hosting check --server example --config sites.yaml --only cert,names,headers --json`.

To configure SSH, run `site-hosting server init example --host example.com --user operator`.
Review the proposed Host block. Compare SSH's fingerprint against the server console before accepting.
Use `site-hosting server status example` for a read-only batch login test. Unlock passphrase-protected
keys in your SSH agent before using batch commands.

For mail, see [Mail setup](docs/mail-setup.md): one hub for all domains, its mailboxes, and what DNS and the relays need.

## What's here

| Path | What it is |
| --- | --- |
| [`.github/workflows/deploy-rsync.yml`](.github/workflows/deploy-rsync.yml) | Reusable workflow that site repos call to deploy |
| [`.github/workflows/check-site.yml`](.github/workflows/check-site.yml) | Reusable workflow that compares a live HTTPS response with a file at the deployed commit |
| [`scripts/site-setup.sh`](scripts/site-setup.sh) | Server: creates or repairs a site's deploy user, directory and SSH key |
| [`scripts/site-deploy-gate.sh`](scripts/site-deploy-gate.sh) | Server: each deploy key's forced command, which lets through only the workflow's upload into the site's directory and its vhost check |
| [`scripts/site-apply-conf.sh`](scripts/site-apply-conf.sh) | Server: installs a site's vhost conf after you've reviewed it |
| [`examples/starter/`](examples/starter/README.md) | `new-site.py` and its template: a new site repo with its page, vhost conf, deploy and live check workflows, AGENTS.md and a backlog of the launch steps |
| [`examples/AGENTS.md`](examples/AGENTS.md) | Instructions for coding agents in site repos: the shared part above its "This server" marker, which each site repo keeps unchanged and completes with its own server section |
| [`docs/server-setup.md`](docs/server-setup.md) | Server prerequisites, adding a site or a second tree, key rotation, what a deploy key can do, troubleshooting |
| [`docs/mail-setup.md`](docs/mail-setup.md) | The mail hub: inventory, install, takeover of a running hub, mailboxes, checks |
| [`docs/architecture.md`](docs/architecture.md) | The parts (edge, web, mail) and their shared core, the inventory with several servers, and what is planned |
| [`mail/`](docs/mail-setup.md) | The mail hub: its docker-mailserver container, fixed settings and timer |
| [`edge/`](edge/README.md) | The edge: Traefik with Let's Encrypt (HTTP-01 and DNS-01), routes to Apache and LAN hosts, and `deploy.py`, which sets up the server over SSH (key login, packages, Apache's port, `/opt/site-hosting`) and then renders and pushes the edge from an instance config (`--config`, `--env-file`) |

## How it fits together

- **One deploy user per site.** Each site has its own user, such as `deploy-example-com`. It has no sudo and isn't in the `www-data` group. The site's directory `/var/www/example.com` belongs to that user with group `www-data` and mode `2750`. Apache reads it through the group, and other sites' deploy users can't read it at all. A leaked key from one site's repo can change only that site.
- **A deploy is an rsync.** The site repo is copied into its directory. Nothing runs as root.
- **A deploy key can only upload.** Its forced command, `site-deploy-gate.sh`, lets through an rsync upload into the site's directory, through rsync's restricted wrapper `rrsync`, and the workflow's vhost check. It refuses and logs anything else, such as a shell.
- **Vhost confs are reviewed, not deployed.** Anyone who can edit a vhost conf can run commands as root (through piped logs, for example). So Apache doesn't read confs from the deployed tree. An admin reviews each change and installs a root-owned copy with `site-apply-conf.sh`. Until then, every deploy shows a warning that the conf isn't applied. Content and `.htaccess` changes take effect immediately.
- **Nothing server-specific lives here.** Host names, users, keys and paths all come from the calling repo.

## Use it from a site repo

Start a new site with [`examples/starter/new-site.py`](examples/starter/README.md). Its workflow, `.github/workflows/deploy.yml` in the site repo, calls this one:

```yaml
jobs:
  deploy:
    uses: iva2k/site-hosting/.github/workflows/deploy-rsync.yml@v1
    with:
      deploy_path: /var/www/example.com
      vhost_conf: example.com.conf
    secrets:
      SSH_HOST: ${{ secrets.SSH_HOST }}
      SSH_USER: ${{ secrets.SSH_USER }}
      SSH_KEY: ${{ secrets.SSH_KEY }}
      SSH_PORT: ${{ secrets.SSH_PORT }}
      SSH_KNOWN_HOSTS: ${{ secrets.SSH_KNOWN_HOSTS }}
```

The secrets live in the site repo's `production` environment. GitHub still requires the caller to name each one under `secrets:`; any secret left out reaches the workflow as an empty string.

### Inputs

| Input | Default | Meaning |
| --- | --- | --- |
| `deploy_path` | required | Absolute directory on the server, such as `/var/www/example.com` |
| `source` | `.` | Directory of the repo whose contents are uploaded. If it's a subdirectory, the runner checks out only it (plus files at the repo root), so a repo can keep private files next to its site. |
| `exclude` | none | Extra rsync exclude patterns, one per line. `.git`, `.github`, `.DS_Store` and `Thumbs.db` are always excluded. |
| `vhost_conf` | none | The site's conf, relative to `source`. After the upload the job warns if it differs from the installed copy. |
| `stamp_file` | none | Writes a JSON stamp (`sha`, `ref`, `time`, `run_url`, `repository`) at this path, relative to `source`, and uploads it with the site. Keep it outside the DocumentRoot. |
| `environment` | `production` | GitHub environment holding the secrets |

### Secrets

| Secret | Value |
| --- | --- |
| `SSH_HOST` | Server host name or IP |
| `SSH_USER` | The site's deploy user |
| `SSH_KEY` | That user's private key |
| `SSH_KNOWN_HOSTS` | The server's host keys, as printed by `site-setup.sh`. If it's missing, the job trusts whatever key the server presents, warns about it, and opens several more connections to ask for the keys. |
| `SSH_PORT` | Optional, if not 22 |

### Variables

| Variable | Value |
| --- | --- |
| `DEPLOY_SSH_DEBUG` | Optional, in the site repo or its environment. `1` adds to the log of the step **Connect, upload and check the vhost conf**: host key fingerprints, expected and live, and a verbose log of the connection. Rerunning a job with debug logging does the same. The log can show the server's address, so unset it when you're done. |

### The SSH connection

The job opens one SSH connection and every step reuses it. It tries up to 3 times, 15 seconds each and 10 seconds apart, so a dropped connection doesn't fail the deploy; a refused key or a wrong host key stops it at once. If it still can't connect, see [Connection timed out](docs/server-setup.md#connection-timed-out).

## Check the live site

**Check live site** runs separately after a successful **Deploy** on `main`. A green deploy and a red check mean the upload succeeded but the runner couldn't get the expected page over HTTPS. The check changes nothing on the server and rolls nothing back.

In the site repo, add `.github/workflows/check-site.yml`. Set `workflows` to the deploy workflow's `name`, `url` to the canonical URL that returns HTTP 200 directly, and `file` to the matching file **from the repo root** (for example, `web/html/index.html` for a site in `web/`). The [starter](examples/starter/template/repo/.github/workflows/check-site.yml) checks after successful deployments when the repository variable `LIVE_CHECK` is `on`. Set it after opening the site from outside. Manual checks always work.

```yaml
name: Check live site

on:
  workflow_run:
    workflows: [Deploy]
    types: [completed]
    branches: [main]
  workflow_dispatch:

permissions:
  contents: read

jobs:
  check:
    if: github.event_name == 'workflow_dispatch' || (vars.LIVE_CHECK == 'on' && github.event.workflow_run.conclusion == 'success')
    concurrency:
      group: check-live-site
      cancel-in-progress: true
    uses: iva2k/site-hosting/.github/workflows/check-site.yml@v1
    with:
      url: https://www.example.com/
      file: html/index.html
      ref: ${{ github.event.workflow_run.head_sha || github.sha }}
```

The check needs no secrets or SSH. It checks out only `file` at the deploy's commit and compares the response body byte for byte, without following redirects. It tries up to five times, waiting ten seconds between attempts. Open the job summary for the URL, commit and each attempt's result. The final error identifies a DNS, connection or certificate failure, a response that didn't arrive in time, an unexpected redirect or HTTP status, or content that differs from the commit.

A newer check cancels a running one. To check again without uploading, use **Actions → Check live site → Run workflow**. A manual run compares against the selected ref, which may have moved since the last successful deploy.

## Develop

Run ./code in Bash or .\code in PowerShell or cmd. It creates .venv, installs the editable package
and dev group, and opens VS Code with that environment active. Use --no-open for setup alone or
--setup to reinstall. A change to pyproject.toml triggers the next install automatically.
On Windows, setup adds a missing `python3.exe` alongside `python.exe` in `.venv\Scripts`.
With the environment active, both names run the project interpreter.
Install ShellCheck and actionlint on PATH. Run `./poe` for the available tasks, `./poe check` for static checks,
`./poe test` for unit tests, and `./poe local-ci` for the full suite (requires Docker Compose and Bash).
No activation is needed. In cmd use `.\poe`.

With an admin login in `gh`, run `./poe github-settings --check` to compare the repository's
[rulesets](.github/rulesets) and [deployment environments](.github/environments.json) with GitHub.
Omit `--check` to review and confirm changes. A ruleset file manages the entire named ruleset.
Unlisted rulesets and environments are always reported and kept. By default the same applies to
extra reviewers, teams, deployment branches and tags. Use `./poe github-settings --remove-extras`
to preview and confirm removal of those entries in listed environments only.
The command exits nonzero while differences remain, including extras.

## Testing

Run `python tests/run.py` with Python 3 and Docker Compose on Linux or Windows with Docker Desktop set to Linux containers. The first run downloads the images and builds an Ubuntu client and server. The suite generates a starter site, deploys it twice through SSH, and checks HTTPS through Traefik and Apache. It also tests failed uploads, retries and errors. No server credentials or public DNS records are needed.

For separate steps, run `python tests/run.py up`, `python tests/run.py test` and `python tests/run.py down`. A failed start or test cleans up automatically. Run `down` after a successful split run or an interrupted session. The one-command run always tears down the stack.

[CI](.github/workflows/ci.yml) runs the same suite and exercises both composite actions on the runner. Only the runner publishes ports, on loopback. Lint checks the workflows and both starter layouts with and without launch tasks.

## Versioning

A new `version` in `pyproject.toml` requests a release when it reaches `main`. Use a new, higher
`X.Y.Z` for every changed build. Site repos call `@v1`. Moving it changes their workflows on the
next run. Breaking changes get `v2`, and each site switches when its caller is updated.

The server step targets the workstation package version and leaves a newer checkout alone.
`--server-ref` explicitly selects a branch, release or commit, including a rollback. Review
the diff before approving. Rolling back v1 alone leaves fixed releases unchanged.

### Before merging

1. Push a branch and open a pull request against `main`. Tick completed tasks in the commits that do the work.
   Bring the branch up to date with `main` and merge after **Lint** and **Test** pass. No approval is required.

   File new tasks at any time with `./poe file-tasks rows.md`, even with open pull requests.
   Run `./poe file-tasks --help` for example rows. The command pushes them directly to `main` from a temporary
   worktree. Merge `origin/main` into open PR branches afterwards.

   Only the root `TASKS.md`, `DONE_TASKS.md` and `CHANGELOG.md` may go straight to `main`. The local pre-push
   hook checks each commit. Never use `--no-verify`. The admin bypass covers **every rule** in the
   [pull request ruleset](.github/rulesets/main.json). GitHub cannot limit it to particular files.
   The [history ruleset](.github/rulesets/history.json) blocks force pushes and deletion of `main` even for admins.

   Pull requests always run CI. Backlog-only pushes to `main` skip CI. A release still runs every check
   and tags the tested commit if `main` advances only through backlog commits during the run.
2. For changes to the reusable workflows or composite actions, rehearse with the dummy site.
   Pin both callers to the candidate's full SHA. Check the upload from a subdirectory and
   the automatic HTTPS check at the deployed site commit. CI compares the first move from
   inline workflows with the rehearsal in [#019]. To check another passing SHA, use
   **Actions → CI → Run workflow** on `main` with target `pypi` and `verified_sha`.
   Cancel any pending automatic run first.
3. Check `./poe github-settings --check`. The `release` environment must exist with its required
   reviewer before enabling the workflow. Restrict all three environments to `main`.
   Configure each index's trusted publisher for `iva2k/site-hosting`, workflow `ci.yml` and
   the matching `pypi` or `testpypi` environment. The reviewer belongs on `release` alone.
   When migrating, keep the old `pypi` reviewer through the merge. Before approving the
   first release, run `./poe github-settings --remove-extras` on updated `main`, confirm only
   the removal of that reviewer and repeat the check.

### Review and approve

Run `./poe release-watch` to follow the production CI run on `main`. The watcher also accepts
a run URL or numeric ID. Lint builds the source archive and wheel once. After Lint, Test and
the Wheel matrix pass, a push with an existing version tag ends without requesting approval.

For an untagged version, open the watcher's link. Check **Review release** in the run summary
for the version, commits since the previous tag, tested commit and SHA-256 checksums. Choose
**Review deployments**, select **release**, then **Approve and deploy**. This authorizes all
of the following steps in order.

1. **Approve and tag release** checks `main` again and creates the fixed `vX.Y.Z` at the tested commit.
2. **Publish** uploads the tested wheel and source archive to PyPI. Only this job can request an identity token.
3. **Verify published package** downloads both files on Linux and Windows, compares their hashes
   with CI, installs the wheel with pipx and checks `site-hosting --version`. Each system checks the
   index independently for at least five minutes if the release still returns 404 or a file is missing.
   For either index, once both files appear after a timeout, choose **Re-run failed jobs** on the original run.
4. The final job stages and checks both files and `SHA256SUMS` in a GitHub draft, advances
   `v1` with a lease on the tag object recorded before testing, then publishes the draft.
   Only the two tag-writing jobs have repository write permission.

Production runs are serialized. If a newer merge supersedes an approval, `./poe release-status`
and `./poe release-watch` link to the older run. Open that link and choose **Cancel workflow**
to unblock the new run. The watcher keeps following the new run. Neither command cancels anything.
Before tagging, only backlog edits may advance `main`. After tagging,
the tested commit must remain in the history of `main`. An unexpected change to `v1` stops the run
in either case. Review the refs before retrying. Never force a fixed tag or bypass the lease.

### Rehearse or retry

For an explicitly authorized TestPyPI rehearsal, run `./poe release-rehearse` on the merged version
and pass the returned run URL to `./poe release-watch`. The rehearsal runs independently of a
pending production approval, skips both tag jobs and uses the `testpypi` environment. Wait for
both verification jobs. Dependencies still come from PyPI. TestPyPI refuses a repeated version.
Before the first ever fixed tag, CI requires byte-for-byte agreement with the rehearsal.

After correcting a failure, run `./poe release` to rerun the failed jobs, then `./poe release-watch`.
For a cancelled run, the retry starts over before tagging or resumes publication after tagging.
While the current version has a tag but its release is incomplete, status, watch and retry use
the tagged commit's run even after a newer merge. A fixed tag at the tested commit, identical PyPI files and
matching GitHub assets count as done. Missing files are uploaded. Conflicting files stop the run.
Use a manual `pypi` dispatch on `main` for a fresh run at the same commit if necessary. A new
run requires approval again. A published PyPI version cannot be replaced. For a broken release,
[yank it](https://docs.pypi.org/project-management/yanking/), give the reason and publish a
corrected version with a new number. Yanking leaves the Git tags in place.

### Check a release

Run `./poe release-status` with a signed-in `gh` to see the version on `origin/main` and the next step.
`./poe release-status --require 1.5.0` exits successfully only when `v1` points to a complete release
of 1.5.0 or newer. A newer version awaiting approval does not block a client of that release.

Without a checkout, ask GitHub with
`gh api --paginate repos/iva2k/site-hosting/tags --jq '.[] | [.name,.commit.sha]'`.
Find the fixed `vX.Y.Z` at the same commit as `v1` and compare versions numerically. For that tag, run
`gh api repos/iva2k/site-hosting/releases/tags/vX.Y.Z`. Require a published, non-prerelease release
with the wheel, source archive and `SHA256SUMS`. Compare the wheel and archive names and SHA-256
digests in `assets` with the non-yanked files in `urls` from
`curl -fsS https://pypi.org/pypi/iva2k-site-hosting/X.Y.Z/json` (replace `X.Y.Z` in both commands).

### Roll back v1

Use the previous and verified commit IDs from the release summary. From a trusted checkout of this repo,
set `previous` to the known-good commit and `released` to the verified commit being rolled back.
The lease stops the rollback if another release already moved the tag.

```bash
git fetch --no-tags origin main &&
git rev-parse --verify "${previous:?}^{commit}" &&
git push --force-with-lease="refs/tags/v1:${released:?}" origin "$previous:refs/tags/v1" &&
test "$(git ls-remote --exit-code --refs origin refs/tags/v1 | cut -f1)" = "$previous"
```

Changes to `scripts/` reach the server when `/opt/site-hosting` is updated there: `edge/deploy.py` does it after showing you the incoming diff, or you do it by hand (see [server setup](docs/server-setup.md)). Changes to `edge/` reach it with the next `edge/deploy.py` run; `--render-only` writes the files it would push, to compare with the server's first.
