"""Tool settings belong to the user. Adapters may only change the rules they own."""
import json
import os
import unittest
from unittest.mock import patch

from ghr import core, doctor, gh, integrations
from support import Sandbox


class IntegrationTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.settings = self.home / ".t3" / "userdata" / "settings.json"
        self.settings.parent.mkdir(parents=True)

    def write(self, data):
        self.settings.write_text(json.dumps(data))
        self.settings.chmod(0o600)

    def read(self):
        return json.loads(self.settings.read_text())

    def rules(self):
        core.add_owner("*", "github.com", "user-1")
        core.add_owner("acme", "github.com", "user-2")

    def test_t3_sync_merges_and_is_idempotent(self):
        other = {"theme": "dark", "sourceControlHosts": {"gitlab": {"x": 1}, "github": {
            "tokens": {"git.example.com": "secret"}, "hosts": {"github.com": {"enabled": True, "owners": {"extra": "user-1"}}}}}}
        self.write(other)
        self.rules()
        self.assertEqual(integrations.sync(dry_run=True)[0]["changed"], [str(self.settings)])
        self.assertEqual(self.read(), other)
        integrations.sync()
        data = self.read()
        host = data["sourceControlHosts"]["github"]["hosts"]["github.com"]
        self.assertEqual(host, {"enabled": True, "account": "user-1", "owners": {"acme": "user-2", "extra": "user-1"}})
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["sourceControlHosts"]["gitlab"], {"x": 1})
        self.assertEqual(data["sourceControlHosts"]["github"]["tokens"], {"git.example.com": "secret"})
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(integrations.sync()[0]["changed"], [])
        integrations.sync(prune=True)
        self.assertEqual(self.read()["sourceControlHosts"]["github"]["hosts"]["github.com"]["owners"], {"acme": "user-2"})

    def test_t3_without_rules_is_left_alone(self):
        self.write({"a": 1})
        self.assertEqual(integrations.sync(prune=True)[0]["changed"], [])
        self.assertEqual(self.read(), {"a": 1})

    def test_t3_repository_exceptions(self):
        self.write({})
        self.rules()
        path = self.repo("app", "acme")
        with core.edit_config() as data:
            data["mappings"] = [{"path": str(path), "host": "github.com", "account": "user-1", "repo": "acme/app"},
                                {"path": str(path), "host": "github.com", "account": "user-2", "repo": "acme/same"}]
        integrations.sync()
        self.assertEqual(self.read()["sourceControlHosts"]["github"]["hosts"]["github.com"]["repositories"], {"acme/app": "user-1"})

    def test_unknown_t3_format_is_never_overwritten(self):
        self.rules()
        for text in ("{broken", "[]", '{"sourceControlHosts": []}', '{"sourceControlHosts": {"github": {"hosts": {"github.com": 1}}}}',
                     '{"sourceControlHosts": {"github": {"hosts": []}}}', '{"sourceControlHosts": {"github": {"tokens": ["x"]}}}',
                     '{"sourceControlHosts": {"github": {"hosts": {"github.com": {"owners": ["x"]}}}}}'):
            with self.subTest(text):
                self.settings.write_text(text)
                with self.assertRaises(core.RouterError):
                    integrations.sync()
                self.assertEqual(self.settings.read_text(), text)

    def test_t3_sign_in_that_overrides_rules_is_reported(self):
        self.write({"sourceControlHosts": {"github": {"tokens": {"github.com": "SECRET"}}}})
        self.rules()
        result = self.cli("sync").stdout
        self.assertIn("overrides account rules", result)
        self.assertNotIn("SECRET", result)

    def test_t3_null_sections_are_filled(self):
        self.write({"sourceControlHosts": {"github": {"hosts": None}}})
        self.rules()
        integrations.sync()
        self.assertEqual(self.read()["sourceControlHosts"]["github"]["hosts"]["github.com"]["account"], "user-1")

    def test_t3_drops_a_repository_rule_that_ghr_no_longer_needs(self):
        self.write({})
        self.rules()
        path = self.repo("app", "acme")
        for account, expected in (("user-1", {"acme/app": "user-1"}), ("user-2", {})):
            core.add_mapping(path, "github.com", account, "acme/app")
            integrations.sync()
            host = self.read()["sourceControlHosts"]["github"]["hosts"]["github.com"]
            self.assertEqual(host.get("repositories", {}), expected)

    def test_t3_forgets_removed_rules_but_keeps_the_users_own(self):
        self.write({"sourceControlHosts": {"github": {"hosts": {"github.com": {"repositories": {"mine/own": "user-2"}}}}}})
        self.rules()
        path = self.repo("app", "acme")
        core.add_mapping(path, "github.com", "user-1", "acme/app")
        integrations.sync()
        core.remove_mapping(path, "github.com", "acme/app")
        core.remove_owner("acme", "github.com")
        core.remove_owner("*", "github.com")
        self.assertEqual(integrations.sync()[0]["changed"], [str(self.settings)])
        host = self.read()["sourceControlHosts"]["github"]["hosts"]["github.com"]
        self.assertEqual((host.get("account"), host["owners"], host["repositories"]), (None, {}, {"mine/own": "user-2"}))

    def test_damaged_sync_record_is_ignored(self):
        self.write({})
        self.rules()
        for text in ('{"github.com": {"owners": []}}', "[]", "{", '{"github.com": 1}'):
            (core.config_path().parent / "t3code-synced.json").write_text(text)
            integrations.sync()
            self.assertEqual(json.loads((core.config_path().parent / "t3code-synced.json").read_text())["github.com"]["account"], "user-1")

    def test_doctor_reports_rules_only_t3_has(self):
        self.write({"sourceControlHosts": {"github": {"hosts": {"github.com": {"owners": {"extra": "user-2"}}}}}})
        self.rules()
        integrations.sync()
        self.assertTrue(any("extra" in row["detail"] for row in doctor.run()))

    def test_concurrent_t3_edit_is_kept(self):
        self.write({"theme": "dark"})
        self.rules()
        original, edits = integrations.T3Code.plan, []

        def plan(tool, prune=False):
            result = original(tool, prune)
            if not edits:
                edits.append(1)
                self.write({"theme": "light"})  # T3 Code saves between ghr's read and write.
            return result
        with patch.object(integrations.T3Code, "plan", plan):
            integrations.sync()
        self.assertEqual(self.read()["theme"], "light")
        self.assertIn("sourceControlHosts", self.read())

    def test_instruction_file_keeps_line_endings_and_blank_lines(self):
        (self.home / ".codex").mkdir()
        path = self.home / ".codex" / "AGENTS.md"
        path.write_bytes(b"# Mine\r\n\r\n\r\n")
        integrations.sync(["codex"])
        data = path.read_bytes()
        self.assertTrue(data.startswith(b"# Mine\r\n\r\n\r\n"))
        self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))
        self.assertEqual(integrations.sync(["codex"])[0]["changed"], [])

    def test_init_checks_every_step_before_changing_anything(self):
        self.settings.write_text("{broken")
        self.assertEqual(self.cli("init", "--default", "user-1", check=False).returncode, 1)
        self.write({})
        self.assertEqual(self.cli("init", "--default", "user-1", "--shim-dir", str(self.bin), check=False).returncode, 1)
        self.assertEqual(core.read_config().get("owners", []), [])

    def test_import_from_t3(self):
        self.write({"sourceControlHosts": {"github": {"hosts": {"github.com": {"account": "user-1", "owners": {"acme": "user-2"}}}}}})
        self.cli("owners", "import", "t3code")
        self.assertEqual([(r["owner"], r["account"]) for r in core.read_config()["owners"]], [("*", "user-1"), ("acme", "user-2")])

    def test_instruction_block_keeps_user_text_and_symlinks(self):
        shared = self.root / "shared.md"
        shared.write_text("# Mine\n\nKeep this.\n")
        for folder, name in ((".claude", "CLAUDE.md"), (".codex", "AGENTS.md")):
            (self.home / folder).mkdir()
            (self.home / folder / name).symlink_to(shared)
        integrations.sync(["claude-code", "codex"])
        text = shared.read_text()
        self.assertTrue(text.startswith("# Mine\n\nKeep this.\n\n" + integrations.BLOCK_START))
        self.assertEqual(text.count(integrations.BLOCK_START), 1)
        self.assertTrue((self.home / ".claude" / "CLAUDE.md").is_symlink())
        shared.write_text(text.replace("Run `gh`", "Old `gh`") + "\nAfter.\n")
        integrations.sync(["codex"])
        self.assertEqual(shared.read_text(), text + "\nAfter.\n")
        shared.write_text(integrations.BLOCK_END + integrations.BLOCK_START)
        with self.assertRaises(core.RouterError):
            integrations.sync(["codex"])

    def test_instruction_files_change_only_by_name(self):
        (self.home / ".claude").mkdir()
        self.write({})
        self.rules()
        integrations.sync()
        self.assertFalse((self.home / ".claude" / "CLAUDE.md").exists())
        with self.assertRaises(core.RouterError):
            integrations.sync(["gemini"])

    def test_init_sets_up_everything_and_doctor_agrees(self):
        self.write({})
        shims = self.root / "shims"
        os.environ["PATH"] = str(shims) + os.pathsep + os.environ["PATH"]
        self.assertEqual(self.cli("doctor", check=False).returncode, 1)
        result = self.cli("init", "--default", "user-1", "--owner", "acme=user-2", "--shim-dir", str(shims))
        self.assertTrue(json.loads(result.stdout)["shim"]["active"])
        report = json.loads(self.cli("doctor", "--json").stdout)
        self.assertEqual([r for r in report if r["level"] != "ok"], [])
        self.assertNotIn("fixture-token", json.dumps(report) + result.stdout)

    def test_init_changes_nothing_when_a_login_is_missing(self):
        self.write({})
        result = self.cli("init", "--default", "user-1", "--owner", "acme=typo", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(core.read_config().get("owners", []), [])
        self.assertEqual(self.read(), {})
        self.assertFalse((self.home / ".local").exists())

    def test_doctor_flags_a_shadowed_shim_and_an_unsafe_helper(self):
        self.rules()
        late = self.root / "late"
        gh.install_shim(late)
        os.environ["PATH"] += os.pathsep + str(late)
        self.run_cmd("git", "config", "--global", "credential.https://github.com.helper", "!/x/python -m ghr credential")
        levels = {r["check"]: r["level"] for r in doctor.run()}
        self.assertEqual((levels["gh shim"], levels["Git helper"]), ("fail", "fail"))


if __name__ == "__main__":
    unittest.main()
