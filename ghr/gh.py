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

from .core import (RouterError, TOKEN_VARS, UnmappedError, canonical, git, is_shim, mark_tried, normalize_host,
                   normalize_repo, owner_account, parse_remote, python_command, read_config, real_gh, repository, resolve, token_for)

# These commands manage gh itself or its stored logins. They must see gh's real state.
UNROUTED = {"auth", "config", "alias", "extension", "extensions", "ext", "completion", "help", "version", "licenses"}

# These commands talk to one host that does not depend on the checkout.
HOST_COMMANDS = {"api", "attestation", "auth", "codespace", "gist", "gpg-key", "org", "project", "search", "skill",
                 "ssh-key", "status"}
# These accept -o for an organization. Elsewhere -o is an output file.
ORG_SHORT_FLAG = {"attestation", "codespace", "ruleset", "secret", "status", "variable"}
REPO_POSITIONAL = {"view", "clone", "edit", "delete", "archive", "unarchive", "fork", "sync", "create", "set-default"}
SLUG = re.compile(r"(?:([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/)?([A-Za-z0-9_][A-Za-z0-9_-]*)/([A-Za-z0-9_.-]+)")
OWNER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")


@functools.lru_cache(maxsize=None)
def flag_table():
    """Load which flags take a value, generated from `gh reference`."""
    return json.loads(Path(__file__).with_name("gh_flags.json").read_text())


def known_command(words):
    """Return the longest documented command that the words start with, after gh's own aliases."""
    table = flag_table()
    for size in range(min(3, len(words)), 0, -1):
        name = " ".join(words[:size])
        name = table["aliases"].get(name, name)
        first, _, rest = name.partition(" ")
        name = f"{table['aliases'].get(first, first)} {rest}".strip()
        name = table["aliases"].get(name, name)
        if name in table["commands"]:
            return name
    return None


def value_flags(words):
    """Return the value flags of a command, so a value is never read as a flag or a target."""
    commands = flag_table()["commands"]
    name = known_command(words)
    parent = name and " " not in name and any(key.startswith(name + " ") for key in commands)
    flags = commands[name] if name and not parent else commands["*"]
    # gh reference leaves out the repository flag that commands inherit from their parent.
    return {*flags["short"], *flags["long"], *([] if words[:1] == ["api"] else ["R", "repo"])}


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
            name = parsed.hostname
        except ValueError:
            return None
        parts = [unquote(p) for p in parsed.path.split("/") if p]
        if parsed.scheme not in ("https", "http", "ssh", "git") or not name:
            return None
        host = normalize_host(re.sub(r"^www\.", "", name))
        if (host != name and name.startswith(("api.", "uploads."))) or parts[:2] in (["api", "v3"], ["api", "uploads"]):
            return parse_endpoint(parsed.path + ("?" + parsed.query if parsed.query else ""), host)
        if len(parts) >= 2 and SLUG.fullmatch("/".join(parts[:2])):
            return Target(parts[0], parts[1].removesuffix(".git"), host)
        return None
    remote = parse_remote(value) if re.match(r"[\w.-]+@", value) else None
    if remote:
        owner, repo = remote["repo"].split("/")
        return Target(owner, repo, remote["host"])
    match = SLUG.fullmatch(value)
    return Target(match[2], match[3].removesuffix(".git"), normalize_host(match[1]) if match[1] else None) if match else None


def parse_search(text, host=None):
    """Read the repo:, org:, and user: qualifiers of a GitHub search."""
    match = re.search(r"(?:^|[\s+(\"'=&])repo:[\"']?([\w-]+)/([\w.-]+)", text)
    if match:
        return Target(match[1], match[2], host)
    match = re.search(r"(?:^|[\s+(\"'=&])(?:org|user):[\"']?([\w-]+)", text)
    return Target(match[1], None, host) if match else None


