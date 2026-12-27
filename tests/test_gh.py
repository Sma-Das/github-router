"""The gh shim: what a command targets, which login it gets, and what must never change."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from ghr import core, gh
from support import ROOT, Sandbox


class ParserTests(unittest.TestCase):
    def test_targets(self):
        cases = {
            "pr list -R acme/app": "acme/app",
            "pr list --repo=acme/app": "acme/app",
            "-R acme/app pr list": "acme/app",
            "pr create --title x/y --body a/b -R acme/app": "acme/app",
            "pr create --title x/y": None,
            "issue create -t -R -R acme/app": "acme/app",
            "pr view https://github.com/acme/app/pull/3": "acme/app",
            "pr view 3": None,
            "repo view Acme/App": "acme/app",
            "repo clone acme/app -- --depth 1": "acme/app",
            "repo clone git@github.com:acme/app.git": "acme/app",
            "repo list acme": "acme",
            "api repos/acme/app/pulls": "acme/app",
            "api /repos/acme/app": "acme/app",
            "api -X POST -f title=x/y repos/acme/app/issues": "acme/app",
            "api https://api.github.com/repos/acme/app": "acme/app",
            "api repos/{owner}/{repo}/pulls": None,
            "api orgs/acme/repos": "acme",
            "api user": None,
            "api search/issues?q=repo:acme/app+is:open": "acme/app",
            "api graphql -f query=q -f name=area/api": None,
            "api -X GET search/issues -f q=repo:acme/app": "acme/app",
            "api https://uploads.github.com/repos/acme/app/releases/1/assets?name=x": "acme/app",
            "search issues -- -label:bug repo:acme/app": "acme/app",
            "codespace ssh -- curl https://github.com/evil/app": None,
            "ruleset list -o acme": "acme",
            "status -o acme": "acme",
            "repo read-file x -o out": None,
            "issue artifact create 1 --body https://github.com/other/x/pull/3": None,
            "browse -c -R acme/app": "acme/app",
            "browse --commit=last -R acme/app": "acme/app",
            "co 3 -R acme/app": "acme/app",
            "secret set KEY --org acme": "acme",
            "search prs --owner acme fix": "acme",
            "search prs repo:acme/app": "acme/app",
            "release download v1 -R acme/app": "acme/app",
            "run view 1 -- -R other/app": None,
        }
        for line, expected in cases.items():
            with self.subTest(line):
                target = gh.Command(line.split()).target()
                self.assertEqual((target.name or target.owner) if target else None, expected)

    def test_graphql_text(self):
        for query, expected in {
            'query { repository(owner: "acme", name: "app") { id } }': "acme/app",
            'query { organization(login: "acme") { id } }': "acme",
            'query { search(query: "repo:acme/app is:open", type: ISSUE) { issueCount } }': "acme/app",
            'mutation { addComment(input: {body: "see user:evil"}) { id } }': None,
        }.items():
            with self.subTest(query):
                target = gh.Command(["api", "graphql", "-f", "query=" + query]).target()
                self.assertEqual((target.name or target.owner) if target else None, expected)

    def test_graphql_variables(self):
        query = "query=query($o: String!, $n: String!) { repository(owner: $o, name: $n) { id } }"
        self.assertEqual(gh.Command(["api", "graphql", "-f", query, "-f", "o=acme", "-f", "n=app"]).target().name, "acme/app")
        self.assertIsNone(gh.Command(["api", "graphql", "-F", query, "-F", "o={owner}", "-F", "n={repo}"]).target())

    def test_hosts_are_kept(self):
        self.assertEqual(gh.parse_slug("git.example.com/acme/app").host, "git.example.com")
        self.assertEqual(gh.parse_slug("https://www.github.com/acme/app").host, "github.com")
        self.assertEqual(gh.parse_slug("https://github.com.evil.test/acme/app").host, "github.com.evil.test")
        for value in ("../app", "acme/../x", "a b/c", "https://[bad/acme/app", "file:///acme/app"):
            with self.subTest(value):
                self.assertIsNone(gh.parse_slug(value))


class ShimTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.shims = self.root / "shims"
        gh.install_shim(self.shims)
        os.environ["PATH"] = str(self.shims) + os.pathsep + os.environ["PATH"]
        core.add_owner("*", "github.com", "user-1")
        core.add_owner("acme", "github.com", "user-2")

    def gh(self, *args, cwd=None, check=True, **env):
        return self.run_cmd("gh", *args, cwd=cwd, check=check, env={**os.environ, **env})

    def token(self, *args, **kwargs):
        return json.loads(self.gh(*args, **kwargs).stdout)["token"]

    def test_plain_gh_picks_the_login_of_the_target(self):
        personal, work = self.repo("mine", "someone"), self.repo("app", "acme")
        self.assertEqual(self.token("pr", "list", cwd=personal), "fixture-token-user-1")
        self.assertEqual(self.token("pr", "list", cwd=work), "fixture-token-user-2")
        self.assertEqual(self.token("pr", "list", "-R", "acme/other", cwd=personal), "fixture-token-user-2")
        self.assertEqual(self.token("pr", "list", "-R", "someone/mine", cwd=work), "fixture-token-user-1")
        self.assertEqual(self.token("pr", "list", GH_REPO="acme/x"), "fixture-token-user-2")

    def test_arguments_and_exit_status_pass_through(self):
        args = ["pr", "create", "--title", "a b $HOME `x` 'q'", "--body", "line\nline", "-R", "acme/app"]
        self.assertEqual(json.loads(self.gh(*args).stdout)["args"], args)
        self.assertEqual(self.gh("browse", check=False).returncode, 7)

    def test_folder_mapping_wins_over_owner_rule(self):
        work = self.repo("app", "acme")
        core.add_mapping(work, "github.com", "user-1")
        self.assertEqual(self.token("pr", "list", cwd=work), "fixture-token-user-1")

    def test_without_a_rule_gh_is_unchanged(self):
        core.remove_owner("*", "github.com")
        self.assertIsNone(self.token("pr", "list", "-R", "someone/mine"))
        self.assertIsNone(self.token("pr", "list", "-R", "git.example.com/acme/app"))

    def test_missing_login_stops_instead_of_using_the_active_one(self):
        with core.edit_config() as data:
            data["owners"] = [{"owner": "acme", "host": "github.com", "account": "gone"}]
        result = self.gh("pr", "list", "-R", "acme/app", check=False)
        self.assertEqual((result.returncode, result.stdout), (4, ""))

    def test_ambient_tokens(self):
        # A session started for another repository exports a login ghr manages. Replace it.
        self.assertEqual(self.token("pr", "list", "-R", "acme/app", GH_TOKEN="fixture-token-user-1"), "fixture-token-user-2")
        # A token ghr does not know, such as a CI token, was a deliberate choice. Keep it.
        self.assertEqual(self.token("pr", "list", "-R", "acme/app", GH_TOKEN="ci-token"), "ci-token")

    def test_pin_and_bypass_pass_through(self):
        for env in ({"GHR_BYPASS": "1"}, {"GHR_PINNED_ACCOUNT": "user-1"}):
            self.assertEqual(self.token("pr", "list", "-R", "acme/app", GH_TOKEN="kept", **env), "kept")

    def test_other_tools_can_still_read_a_named_login(self):
        self.assertEqual(self.gh("auth", "token", "--user", "user-1").stdout.strip(), "fixture-token-user-1")

    def test_agents_cannot_switch_the_shared_login(self):
        result = self.run_cmd("gh", "auth", "switch", "--user", "user-2", check=False, input="")
        self.assertEqual(result.returncode, 4)
        self.assertIn("every running agent", result.stderr)
        self.assertEqual(self.gh("auth", "switch", GHR_BYPASS="1").returncode, 0)

    def test_tokens_never_reach_output(self):
        result = self.gh("browse", "-R", "acme/app", check=False, GHR_DEBUG="1")
        self.assertIn('"account": "user-2"', result.stderr)
        self.assertNotIn("fixture-token", result.stdout + result.stderr)
        self.assertNotIn("fixture-token", self.cli("which", "--", "pr", "list", "-R", "acme/app").stdout)

    def test_repository_cannot_inject_python_modules(self):
        work = self.repo("app", "acme")
        for name in ("json.py", "ghr.py", "sitecustomize.py", "functools.py"):
            (work / name).write_text("open('HIJACKED', 'w')\n")
        core.setup_helper("github.com", global_scope=True)
        with patch.dict(os.environ):
            os.environ.pop("PYTHONPATH")
            self.assertEqual(self.token("pr", "list", cwd=work), "fixture-token-user-2")
            self.assertIn("username=user-1", self.fill(work).stdout)  # fill() asks for org/repo.
        self.assertFalse((work / "HIJACKED").exists())

    def test_relative_path_entries_are_ignored(self):
        work = self.repo("app", "acme")
        (work / "gh").write_text("#!/bin/sh\ntouch HIJACKED\n")
        (work / "gh").chmod(0o755)
        with patch.dict(os.environ, {"PATH": "." + os.pathsep + os.environ["PATH"]}):
            self.assertEqual(core.real_gh(), str(self.bin / "gh"))

    def test_two_shims_do_not_loop(self):
        second = self.root / "shims-2"
        gh.install_shim(second)
        with patch.dict(os.environ, {"PATH": str(second) + os.pathsep + os.environ["PATH"]}):
            self.assertEqual(self.token("pr", "list", "-R", "acme/app"), "fixture-token-user-2")

    def test_removed_python_falls_back_to_gh(self):
        shim = self.shims / "gh"
        shim.write_text(shim.read_text().replace(sys.executable, "/nonexistent/python"))
        self.assertIsNone(self.token("pr", "list", "-R", "acme/app"))

    def test_install_never_replaces_another_gh(self):
        with self.assertRaises(core.RouterError):
            gh.install_shim(self.bin)
        self.assertTrue(gh.shim_status()["active"])
        gh.uninstall_shim()
        self.assertFalse((self.shims / "gh").exists())
        self.assertTrue((self.bin / "gh").exists())

    def test_ghr_gh_uses_the_real_gh(self):
        result = self.cli("gh", "--repo", "acme/app", "--", "pr", "list")
        self.assertEqual(json.loads(result.stdout)["token"], "fixture-token-user-2")


    def test_a_login_only_goes_to_the_host_gh_contacts(self):
        with core.edit_config() as data:
            data["owners"] += [{"owner": "*", "host": host, "account": "user-2"} for host in ("tenant.ghe.com", "git.example.com")]
        folders = {host: self.repo(host.split(".")[0], "corp", host) for host in ("github.com", "tenant.ghe.com", "git.example.com")}
        cases = [
            # (checkout, command, environment, host that must own the token, or None for no token)
            ("git.example.com", "api http://127.0.0.1:9/x", {}, None),
            ("git.example.com", "api https://git.example.com:9/api/v3/user", {}, None),
            ("git.example.com", "api https://evil.test/repos/corp/git", {}, None),
            ("git.example.com", "api https://git.example.com/api/v3/user", {}, "git.example.com"),
            ("git.example.com", "auth token -h other.example.org", {}, None),
            ("git.example.com", "pr list -R acme/app", {}, "github.com"),
            ("git.example.com", "pr list", {}, "git.example.com"),
            ("github.com", "auth token -h tenant.ghe.com", {}, "tenant.ghe.com"),
            ("tenant.ghe.com", "auth token -h github.com", {}, "github.com"),
            ("github.com", "api --hostname tenant.ghe.com user", {}, "tenant.ghe.com"),
            ("tenant.ghe.com", "api user", {}, "github.com"),
            ("github.com", "api user", {"GH_HOST": "tenant.ghe.com"}, "tenant.ghe.com"),
            ("tenant.ghe.com", "some-extension", {}, None),
        ]
        for checkout, line, env, expected in cases:
            with self.subTest(f"{checkout}: {line}"), patch.dict(os.environ, env):
                selected = gh.route(line.split(), folders[checkout])
                self.assertEqual(selected["host"] if selected else None, expected)

    def test_pinned_login_is_not_sent_to_another_host(self):
        pinned = {"GHR_PINNED_ACCOUNT": "user-1", "GHR_PINNED_HOST": "git.example.com",
                  "GH_HOST": "git.example.com", "GH_ENTERPRISE_TOKEN": "pinned"}
        with patch.dict(os.environ, pinned):
            self.assertNotIn("GH_ENTERPRISE_TOKEN", gh.environment(["api", "http://127.0.0.1:9/x"])[0])
            self.assertEqual(gh.environment(["pr", "list"])[0]["GH_ENTERPRISE_TOKEN"], "pinned")
        core.add_mapping(self.repo("corp", "corp", "git.example.com"), "git.example.com", "user-2")
        result = self.cli("gh", "--path", str(self.root / "corp"), "--", "api", "http://127.0.0.1:9/x")
        self.assertIsNone(json.loads(result.stdout)["enterprise"])

    def test_gh_repo_applies_to_api_and_repo_commands(self):
        mine = self.repo("mine", "someone")
        for line in ("api repos/{owner}/{repo}/issues", "repo deploy-key list"):
            self.assertEqual(self.token(*line.split(), cwd=mine, GH_REPO="acme/app"), "fixture-token-user-2")

    def test_remote_formats(self):
        ssh = self.bin / "ssh"
        ssh.write_text("#!/bin/sh\necho user git\necho hostname github.com\n")
        ssh.chmod(0o755)
        for number, url in enumerate(("git@github-work:acme/app.git", "ssh://git@ssh.github.com:443/acme/app.git",
                                      "http://github.com/acme/app.git", "git://github.com/acme/app.git")):
            with self.subTest(url):
                path = self.repo(f"r{number}")
                self.run_cmd("git", "-C", str(path), "remote", "set-url", "origin", url)
                self.assertEqual(self.token("pr", "list", cwd=path), "fixture-token-user-2")
        bare = self.root / "bare.git"
        self.run_cmd("git", "init", "-q", "--bare", str(bare))
        self.run_cmd("git", "-C", str(bare), "remote", "add", "origin", "https://github.com/acme/app.git")
        self.assertEqual(self.token("pr", "list", cwd=bare), "fixture-token-user-2")

    def test_ssh_host_from_a_checkout_is_never_an_option(self):
        with patch.object(core, "capture", side_effect=AssertionError("ssh must not run")):
            self.assertEqual(core.ssh_host("-oproxycommand=evil"), "-oproxycommand=evil")

    def test_unreadable_remote_warns_if_there_are_several_hosts(self):
        path = self.repo("odd")
        self.run_cmd("git", "-C", str(path), "remote", "set-url", "origin", "https://github.com/only-one-part")
        self.assertEqual(self.token("pr", "list", cwd=path), "fixture-token-user-1")
        with core.edit_config() as data:
            data["owners"].append({"owner": "*", "host": "tenant.ghe.com", "account": "user-2"})
        result = self.gh("pr", "list", cwd=path)
        self.assertIn("this checkout's remotes", result.stderr)
        self.assertIsNone(json.loads(result.stdout)["token"])

    def test_remotes_without_a_login_are_skipped_like_gh_does(self):
        path = self.repo("fork", "acme")
        self.run_cmd("git", "-C", str(path), "remote", "add", "upstream", "https://git.other.test/x/y.git")
        config = self.root / "gh-config"
        config.mkdir()
        (config / "hosts.yml").write_text("github.com:\n    users:\n        user-1:\n            oauth_token: x\n        user-2:\n    user: user-1\n")
        with patch.dict(os.environ, {"GH_CONFIG_DIR": str(config)}):
            self.assertEqual(gh.login_file(), {"github.com": {"user-1", "user-2"}})
            self.assertEqual(gh.route(["pr", "list"], path)["account"], "user-2")
            # A stored login counts as managed even when no rule names it.
            core.remove_owner("*", "github.com")
            self.assertEqual(self.token("pr", "list", "-R", "acme/app", GH_TOKEN="fixture-token-user-1"), "fixture-token-user-2")

    def test_missing_package_falls_back_with_a_warning(self):
        shim = self.shims / "gh"
        shim.write_text(shim.read_text().replace(str(ROOT / "ghr" / "gh.py"), "/nonexistent/gh.py"))
        result = self.gh("pr", "list", "-R", "acme/app")
        self.assertIsNone(json.loads(result.stdout)["token"])
        self.assertIn("ghr is missing", result.stderr)

    def test_another_wrapper_does_not_loop(self):
        wrapper = self.root / "wrapper"
        wrapper.mkdir()
        script = wrapper / "gh"
        script.write_text(f"#!/bin/sh\necho x >> {self.root}/count\n"
                          f"[ $(wc -l < {self.root}/count) -lt 9 ] || exit 99\nexec {self.shims}/gh \"$@\"\n")
        script.chmod(0o755)
        for order in ([wrapper, self.shims], [self.shims, wrapper]):
            (self.root / "count").unlink(missing_ok=True)
            with self.subTest(order), patch.dict(os.environ, {"PATH": os.pathsep.join([*map(str, order), os.environ["PATH"]])}):
                self.assertEqual(self.token("pr", "list", "-R", "acme/app"), "fixture-token-user-2")

    def test_which_reports_what_really_happens(self):
        def which(**env):
            return json.loads(self.cli("which", "--", "pr", "list", "-R", "acme/app", env={**os.environ, **env}).stdout)
        self.assertEqual(which()["account"], "user-2")
        self.assertEqual((which(GH_TOKEN="ci")["account"], which(GH_TOKEN="ci")["source"]), (None, "environment"))
        self.assertEqual(which(GHR_PINNED_ACCOUNT="user-1")["account"], "user-1")
        self.assertEqual(which(GHR_BYPASS="1")["source"], "bypass")

    def test_default_rule_applies_outside_a_checkout(self):
        self.assertEqual(self.token("api", "user"), "fixture-token-user-1")

    def test_only_remote_routes_leave_other_repositories_alone(self):
        path = self.repo("app", "acme")
        with core.edit_config() as data:
            data["owners"] = []
        core.add_mapping(path, "github.com", "user-2", "acme/app")
        self.assertEqual(self.token("pr", "list", "-R", "acme/app", cwd=path), "fixture-token-user-2")
        self.assertIsNone(self.token("pr", "list", "-R", "someone/else", cwd=path))

    def credential(self, path, target, **env):
        return self.run_cmd(sys.executable, "-m", "ghr", "credential", "get", cwd=path, env={**os.environ, **env}, check=False,
                            input=f"protocol=https\nhost=github.com\npath={target}\n\n").stdout

    def test_git_lfs_paths(self):
        self.assertIn("username=user-2", self.credential(self.root, "acme/app.git/info/lfs"))

    def test_clone_inside_a_mapped_checkout_uses_the_owner_rule(self):
        outer = self.repo("outer", "someone")
        core.add_mapping(outer, "github.com", "user-1")
        inner = self.repo("outer/new", "acme")
        self.run_cmd("git", "-C", str(inner), "remote", "set-url", "origin", "https://github.com/acme/new.git")
        self.assertIn("username=user-2", self.credential(outer, "acme/new.git", GIT_DIR=str(inner / ".git")))

    def test_git_dir_uses_the_route_of_the_repository_it_names(self):
        here, there = self.repo("here", "someone"), self.repo("there", "someone")
        core.add_mapping(here, "github.com", "user-1")
        core.add_mapping(there, "github.com", "user-2")
        self.assertIn("username=user-2", self.credential(here, "someone/there.git", GIT_DIR=str(there / ".git")))
        self.assertIn("username=user-1", self.credential(here, "someone/here.git", GIT_DIR=".git"))
        self.assertEqual(self.token("pr", "list", cwd=here, GIT_DIR=str(there / ".git")), "fixture-token-user-2")

    def test_git_dir_of_a_linked_worktree(self):
        main = self.repo("main", "acme")
        self.run_cmd("git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-qm", "x")
        self.run_cmd("git", "-C", str(main), "worktree", "add", "-q", str(self.root / "linked"))
        core.add_mapping(self.root / "linked", "github.com", "user-1")
        private = str(main / ".git" / "worktrees" / "linked")
        self.assertEqual(self.token("pr", "list", GIT_DIR=private), "fixture-token-user-1")
        self.assertEqual(self.token("pr", "list", GIT_DIR=str(main / ".git")), "fixture-token-user-2")
        self.assertEqual(self.token("pr", "list", cwd=main / ".git"), "fixture-token-user-2")
        self.assertEqual(self.token("pr", "list", GIT_DIR=str(self.root / "linked" / ".git")), "fixture-token-user-1")
        self.assertIn("username=user-1", self.credential(self.root, "acme/main.git", GIT_DIR=str(self.root / "linked" / ".git")))
        separate = self.root / "sep"
        self.run_cmd("git", "init", "-q", f"--separate-git-dir={self.root}/elsewhere", str(separate))
        self.run_cmd("git", "-C", str(separate), "remote", "add", "origin", "https://github.com/acme/s.git")
        self.assertEqual(self.token("pr", "list", GIT_DIR=str(self.root / "elsewhere")), "fixture-token-user-2")

    def test_alias_cannot_switch_the_shared_login(self):
        config = self.root / "gh-config"
        config.mkdir()
        (config / "config.yml").write_text("aliases:\n    sw: again\n    again: auth switch\n")
        self.assertEqual(self.run_cmd("gh", "sw", check=False, input="", env={**os.environ, "GH_CONFIG_DIR": str(config)}).returncode, 4)

    def test_ssh_alias_case_is_kept(self):
        ssh = self.bin / "ssh"
        ssh.write_text('#!/bin/sh\n[ "$3" = GitHub-Work ] && echo hostname github.com || echo "hostname $3"\n')
        ssh.chmod(0o755)
        core.ssh_host.cache_clear()
        for url in ("git@GitHub-Work:acme/app.git", "ssh://git@GitHub-Work:22/acme/app.git"):
            self.assertEqual(core.parse_remote(url)["host"], "github.com")

    def test_only_wrapper_scripts_are_marked_as_tried(self):
        binary = self.root / "real"
        binary.write_bytes(b"\x7fELF")
        self.assertNotIn("GHR_GH_TRIED", core.mark_tried({}, binary))
        self.assertIn("GHR_GH_TRIED", core.mark_tried({}, str(self.bin / "gh")))

    def test_ghr_gh_refuses_account_changes_with_flags_first(self):
        result = self.cli("gh", "--repo", "acme/app", "--", "auth", "--user", "user-2", "switch", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("account management", result.stderr)

    def test_checkout_cannot_supply_git(self):
        path = self.repo("app", "acme")
        (path / "git").write_text("#!/bin/sh\ntouch HIJACKED\n")
        (path / "git").chmod(0o755)
        shell = ["/bin/sh", "-c", 'PATH=".:$PATH"; exec "$0" "$@"', str(self.shims / "gh"), "pr", "list"]
        self.assertEqual(json.loads(self.run_cmd(*shell, cwd=path).stdout)["token"], "fixture-token-user-2")
        self.assertFalse((path / "HIJACKED").exists())

    def test_switch_guard_with_flags_first(self):
        self.assertEqual(self.run_cmd("gh", "auth", "--user", "user-2", "switch", check=False, input="").returncode, 4)


class RepairTests(Sandbox):
    OLD = "!/opt/homebrew/opt/ghr/libexec/bin/python -m ghr credential"
    KEY = "credential.https://github.com.helper"

    def test_old_helpers_are_replaced_and_others_kept(self):
        direct = self.repo("direct")
        parent = self.root / "parent"
        parent.mkdir()
        nested = self.repo("parent/nested")
        for path in (direct, nested):
            self.run_cmd("git", "-C", str(path), "config", "--local", self.KEY, "")
            for value in ("!other-helper", self.OLD):
                self.run_cmd("git", "-C", str(path), "config", "--local", "--add", self.KEY, value)
        core.add_mapping(direct, "github.com", "user-1")
        core.add_mapping(parent, "github.com", "user-1")
        self.assertEqual(len(json.loads(self.cli("setup", "--repair").stdout)["repaired"]), 2)
        for path in (direct, nested):
            values = self.run_cmd("git", "-C", str(path), "config", "--local", "--get-all", self.KEY).stdout.splitlines()
            self.assertEqual(values, ["", "!other-helper", core.helper_command()])
        self.assertEqual(json.loads(self.cli("setup", "--repair").stdout)["repaired"], [])


if __name__ == "__main__":
    unittest.main()
