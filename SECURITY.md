# Security

Report a vulnerability through [a private advisory](https://github.com/Sma-Das/github-router/security/advisories/new). Please do not open a public issue for it.

## What ghr protects

- **Tokens stay with GitHub CLI.** `ghr` asks `gh auth token` for one when a command needs it. It writes no token to its config, output, logs, or dashboard.
- **A missing login stops the command.** `ghr` does not fall back to another login.
- **A checkout cannot run code through ghr.** The shim and the Git helper start Python in isolated mode, so Python files in a repository are not imported. `ghr` also ignores relative PATH entries when it looks for `gh`.
- **The dashboard listens on loopback only** and requires a session key. See [docs/dashboard.md](docs/dashboard.md).

## What it does not protect

`ghr` prevents mistakes between logins. It is not a sandbox. Any process that runs as you can call `gh auth token --user NAME` and read every stored login. To keep an agent away from an account, run it as another system user or in a container.

A routed command receives its token in the environment, as `gh` documents. Child processes of that command, such as `gh` extensions and pagers, can read it.

## Fixed in 1.0.0

Versions before 1.0.0 saved a Git credential helper that started Python in the current checkout without isolated mode. A repository with a file such as `json.py` could run code when you used Git over HTTPS there. Upgrading does not change helpers that are already saved. Run `ghr setup --repair` once after you upgrade.
