"""Run the real gh and record which host receives which token.

gh sends an environment token to more than one host, so a wrong guess in ghr would leak a login.
The offline fixture cannot show that. Here gh talks to a local socket and every token is fake.
"""
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import queue
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest

from ghr.core import is_shim, normalize_host
from support import ROOT

LOGINS = {"github.com": ("gh-active", "gh-rule"), "tenant.ghe.com": ("tn-active", "tn-rule"),
          "git.example.com": ("ge-active", "ge-rule")}
OWNER_OF = {f"FAKE-{login}": host for host, logins in LOGINS.items() for login in logins}
REAL = next((path for folder in os.environ.get("PATH", "").split(os.pathsep)
             for path in [shutil.which("gh", path=folder)] if path and not is_shim(path)), None)

COMMANDS = """
pr list
pr view 1
pr status
pr checkout 1
pr list -R acme/app
pr list -R tenant.ghe.com/corp/app
pr list -R git.example.com/corp/app
pr list -R ghe/o/r
pr list -R other.corp/o/r
pr list -R other.corp:8443/o/r
pr list -R git+https://other.corp/o/r
pr view https://other.corp/o/r/pull/3
pr view HTTPS://other.corp/o/r/pull/3
pr view https://other.corp/o/r/pull/3 -R git.example.com/a/b
pr view https://tenant.ghe.com/o/r/pull/3 -R acme/app
issue list
issue view https://other.corp/o/r/issues/3 -R git.example.com/a/b
issue transfer 1 acme/other
release list
run list
workflow list
label list
cache list
ruleset list
ruleset list -o acme
secret list
secret list --user
secret list --org acme
secret set X --user --body x
variable list
variable list --org acme
event subscription list
repo view
repo view justname
repo view acme/app
repo view tenant.ghe.com/corp/app
repo list
repo list acme
repo license list
repo gitignore list
repo deploy-key list
repo autolink list
repo fork --org acme
repo fork tenant.ghe.com/corp/app --org acme
repo fork tenant.ghe.com/corp/app
repo sync acme/app
repo edit --description x
repo create newrepo --private
repo delete tenant.ghe.com/corp/app --yes
search prs foo
search prs --repo acme/app
search code x --owner acme
gist list
gist view abc
gist view https://gist.tenant.ghe.com/u/abc
org list
status
status -o acme
ssh-key list
gpg-key list
project list --owner acme
project view 1 --owner acme
codespace list
api user
api --hostname tenant.ghe.com user
api --hostname git.example.com user
api --hostname other.corp user
api repos/acme/app
api repos/{owner}/{repo}
api http://other.corp/x
api https://other.corp/x
api https://git.example.com:8443/x
api https://api.github.com/user
api https://uploads.github.com/repos/acme/app/releases/1/assets
api https://api.tenant.ghe.com/user
api graphql -f query=query{viewer{login}}
api graphql -f query=query($o:String!){repository(owner:$o,name:"x"){id}} -f o=acme
attestation verify README -R acme/app
attestation trusted-root --hostname tenant.ghe.com
attestation verify README --owner acme --hostname tenant.ghe.com
browse -n -R tenant.ghe.com/corp/app
project link 1 --owner acme --repo tenant.ghe.com/corp/app
project link 1 --owner acme
repo fork other.ghe.com/o/r
repo fork other.corp/o/r
repo sync other.ghe.com/o/r
repo edit other.ghe.com/o/r --description x
repo delete other.corp/o/r --yes
repo archive other.ghe.com/o/r --yes
repo unarchive other.ghe.com/o/r --yes
repo create other.ghe.com/o/r --private
skill install other.ghe.com/o/r x
skill preview other.ghe.com/o/r x
skill install other.ghe.com/o/r@v1 x
repo fork ghe/o/r
repo fork other.corp:8443/o/r
repo view other.corp:8443/o/r
repo view other_x.corp/o/r
repo sync other_x.corp/o/r
repo create acme/new --private --template other.corp:8443/o/r
repo create acme/new --private -p other.ghe.com/o/r
repo sync acme/app -s other.ghe.com/o/r
co 1
co 1 -R tenant.ghe.com/o/r
own 1
myext list other.ghe.com/o/r
myext other.corp/o/r
myext --repo=other.ghe.com/o/r
extension exec myext list other.ghe.com/o/r
extension search x
extension install other.ghe.com/o/gh-r
extension install other.corp/o/gh-r
ext install tenant.ghe.com/o/gh-r
skill preview https://other.ghe.com/o/r x
nested
label clone tenant.ghe.com/o/r
label clone acme/app
issue transfer 1 tenant.ghe.com/o/r
issue create --title x --body y --parent https://tenant.ghe.com/o/r/issues/1
issue close 1 --duplicate-of https://tenant.ghe.com/o/r/issues/1
issue edit 1 --add-sub-issue https://other.corp/o/r/issues/1
issue develop 1 --branch-repo tenant.ghe.com/o/r --name x
pr view https://tenant.ghe.com/o/r/issues/3
pr close https://tenant.ghe.com/o/r/tree/main
pr checkout https://github.com/o/r
pr comment ssh://git@tenant.ghe.com/o/r --body x
pr view tenant.ghe.com/o/r
variable set X -b y
variable delete X
pr list -R tenant@tenant.ghe.com:o/r
repo view tenant@tenant.ghe.com:o/r
pr list --repo acme/app --repo=
repo create acme/new --private --template tenant.ghe.com/o/r
repo edit --homepage https://tenant.ghe.com/a/b
commented
continued
dollar -R tenant.ghe.com/o/r
skill search x
preview prompter
co 1
agent-task list
run view https://tenant.ghe.com/corp/app/actions/runs/1
release view v1 -R tenant.ghe.com/corp/app
issue create --title x --body https://tenant.ghe.com/o/r
pr create --title x --body y --head z
gist create README -p
gist clone https://gist.tenant.ghe.com/u/abc x
gist edit abc
org list --limit 1
repo set-default tenant.ghe.com/corp/app
repo rename x --yes
repo rename x -R tenant.ghe.com/corp/app --yes
repo archive tenant.ghe.com/corp/app --yes
repo clone tenant.ghe.com/corp/app x
repo clone corp x2
repo clone git@tenant.ghe.com:corp/app.git x3
tme
tpr corp/app
shellalias
""".strip().splitlines()
EXTRA = [
    # (checkout, environment, command)
    *[(place, {"GH_REPO": "tenant.ghe.com/corp/app"}, line) for place in ("hub", "none") for line in
      ("search prs foo", "gist list", "org list", "pr list", "api repos/{owner}/{repo}", "repo view", "secret list --user")],
    ("ghes", {"GH_REPO": "ghe/o/r"}, "pr list"),
    ("ghes", {"GH_REPO": "not a repo"}, "pr list"),
    *[(place, {"GH_HOST": host}, line) for place in ("hub", "tenant", "ghes") for host in ("tenant.ghe.com", "github.com", "other.corp")
      for line in ("pr list", "api user", "repo list", "pr list -R acme/app")],
    ("tenant", {"GIT_DIR": "{root}/hub/.git"}, "pr list"),
    ("hub", {"GIT_DIR": "{root}/tenant/.git"}, "pr list"),
    # T3 Code and similar tools export the login of the folder a session started in.
    *[("hub", {"GH_TOKEN": "FAKE-gh-active"}, line) for line in
      ("pr list -R tenant.ghe.com/corp/app", "api --hostname tenant.ghe.com user", "pr list", "repo fork tenant.ghe.com/corp/app --org acme")],
    *[("hub", {"GH_TOKEN": "FAKE-gh-active"}, line) for line in
      ("extension install tenant.ghe.com/o/gh-r", "extension exec myext tenant.ghe.com/o/r", "myext tenant.ghe.com/o/r", "own 1")],
    *[("tenant", {"GH_TOKEN": "FAKE-tn-active"}, line) for line in
      ("extension search x", "extension create --precompiled=go foo", "einst acme/gh-r", "eup")],
    ("ghes", {"GH_ENTERPRISE_TOKEN": "FAKE-ge-active"}, "api --hostname other.corp user"),
]
PINNED = ["pr list", "api user", "api --hostname tenant.ghe.com user", "api --hostname other.corp user", "api http://other.corp/x",
          "pr list -R tenant.ghe.com/corp/app", "pr list -R acme/app", "secret list --user", "gist list", "repo view", "tme"]


