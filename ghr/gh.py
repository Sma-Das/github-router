"""Run gh with the login that the target repository needs.

This module backs the `gh` shim. It reads the command line the way gh does, finds the
repository or owner the command targets, and replaces the process with the real gh.
Commands that no rule covers run unchanged.
"""

import functools
import hmac
import json
import os
from pathlib import Path
import re
import shlex
import sys
from urllib.parse import unquote, urlsplit

from .core import (RouterError, TOKEN_VARS, UnmappedError, canonical, git, is_shim, normalize_repo, owner_account,
                   parse_remote, python_command, read_config, real_gh, repository, resolve, token_for)

# These commands manage gh itself or its stored logins. They must see gh's real state.
UNROUTED = {"auth", "config", "alias", "extension", "extensions", "ext", "completion", "help", "version", "licenses"}

REPO_POSITIONAL = {"view", "clone", "edit", "delete", "archive", "unarchive", "fork", "sync", "create", "set-default"}
SLUG = re.compile(r"(?:([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/)?([A-Za-z0-9_][A-Za-z0-9_-]*)/([A-Za-z0-9_.-]+)")
OWNER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")


@functools.lru_cache(maxsize=None)
def flag_table():
    """Load which flags take a value, generated from `gh reference`."""
    return json.loads(Path(__file__).with_name("gh_flags.json").read_text())


def value_flags(group, sub):
    """Return the value flags of a command, so a value is never read as a flag or a target."""
    table = flag_table()
    commands, aliases = table["commands"], table["aliases"]
    group = aliases.get(group, group)
    name = f"{group} {sub}"
    flags = commands.get(aliases.get(name, name))
    if flags is None and not any(key.startswith(f"{group} ") for key in commands):
        flags = commands.get(group)  # A command without subcommands, such as api or browse.
    flags = flags or commands["*"]
    # gh reference leaves out the repository flag that commands inherit from their parent.
    return {*flags["short"], *flags["long"], *([] if group == "api" else ["R", "repo"])}


class Target:
    """What a command acts on: a repository, or an owner when only that is known."""

    def __init__(self, owner, repo=None, host=None):
        self.owner, self.repo, self.host = owner.lower(), repo, host.lower() if host else None

    @property
    def name(self):
        return normalize_repo(f"{self.owner}/{self.repo}") if self.repo else None

    def __eq__(self, other):
        return isinstance(other, Target) and vars(self) == vars(other)

    def __repr__(self):
        return f"Target({self.host}:{self.owner}/{self.repo})"


def parse_slug(value):
    """Read OWNER/REPO, HOST/OWNER/REPO, or a repository URL of any depth."""
    if any(c.isspace() for c in value):
        return None
    if "://" in value:
        try:
            parsed = urlsplit(value)
            host = parsed.hostname
        except ValueError:
            return None
        parts = [unquote(p) for p in parsed.path.split("/") if p]
        if parsed.scheme not in ("https", "http", "ssh", "git") or not host:
            return None
        if host.startswith("api.") or parts[:2] == ["api", "v3"]:
            return parse_endpoint(parsed.path + ("?" + parsed.query if parsed.query else ""), re.sub(r"^api\.", "", host))
        if len(parts) >= 2 and SLUG.fullmatch("/".join(parts[:2])):
            return Target(parts[0], parts[1].removesuffix(".git"), re.sub(r"^(www|ssh)\.", "", host))
        return None
    remote = parse_remote(value) if value.startswith("git@") else None
    if remote:
        owner, repo = remote["repo"].split("/")
        return Target(owner, repo, remote["host"])
    match = SLUG.fullmatch(value)
    return Target(match[2], match[3].removesuffix(".git"), match[1]) if match else None


def parse_search(text, host=None):
    """Read the repo:, org:, and user: qualifiers of a GitHub search."""
    match = re.search(r"(?:^|[\s+(\"'=&])repo:[\"']?([\w-]+)/([\w.-]+)", text)
    if match:
        return Target(match[1], match[2], host)
    match = re.search(r"(?:^|[\s+(\"'=&])(?:org|user):[\"']?([\w-]+)", text)
    return Target(match[1], None, host) if match else None