def parse_endpoint(endpoint, host=None, fields=None):
    """Read the target of a REST path. Placeholders such as {owner} mean the current checkout."""
    path, _, query = endpoint.partition("?")
    parts = [unquote(p) for p in path.split("/") if p]
    if parts[:2] in (["api", "v3"], ["api", "uploads"]):
        parts = parts[2:]
    if parts[:1] == ["repos"] and len(parts) >= 3:
        valid = OWNER.fullmatch(parts[1]) and SLUG.fullmatch("/".join(parts[1:3]))
        return Target(parts[1], parts[2], host) if valid else None
    if parts[:1] in (["orgs"], ["users"]) and len(parts) >= 2 and OWNER.fullmatch(parts[1]):
        return Target(parts[1], None, host)
    if parts[:1] == ["search"]:
        return parse_search(unquote(query.replace("+", " ")) + " " + (fields or {}).get("q", ""), host)
    return None


def parse_graphql(fields, host=None):
    """Read the repository of a GraphQL query, from its text and the variables it uses."""
    query = fields.get("query", "")
    if query.startswith("@") and query != "@-":
        try:
            with open(query[1:], encoding="utf-8") as stream:
                query = stream.read(1_000_000)
        except (OSError, UnicodeDecodeError):
            query = ""

    def argument(name, text):
        found = re.search(name + r'\s*:\s*(?:"((?:[^"\\]|\\.)*)"|\$(\w+))', text)
        return (found[1] if found[1] is not None else fields.get(found[2], "")) if found else ""

    for call in re.findall(r"\brepository\s*\(([^)]*)\)", query):
        owner, name = argument("owner", call), argument("name", call)
        if OWNER.fullmatch(owner) and re.fullmatch(r"[\w.-]+", name):
            return Target(owner, name, host)
    for call in re.findall(r"\b(?:organization|user|repositoryOwner)\s*\(([^)]*)\)", query):
        if OWNER.fullmatch(argument("login", call)):
            return Target(argument("login", call), None, host)
    search = re.search(r'\bsearch\s*\(((?:"(?:[^"\\]|\\.)*"|[^)"])*)\)', query)
    return parse_search(argument("query", search[1]), host) if search else None


class Command:
    """The parts of a gh command line that decide routing."""

    def __init__(self, args):
        self.args = list(args)
        self.words, self.flags = [], []
        index = 0
        while index < len(self.args):
            arg = self.args[index]
            index += 1
            if arg == "--":
                # The rest are plain arguments. A codespace runs them as a remote command instead.
                if self.words[:1] not in (["codespace"], ["cs"]):
                    self.words += self.args[index:]
                break
            if arg.startswith("--") and len(arg) > 2:
                name, equals, value = arg[2:].partition("=")
                if not equals and name in value_flags(self.words) and index < len(self.args):
                    value = self.args[index]
                    index += 1
                self.flags.append((name, value))
            elif arg.startswith("-") and len(arg) > 1:
                values = value_flags(self.words)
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
        name = known_command(self.words)
        self.known = name is not None
        full = (name or "").split()
        self.group = full[0] if full else next(iter(self.words), None)
        self.sub = full[1] if len(full) > 1 else next(iter(self.words[1:]), None)

    def flag(self, *names):
        """Return the last value, which is the one gh uses."""
        found = [value for name, value in self.flags if name in names and value]
        return found[-1] if found else None

    @property
    def endpoint(self):
        return self.words[1] if self.group == "api" and len(self.words) > 1 else ""

    def fields(self):
        pairs = [value.partition("=") for name, value in self.flags if name in ("f", "F", "field", "raw-field")]
        return {key: value for key, _, value in pairs}

    def hostname(self):
        """Return the host named by a flag."""
        value = self.flag("hostname", "h") if self.group == "auth" else self.flag("hostname")
        return normalize_host(value) if value else None

    def uses_checkout_host(self):
        return self.group not in HOST_COMMANDS and not (self.group == "repo" and self.sub in ("list", "create", "clone"))

    def target(self):
        """Return the explicit target, or None when the command uses the current checkout."""
        repo = self.flag("R", "repo") if self.group not in ("api", "repo") else None
        if repo:
            return parse_slug(repo)
        if self.group == "api":
            if len(self.words) < 2:
                return None
            if self.endpoint.strip("/") == "graphql":
                return parse_graphql(self.fields())
            if "://" in self.endpoint:
                return parse_slug(self.endpoint)
            return parse_endpoint(self.endpoint, fields=self.fields())
        owner = self.flag("org", "owner")
        if not owner and self.group in ORG_SHORT_FLAG:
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
        for word in self.words[2:]:
            if word.startswith(("https://", "http://")):
                target = parse_slug(word)
                if target:
                    return target
        return None


