# Integrations

The shim and the Git helper cover any tool that runs `gh` or HTTPS `git` with your PATH and home folder. A tool needs an adapter in two cases:

- It picks GitHub logins itself, as T3 Code does for pull requests and issues.
- You want a note in the instruction file its agents read.

```sh
ghr integrations          # what was found, and whether it matches
ghr sync --dry-run        # which files would change
ghr sync                  # tools that pick logins themselves
ghr sync claude-code      # an instruction file, only when you name it
```

## T3 Code

`ghr sync` edits `~/.t3/userdata/settings.json`, or the same path under `T3CODE_HOME`. It changes only the account rules under `sourceControlHosts.github.hosts`:

| ghr rule | T3 Code setting |
| --- | --- |
| `*` | `account` |
| Owner rule | `owners` |
| Route for one remote, if every checkout agrees | `repositories` |

Folder routes have no equivalent there, so `ghr` does not copy them. `ghr` remembers which rules it wrote, in `~/.config/ghr/t3code-synced.json`, and removes them when you remove them from `ghr`. Rules you added in T3 Code stay, and `ghr doctor` lists them. Pass `--prune` to remove them. If T3 Code saves its settings during a sync, `ghr` reads them again and retries. To start from the rules you already have there, run `ghr owners import t3code`.

A token or sign-in saved in T3 Code overrides these rules. `ghr sync` and `ghr doctor` warn about it, and you remove it in Settings > Source control & issues.

Tested with T3 Code 0.1.18. `ghr` stops without writing if the settings have a shape it does not know.

## Instruction files

| Name | File |
| --- | --- |
| `claude-code` | `~/.claude/CLAUDE.md` |
| `codex` | `~/.codex/AGENTS.md` |
| `opencode` | `~/.config/opencode/AGENTS.md` |
| `gemini` | `~/.gemini/GEMINI.md` |

`ghr` writes one block between `<!-- ghr:start -->` and `<!-- ghr:end -->` and leaves the rest of the file alone. Delete the block to remove it.

## Add a tool

First run `ghr doctor` and `ghr which -- pr list` from the tool's own terminal. If both are right, it needs no adapter.

Otherwise add a class to `ghr/integrations.py` and list it in `INTEGRATIONS`:

```python
class MyTool(Integration):
    name, label, automatic = "mytool", "My Tool", True

    def path(self):
        return home() / ".mytool" / "settings.json"

    def detected(self):
        return self.path().is_file()

    def plan(self, prune=False):
        # Return {path: new text} for files that must change, or {}.
        ...
```

Rules for `plan`:

- Do not write. `sync` handles dry runs, atomic writes, file modes, and symlinks.
- Keep every setting you do not own, and return `{}` when nothing changes.
- Raise `RouterError` if you do not recognize the format.
- Never copy or print a token.

Add tests for those four points in `tests/test_integrations.py`. For a tool that reads a Markdown file, an `InstructionFile(...)` entry is enough.