def parse_endpoint(endpoint, host=None):
    """Read the target of a REST path. Placeholders such as {owner} mean the current checkout."""
    path, _, query = endpoint.partition("?")
    parts = [unquote(p) for p in path.split("/") if p]
    if parts[:2] == ["api", "v3"]:
        parts = parts[2:]
    if parts[:1] == ["repos"] and len(parts) >= 3:
        valid = OWNER.fullmatch(parts[1]) and SLUG.fullmatch("/".join(parts[1:3]))
        return Target(parts[1], parts[2], host) if valid else None
    if parts[:1] in (["orgs"], ["users"]) and len(parts) >= 2 and OWNER.fullmatch(parts[1]):
        return Target(parts[1], None, host)
    if parts[:1] == ["search"]:
        return parse_search(unquote(query.replace("+", " ")), host)
    return None


def parse_graphql(fields, host=None):
    """Read the repository of a GraphQL query, from its text or its variables."""
    query = fields.get("query", "")
    literal = re.search(r"repository\s*\([^)]*\)", query)
    if literal:
        owner = re.search(r'owner\s*:\s*"([\w-]+)"', literal[0])
        name = re.search(r'name\s*:\s*"([\w.-]+)"', literal[0])
        if owner and name:
            return Target(owner[1], name[1], host)
    owner = fields.get("owner") or fields.get("org") or fields.get("organization") or fields.get("login") or ""
    name = fields.get("name") or fields.get("repo") or fields.get("repository") or ""
    if "/" in name and not owner:
        return parse_slug(name)
    if OWNER.fullmatch(owner):
        return Target(owner, name if re.fullmatch(r"[\w.-]+", name) else None, host)
    match = re.search(r'(?:organization|user|repositoryOwner)\s*\(\s*login\s*:\s*"([\w-]+)"', query)
    if match:
        return Target(match[1], None, host)
    search = re.search(r'search\s*\([^)]*query\s*:\s*"((?:[^"\\]|\\.)*)"', query)
    return parse_search(search[1], host) if search else None


class Command:
    """The parts of a gh command line that decide routing."""

    def __init__(self, args):
        self.args = list(args)
        self.words, self.flags = [], []
        group, sub = None, None
        index = 0
        while index < len(self.args):
            arg = self.args[index]
            index += 1
            if arg == "--":
                # After --, gh passes arguments to git or an extension.
                break
            if arg.startswith("--") and len(arg) > 2:
                name, equals, value = arg[2:].partition("=")
                if not equals and name in value_flags(group, sub) and index < len(self.args):
                    value = self.args[index]
                    index += 1
                self.flags.append((name, value))
            elif arg.startswith("-") and len(arg) > 1:
                values = value_flags(group, sub)
                for position, letter in enumerate(arg[1:], 2):
                    if letter in values:
                        value = arg[position:]
                        if value.startswith("="):
                            value = value[1:]
                        elif not value and index < len(self.args):
                            value = self.args[index]
                            index += 1
                        self.flags.append((letter, value))
                        break
                    self.flags.append((letter, ""))
            else:
                self.words.append(arg)
                if group is None:
                    group = arg
                elif sub is None:
                    sub = arg
        table = flag_table()["aliases"]
        full = table.get(f"{group} {sub}", "").split()
        self.group = full[0] if full else table.get(group, group)
        self.sub = full[1] if len(full) > 1 else sub

    def flag(self, *names):
        """Return the last value, which is the one gh uses."""
        found = [value for name, value in self.flags if name in names and value]
        return found[-1] if found else None

    def target(self):
        """Return the explicit target, or None when the command uses the current checkout."""
        host = self.flag("hostname") if self.group == "api" else None
        repo = self.flag("R", "repo") if self.group not in ("api", "repo") else None
        if repo:
            return parse_slug(repo)
        if self.group == "api":
            if len(self.words) < 2:
                return None
            endpoint = self.words[1]
            if endpoint.strip("/") == "graphql":
                pairs = [value.partition("=") for name, value in self.flags if name in ("f", "F", "field", "raw-field")]
                return parse_graphql({key: value for key, _, value in pairs}, host)
            return parse_slug(endpoint) if "://" in endpoint else parse_endpoint(endpoint, host)
        owner = self.flag("org", "owner")
        if not owner and self.group in ("secret", "variable"):
            owner = self.flag("o")
        if owner and OWNER.fullmatch(owner):
            return Target(owner)
        if self.group == "repo":
            if self.sub in REPO_POSITIONAL and len(self.words) > 2:
                return parse_slug(self.words[2])
            if self.sub == "list" and len(self.words) > 2 and OWNER.fullmatch(self.words[2]):
                return Target(self.words[2])
            repo = self.flag("R", "repo")
            return parse_slug(repo) if repo else None
        if self.group == "search":
            return parse_search(" ".join(self.words[2:]))
        for word in self.words[1:]:
            if word.startswith(("https://", "http://")):
                target = parse_slug(word)
                if target:
                    return target
        return None