def login_file():
    """Read hosts and logins from gh's own file. It is faster than gh auth status, which calls GitHub."""
    folder = os.environ.get("GH_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config", "gh")
    try:
        lines = Path(folder, "hosts.yml").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return {}
    hosts, host, users_depth, name_depth = {}, None, None, None
    for line in lines:
        match = re.match(r"( *)[\"']?([\w.-]+)[\"']?:", line)
        if not match:
            continue
        depth, key = len(match[1]), match[2]
        if depth == 0:
            host, users_depth = key.lower(), None
            hosts[host] = set()
        elif users_depth is None or depth <= users_depth:
            users_depth, name_depth = (depth, None) if key == "users" else (None, None)
        else:
            # Names are the first level below users. Anything deeper is a setting of that login.
            name_depth = name_depth or depth
            if depth == name_depth and host:
                hosts[host].add(key)
    return hosts


def default_host():
    """Return the host gh uses when nothing names one."""
    if os.environ.get("GH_HOST"):
        return normalize_host(os.environ["GH_HOST"])
    hosts = list(login_file())
    return hosts[0] if len(hosts) == 1 else "github.com"


def url_host(command):
    """Return (True, host) for an absolute API URL. The host is None if no stored login should go there."""
    if not command.endpoint.lower().startswith(("https://", "http://")):
        return False, None
    try:
        parsed = urlsplit(command.endpoint)
        plain = parsed.scheme == "https" and parsed.port in (None, 443) and parsed.username is None
        return True, normalize_host(parsed.hostname) if plain and parsed.hostname else None
    except ValueError:
        return True, None


def base_repository(repo, host=None):
    """Choose the remote gh would use for a checkout without prompting."""
    remotes = [r for r in (repo or {}).get("remotes", []) if r["direction"] == "fetch"]
    if host:
        remotes = [r for r in remotes if r["host"] == host]
    else:
        # gh skips remotes on hosts where you are not signed in.
        signed_in = login_file()
        remotes = [r for r in remotes if r["host"] in signed_in] or remotes
    if not remotes:
        return None
    resolved = git(repo["path"], "config", "--get-regexp", r"^remote\..*\.gh-resolved$").stdout
    for line in resolved.splitlines():
        key, _, value = line.partition(" ")
        name = key[len("remote."):-len(".gh-resolved")]
        remote = next((r for r in remotes if r["name"] == name), None)
        if remote and value == "base":
            break
        chosen = parse_slug(value) if remote else None
        if chosen and (not host or chosen.host in (None, host)):
            return Target(chosen.owner, chosen.repo, chosen.host or remote["host"])
    else:
        order = {"upstream": 0, "github": 1, "origin": 2}
        remote = min(remotes, key=lambda r: order.get(r["name"].lower(), 3))
    owner, name = remote["repo"].split("/")
    return Target(owner, name, remote["host"])


