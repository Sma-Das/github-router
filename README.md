# ghr, a GitHub account router

Use several GitHub logins on one machine without `gh auth switch`. `ghr` picks the login for each `gh` and `git` command from the repository it targets, so agents and terminals can work with different accounts at the same time.

```console
$ ghr which -- pr list --repo my-company/app
{ "account": "me-at-work", "host": "github.com", "target": "my-company/app", "source": "owner" }
$ ghr which -- pr list --repo me/dotfiles
{ "account": "me", "host": "github.com", "target": "me/dotfiles", "source": "owner" }
```

It works in T3 Code, Claude Code, Codex, Cursor, and other tools that run `gh` or `git`. [Try the dashboard demo](https://github-account-router-demo.vercel.app).

## Install

You need macOS or Linux, Python 3.9+, Git 2.31+, and [GitHub CLI](https://cli.github.com/) 2.40+.

```sh
# Homebrew
brew tap Sma-Das/github-router https://github.com/Sma-Das/github-router
brew install --HEAD Sma-Das/github-router/ghr

# or pipx
pipx install git+https://github.com/Sma-Das/github-router
```

## Set up

Sign in to each account once, then run `ghr init`:

```sh
gh auth login --hostname github.com   # repeat for each account
ghr init --default me --owner my-company=me-at-work
ghr doctor
```

`--default` is the login for every owner without its own rule. Repeat `--owner` for each exception. Restart open agent apps afterwards so they see the new `gh`.

`ghr init` does four things:

1. Saves the owner rules in `~/.config/ghr/config.json`.
2. Installs a `gh` shim in `~/.local/bin`. That folder must come before the real `gh` on PATH.
3. Sets a global Git credential helper for `https://github.com`. This replaces the helper you have for that host.
4. Copies the rules to T3 Code if it is installed.

Skip a step with `--no-shim`, `--no-git`, or `--no-sync`.

You can also have a coding agent do it. Tell it to follow [setup.md](setup.md).

## How it picks a login

For each command, `ghr` finds the target repository from `--repo`, a URL, an API path, `GH_REPO`, or the current checkout. Then it uses the first match:

1. A [folder route](docs/folder-routes.md) for the current checkout, if the target is one of its remotes.
2. The rule for the target's owner.
3. The `*` rule.
4. A folder route for the current folder, if no owner rule matched.
5. No match: `gh` runs unchanged with its active login. Git over HTTPS stops with an error.

A login only goes to its own host. If you use only github.com, this needs no attention. If you use more than one GitHub host and `ghr` cannot tell which one a command contacts, it sets no login and prints a warning. `gh` then uses its active login for that host. An API URL with a port or over plain HTTP gets no login from `ghr` either.

If the matching login is signed out, the command stops with exit code 4. It never retries with another login.

```sh
ghr owners list
ghr owners set another-org --account me-at-work
ghr owners remove another-org
```

`gh config`, `gh alias`, `gh extension`, and most `gh auth` commands run unchanged. `gh auth token` without `--user` returns the routed login's token. The shim refuses `gh auth switch` outside an interactive terminal because it would change the login for every running agent.

### Tokens already in the environment

If `GH_TOKEN` holds a login that `ghr` manages, the shim replaces it when the target needs another one. This also applies to `GH_TOKEN=$(gh auth token --user me) gh ...`. If it holds any other token, such as a CI token, the shim keeps it. `GHR_BYPASS=1` turns routing off for one command.

## Tools

| Tool | How ghr reaches it |
| --- | --- |
| T3 Code | Shim and Git helper for agent shells. `ghr sync` also copies your rules into its settings, because T3 Code picks logins itself for pull requests and issues. |
| Claude Code, Codex, OpenCode, Gemini CLI | Shim and Git helper. `ghr sync claude-code` and the like add an optional note to the global instruction file. |
| Cursor, VS Code, Zed, and others | Shim and Git helper, if the tool starts commands with your PATH. Run `ghr doctor` in its terminal to check. |

A tool's built-in GitHub sign-in is separate, and `ghr` does not change it. See [docs/integrations.md](docs/integrations.md) for what each adapter writes and how to add one.

## When something uses the wrong login

```sh
ghr doctor                                 # checks logins, PATH, Git, and tools
ghr which -- pr list --repo OWNER/REPO     # shows the login, or what overrides it
GHR_DEBUG=1 gh pr list                     # prints the login, then runs
```

## Upgrade from an older ghr

Older versions saved a Git helper that starts Python inside your checkout, where a file such as `json.py` in the repository would run as code. After you upgrade, replace those helpers:

```sh
ghr setup --repair                  # every mapped checkout, and the global config
ghr setup --repair --path ~/GitHub  # also every checkout below a folder
```

`ghr doctor` checks the global helper. Existing folder routes keep working. If you installed from `Sma-Das/multi-github-account` or `Sma-Das/AccountDeck`, uninstall that version first. Your config stays in place.

## Dashboard

`ghr ui` opens a local page for editing routes and owner rules, on this computer and on paired ones. See [docs/dashboard.md](docs/dashboard.md).

## Enterprise and SSH

For GitHub Enterprise Server:

```sh
gh auth login --hostname git.company.example
ghr map ~/work/company --host git.company.example --account work-user
ghr setup --global --host git.company.example
ghr gh --path ~/work/company/my-repo --host git.company.example -- pr list
```

Hosts on `*.ghe.com` use `GH_TOKEN`, following GitHub CLI's documented behavior. Other enterprise hosts use `GH_ENTERPRISE_TOKEN`. If the same folder has routes for multiple hosts, specify `--host`.

HTTPS Git authentication is supported. SSH Git authentication uses SSH keys instead of HTTPS credential helpers, so an SSH push does not use this router. You can keep SSH for Git and still use `ghr gh` for the API, or change the fetch and any separate push URL to HTTPS:

```sh
git remote set-url origin https://github.com/OWNER/REPO.git
# Only if your remote has an explicit push URL:
git remote set-url --push origin https://github.com/OWNER/REPO.git
```

The router does not change commit authorship. Use repository-local `user.name` and `user.email`, or Git's `includeIf`, for personal/work commit identities. Routing also does not resolve branch conflicts between agents pushing to the same branch. Give those agents separate branches and worktrees.

## Limits

- `ghr` reads the command line. It cannot see a repository or host named only in standard input, or in an `--input` file. Those use the current checkout's login.
- `ghr` cannot read a `gh` alias that spans several lines. It prints a warning, sets no login, and `gh` uses its active one.
- An extension gets a login only if you use a single GitHub host, because `ghr` cannot tell which host it contacts.
- A tool that calls the real `gh` by its full path skips the shim.
- `ghr` keeps logins from being mixed up. It does not stop an agent that wants another login, because every process you run can read `gh`'s stored logins. See [SECURITY.md](SECURITY.md).

## Remove ghr

```sh
ghr shim uninstall
git config --global --unset-all credential.https://github.com.helper
git config --global --unset-all credential.https://github.com.useHttpPath
gh auth setup-git --hostname github.com
```

In a checkout where you ran `ghr setup`, repeat the two `git config` lines with `--local`.

## Development

```sh
python3 -m unittest discover -s tests
npm run test:demo
scripts/update-gh-flags.py   # after a gh release adds flags
```

The tests run real Git and an offline `gh`. `tests/test_wire.py` runs the real `gh` against a local socket with fake tokens, and checks that each token only reaches its own host. No test contacts GitHub.

### Build and deploy the demo

The demo build uses Node.js 22+ and no npm dependencies:

```sh
npm run test:demo
npm run build:demo
python3 -m http.server 8877 --bind 127.0.0.1 --directory demo/dist
```

Open `http://127.0.0.1:8877` to preview it. `scripts/build-demo.mjs` copies only the public UI assets and adds `demo/demo.js`, the mock API and sample data. The generated `demo/dist` directory is ignored by Git.

To deploy with your own Vercel account:

```sh
vercel --prod
```

`vercel.json` configures the static build and output directory. The demo's Content Security Policy disallows network API connections. The local Python dashboard continues to use its authenticated API.

For automatic deployments, connect the Vercel project to your GitHub repository with `vercel git connect https://github.com/YOUR-USER/YOUR-REPO`.

## Related work

- [GitHub CLI's multi-account design](https://github.com/cli/cli/blob/trunk/docs/multiple-accounts.md) describes the shared active account and the `gh auth token --user` automation hook. The document is historical; current environment behavior is in [the CLI manual](https://cli.github.com/manual/gh_help_environment).
- [ghctx](https://github.com/jasonwbarnett/ghctx) uses shell-local tokens and optional prompt hooks. It documents this same account-switching race. `ghr` uses an executable agent wrapper and a Git helper rather than depending on shell hooks, and adds a local mapping dashboard.
- SSH host aliases plus Git `includeIf` are useful for transport credentials and commit identity. `gh` API authentication still needs a process-specific token.
