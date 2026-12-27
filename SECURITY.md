# Security

Report a vulnerability through [a private advisory](https://github.com/Sma-Das/github-router/security/advisories/new). Please do not open a public issue for it.

## What ghr protects

- **Tokens stay with GitHub CLI.** `ghr` asks `gh auth token` for one when a command needs it. It writes no token to its config, output, logs, or dashboard.
- **A login goes only to its own host.** `gh` sends `GH_TOKEN` to github.com and every `*.ghe.com` host, and `GH_ENTERPRISE_TOKEN` to any other host. So `ghr` sets a token only when it knows the one host a command contacts, and otherwise sets none. `tests/test_wire.py` checks this with the real `gh`. Extensions are the exception: if all your logins are on one host, they receive that login.
- **A missing login stops the command.** `ghr` does not fall back to another login. If `ghr` itself is gone and only the shim is left, `gh` runs with its active login and prints a warning.
- **A checkout cannot run code through ghr.** The shim and the Git helper start Python in isolated mode, so Python files in a repository are not imported. `ghr` also ignores relative PATH entries when it looks for `gh`, `git`, and `ssh`.
- **The dashboard listens on loopback only** and requires a session key. See [docs/dashboard.md](docs/dashboard.md).

## What it does not protect

`ghr` prevents mistakes between logins. It is not a sandbox. Any process that runs as you can call `gh auth token --user NAME` and read every stored login. To keep an agent away from an account, run it as another system user or in a container.

Git passes a working login to every credential helper in the list. `ghr setup` clears that list for the host. If a checkout adds another helper later, such as `store`, that helper can save the token to disk.

A routed command receives its token in the environment, as `gh` documents. Child processes of that command, such as `gh` extensions and pagers, can read it.

## Fixed in 1.0.0

Versions before 1.0.0 saved a Git credential helper that started Python in the current checkout without isolated mode. A repository with a file such as `json.py` could run code when you used Git over HTTPS there. Upgrading does not change helpers that are already saved. Run `ghr setup --repair` once after you upgrade.
