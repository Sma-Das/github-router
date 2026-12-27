#!/usr/bin/env python3
"""Regenerate ghr/gh_flags.json from `gh reference`.

The shim must know which flags take a value, or it could read a value as a repository.
Run this after a gh release that adds commands or flags: python3 scripts/update-gh-flags.py
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ghr.core import real_gh  # noqa: E402


def parse(text):
    commands, aliases, switches = {}, {}, set()
    current = name = None
    for line in text.splitlines():
        heading = re.match(r"#{2,} `?gh ([a-z][a-z-]*(?: [a-z][a-z-]*)*)", line)
        if heading:
            name = heading[1]
            current = commands.setdefault(name, {"short": "", "long": []})
            continue
        if name and re.fullmatch(r"gh [a-z][a-z -]*(, gh [a-z][a-z -]*)*", line):
            for alias in line.split(", "):
                aliases[alias[3:]] = name
            continue
        flag = re.match(r"\s+(?:-(\w), )?--([a-z][a-z0-9-]*)(\[?=?)(?: ?(\S+))?", line)
        # pflag prints [=true|false] or nothing after a switch, and a type name after a value flag.
        if flag and current is not None:
            rest = line[flag.end(2):]
            # --commit string[="last"] takes a value only after an equals sign.
            if re.match(r"(?: \S+)?\[=", rest) or not re.match(r" \S", rest):
                switches.update(filter(None, (flag[1], flag[2])))
                continue
            current["short"] += flag[1] or ""
            current["long"].append(flag[2])
    # User aliases and extensions are unknown here. For them, trust only flags that always take a value.
    always = {letter for c in commands.values() for letter in [*c["short"], *c["long"]]} - switches
    commands["*"] = {"short": [f for f in always if len(f) == 1], "long": [f for f in always if len(f) > 1]}
    commands = {name: {"short": "".join(sorted(set(c["short"]))), "long": sorted(set(c["long"]))}
                for name, c in sorted(commands.items())}
    return commands, {alias: target for alias, target in sorted(aliases.items()) if alias not in commands}


if __name__ == "__main__":
    gh = real_gh()
    version = subprocess.run([gh, "--version"], capture_output=True, text=True, check=True).stdout.split()[2]
    # gh reference also lists your extensions and aliases, and co is a default one. Empty folders leave them out.
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "config.yml").write_text('version: "1"\naliases: {}\n')
        text = subprocess.run([gh, "reference"], capture_output=True, text=True, check=True,
                              env={**os.environ, "GH_CONFIG_DIR": folder, "XDG_DATA_HOME": folder}).stdout
    commands, aliases = parse(text)
    if len(commands) < 100:
        sys.exit(f"Read only {len(commands)} commands. The format of gh reference may have changed.")
    target = Path(__file__).resolve().parent.parent / "ghr" / "gh_flags.json"
    lines = [f'  {json.dumps(name)}: {json.dumps(flags)}' for name, flags in commands.items()]
    target.write_text('{\n  "gh_version": ' + json.dumps(version) + ',\n  "aliases": ' + json.dumps(aliases)
                      + ',\n  "commands": {\n' + ",\n".join("  " + line for line in lines) + "\n  }\n}\n")
    print(f"Wrote {len(commands)} commands from gh {version}.")