EXTENSION = """#!/bin/sh
for word; do case $word in *.*/*) host=${word#*=}; host=${host%%/*};; esac; done
case $host in ''|github.com|*.ghe.com) token=${GH_TOKEN:-$GITHUB_TOKEN};; *) token=$GH_ENTERPRISE_TOKEN;; esac
[ -n "$token" ] && curl -s --unix-socket "$GH_CONFIG_DIR/s" -H "Authorization: token $token" "http://${host:-github.com}/x"
"""


class Recorder(BaseHTTPRequestHandler):
    def address_string(self):
        return "local"

    def log_message(self, *args):
        pass

    def reply(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.headers.get("Host", ""), self.headers.get("Authorization", "")))
        body = json.dumps({"data": {"viewer": {"login": "x"}}, "login": "x", "id": 1}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Oauth-Scopes", "repo, read:org, gist, project, admin:org")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = reply


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # gh may exit before it reads the whole reply.


@unittest.skipUnless(REAL, "needs GitHub CLI")
class WireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Socket paths must be short.
        cls.temp = tempfile.TemporaryDirectory(prefix="ghrw", dir="/tmp")
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = root = Path(cls.temp.name).resolve()
        (root / "home").mkdir()
        base = {key: value for key, value in os.environ.items() if not key.startswith(("GH_", "GHR_", "GITHUB_", "GIT_"))}
        cls.env = {**base, "HOME": str(root / "home"), "PYTHONPATH": str(ROOT), "GHR_CONFIG": str(root / "ghr.json"),
                   "GIT_CONFIG_GLOBAL": str(root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1", "GH_PROMPT_DISABLED": "1",
                   "GH_NO_UPDATE_NOTIFIER": "1", "GIT_TERMINAL_PROMPT": "0", "T3CODE_HOME": str(root / "t3"),
                   "PATH": os.pathsep.join([str(root / "shims"), str(Path(REAL).parent), base["PATH"]])}
        for name, urls in {"hub": ["https://github.com/me/mine.git"], "tenant": ["https://tenant.ghe.com/corp/app.git"],
                           "ghes": ["https://git.example.com/corp/app.git"], "none": [],
                           "plus": ["git+ssh://git@tenant.ghe.com/corp/app.git", "https://github.com/up/stream.git"],
                           "gitlab": ["https://github.com/me/mine.git", "https://gitlab.com/me/mine.git"],
                           "mixed": ["https://tenant.ghe.com/corp/app.git", "https://github.com/up/stream.git"]}.items():
            subprocess.run(["git", "init", "-q", str(root / name)] if urls else ["mkdir", str(root / name)], check=True, env=cls.env)
            for remote, url in zip(("origin", "upstream"), urls):
                subprocess.run(["git", "-C", str(root / name), "remote", "add", remote, url], check=True, env=cls.env)
        # The default remote is not the one gh sorts first.
        shutil.copytree(root / "mixed", root / "resolved")
        subprocess.run(["git", "-C", str(root / "resolved"), "config", "remote.origin.gh-resolved", "base"], check=True, env=cls.env)
        shutil.copytree(root / "tenant", root / "main")
        subprocess.run(["git", "-C", str(root / "main"), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True, env=cls.env)
        (root / "ghr.json").write_text(json.dumps({"version": 1, "mappings": [], "owners": [
            {"owner": "*", "host": host, "account": logins[1]} for host, logins in LOGINS.items()]}))
        subprocess.run([sys.executable, "-m", "ghr", "shim", "install", "--dir", str(root / "shims")],
                       check=True, env=cls.env, cwd=ROOT, capture_output=True)
        cls.workers = queue.Queue()
        for number in range(6):
            folder = root / f"c{number}"
            folder.mkdir()
            cls.write_logins(folder, LOGINS)
            # An extension that sends the token from its environment to the host in its arguments.
            extension = root / "home" / ".local" / "share" / "gh" / "extensions" / "gh-myext" / "gh-myext"
            extension.parent.mkdir(parents=True, exist_ok=True)
            extension.write_text(EXTENSION)
            extension.chmod(0o755)
            (folder / "config.yml").write_text(f'version: "1"\nhttp_unix_socket: {folder}/s\naliases:\n'
                                               "    tme: api --hostname tenant.ghe.com user\n"
                                               "    tpr: pr list -R tenant.ghe.com/$1\n"
                                               "    co: pr checkout\n    einst: extension install\n    eup: extension upgrade --all\n    own: pr checkout $1 -R tenant.ghe.com/corp/app\n"
                                               "    shellarg: '!gh api --hostname $1 user'\n"
                                               "    shellalias: '!gh api --hostname tenant.ghe.com user'\n"
                                               "    commented: pr list # -R acme/app\n"
                                               "    continued: api\n        --hostname tenant.ghe.com user\n"
                                               "    nested: tme --verbose\n"
                                               "    dollar: pr list --search $x\n")
            server = Server(str(folder / "s"), Recorder)
            server.seen = []
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.addClassCleanup(server.server_close)
            cls.addClassCleanup(server.shutdown)
            cls.workers.put((folder, server))

    @staticmethod
    def write_logins(folder, logins):
        text = ""
        for host, (active, rule) in logins.items():
            text += (f"{host}:\n    users:\n        {active}:\n            oauth_token: FAKE-{active}\n"
                     f"        {rule}:\n            oauth_token: FAKE-{rule}\n    oauth_token: FAKE-{active}\n    user: {active}\n")
        (folder / "hosts.yml").write_text(text)
        (folder / "hosts.yml").chmod(0o600)

    def send(self, place, env, command, logins=None):
        """Run one command and return [(host, token)]."""
        folder, server = self.workers.get()
        try:
            server.seen.clear()
            if logins:
                self.write_logins(folder, logins)
            # Commands such as repo rename edit the checkout, so each one gets fresh copies.
            fresh = folder / "work"
            shutil.rmtree(fresh, ignore_errors=True)
            for name in {place.split("/")[0], *(n for n in ("hub", "tenant") if any("{root}" in v for v in env.values()))}:
                shutil.copytree(self.root / name, fresh / name)
            values = {key: value.format(root=fresh) for key, value in env.items()}
            result = subprocess.run(command, cwd=fresh / place, env={**self.env, "GH_CONFIG_DIR": str(folder), **values},
                                    capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
            self.assertNotIn("Traceback", result.stderr)
            return [(normalize_host(host.split(":")[0]), auth.split()[-1] if auth else None) for host, auth in server.seen]
        finally:
            if logins:
                self.write_logins(folder, LOGINS)
            self.workers.put((folder, server))

    def check(self, cases):
        """Every token must reach only its own host."""
        def run(case):
            return case, self.send(*case)
        contacted = 0
        with ThreadPoolExecutor(max_workers=6) as pool:
            for (place, env, command, *_), requests in pool.map(run, cases):
                for host, token in requests:
                    contacted += 1
                    with self.subTest(place=place, env=env, command=" ".join(command[-6:]), sent_to=host):
                        self.assertIn(OWNER_OF.get(token, host), (host,), f"{token} reached {host}")
        self.assertGreater(contacted, len(cases) // 3, "gh did not reach the recorder")

    def test_every_token_reaches_only_its_own_host(self):
        self.check([(place, {}, ["gh", *line.split()])
                    for place in ("hub", "tenant", "ghes", "none", "mixed") for line in COMMANDS])

    def test_unusual_checkouts(self):
        self.check([(place, {}, ["gh", *line.split()]) for place in ("resolved", "plus", "tenant/.git") for line in
                    ("pr list", "issue list", "run list", "variable set X -b y", "variable list", "secret list", "repo view", "api user")])

    def test_environment_variables_do_not_redirect_a_login(self):
        self.check([(place, env, ["gh", *line.split()]) for place, env, line in EXTRA])

    def test_pinned_logins_stay_on_their_host(self):
        ghr = [sys.executable, "-m", "ghr"]
        self.check([(place, {}, [*ghr, *start, *line.split()]) for place in ("hub", "tenant", "ghes") for line in [*PINNED, "label clone tenant.ghe.com/o/r", "shellalias", "shellarg tenant.ghe.com",
                                                                                         "extension install tenant.ghe.com/o/gh-r", "extension search x",
                                                                                         "extension exec myext list tenant.ghe.com/o/r", "co 1", "own 1"]
                    for start in (["gh", "--"], ["exec", "--", "gh"])])

    def test_unlisted_github_login_and_mixed_remotes(self):
        logins = {host: LOGINS[host] for host in ("tenant.ghe.com", "git.example.com")}
        self.check([(place, {}, ["gh", *line.split()], logins) for place in ("mixed", "tenant") for line in
                    ("pr list", "api user", "repo view", "secret list --user")])

    def test_the_rule_decides_the_login(self):
        for place, line, expected in [
                ("hub", "pr list", "gh-rule"), ("tenant", "pr list", "tn-rule"), ("ghes", "pr list", "ge-rule"),
                ("tenant", "pr list -R github.com/acme/app", "gh-rule"), ("ghes", "api user", "gh-rule"),
                ("hub", "api --hostname tenant.ghe.com user", "tn-rule"), ("hub", "tme", "tn-rule"), ("none", "tpr corp/app", "tn-rule"),
                ("hub", "shellalias", "tn-rule"), ("tenant", "search prs foo", "gh-rule"), ("mixed", "pr list", "gh-rule"),
                ("ghes", "repo view acme/app", "gh-rule"), ("tenant", "co 1", "tn-rule"), ("ghes", "co 1", "ge-rule"), ("mixed", "co 1", "gh-rule"), ("none", "gist list", "gh-rule")]:
            with self.subTest(place=place, line=line):
                self.assertIn(f"FAKE-{expected}", [token for _, token in self.send(place, {}, ["gh", *line.split()])])

    def test_with_only_github_every_command_uses_the_rule(self):
        only = {"github.com": LOGINS["github.com"]}
        rules = self.root / "one.json"
        rules.write_text(json.dumps({"version": 1, "mappings": [], "owners": [{"owner": "*", "host": "github.com", "account": "gh-rule"}]}))
        for line in ("co 1", "myext list", "repo edit --homepage https://example.com/docs/site", "repo create acme/new --private --homepage https://example.com/a/b",
                     "project list", "gist view https://gist.github.com/abc123", "repo autolink create A- https://jira.example.com/browse/<num>",
                     "pr view https://github.com/me/mine/tree/x", "label clone acme/app", "variable list", "pr list", "secret list --user", "repo fork --org acme", "repo list", "repo view x", "project list --owner acme", "gist list",
                     "event subscription list", "variable list --org acme", "repo license list", "codespace list"):
            with self.subTest(line):
                for place in ("hub", "gitlab"):
                    seen = self.send(place, {"GHR_CONFIG": str(rules)}, ["gh", *line.split()], only)
                    self.assertEqual({token for _, token in seen}, {"FAKE-gh-rule"}, place)

    def test_one_login_never_reaches_a_host_you_did_not_sign_in_to(self):
        lines = [line for line in COMMANDS if "other" in line or "ghe/" in line or "tenant." in line or line in ("pr list", "tme", "nested", "shellalias")]
        for host in ("github.com", "git.example.com"):
            rules = self.root / f"only-{host}.json"
            rules.write_text(json.dumps({"version": 1, "mappings": [], "owners": [
                {"owner": "*", "host": host, "account": LOGINS[host][1]}]}))
            start = [["gh"], [sys.executable, "-m", "ghr", "gh", "--"]]
            self.check([(place, {"GHR_CONFIG": str(rules)}, [*command, *line.split()], {host: LOGINS[host]})
                        for place in (("hub",) if host == "github.com" else ("ghes",)) for line in lines for command in start])

    def test_alias_formats_that_gh_writes(self):
        folder, server = self.workers.get()
        config = folder / "config.yml"
        original = config.read_text()
        head = original.split("aliases:")[0]
        try:
            for aliases, line, expected in (
                    ("{}", "pr list", "gh-rule"), ("{} # none", "pr list", "gh-rule"), ("# none", "pr list", "gh-rule"),
                    ("{b: pr list -R tenant.ghe.com/o/r}", "b", "tn-rule"), ("{a: pr list, b: 'api --hostname tenant.ghe.com user'}", "b", "tn-rule"),
                    ("{a: b --limit 3, b: pr list -R tenant.ghe.com/o/r}", "a", "tn-rule"), ("[odd]", "pr list", "gh-rule")):
                with self.subTest(aliases):
                    config.write_text(head + "aliases: " + aliases + "\n")
                    env = {**self.env, "GH_CONFIG_DIR": str(folder)}
                    result = subprocess.run([sys.executable, "-m", "ghr", "which", "--", *line.split()], cwd=self.root / "hub", env=env,
                                            capture_output=True, text=True)
                    self.assertEqual(json.loads(result.stdout)["account"], expected)
            for text in ("", "\n# only a comment\n"):
                with self.subTest(config=text):
                    config.write_text(text)
                    result = subprocess.run([sys.executable, "-m", "ghr", "which", "--", "co", "1"], cwd=self.root / "tenant", env=env,
                                            capture_output=True, text=True)
                    self.assertEqual(json.loads(result.stdout)["account"], "tn-rule")
            # Check the format against gh itself.
            config.write_text(head + "aliases:\n    co: pr checkout\n")
            subprocess.run([REAL, "alias", "delete", "co"], env=env, capture_output=True, check=True)
            subprocess.run([REAL, "alias", "set", "mine", "pr list -R tenant.ghe.com/o/r --search 'a, b: {c}'"], env=env, capture_output=True, check=True)
            result = subprocess.run([sys.executable, "-m", "ghr", "which", "--", "mine"], cwd=self.root / "hub", env=env, capture_output=True, text=True)
            self.assertEqual(json.loads(result.stdout)["account"], "tn-rule", config.read_text())
            self.check_written_aliases(folder, server, env, head)
        finally:
            config.write_text(original)
            self.workers.put((folder, server))

    def check_written_aliases(self, folder, server, env, head):
        """Let gh save awkward aliases in both of its formats, then compare the routing with what it contacts."""
        tenant = "-R tenant.ghe.com/o/r"
        aliases = {
            "newline": f"pr list\n{tenant}", "tab": f"pr list\t{tenant}", "crlf": f"pr list\r\n{tenant}",
            "host": "api user\n--hostname tenant.ghe.com", "comment": f"pr list # {tenant}", "hash": f"pr list {tenant} --base a#b",
            "back": f"pr list {tenant} --base 'a\\\\b \\d'", "quote": f"pr list {tenant} --base \"it's, {{x}}: 'y'\"",
            "a:b": f"pr list {tenant}", "two words": f"pr list {tenant}", "\U0001f600": f"pr list {tenant}", "caf\u00e9": f"pr list {tenant}",
            "midhash": f"pr list {tenant} --base a#b", "emoji": f"pr list {tenant} --base \U0001f600", "nbsp": f"pr list {tenant} --base a\u00a0b", "dollar": "pr list -R $1/o/r",
            "long": f"pr list --base '{'word ' * 60}' {tenant}", "pr mine": f"pr list {tenant}", "sh": f"!gh pr list {tenant}",
            "multi": f"!gh pr list {tenant}\necho done\n", "plain": "pr list", "co": f"pr checkout 1 {tenant}"}
        for start in ("aliases: {}\n", "aliases:\n    keep: pr status\n"):
            for name, text in aliases.items():
                (folder / "config.yml").write_text(head + start)
                saved = subprocess.run([REAL, "alias", "set", name, "-", "--clobber"], env=env, input=text, capture_output=True, text=True)
                if saved.returncode:
                    continue
                server.seen.clear()
                command = ["gh", *name.split(" "), *(["tenant.ghe.com"] if name == "dollar" else [])]
                subprocess.run(command, cwd=self.root / "hub", env=env, capture_output=True, timeout=60)
                seen = [(normalize_host(host.split(":")[0]), auth.split()[-1] if auth else None) for host, auth in server.seen]
                with self.subTest(start=start, name=name, saved=(folder / "config.yml").read_text().split("aliases:")[1][:300]):
                    self.assertTrue(seen)
                    for host, token in seen:
                        self.assertIn(OWNER_OF.get(token, host), (host,))
                    if "|" in (folder / "config.yml").read_text().split("aliases:")[1] and name in ("newline", "host"):
                        # ghr does not read values that span lines. It warns and sets no login.
                        self.assertEqual({token for _, token in seen}, {"FAKE-tn-active"})
                    elif name in ("newline", "tab", "crlf", "host", "back", "quote", "a:b", "caf\u00e9", "dollar", "long", "sh", "multi", "emoji", "midhash",
                                  "\U0001f600", "co"):
                        self.assertEqual({token for _, token in seen}, {"FAKE-tn-rule"})
                    if name == "plain":
                        self.assertEqual({token for _, token in seen}, {"FAKE-gh-rule"})

    def test_paths_and_other_sites_are_not_hosts(self):
        for line in ("gist create a.b/c/d", "skill install acme/app docs.v1/a/b", "repo autolink create A- https://jira.example.com/browse/x",
                     "repo create acme/new --private --source a.b/c/d", "repo list --json name --template {{.a}}/{{.b}}/x", "co 1"):
            with self.subTest(line):
                env = {**self.env, "GH_CONFIG_DIR": str(self.root / "c0")}
                result = subprocess.run([sys.executable, "-m", "ghr", "which", "--", *line.split()], cwd=self.root / "hub", env=env,
                                        capture_output=True, text=True)
                self.assertEqual(json.loads(result.stdout)["account"], "gh-rule")

    def test_piped_query_reaches_gh(self):
        folder, server = self.workers.get()
        try:
            command = 'gh api graphql -F query=@<(echo "query{viewer{login}}") --verbose'
            result = subprocess.run(["bash", "-c", command], cwd=self.root / "hub", capture_output=True, text=True, timeout=60,
                                    env={**self.env, "GH_CONFIG_DIR": str(folder)})
            self.assertIn("viewer", result.stdout.split("< HTTP")[0])
        finally:
            self.workers.put((folder, server))


if __name__ == "__main__":
    unittest.main()
