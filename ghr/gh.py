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
import stat
import sys
from urllib.parse import unquote, urlsplit

from .core import (RouterError, TOKEN_VARS, UnmappedError, canonical, git, git_dir_repository, is_shim, mark_tried,
                   normalize_host, normalize_repo, owner_account, parse_remote, python_command, read_config, real_gh, repository, resolve, token_for)

# These commands manage gh itself or its stored logins. They must see gh's real state.
UNROUTED = {"auth", "config", "alias", "extension", "extensions", "ext", "completion", "help", "version", "licenses"}

# gh sends GH_TOKEN to github.com and every *.ghe.com host, and GH_ENTERPRISE_TOKEN to any other host. So ghr
# must know the host before it sets a login. Checked against gh 2.105 by tests/test_wire.py.
# These always contact gh's default host.
DEFAULT_HOST_COMMANDS = {"search", "org", "status", "ssh-key", "gpg-key"}
# These contact the host of the repository they act on.
REPOSITORY_COMMANDS = {"pr", "issue", "release", "run", "workflow", "label", "cache", "browse", "ruleset", "secret", "variable"}
# Flags besides --repo that name a repository, an issue, or a pull request.
REPOSITORY_FLAGS = {"branch-repo", "parent", "source", "duplicate-of", "resource", "blocked-by", "blocking",
                    "add-sub-issue", "add-blocked-by", "add-blocking", "remove-sub-issue", "remove-blocked-by", "remove-blocking",
                    "R", "repo"}
# These accept -o for an organization. Elsewhere -o is an output file.
ORG_SHORT_FLAG = {"attestation", "codespace", "ruleset", "secret", "status", "variable"}
REPO_POSITIONAL = {"view", "clone", "edit", "delete", "archive", "unarchive", "fork", "sync", "create", "set-default"}
SLUG = re.compile(r"(?:([A-Za-z0-9][A-Za-z0-9.-]*)/)?([A-Za-z0-9_][A-Za-z0-9_-]*)/([A-Za-z0-9_.-]+)")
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


class UnsureError(RouterError):
    """ghr cannot tell which host gh will contact, so it must not hand over a login."""

    def __init__(self, what, firm=False):
        super().__init__(what)
        self.firm = firm  # The command names something that no login should go to.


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
            parsed = urlsplit(re.sub(r"^git\+", "", value, flags=re.IGNORECASE))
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
    remote = parse_remote(value) if value.startswith("git@") else None  # The only user gh accepts here.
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
            # Reading a pipe would take the query away from gh.
            regular = stat.S_ISREG(os.stat(query[1:]).st_mode)
            query = Path(query[1:]).read_text(encoding="utf-8") if regular else ""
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
        """Return the last value, which is the one gh uses even if it is empty."""
        found = [value for name, value in self.flags if name in names]
        return (found[-1] or None) if found else None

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

    def urls(self):
        return [word for word in self.words[2:] if "://" in word]

    def item_url(self):
        """Return a pull request or issue URL. gh reads any other URL as a branch name."""
        kinds = {"pr": "pull", "issue": "issues|pull"}.get(self.group)
        return next((url for url in self.urls() if kinds and re.match(rf"https?://[^/]+/[^/]+/[^/]+/(?:{kinds})/\d+", url, re.IGNORECASE)), None)

    def second_repository(self):
        """Return the other repository of a command that contacts two."""
        if (self.group, self.sub) == ("label", "clone"):
            return self.words[2] if len(self.words) > 2 else None
        if (self.group, self.sub) == ("issue", "transfer"):
            return self.words[3] if len(self.words) > 3 else None
        return None

    def mentioned_hosts(self, known):
        """Return the hosts named anywhere on the command line that a login could go to."""
        found = {self.hostname()} - {None}
        for value in [*self.words[1:], *(value for _, value in self.flags)]:
            for text in re.findall(r"[A-Za-z0-9][A-Za-z0-9.-]*", value):
                if "." in text and (normalize_host(text) in known or not self.known and text.lower().endswith(".ghe.com")):
                    found.add(normalize_host(text))
        if not self.known:
            # An extension can take a repository anywhere.
            for value in [*self.words[1:], *(value for _, value in self.flags)]:
                target = parse_slug(value) if "/" in value else None
                if target and target.host and "." in target.host:
                    found.add(target.host)
        names = REPOSITORY_FLAGS
        if (self.group, self.sub) == ("repo", "create"):
            names = {"template", "p"}  # --source is a folder on this machine.
        elif (self.group, self.sub) == ("repo", "sync"):
            names = {*names, "s"}
        for value in (value for name, value in self.flags if name in names and "/" in value):
            target = parse_slug(value)
            if not target:
                raise UnsureError("the repository in this command")
            if target.host:
                found.add(target.host)
        return found

    def repo_flag(self):
        return self.flag("R", "repo") if self.group != "api" else None

    def target(self):
        """Return the explicit target, or None when the command uses the current checkout."""
        if self.group == "api":
            if self.endpoint.strip("/") == "graphql":
                return parse_graphql(self.fields())
            if "://" in self.endpoint:
                return parse_slug(self.endpoint)
            return parse_endpoint(self.endpoint, fields=self.fields())
        if self.item_url():
            return parse_slug(self.item_url())  # gh prefers it to --repo.
        if self.repo_flag() and self.group != "repo":
            return parse_slug(self.repo_flag())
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
            return parse_slug(self.repo_flag()) if self.repo_flag() else None
        if self.group == "search":
            return parse_search(" ".join(self.words[2:]))
        return parse_slug(self.urls()[0]) if self.urls() and self.group not in ("pr", "issue") else None


