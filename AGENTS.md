## Agent skills

### Issue tracker

Issues and specs live as GitHub issues in wangsd01/collect-tv-txt (via the `gh` CLI). See `docs/agents/issue-tracker.md`.

### Triage labels

Default label vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (one `CONTEXT.md` + `docs/adr/` at the repo root, created lazily as terms/decisions get resolved). See `docs/agents/domain.md`.

## Environment

### `gh` is a snap build

Snap confinement blocks two things `gh` needs, and both fail in ways that look
like something else:

- It cannot read `/etc/gitconfig` (`unable to access '/etc/gitconfig':
  Permission denied`, then `fatal: unknown error occurred while reading the
  configuration files`). Any `gh` command that shells out to git dies this way.
  Prefix every `gh` call with `GIT_CONFIG_NOSYSTEM=1`.
- It cannot exec `ssh`, so a `gh` subcommand that drives git over ssh fails at
  that step *after* the GitHub-side change has landed. `gh pr merge
  --delete-branch` merges the PR, then fails on the local fast-forward and
  branch delete, and exits non-zero. Confirm what actually happened with
  `gh api repos/{owner}/{repo}/pulls/N --jq .merged`, then finish the local
  half with git.

Plain `git` needs none of this: it reads the system config and talks to origin
over ssh normally, sandbox included. Apply these two workarounds to `gh` alone.