def base_repository(repo):
    """Choose the remote gh would use for a checkout without prompting."""
    remotes = [r for r in repo["remotes"] if r["direction"] == "fetch"]
    host = os.environ.get("GH_HOST", "").lower()
    if host:
        remotes = [r for r in remotes if r["host"] == host]
    if not remotes:
        return None
    resolved = git(repo["path"], "config", "--get-regexp", r"^remote\..*\.gh-resolved$").stdout
    for line in resolved.splitlines():
        key, _, value = line.partition(" ")
        name = key[len("remote."):-len(".gh-resolved")]
        remote = next((r for r in remotes if r["name"] == name), None)
        if remote and value == "base":
            break
        if remote and parse_slug(value):
            chosen = parse_slug(value)
            return Target(chosen.owner, chosen.repo, chosen.host or remote["host"])
    else:
        order = {"upstream": 0, "github": 1, "origin": 2}
        remote = min(remotes, key=lambda r: order.get(r["name"].lower(), 3))
    owner, name = remote["repo"].split("/")
    return Target(owner, name, remote["host"])


def route(args, cwd="."):
    """Return {"account", "host", "target", "source"} for a gh command, or None to leave it alone."""
    command = Command(args)
    if command.group is None or (command.group in UNROUTED and command.words[:2] != ["auth", "token"]):
        return None
    if command.group == "auth" and command.flag("user", "u"):
        return None
    if any(name == "help" for name, _ in command.flags):
        return None
    cwd = canonical(cwd)
    target = command.target()
    if target is None and command.group not in ("api", "auth", "repo") and os.environ.get("GH_REPO"):
        target = parse_slug(os.environ["GH_REPO"])
    explicit = target is not None
    if target is None:
        repo = repository(cwd)
        target = base_repository(repo) if repo else None
    host = target.host if target else None
    if explicit and not host:
        host = (os.environ.get("GH_HOST") or "").lower() or None
    if target and not target.repo:
        host = host or "github.com"
        account = owner_account(read_config().get("owners", []), host, f"{target.owner}/any")
        if account:
            return {"account": account, "host": host, "target": target.owner, "source": "owner"}
        target = None
    try:
        mapping = resolve(cwd, host, target=target.name if target else None)
    except UnmappedError:
        return None
    return {"account": mapping["account"], "host": mapping["host"], "target": target.name if target else None,
            "source": mapping.get("source", "folder")}


def known_accounts(host):
    config = read_config()
    return {rule["account"] for rule in [*config["mappings"], *config.get("owners", [])] if rule["host"] == host}


def token_key(host):
    return "GH_TOKEN" if host == "github.com" or host.endswith(".ghe.com") else "GH_ENTERPRISE_TOKEN"


def token_names(host):
    """The variables gh reads for this host, in its order."""
    return TOKEN_VARS[:2] if token_key(host) == "GH_TOKEN" else TOKEN_VARS[2:]