def yaml_string(text):
    """Decode one YAML string exactly as gh does, or return None."""
    if text[:1] == "'":
        return text[1:-1].replace("''", "'") if re.fullmatch(r"'(?:[^']|'')*'", text) else None
    if text[:1] == '"':
        def character(match):
            return json.dumps(chr(int(match[1], 16)))[1:-1] if match[1] else match[0]

        try:
            # YAML writes an emoji as \UXXXXXXXX, which JSON does not know.
            text = re.sub(r"\\(?:U([0-9A-Fa-f]{8})|.)", character, text)
            value = json.loads(text, strict=False)  # Fails on the escapes that only YAML has.
        except ValueError:
            return None
        return value if isinstance(value, str) else None
    return None if text[:1] in tuple("|>&*!%@`[]{}") else text


def flow_mapping(text):
    """Split a one-line YAML mapping such as {a: b, c: 'd'} into its raw keys and values, or return None."""
    if text[:1] != "{" or text[-1:] != "}":
        return None
    pairs, rest = [], text[1:-1].strip()
    quoted = r"""'(?:[^']|'')*'|"(?:[^"\\]|\\.)*\""""
    item = re.compile(rf"({quoted}|[^\s'\",{{}}\[\]][^,{{}}\[\]]*?)\s*:\s+({quoted}|[^\s'\",{{}}\[\]][^,{{}}\[\]]*?)\s*(?:,\s*|$)")
    while rest:
        match = item.match(rest)
        if not match:
            return None
        pairs.append(match.groups())
        rest = rest[match.end():]
    return pairs


def read_aliases():
    """Read the user's aliases from gh's config. An alias that ghr cannot read is None.

    Return None if ghr cannot tell which aliases exist.
    """
    folder = os.environ.get("GH_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config", "gh")
    try:
        lines = Path(folder, "config.yml").read_text(encoding="utf-8").split("\n")
    except FileNotFoundError:
        return {"co": "pr checkout"}  # The default alias of gh.
    except (OSError, UnicodeDecodeError):
        return None
    if not any(line.strip() and not line.lstrip().startswith("#") for line in lines):
        return {"co": "pr checkout"}
    inside, pairs, depth = False, [], None
    for line in lines:
        if re.match(r"[^\s#]", line):
            inside = line.startswith("aliases:")
            rest = line[len("aliases:"):].strip() if inside else ""
            if rest and rest != "null" and not rest.startswith("#"):
                # gh writes {a: b} on one line after the last alias was deleted.
                pairs = flow_mapping(rest)
                if pairs is None:
                    pairs = flow_mapping(re.sub(r"\s+#[^{}'\"]*$", "", rest))
                if pairs is None:
                    return None
            continue
        indent = len(line) - len(line.lstrip())
        if not inside or not line.strip() or line.lstrip().startswith("#"):
            continue
        if depth is not None and indent > depth:
            if not pairs:
                return None
            pairs[-1] = (pairs[-1][0], "|")  # A value on several lines.
            continue
        match = re.fullmatch(r"""('(?:[^']|'')*'|"(?:[^"\\]|\\.)*"|[^'"].*?)\s*:(?:\s+(.*))?""", line.strip())
        if not match:
            return None
        depth, value = indent, match[2] or ""
        pairs.append((match[1], value if value[:1] in ("'", '"') else re.sub(r"(^|\s+)#.*", "", value)))
    known = {yaml_string(name): yaml_string(value) for name, value in pairs}
    return None if None in known else known


