"""Connect ghr's rules to agent development environments (ADEs).

Most tools need nothing here: the `gh` shim and the Git helper already route whatever they run.
An adapter exists only when a tool picks GitHub logins itself, or reads an instruction file.
See docs/integrations.md for how to add one.
"""

import json
import os
from pathlib import Path
import tempfile

from .core import RouterError, read_config

BLOCK_START = "<!-- ghr:start -->"
BLOCK_END = "<!-- ghr:end -->"
INSTRUCTIONS = """\
# GitHub accounts

`gh` and HTTPS `git` pick the right GitHub login for each repository on this machine (managed by `ghr`).

- Run `gh` and `git` normally. To target another repository, pass `--repo OWNER/REPO`.
- Never run `gh auth switch` or set `GH_TOKEN` yourself. Other agents share this machine.
- To see which login a command uses, run `ghr which -- pr list --repo OWNER/REPO`.
- If a repository is not found, run `ghr doctor` and report the result. Do not retry with another login.
"""


def home():
    return Path.home()


def write_atomic(path, text):
    """Replace a file in one step. Follow symlinks so shared dotfiles stay linked."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    descriptor, temporary = tempfile.mkstemp(prefix=".ghr-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        raise RouterError(f"Cannot read {path}.") from error


class Integration:
    """One tool. `plan` returns {path: new text} for files that need to change."""

    name = label = ""
    # Automatic adapters copy account rules. The others edit instruction files, so the user must name them.
    automatic = False

    def detected(self):
        raise NotImplementedError

    def plan(self, prune=False):
        raise NotImplementedError

    def warnings(self):
        return []


class T3Code(Integration):
    """T3 Code reads pull requests and issues with its own account rules, in its settings file."""

    name, label, automatic = "t3code", "T3 Code", True

    def path(self):
        return Path(os.environ.get("T3CODE_HOME") or home() / ".t3").expanduser() / "userdata" / "settings.json"

    def detected(self):
        return self.path().is_file()

    def read(self):
        text = read_text(self.path())
        try:
            data = json.loads(text or "{}")
        except ValueError as error:
            raise RouterError(f"Cannot read T3 Code settings at {self.path()}. Open T3 Code to repair them.") from error
        if not isinstance(data, dict):
            raise RouterError("Unsupported T3 Code settings format.")
        return text, data

    def github(self, data):
        section = data
        for key in ("sourceControlHosts", "github"):
            section = section.get(key, {})
            if not isinstance(section, dict):
                raise RouterError("Unsupported T3 Code account settings. This version of ghr may be too old for it.")
        return section

    def rules(self):
        """Translate ghr rules. T3 Code matches repository, then owner, then the default account."""
        config = read_config()
        hosts = {}
        for rule in config.get("owners", []):
            entry = hosts.setdefault(rule["host"], {"owners": {}, "repositories": {}})
            if rule["owner"] == "*":
                entry["account"] = rule["account"]
            else:
                entry["owners"][rule["owner"]] = rule["account"]
        # T3 Code has no folder rules. Carry over a repository only if every checkout agrees on it.
        choices = {}
        for mapping in config["mappings"]:
            if mapping.get("repo"):
                choices.setdefault((mapping["host"], mapping["repo"]), set()).add(mapping["account"])
        for (host, repo), accounts in choices.items():
            entry = hosts.setdefault(host, {"owners": {}, "repositories": {}})
            account = next(iter(accounts))
            if len(accounts) == 1 and account != entry["owners"].get(repo.split("/")[0], entry.get("account")):
                entry["repositories"][repo] = account
        return hosts

    def plan(self, prune=False):
        text, data = self.read()
        before = json.dumps(data)
        self.github(data)  # Validate before changing anything.
        section = data.setdefault("sourceControlHosts", {}).setdefault("github", {})
        hosts = section.setdefault("hosts", {})
        for host, rules in self.rules().items():
            entry = hosts.setdefault(host, {"enabled": True})
            if not isinstance(entry, dict):
                raise RouterError("Unsupported T3 Code account settings. This version of ghr may be too old for it.")
            if rules.get("account"):
                entry["account"] = rules["account"]
            elif prune:
                entry.pop("account", None)
            for kind in ("owners", "repositories"):
                merged = {**({} if prune else entry.get(kind) or {}), **rules[kind]}
                if merged or kind in entry:
                    entry[kind] = dict(sorted(merged.items()))
        if json.dumps(data) == before or not self.rules():
            return {}
        return {self.path(): json.dumps(data, indent=2, ensure_ascii=False) + ("\n" if (text or "").endswith("\n") else "")}

    def warnings(self):
        section = self.github(self.read()[1])
        found = []
        for host in self.rules():
            if (section.get("tokens") or {}).get(host) or (section.get("signIns") or {}).get(host):
                found.append(f"T3 Code has its own sign-in for {host}, which overrides account rules. "
                             "Remove it in Settings > Source control & issues.")
            if (section.get("hosts") or {}).get(host, {}).get("enabled") is False:
                found.append(f"T3 Code has {host} turned off in Settings > Source control & issues.")
        return found

    def owner_rules(self):
        """Read T3 Code's rules for `ghr owners import t3code`."""
        rules = []
        for host, entry in (self.github(self.read()[1]).get("hosts") or {}).items():
            if entry.get("account"):
                rules.append(("*", host, entry["account"]))
            rules += [(owner, host, account) for owner, account in (entry.get("owners") or {}).items()]
        return rules