def destination(command, cwd):
    """Return (host gh will contact, target). A login is only ever used for that exact host."""
    target = command.target()
    absolute, host = url_host(command)
    if absolute and not host:
        return None, None
    host = host or command.hostname()
    if target is None and os.environ.get("GH_REPO") and command.group != "auth" and not absolute and not (
            command.group == "repo" and command.sub in REPO_POSITIONAL | {"list"}):
        target = parse_slug(os.environ["GH_REPO"])
    if not host and command.group != "api" and target:
        host = target.host
    if not host and (target or not command.uses_checkout_host()):
        host = default_host()
    if target and target.host in (None, host):
        return host, target
    repo = repository(cwd)
    if not host and repo and repo.get("unreadable") and not repo["remotes"]:
        print("ghr: could not read this checkout's remotes, so gh uses its active login. Pass --repo OWNER/REPO.", file=sys.stderr)
        return None, None
    if not host and os.environ.get("GH_HOST"):
        host = default_host()
    base = base_repository(repo, host)
    return host or (base.host if base else default_host()), base


def route(args, cwd="."):
    """Return {"account", "host", "target", "source"} for a gh command, or None to leave it alone."""
    command = Command(args)
    if command.group is None or (command.group in UNROUTED and command.words[:2] != ["auth", "token"]):
        return None
    if command.group == "auth" and command.flag("user", "u"):
        return None
    if any(name == "help" for name, _ in command.flags):
        return None
    config = read_config()
    owners = config.get("owners", [])
    if not owners and not config["mappings"]:
        return None
    cwd = canonical(cwd)
    host, target = destination(command, cwd)
    # gh sends GH_TOKEN to more than one host. An extension can contact any of them, so give it github.com only.
    if not host or (not command.known and host != "github.com"):
        return None
    if target and not target.repo:
        account = owner_account(owners, host, f"{target.owner}/any")
        if account:
            return {"account": account, "host": host, "target": target.owner, "source": "owner"}
    name = target.name if target else None
    try:
        mapping = resolve(cwd, host, target=name)
    except UnmappedError:
        account = None if target else next((r["account"] for r in owners if (r["owner"], r["host"]) == ("*", host)), None)
        return {"account": account, "host": host, "target": None, "source": "owner"} if account else None
    if mapping["host"] != host:
        raise RouterError(f"The rule for this folder is for {mapping['host']}, but the command contacts {host}.")
    return {"account": mapping["account"], "host": host, "target": name, "source": mapping.get("source", "folder")}


def known_accounts(host):
    config = read_config()
    return login_file().get(host, set()) | {
        rule["account"] for rule in [*config["mappings"], *config.get("owners", [])] if rule["host"] == host}


def token_key(host):
    return "GH_TOKEN" if host == "github.com" or host.endswith(".ghe.com") else "GH_ENTERPRISE_TOKEN"


def token_names(host):
    """The variables gh reads for this host, in its order."""
    return TOKEN_VARS[:2] if token_key(host) == "GH_TOKEN" else TOKEN_VARS[2:]


def ambient_token(host):
    return next((os.environ[name] for name in token_names(host) if os.environ.get(name)), None)


def drop_foreign_token(args, env, host):
    """Remove a pinned login when an API URL points at another host. gh would send it there."""
    absolute, contacted = url_host(Command(args))
    if absolute and contacted != host:
        for name in token_names(host):
            env.pop(name, None)
    return env