def is_builtin(words):
    """Return True if the words start with one of gh's own commands, which an alias cannot replace."""
    name = known_command(words)
    commands = flag_table()["commands"]
    return bool(name) and (" " in name or not any(key.startswith(name + " ") for key in commands))


def alias_expansion(args):
    """Expand a user's gh aliases as gh does. Return the text of a shell alias, whose gh commands reach the shim again."""
    known = read_aliases()
    if known is None:
        if is_builtin(Command(args).words):
            return args
        raise UnsureError("this gh alias")
    for _ in range(10):
        if is_builtin(args):
            return args
        size = next((size for size in range(len(args), 0, -1) if " ".join(args[:size]) in known), 0)
        if not size:
            return args
        text = known[" ".join(args[:size])]
        if text is None:
            raise UnsureError("this gh alias")
        if text.startswith("!"):
            return text
        extra = []
        for number, value in enumerate(args[size:], 1):
            # gh appends arguments only if the alias has no placeholder left.
            if "$" in text:
                text = text.replace(f"${number}", value)
            else:
                extra.append(value)
        try:
            args = shlex.split(text)
            if re.search(r"(^|\s)#", text) and args != shlex.split(text, comments=True):
                raise UnsureError("this gh alias")  # gh and Python disagree about where a comment starts.
        except ValueError as error:
            raise UnsureError("this gh alias") from error
        args += extra
    raise UnsureError("this gh alias")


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


def known_hosts():
    config = read_config()
    return set(login_file()) | {rule["host"] for rule in [*config["mappings"], *config.get("owners", [])]}


def host_of(url):
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    if not host:
        raise UnsureError("this URL")
    return normalize_host(re.sub(r"^www\.", "", host))


def base_repository(repo, host=None, defaults=True):
    """Choose the remote gh would use for a checkout without prompting."""
    remotes = [r for r in (repo or {}).get("remotes", []) if r["direction"] == "fetch"]
    if host:
        remotes = [r for r in remotes if r["host"] == host]
    else:
        # gh skips remotes on hosts where you are not signed in. It always counts its default host.
        signed_in = {*login_file(), "github.com", default_host()}
        remotes = [r for r in remotes if r["host"] in signed_in] or remotes
    if not remotes:
        return None
    resolved = git(repo["path"], "config", "--get-regexp", r"^remote\..*\.gh-resolved$").stdout if defaults else ""
    order = {"upstream": 0, "github": 1, "origin": 2}
    remotes.sort(key=lambda r: order.get(r["name"].lower(), 3))
    values = dict(line.partition(" ")[::2] for line in resolved.splitlines())
    for remote in remotes:
        value = values.get(f"remote.{remote['name']}.gh-resolved")
        chosen = parse_slug(value) if value and value != "base" else None
        if chosen:
            return Target(chosen.owner, chosen.repo, remote["host"])  # gh ignores a host in this value.
        if value:
            break
    else:
        remote = remotes[0]
    owner, name = remote["repo"].split("/")
    return Target(owner, name, remote["host"])


