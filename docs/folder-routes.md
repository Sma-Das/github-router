# Folder routes

Owner rules cover most setups. Use folder routes when the owner does not decide the login, for example when both logins can access a repository.

```sh
ghr map ~/GitHub/repo-1 --account user-1
ghr map ~/work/company --account user-2
ghr list
ghr unmap ~/GitHub/repo-1
```

The longest matching folder wins, and a folder route beats an owner rule for the checkout's own remotes. ghr resolves symlinks to their real location. Mapping a subfolder of a checkout maps the whole checkout.

Linked Git worktrees use the route of their main checkout, including worktrees in `/tmp`. Map a worktree to override that.

The config file is `~/.config/ghr/config.json`, or `$XDG_CONFIG_HOME/ghr/config.json`. Set `GHR_CONFIG` to use another file. It holds paths, hostnames, and account names, and never tokens.

## One checkout, several accounts

A single checkout can fetch from one account's repository and push to another account's repository. Bind credentials to each remote target instead of changing the folder route between operations:

```sh
ghr map ~/Projects/migration --account destination-user
ghr map ~/Projects/migration --remote source --account source-user
ghr map ~/Projects/migration --remote destination --account destination-user
ghr setup --path ~/Projects/migration

git -C ~/Projects/migration fetch source
git -C ~/Projects/migration push destination
```

The HTTPS helper matches the requested hostname and `OWNER/REPO` path. Once a checkout has remote-specific routes for a host, unmapped remote targets on that host stop instead of borrowing the folder's default credentials. Linked worktrees inherit these routes.

Select the remote for GitHub API commands too:

```sh
ghr gh --path ~/Projects/migration --remote source -- repo view
ghr gh --path ~/Projects/migration --remote destination -- pr create
```

This sets both the process-local token and `GH_REPO`. If one named remote has different fetch and push URLs, use `--repo OWNER/REPO` to choose the exact target. You can inspect a target with `ghr whoami --path REPO --remote NAME`, and remove one binding with `ghr unmap REPO --remote NAME`.

For a one-off operation, choose an account explicitly without editing stored routes:

```sh
ghr exec --path ~/Projects/migration --account source-user -- git fetch source
ghr gh --path ~/Projects/migration --account destination-user --repo OWNER/REPO -- pr list
```

An explicit `--account` overrides Git credential selection for that process. Without that override, a wrapped agent can use multiple configured Git remote identities while its ordinary `gh` calls use the selected default account. Its remote bindings are captured when it starts, so later mapping edits do not change an in-flight operation. Use `ghr gh --remote` for API operations targeting another account.

To run individual operations:

```sh
ghr gh --path ~/GitHub/repo-1 -- pr create
ghr exec --path ~/GitHub/repo-3 -- git push
ghr whoami --path ~/GitHub/repo-3
```

For agents launched outside this wrapper, put the instructions in `docs/agent-instructions.md` into your agent's repository instructions. Shell aliases and prompt hooks are unreliable in non-interactive agent shells.

## Pin one login to a process

`ghr exec` gives a process and everything it starts one login:

```sh
ghr exec --path ~/GitHub/repo-1 -- claude
```

The shim leaves commands inside `ghr exec` alone, so that login stays fixed even when you edit a route. The Git helper stops if the process touches a checkout that needs another login.