def decide(args, cwd="."):
    """Return (route, token, reason). Without a route, the reason says which login gh uses instead."""
    if os.environ.get("GHR_BYPASS") == "1":
        return None, None, {"source": "bypass", "detail": "GHR_BYPASS=1 turns routing off."}
    if os.environ.get("GHR_PINNED_ACCOUNT"):
        # `ghr exec` already chose one login for this process tree.
        return None, None, {"account": os.environ["GHR_PINNED_ACCOUNT"], "source": "ghr exec",
                            "detail": "ghr exec chose this login for the whole process."}
    selected = route(args, cwd)
    if not selected:
        return None, None, {"source": "none", "detail": "No rule applies. gh uses its active login."}
    host = selected["host"]
    token = token_for(host, selected["account"])
    ambient = ambient_token(host)
    if ambient and ambient != token:
        # An environment such as T3 Code may export the login of the folder a session started in.
        # Replace that one, but keep any token ghr does not know, such as a CI token or a PAT.
        managed = False
        for account in sorted(known_accounts(host) - {selected["account"]}):
            try:
                managed = managed or hmac.compare_digest(token_for(host, account).encode(), ambient.encode())
            except RouterError:
                continue
        if not managed:
            return None, None, {"source": "environment",
                                "detail": "GH_TOKEN or GITHUB_TOKEN holds a token ghr does not know. It overrides the rules."}
    return selected, token, None


def environment(args, cwd="."):
    """Return (environment for gh, route). The environment is unchanged when nothing is routed."""
    env = os.environ.copy()
    selected, token, reason = decide(args, cwd)
    if not selected:
        if reason["source"] == "ghr exec":
            drop_foreign_token(args, env, os.environ.get("GHR_PINNED_HOST", "github.com"))
        return env, None
    for name in token_names(selected["host"]):
        env.pop(name, None)
    env[token_key(selected["host"])] = token
    return env, selected


def refuse_switch(args):
    """Stop agents from changing the login that every other process shares."""
    if args[:1] == ["auth"] and "switch" in args and os.environ.get("GHR_BYPASS") != "1" and not sys.stdin.isatty():
        raise RouterError("gh auth switch changes the login for every running agent. ghr already picks the login "
                          "for each repository, so run the command you need directly. Set GHR_BYPASS=1 to switch anyway.")


def explain(args, cwd="."):
    selected, _, reason = decide(args, cwd)
    return selected or {"account": None, **reason}


def main():
    args = sys.argv[1:]
    try:
        refuse_switch(args)
        env, selected = environment(args)
        if selected and os.environ.get("GHR_DEBUG") == "1":
            print("ghr: " + json.dumps(selected), file=sys.stderr)
        binary = real_gh()
        os.execve(binary, [binary, *args], mark_tried(env, binary))
    except (RouterError, OSError) as error:
        print(f"ghr: {error}", file=sys.stderr)
        sys.exit(4)  # gh's own exit code for authentication problems.


def shim_text():
    command = python_command("ghr.gh")
    ready = f"[ -x {shlex.quote(command[0])} ]"
    if "-m" not in command:
        # This Python can outlive ghr. A Homebrew environment is removed together with it.
        ready += f" && [ -f {shlex.quote(str(Path(__file__).resolve()))} ]"
    return (f"#!/bin/sh\n# ghr-shim: picks the GitHub login for each repository. Remove with: ghr shim uninstall\n"
            f"if {ready}; then exec {shlex.join(command)} \"$@\"; fi\n"
            f"echo \"ghr: ghr is missing, so gh uses its active login. Reinstall ghr or delete $0.\" >&2\n"
            f"exec {shlex.quote(real_gh())} \"$@\"\n")


def path_folders():
    return [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(p)]


def shim_status():
    """Report where the shim is and whether PATH reaches it before gh."""
    first = next((f / "gh" for f in path_folders() if os.access(f / "gh", os.X_OK) and (f / "gh").is_file()), None)
    installed = [str(f / "gh") for f in path_folders() if is_shim(f / "gh")]
    return {"installed": installed, "active": bool(first and is_shim(first)), "first": str(first) if first else None}


def shim_path(folder=None):
    """Return where the shim goes. Refuse to replace anything else."""
    path = (canonical(folder) if folder else Path.home() / ".local" / "bin") / "gh"
    if (path.exists() or path.is_symlink()) and not is_shim(path):
        raise RouterError(f"{path} already exists and is not a ghr shim. Choose another folder with --dir.")
    return path


def install_shim(folder=None):
    path = shim_path(folder)
    folder = path.parent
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