def destination(command, repo):
    """Return (host, target) for the one host gh will contact. Raise UnsureError if there could be another."""
    default = default_host()
    pinned = normalize_host(os.environ["GH_HOST"]) if os.environ.get("GH_HOST") else None
    target = command.target()
    if command.group == "api":
        absolute, host = url_host(command)
        if absolute and not host:
            raise UnsureError("this URL", firm=True)
        host = host or command.hostname() or default
        if target is None and not absolute and os.environ.get("GH_REPO"):
            target = parse_slug(os.environ["GH_REPO"])
        return host, target if target and target.host in (None, host) else base_repository(repo, host)
    if command.group == "auth":
        host = command.hostname() or default
        return host, base_repository(repo, host)
    if command.group in DEFAULT_HOST_COMMANDS or (command.group == "gist" and not any("/" in w for w in command.words[2:])):
        return default, target if target and target.host in (None, default) else base_repository(repo, default)

    # Every place that can name a repository. One that ghr cannot read could be on any host.
    named = [command.item_url() or command.repo_flag()]
    if command.group == "repo" and command.sub in REPO_POSITIONAL:
        named += [word for word in command.words[2:3] if "/" in word]
    if command.group == "skill" and command.sub in ("install", "preview") and not any(name == "from-local" for name, _ in command.flags):
        named += [re.sub(r"@[^/@:]+$", "", word) for word in command.words[2:3] if "/" in word]  # Without @VERSION.
    if not any(named) and not (command.group == "repo" and command.sub in REPO_POSITIONAL | {"list"}):
        named.append(os.environ.get("GH_REPO"))
        target = target or (parse_slug(named[-1]) if named[-1] else None)
    explicit = [parse_slug(value) for value in [*named, command.second_repository()] if value]
    if None in explicit:
        raise UnsureError("the repository in this command")
    hosts = {t.host or default for t in explicit}

    known = known_hosts() | {"github.com", default}
    # gh variable ignores the default that gh repo set-default saves.
    defaults = command.group != "variable"
    base = base_repository(repo, pinned, defaults)
    if repo and repo.get("unreadable") and not any(named) and (len(known) > 1 or not repo["remotes"]):
        raise UnsureError("this checkout's remotes")
    scoped = command.group in ("ruleset", "secret", "variable") and command.flag("org", "o", "user", "u") is not None
    scoped = scoped or any(name in ("user", "u") for name, _ in command.flags)
    if command.group in REPOSITORY_COMMANDS and not scoped:
        if not any(named):
            hosts.add(base.host if base else default)
        # gh may contact the host of a URL, or read the URL as a branch name and contact the checkout's host.
        for url in command.urls():
            hosts.add(host_of(url))
        for value in (value for name, value in command.flags if name in REPOSITORY_FLAGS and "://" in value):
            hosts.add(host_of(value))
    elif command.group == "repo" and command.sub in ("view", "clone") and target and target.repo:
        hosts = {target.host or default}
    else:
        # Anything else might use gh's default host, the checkout's host, or both.
        hosts |= {default, *command.mentioned_hosts(known)}
        if (command.group, command.sub) != ("repo", "autolink"):  # Its URLs belong to other sites.
            for url in command.urls():
                if re.match(r"(?:git\+)?(?:https?|ssh|git)://", url, re.IGNORECASE):
                    host = host_of(url)
                    hosts.add(host[len("gist."):] if command.group == "gist" and host.startswith("gist.") else host)
        if command.group == "codespace" and os.environ.get("GITHUB_API_URL"):
            hosts.add(host_of(os.environ["GITHUB_API_URL"]))
        hosts |= {r["host"] for r in (repo or {}).get("remotes", []) if r["host"] in known and pinned in (None, r["host"])}
        if not command.known:
            hosts |= known_hosts()
    if len(hosts) != 1:
        raise UnsureError("this command")
    host = next(iter(hosts))
    return host, target if target and target.host in (None, host) else base_repository(repo, host, defaults)


def only_github(args, repo):
    """Return True if a github.com token cannot reach another host.

    gh sends GH_TOKEN to github.com and *.ghe.com only. Without a tenant in sight, a wrong guess is harmless.
    """
    if known_hosts() | {default_host()} != {"github.com"}:
        return False
    text = " ".join([*args, os.environ.get("GH_REPO", ""), os.environ.get("GITHUB_API_URL", "")]).lower()
    return "ghe.com" not in text and not any(r["host"].endswith(".ghe.com") for r in (repo or {}).get("remotes", []))


def unrouted(command):
    """Commands that manage gh itself or its stored logins must see gh's real state."""
    if command.group is None or any(name == "help" for name, _ in command.flags):
        return True
    if command.group == "auth":
        return command.words[:2] != ["auth", "token"] or bool(command.flag("user", "u"))
    return command.group in UNROUTED


