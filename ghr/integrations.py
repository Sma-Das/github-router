"""Connect ghr's rules to agent development environments (ADEs).

Most tools need nothing here: the `gh` shim and the Git helper already route whatever they run.
An adapter exists only when a tool picks GitHub logins itself, or reads an instruction file.
See docs/integrations.md for how to add one.
"""

import json
import os
from pathlib import Path
import tempfile

from .core import RouterError, config_path, read_config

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


class ChangedError(RouterError):
    """Another program wrote the file after ghr read it."""


def child(container, key):
    """Return a nested settings object, creating it if missing. Refuse shapes ghr does not know."""
    if container.get(key) is None:
        container[key] = {}
    if not isinstance(container[key], dict):
        raise RouterError(f"Unsupported settings under {key!r}. This version of ghr may be too old for the tool.")
    return container[key]


def write_atomic(path, text, expected):
    """Replace a file in one step, unless it changed. Follow symlinks so shared dotfiles stay linked."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    descriptor, temporary = tempfile.mkstemp(prefix=".ghr-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        if read_text(path) != expected:
            raise ChangedError(f"{path} keeps changing. Close the tool that uses it, then run ghr sync again.")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_text(path):
    try:
        # Keep line endings as they are.
        with open(path, encoding="utf-8", newline="") as stream:
            return stream.read()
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

    def written(self):
        """Called after a sync, so that the next one can remove rules that ghr wrote and no longer has."""

    def warnings(self):
        """Settings that stop the rules from working."""
        return []

    def extras(self):
        """Rules the tool has and ghr does not."""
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
        section = child(child(data, "sourceControlHosts"), "github")
        for key in ("tokens", "signIns"):
            child(section, key)
        for host in child(section, "hosts"):
            for key in ("owners", "repositories"):
                child(child(section["hosts"], host), key)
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
            if len(accounts) == 1:
                # None removes an older exception that the owner rule now covers.
                covered = account == entry["owners"].get(repo.split("/")[0], entry.get("account"))
                entry["repositories"][repo] = None if covered else account
        return hosts

    def plan(self, prune=False):
        text, data = self.read()
        self.github(json.loads(json.dumps(data)))  # Check a copy, so that empty sections are not added.
        rules = self.rules()
        before = json.dumps(data)
        previous = self.previous()
        for host in {**previous, **rules}:
            wanted = rules.get(host, {"owners": {}, "repositories": {}})
            old = previous.get(host, {})
            hosts = child(child(child(data, "sourceControlHosts"), "github"), "hosts")
            entry = hosts.setdefault(host, {"enabled": True}) or child(hosts, host)
            if wanted.get("account"):
                entry["account"] = wanted["account"]
            elif entry.get("account") and (prune or entry["account"] == old.get("account")):
                del entry["account"]
            for kind in ("owners", "repositories"):
                current = entry.get(kind) or {}
                # Drop what ghr wrote earlier and no longer has, unless someone changed it since.
                kept = {} if prune else {name: account for name, account in current.items()
                                         if old.get(kind, {}).get(name) != account}
                merged = {**kept, **wanted[kind]}
                merged = {key: account for key, account in sorted(merged.items()) if account}
                if merged != (entry.get(kind) or {}):
                    entry[kind] = merged
        if json.dumps(data) == before:
            return {}
        return {self.path(): json.dumps(data, indent=2, ensure_ascii=False) + ("\n" if (text or "").endswith("\n") else "")}

    def record_path(self):
        return config_path().parent / "t3code-synced.json"

    def previous(self):
        try:
            data = json.loads(read_text(self.record_path()) or "{}")
        except ValueError:
            return {}
        valid = isinstance(data, dict) and all(
            isinstance(entry, dict) and all(isinstance(entry.get(kind, {}), dict) for kind in ("owners", "repositories"))
            for entry in data.values())
        return data if valid else {}

    def written(self):
        text = json.dumps(self.rules(), indent=2, sort_keys=True) + "\n"
        before = read_text(self.record_path())
        if text != before:
            write_atomic(self.record_path(), text, before)

    def warnings(self):
        section = self.github(self.read()[1])
        found = []
        for host in self.rules():
            if section["tokens"].get(host) or section["signIns"].get(host):
                found.append(f"T3 Code has its own sign-in for {host}, which overrides account rules. "
                             "Remove it in Settings > Source control & issues.")
            if section["hosts"].get(host, {}).get("enabled") is False:
                found.append(f"T3 Code has {host} turned off in Settings > Source control & issues.")
        return found

    def extras(self):
        section, rules = self.github(self.read()[1]), self.rules()
        names = [name for host, wanted in rules.items() for kind in ("owners", "repositories")
                 for name in section["hosts"].get(host, {}).get(kind, {}) if name not in wanted[kind]]
        return [f"It also has rules ghr does not: {', '.join(sorted(names))}. Add them to ghr, "
                "or remove them with ghr sync t3code --prune."] if names else []

    def owner_rules(self):
        """Read T3 Code's rules for `ghr owners import t3code`."""
        rules = []
        for host, entry in self.github(self.read()[1])["hosts"].items():
            if entry.get("account"):
                rules.append(("*", host, entry["account"]))
            rules += [(owner, host, account) for owner, account in entry["owners"].items()]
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
        newline = "\r\n" if "\r\n" in text else "\n"
        block = f"{BLOCK_START}\n{INSTRUCTIONS}{BLOCK_END}\n".replace("\n", newline)
        if text.count(BLOCK_START) != text.count(BLOCK_END) or text.count(BLOCK_START) > 1:
            raise RouterError(f"The ghr block in {self.path()} is damaged. Remove its markers and run ghr sync again.")
        if BLOCK_START in text:
            head, rest = text.split(BLOCK_START, 1)
            if BLOCK_END not in rest:
                raise RouterError(f"The ghr block in {self.path()} is damaged. Remove its markers and run ghr sync again.")
            updated = head + block + rest.split(BLOCK_END, 1)[1].removeprefix(newline)
        else:
            gap = "" if not text else newline if text.endswith("\n") else newline * 2
            updated = text + gap + block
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
        warnings = integration.warnings()  # Before writing, so a setting ghr cannot read stops the sync.
        path = integration.path()
        for attempt in range(3):
            before = read_text(path)
            changes = integration.plan(prune)
            real = os.path.realpath(path)
            if real in written or not changes:
                changes = {}
            if changes and not dry_run:
                try:
                    write_atomic(path, changes[path], before)
                except ChangedError:
                    if attempt == 2:
                        raise
                    continue
            break
        if changes:
            written.add(real)
        if not dry_run:
            integration.written()
        results.append({"name": integration.name, "changed": [str(p) for p in changes], "dry_run": dry_run,
                        "warnings": warnings})
    return results
