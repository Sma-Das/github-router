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
            "api graphql -f query=q -f owner=acme -f name=app": "acme/app",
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