def check_extension(args, hosts):
    """Raise UnsureError if a `gh extension` command could take a login for these hosts to another one."""
    args = alias_expansion(list(args))
    command = Command(args) if isinstance(args, list) else None
    if command is None or command.group not in ("extension", "extensions", "ext"):
        return
    used, default = set(), default_host()
    if command.sub == "install":
        source = next(iter(command.words[2:]), "")
        if "/" in source:
            target = parse_slug(source)
            if not target:
                raise UnsureError("the repository in this command")
            used = {target.host or default}
    elif command.sub in ("search", "browse", "create"):
        used = {default}
    elif command.sub in ("exec", "upgrade"):
        extension = Command(args[args.index("exec") + 1:]) if "exec" in args else command
        extension.known = False
        used = {default, *known_hosts(), *extension.mentioned_hosts(known_hosts())}
    if used - hosts:
        raise UnsureError("this extension command")


def contact(args, cwd="."):
    """Return (command, host, target, repo) for a gh command line, or None if it needs no login from ghr."""
    args = alias_expansion(list(args))
    command = Command(args) if isinstance(args, list) else None
    if command is None or unrouted(command):
        return None
    # gh follows GIT_DIR.
    repo = git_dir_repository() if os.environ.get("GIT_DIR") else repository(canonical(cwd))
    try:
        if repo is None and os.environ.get("GIT_DIR"):
            raise UnsureError("the repository in GIT_DIR")
        return (command, *destination(command, repo), repo)
    except UnsureError as error:
        if error.firm or not only_github(args, repo):
            raise
        target = command.target()
        return command, "github.com", target if target and target.host in (None, "github.com") else base_repository(repo, "github.com"), repo


def select(contacted, cwd="."):
    """Return {"account", "host", "target", "source"}, or None when no rule applies."""
    command, host, target, repo = contacted
    owners = read_config().get("owners", [])
    if target and not target.repo:
        account = owner_account(owners, host, f"{target.owner}/any")
        if account:
            return {"account": account, "host": host, "target": target.owner, "source": "owner"}
    name = target.name if target else None
    try:
        mapping = resolve(repo["path"] if repo else cwd, host, target=name, repo=repo)
    except UnmappedError:
        account = None if target else next((r["account"] for r in owners if (r["owner"], r["host"]) == ("*", host)), None)
        return {"account": account, "host": host, "target": None, "source": "owner"} if account else None
    if mapping["host"] != host:
        raise RouterError(f"The rule for this folder is for {mapping['host']}, but the command contacts {host}.")
    return {"account": mapping["account"], "host": host, "target": name, "source": mapping.get("source", "folder")}


def route(args, cwd="."):
    """Return the login for a gh command, or None to leave it alone."""
    try:
        contacted = contact(args, cwd)
    except UnsureError:
        return None
    return select(contacted, cwd) if contacted else None


def known_accounts(host):
    config = read_config()
    return login_file().get(host, set()) | {
        rule["account"] for rule in [*config["mappings"], *config.get("owners", [])] if rule["host"] == host}


def token_key(host):
    return "GH_TOKEN" if host == "github.com" or host.endswith(".ghe.com") else "GH_ENTERPRISE_TOKEN"


def token_names(host):
    """The variables gh reads for this host, in its order."""
    return TOKEN_VARS[:2] if token_key(host) == "GH_TOKEN" else TOKEN_VARS[2:]


def token_hosts(token, hosts):
    """Return the hosts on which a token is one of the stored logins."""
    found = set()
    for host in hosts:
        for account in sorted(known_accounts(host)):
            try:
                if hmac.compare_digest(token_for(host, account).encode(), token.encode()):
                    found.add(host)
                    break
            except RouterError:
                continue
    return found


def ambient_hosts():
    """Return the hosts whose stored logins are in the environment."""
    found = set()
    for names in (TOKEN_VARS[:2], TOKEN_VARS[2:]):
        token = next((os.environ[name] for name in names if os.environ.get(name)), None)
        if token:
            found |= token_hosts(token, {host for host in known_hosts() if token_names(host) == names})
    return found


