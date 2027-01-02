# Working in this repo

Shared hosting for domains: static sites and their mail. The repo holds the reusable deploy workflow, the server
scripts (`scripts/`), the edge (`edge/`, Traefik and its deploy) and the templates site repos copy (`examples/`). The
README says how the pieces fit, and [docs/architecture.md](docs/architecture.md) how the code is divided.

**The parts:** edge, web and mail on one core.

1. A part imports the core, never another part, and the core imports no part. A test checks it.
2. One inventory describes the servers, their parts, and each domain's web and mail. It comes from the client on each run.
3. A part says what it needs from outside (DNS records, open ports, secrets by name), and the client provides it. The
   package never changes DNS or a firewall.
4. Every part can be installed, shows what an install would change without changing it, and can be checked.
5. Only what two parts really use goes into the core.

When a release needs another step on a server, add it to that part's `server install` plan and apply it
under the same approval. Include it in the repeat-run tests. A note in the upgrade instructions alone is insufficient.

## Branches and pull requests

**File new tasks** with `./poe file-tasks rows.md` from any branch, even while pull requests are open.
Omit the filename to read from stdin. The default section is `Bugs`. Use `--section NAME` for another existing
group under Todo. See `./poe file-tasks --help` for the row format. Give each new row a placeholder such as
`@first` and refer to it as `[#@first]` in text or `@first` in `blocked_by`.

The command allocates IDs from the latest `origin/main`, commits the new rows in a temporary worktree and
pushes them straight to `main`. It leaves your branch, index and working files alone. Merge `origin/main`
into the branch before working on the new tasks or merging an open pull request.

Only the root `TASKS.md`, `DONE_TASKS.md` and `CHANGELOG.md` may go directly to `main`. Run `./code --no-open`
to enable the pre-push hook. If setup keeps your custom hooks, make sure your pre-push hook passes Git's
arguments and input to `.githooks/pre-push` and stops the push if it fails.
Never use `--no-verify`. Tick a task and record its result in the same commit as its work on the branch.

**Other changes go through a pull request.** The [ruleset](.github/rulesets/main.json) requires green Lint and
Test checks on a branch up to date with `main`. GitHub requires no approving reviews. The user merges.

1. **Before the first edit,** look at the branch: `git status -sb`. On `main`, run `git pull --ff-only` and then
   `git switch -c Sprint<N>`: one branch per sprint. A task outside a sprint gets a branch of its own,
   `Task<id>`. A topic may follow after a hyphen: `Sprint<N>-<topic>`. If `main` has commits that GitHub lacks, tell
   the user first.
2. **Commit on the branch,** one commit per task, with its backlog changes in the same commit.
3. **Open the pull request** when the user says so: `git push -u origin HEAD`, then `gh pr create --fill`. Each
   later push runs the checks again; follow them with `gh pr checks --watch`.
4. **When `main` has moved on,** merge it into the branch: `git fetch`, then `git merge origin/main`. Don't rebase or
   force-push a branch that has been pushed.
5. **Merge** with `gh pr merge --merge --delete-branch`: a merge commit keeps each task's commit and its id. A squash or
   a rebase would replace them. A long sprint can merge in parts, when every finished task leaves `main` working; go on
   with a new branch from `main`.
6. **Afterwards,** `git switch main` and `git pull --ff-only`.

A new package version on `main` requests a release. The operator approves it in the `release` environment
before CI writes any tag or publishes any package.
Track releases by version in GitHub, without separate release tasks. A task that needs a release names
the minimum version and uses a read-only check such as `CHECK: ./poe release-status --require 1.6.0`.
Run that check before starting dependent work.

## Rules

- **This repo is public, and names only public repos.** Code, docs, comments, examples and commit messages name no
  private repo, no particular server and no particular operator's setup. A server's own config, secrets and
  operation live with whoever runs it; describe them here only in general terms ("the server", "the edge config").
  One exception: `site-hosting-dummy`, the private repo of the dummy site that rehearses releases. It belongs to this
  repo, so the backlog and commands may name it, but not its domain or server.
- **Nothing server-specific.** Host names, users, keys, addresses and domain lists come from the caller: the site
  repo's workflow inputs and secrets, or the edge's `--config` and `--env-file`.
- **The list of names belongs to the client,** whoever or whatever runs `site-hosting`. A command that needs it takes an
  inventory (`--config FILE`, or `-` for stdin) or stops. It never works the names or their right answers out from the
  server, and never looks for a client's own data.
- **`examples/AGENTS.md` is shared:** site repos keep everything above its "This server" marker unchanged and write
  their own part below it. Edit the shared part here, and keep it server-agnostic.
- **Callers pin `@v1`.** Workflow changes reach `main` by pull request ("Branches and pull requests" above). Moving `v1`
  requires release approval on `main` and a verified PyPI package. Check README "Versioning"
  for the cross-repo rehearsal and rollback. A breaking change gets `v2`.
- `scripts/` run as root on servers: keep them small, reviewed, and passing `shellcheck` (CI's Lint job).
- Use LF line endings.
- Add each new command for working on this repo, including GitHub operations, as a poe task with help text.
  Run `./code --no-open` for setup. Bare `./poe` lists the tasks, and `./poe <task>` runs one without activation.
- Filing new tasks with `./poe file-tasks` includes the backlog commit and push. Otherwise, push, open a pull request
  and merge only when the user asks. Commit only when they ask or when they request a whole sprint, one commit per
  finished task. Never commit on the local `main` branch.
- Work is tracked in `TASKS.md`, `DONE_TASKS.md` and `CHANGELOG.md` at the repo root, in the format and with the rules
  of [examples/AGENTS.md](examples/AGENTS.md), "Backlog: TASKS.md and CHANGELOG.md".
- **A review ends.** A finding reopens a finished sprint only if the sprint's own change is incomplete, broke something that worked, or
  if it causes an outage, a loss of data or a security hole. File anything else under `[Bugs]` or in a later sprint, and
  say which it is. A case that a task's promise doesn't cover is a new feature.
- **Two fixes with the same cause are a design fault.** Before a third, stop and ask which fact the code guesses, who
  knows it, and how it gets to the code: from the caller, or from a record that the command wrote itself. Propose that
  to the user instead of the next patch.
- **Human steps** are tasks of their own, tagged `[HUMAN]`, never a sentence inside another task; the tasks that need
  the step name it in `blocked_by`. When the commands are known, the details give each as one short line:
  - `CMD:` what the user runs, joined with `&&` (or `;`), so that exit code 0 means it worked.
  - `CHECK:` a read-only command whose exit code 0 means that the step is done. Agents run it to see whether they may go
    on, and tick the task when it passes. They never run `CMD:` themselves, unless asked specifically to do it.

  Both are for Bash (Git Bash on Windows) at the top of this repo, and run as they stand: a command reads a value that
  is known or written down somewhere from there, and a tool finds out what it can work on. Leave a `<...>` to fill in
  only for a choice that nobody has made yet. No pipe character, which separates a task's columns. Split a step whose
  line gets long into two tasks; don't write a script only for it, since someone would have to remove it. A script used
  in one exits with an error code when it fails.
