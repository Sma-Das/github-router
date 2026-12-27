# GitHub accounts

`gh` and HTTPS `git` pick the right GitHub login for each repository on this machine (managed by `ghr`).

- Run `gh` and `git` normally. To target another repository, pass `--repo OWNER/REPO`.
- Never run `gh auth switch` or set `GH_TOKEN` yourself. Other agents share this machine.
- To see which login a command uses, run `ghr which -- pr list --repo OWNER/REPO`.
- If a repository is not found, run `ghr doctor` and report the result. Do not retry with another login.

## Without the shim

If `ghr doctor` says the `gh` shim is not active, name the repository on each command:

- API: `ghr gh --repo OWNER/REPO -- pr list`
- Git: `ghr exec --path /absolute/path/to/repo -- git push`