def ambient_token(host):
    return next((os.environ[name] for name in token_names(host) if os.environ.get(name)), None)


def decide(args, cwd="."):
    """Return (environment for gh, route, reason). Without a route, the reason says which login gh uses."""
    env = os.environ.copy()
    if env.get("GHR_BYPASS") == "1":
        return env, None, {"source": "bypass", "detail": "GHR_BYPASS=1 turns routing off."}
    pinned = env.get("GHR_PINNED_ACCOUNT")
    config = read_config()
    if not pinned and not config["mappings"] and not config.get("owners"):
        return env, None, {"source": "none", "detail": "No rules yet. gh uses its active login."}
    unsure = None
    try:
        contacted = contact(args, cwd)
        shell = alias_expansion(list(args)) if pinned else None
        if isinstance(shell, str) and not shim_status()["active"] and (
                known_hosts() | {default_host()} != {"github.com"} or "ghe.com" in " ".join([shell, *args]).lower()):
            raise UnsureError("this shell alias")  # Without the shim, nothing checks the commands inside it.
        if not contacted:
            # These commands get no login from ghr, but one may already be in the environment.
            held = {env.get("GHR_PINNED_HOST", "github.com")} if pinned else (
                ambient_hosts() if {"extension", "extensions", "ext"} & set(alias_expansion(list(args))) else set())
            if held:
                check_extension(args, held)
            return env, None, {"source": "none", "detail": "ghr does not route this command. gh uses its own state."}
        host = contacted[1]
    except UnsureError as error:
        contacted, host = None, None
        unsure = f"Could not tell which host gh contacts for {error}, so ghr set no login. gh uses its active one."
    if pinned:
        # `ghr exec` already chose one login for this process tree.
        own = env.get("GHR_PINNED_HOST", "github.com")
        if host == own:
            return env, None, {"account": pinned, "source": "ghr exec", "detail": "ghr exec chose this login for the whole process."}
        for name in token_names(own):
            env.pop(name, None)
        return env, None, {"source": "ghr exec", "warn": True, "detail": unsure or
                           f"This process has a login for {own}, but the command contacts {host}. gh uses its active login."}
    selected = select(contacted, cwd) if contacted else None
    token = token_for(host, selected["account"]) if selected else None
    # An environment such as T3 Code may export the login of the folder a session started in.
    # Replace that one, but keep any token ghr does not know, such as a CI token or a PAT.
    for names in (TOKEN_VARS[:2], TOKEN_VARS[2:]):
        ambient = next((env[name] for name in names if env.get(name)), None)
        if not ambient or ambient == token:
            continue
        family = {h for h in known_hosts() if token_names(h) == names}
        owners = token_hosts(ambient, family)
        if owners and (selected or host not in owners):
            for name in names:
                env.pop(name, None)
        elif not owners and host and token_names(host) == names:
            return env, None, {"source": "environment",
                               "detail": f"{names[0]} or {names[1]} holds a token ghr does not know. It overrides the rules."}
    if not selected:
        return env, None, {"source": "unsure" if unsure else "none", "warn": bool(unsure),
                           "detail": unsure or "No rule applies. gh uses its active login."}
    for name in token_names(host):
        env.pop(name, None)
    env[token_key(host)] = token
    return env, selected, None


def environment(args, cwd="."):
    """Return (environment for gh, route)."""
    env, selected, reason = decide(args, cwd)
    if reason and reason.get("warn"):
        print(f"ghr: {reason['detail']}", file=sys.stderr)
    return env, selected


def refuse_switch(args):
    """Stop agents from changing the login that every other process shares."""
    try:
        expanded = alias_expansion(list(args))
        args = expanded if isinstance(expanded, list) else []
    except UnsureError:
        pass
    if args[:1] == ["auth"] and "switch" in args and os.environ.get("GHR_BYPASS") != "1" and not sys.stdin.isatty():
        raise RouterError("gh auth switch changes the login for every running agent. ghr already picks the login "
                          "for each repository, so run the command you need directly. Set GHR_BYPASS=1 to switch anyway.")


def explain(args, cwd="."):
    _, selected, reason = decide(args, cwd)
    return selected or {"account": None, **{key: value for key, value in reason.items() if key != "warn"}}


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
