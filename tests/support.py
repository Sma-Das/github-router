"""A sandbox with an offline gh, its own Git config, and its own home folder."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ghr import core

ROOT = Path(__file__).resolve().parents[1]


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ghr-tests-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        fake = self.bin / "gh"
        fake.write_bytes((ROOT / "tests" / "fixtures" / "gh").read_bytes())
        fake.chmod(0o755)
        self.home = self.root / "home"
        self.home.mkdir()
        env = {"HOME": str(self.home), "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
               "GHR_CONFIG": str(self.root / "config.json"),
               "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
               "PYTHONPATH": str(ROOT)}
        self.environ = patch.dict(os.environ, env)
        self.environ.start()
        self.addCleanup(self.environ.stop)
        for key in (*core.TOKEN_VARS, "GHR_PINNED_PATH", "GHR_PINNED_HOST", "GHR_PINNED_ACCOUNT",
                    "GHR_PINNED_REMOTES", "GHR_PINNED_OVERRIDE", "GIT_CONFIG_COUNT", "GHR_BYPASS", "GHR_GH_TRIED",
                    "GH_CONFIG_DIR", "XDG_CONFIG_HOME",
                    "GHR_DEBUG", "GH_REPO", "GH_HOST", "T3CODE_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "OPENCODE_CONFIG_DIR"):
            os.environ.pop(key, None)

    def run_cmd(self, *args, cwd=None, env=None, input=None, check=True):
        return subprocess.run(args, cwd=cwd or self.root, env=env, input=input,
                              capture_output=True, text=True, check=check)

    def repo(self, name, owner="owner", host="github.com"):
        path = self.root / name
        path.mkdir()
        self.run_cmd("git", "init", "-q", str(path))
        self.run_cmd("git", "-C", str(path), "remote", "add", "origin", f"https://{host}/{owner}/{name}.git")
        return path

    def cli(self, *args, **kwargs):
        return self.run_cmd(sys.executable, "-m", "ghr", *args, **kwargs)

    def fill(self, path, env=None):
        return self.run_cmd("git", "credential", "fill", cwd=path, env=env,
                            input="protocol=https\nhost=github.com\npath=org/repo.git\n\n")