class InstructionFile(Integration):
    """An agent that loads a global Markdown file. ghr owns one marked block and nothing else."""

    def __init__(self, name, label, variable, folder, filename):
        self.name, self.label, self.variable, self.folder, self.filename = name, label, variable, folder, filename

    def path(self):
        root = os.environ.get(self.variable) if self.variable else None
        return (Path(root).expanduser() if root else home() / self.folder) / self.filename

    def detected(self):
        return self.path().parent.is_dir()

    def plan(self, prune=False):
        text = read_text(self.path()) or ""
        block = f"{BLOCK_START}\n{INSTRUCTIONS}{BLOCK_END}\n"
        if text.count(BLOCK_START) != text.count(BLOCK_END) or text.count(BLOCK_START) > 1:
            raise RouterError(f"The ghr block in {self.path()} is damaged. Remove its markers and run ghr sync again.")
        if BLOCK_START in text:
            head, rest = text.split(BLOCK_START, 1)
            if BLOCK_END not in rest:
                raise RouterError(f"The ghr block in {self.path()} is damaged. Remove its markers and run ghr sync again.")
            updated = head + block + rest.split(BLOCK_END, 1)[1].removeprefix("\n")
        else:
            updated = text.rstrip("\n") + ("\n\n" if text.strip() else "") + block
        return {self.path(): updated} if updated != text else {}


INTEGRATIONS = [
    T3Code(),
    InstructionFile("claude-code", "Claude Code", "CLAUDE_CONFIG_DIR", ".claude", "CLAUDE.md"),
    InstructionFile("codex", "Codex", "CODEX_HOME", ".codex", "AGENTS.md"),
    InstructionFile("opencode", "OpenCode", "OPENCODE_CONFIG_DIR", ".config/opencode", "AGENTS.md"),
    InstructionFile("gemini", "Gemini CLI", None, ".gemini", "GEMINI.md"),
]


def find(name):
    for integration in INTEGRATIONS:
        if integration.name == name:
            return integration
    raise RouterError(f"Unknown integration {name}. Choose from: {', '.join(i.name for i in INTEGRATIONS)}.")


def list_integrations():
    rows = []
    for integration in INTEGRATIONS:
        row = {"name": integration.name, "label": integration.label, "path": str(integration.path()),
               "detected": integration.detected(), "sync": "automatic" if integration.automatic else "by name"}
        if row["detected"]:
            try:
                row["state"] = "out of date" if integration.plan() else "in sync"
            except RouterError as error:
                row["state"] = str(error)
        rows.append(row)
    return rows


def sync(names=(), dry_run=False, prune=False):
    """Apply rules to the named tools, or to every detected automatic one."""
    chosen = [find(name) for name in names] if names else [i for i in INTEGRATIONS if i.automatic and i.detected()]
    results, written = [], set()
    for integration in chosen:
        if not integration.detected():
            raise RouterError(f"{integration.label} was not found at {integration.path()}.")
        changed = []
        for path, text in integration.plan(prune).items():
            real = os.path.realpath(path)
            if real not in written:
                written.add(real)
                changed.append(str(path))
                if not dry_run:
                    write_atomic(path, text)
        results.append({"name": integration.name, "changed": changed, "dry_run": dry_run,
                        "warnings": integration.warnings()})
    return results
