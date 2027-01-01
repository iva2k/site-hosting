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

## Branches and pull requests

GitHub refuses a direct push to `main`: a change needs a pull request whose Lint and Test checks are green and whose
branch is up to date with `main` ([the ruleset](.github/rulesets/main.json)). No approval is needed; the user merges.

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

**New tasks while a branch is open:** one contributor works here now, with one pull request at a time, so follow-up
tasks go into that branch. As soon as a second branch or pull request is open, file new tasks on `main` first, in a
small pull request that changes only `TASKS.md`: two branches that take the same id can merge without a conflict.

A merge releases nothing: `v1` and the package on PyPI move only with a manual release (README, "Versioning").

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
- **Callers pin `@v1`.** Changes reach `main` by pull request ("Branches and pull requests" above). Moving `v1`
  requires a separate manual CI run on `main` with explicit release approval. Check README "Versioning"
  for the cross-repo rehearsal and rollback. A breaking change gets `v2`.
- `scripts/` run as root on servers: keep them small, reviewed, and passing `shellcheck` (CI's Lint job).
- Use LF line endings.
- Add each new command for working on this repo, including GitHub operations, as a poe task with help text.
  Run `./code --no-open` for setup. Bare `./poe` lists the tasks, and `./poe <task>` runs one without activation.
- Push, open a pull request and merge only when the user asks. Commit only when they ask, or when they ask for a whole
  sprint: then one commit per finished task. Never commit on `main`.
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
