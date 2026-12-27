"""Explain, in one report, why a command might use the wrong login."""

import os
import re

from . import core, gh, integrations
from .core import RouterError


def check(name, level, detail, fix=None):
    return {"check": name, "level": level, "detail": detail, **({"fix": fix} if fix else {})}


def github_cli():
    path = core.real_gh()
    output = core.capture([path, "--version"], env=core.clean_env()).stdout
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", output)
    if not match:
        return check("GitHub CLI", "warn", f"Could not read the version of {path}.")
    if (int(match[1]), int(match[2])) < (2, 40):
        return check("GitHub CLI", "fail", f"gh {match[0]} cannot store several accounts.", "Update gh to 2.40 or newer.")
    return check("GitHub CLI", "ok", f"gh {match[0]} at {path}")


def logins(config):
    needed = sorted({(r["host"], r["account"]) for r in [*config["mappings"], *config.get("owners", [])]})
    if not needed:
        return [check("Rules", "fail", "No rules yet, so every command uses gh's active login.",
                      "Run ghr init --default YOUR-LOGIN --owner ORG=OTHER-LOGIN.")]
    rows = []
    for host, account in needed:
        try:
            core.token_for(host, account)
            rows.append(check(f"Login {account}", "ok", f"Signed in on {host}."))
        except RouterError as error:
            rows.append(check(f"Login {account}", "fail", str(error), f"gh auth login --hostname {host}"))
    if not any(r["owner"] == "*" for r in config.get("owners", [])):
        rows.append(check("Default rule", "warn", "Repositories without a rule use gh's active login.",
                          "ghr owners set '*' --account YOUR-LOGIN"))
    return rows


def shim():
    status = gh.shim_status()
    if status["active"]:
        return check("gh shim", "ok", f"Active at {status['first']}.")
    if status["installed"]:
        return check("gh shim", "fail", f"{status['first']} comes before the shim on PATH, so plain gh is not routed.",
                     f"Put {os.path.dirname(status['installed'][0])} first on PATH, then restart your agent apps.")
    return check("gh shim", "warn", "Plain gh is not routed. Only ghr gh is.", "ghr shim install")


def git_helper():
    values = [line for line in core.capture(["git", "config", "--global", "--get-all",
                                             "credential.https://github.com.helper"]).stdout.splitlines() if line]
    if any(core.is_unsafe_helper(v) for v in values):
        return check("Git helper", "fail", "The helper was written by an older ghr and can load code from a checkout.",
                     "ghr setup --repair")
    if values and values[-1] == core.helper_command():
        return check("Git helper", "ok", "HTTPS Git commands are routed.")
    return check("Git helper", "warn", "HTTPS Git commands are routed only where you ran ghr setup.", "ghr setup --global")


def environment(config):
    rows = []
    if os.environ.get("GHR_BYPASS") == "1":
        rows.append(check("Environment", "warn", "GHR_BYPASS=1 turns routing off in this shell.", "unset GHR_BYPASS"))
    ambient = gh.ambient_token("github.com")
    if ambient:
        managed = False
        for account in gh.known_accounts("github.com"):
            try:
                managed = managed or core.token_for("github.com", account) == ambient
            except RouterError:
                continue
        rows.append(check("Environment", "ok", "GH_TOKEN holds a login ghr manages. The shim replaces it when needed.") if managed
                    else check("Environment", "warn", "GH_TOKEN or GITHUB_TOKEN holds a token ghr does not manage. It overrides every rule.",
                               "unset GH_TOKEN GITHUB_TOKEN"))
    return rows


def tools():
    rows = []
    for integration in integrations.INTEGRATIONS:
        if not integration.automatic or not integration.detected():
            continue
        try:
            rows.append(check(integration.label, "warn", "Its account rules differ from ghr's.", f"ghr sync {integration.name}")
                        if integration.plan() else check(integration.label, "ok", "Its account rules match ghr's."))
            rows += [check(integration.label, "warn", text) for text in integration.warnings()]
        except RouterError as error:
            rows.append(check(integration.label, "fail", str(error)))
    return rows


def run():
    rows = []
    for step in (github_cli, lambda: logins(core.read_config()), shim, git_helper,
                 lambda: environment(core.read_config()), tools):
        try:
            result = step()
            rows += result if isinstance(result, list) else [result]
        except RouterError as error:
            rows.append(check("Setup", "fail", str(error)))
    return rows


def render(rows):
    marks = {"ok": "ok   ", "warn": "WARN ", "fail": "FAIL "}
    lines = []
    for row in rows:
        lines.append(f"{marks[row['level']]}{row['check']}: {row['detail']}")
        if row.get("fix"):
            lines.append(f"       Fix: {row['fix']}")
    return "\n".join(lines)