def ambient_token(host):
    return next((os.environ[name] for name in token_names(host) if os.environ.get(name)), None)


def environment(args, cwd="."):
    """Return (environment for gh, route). The environment is unchanged when nothing is routed."""
    env = os.environ.copy()
    # `ghr exec` already chose one login for this process tree. GHR_BYPASS is the manual way out.
    if env.get("GHR_BYPASS") == "1" or env.get("GHR_PINNED_ACCOUNT"):
        return env, None
    selected = route(args, cwd)
    if not selected:
        return env, None
    host = selected["host"]
    token = token_for(host, selected["account"])
    ambient = ambient_token(host)
    if ambient and ambient != token:
        # An environment such as T3 Code may export the login of the folder a session started in.
        # Replace that one, but keep any token ghr does not manage, such as a CI token or a PAT.
        managed = False
        for account in known_accounts(host) - {selected["account"]}:
            try:
                managed = managed or hmac.compare_digest(token_for(host, account).encode(), ambient.encode())
            except RouterError:
                continue
        if not managed:
            return env, None
    for name in token_names(host):
        env.pop(name, None)
    env[token_key(host)] = token
    return env, selected


def refuse_switch(args):
    """Stop agents from changing the login that every other process shares."""
    if args[:2] == ["auth", "switch"] and os.environ.get("GHR_BYPASS") != "1" and not sys.stdin.isatty():
        raise RouterError("gh auth switch changes the login for every running agent. ghr already picks the login "
                          "for each repository, so run the command you need directly. Set GHR_BYPASS=1 to switch anyway.")


def explain(args, cwd="."):
    selected = route(args, cwd)
    return selected or {"account": None, "source": "none", "detail": "No rule applies. gh uses its active login."}


def main():
    args = sys.argv[1:]
    try:
        refuse_switch(args)
        env, selected = environment(args)
        if selected and os.environ.get("GHR_DEBUG") == "1":
            print("ghr: " + json.dumps(selected), file=sys.stderr)
        binary = real_gh()
        os.execve(binary, [binary, *args], env)
    except (RouterError, OSError) as error:
        print(f"ghr: {error}", file=sys.stderr)
        sys.exit(4)  # gh's own exit code for authentication problems.


def shim_text():
    command = python_command("ghr.gh")
    return (f"#!/bin/sh\n# ghr-shim: picks the GitHub login for each repository. Remove with: ghr shim uninstall\n"
            f"[ -x {shlex.quote(command[0])} ] || exec {shlex.quote(real_gh())} \"$@\"\n"
            f"exec {shlex.join(command)} \"$@\"\n")


def path_folders():
    return [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p)]


def shim_status():
    """Report where the shim is and whether PATH reaches it before gh."""
    first = next((f / "gh" for f in path_folders() if os.access(f / "gh", os.X_OK) and (f / "gh").is_file()), None)
    installed = [str(f / "gh") for f in path_folders() if is_shim(f / "gh")]
    return {"installed": installed, "active": bool(first and is_shim(first)), "first": str(first) if first else None}


def install_shim(folder=None):
    folder = canonical(folder) if folder else Path.home() / ".local" / "bin"
    path = folder / "gh"
    if (path.exists() or path.is_symlink()) and not is_shim(path):
        raise RouterError(f"{path} already exists and is not a ghr shim. Choose another folder with --dir.")
    text = shim_text()
    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder / f".gh-shim-{os.getpid()}"
    try:
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o755)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
    status = shim_status()
    result = {"path": str(path), "active": status["active"]}
    if not status["active"]:
        result["next"] = f"Put {folder} before {Path(real_gh()).parent} on PATH, then restart your terminal and agent apps."
    return result


def uninstall_shim(folder=None):
    folders = [canonical(folder)] if folder else [*path_folders(), Path.home() / ".local" / "bin"]
    removed = []
    for path in {f / "gh" for f in folders}:
        if is_shim(path):
            path.unlink()
            removed.append(str(path))
    return {"removed": sorted(removed)}


if __name__ == "__main__":
    main()
