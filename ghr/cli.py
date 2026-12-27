import argparse
import json
import os
import sys
from urllib.parse import urlencode

from . import __version__, doctor, gh, integrations
from .core import (RouterError, accounts, add_mapping, add_owner, canonical, credential,
                   process_env, read_config, real_gh, remote_target, repair_helpers, remove_mapping, remove_owner, repository,
                   resolve, scan, setup_helper, normalize_repo, validate_identity)
from .machines import add_machine, list_machines, remote_request, remove_machine


def initialize(args):
    """Apply every rule first, so a bad login stops setup before anything else changes."""
    rules = [(owner, login) for owner, separator, login in (value.partition("=") for value in args.owner)]
    if any(not owner or not login for owner, login in rules):
        raise RouterError("Write each --owner as OWNER=LOGIN, for example --owner my-company=work-login.")
    if args.default:
        rules.append(("*", args.default))
    if not rules and not read_config().get("owners"):
        raise RouterError("Choose a login with --default LOGIN, and one --owner OWNER=LOGIN for each exception.")
    signed_in = {(a["host"], a["account"]) for a in accounts() if a["state"] == "success"}
    for _, login in rules:
        if (args.host, login) not in signed_in:
            raise RouterError(f"{login} is not signed in on {args.host}. Run gh auth login --hostname {args.host}.")
    # Find problems with later steps now, while nothing has changed.
    if not args.no_shim:
        gh.shim_path(args.shim_dir)
    if not args.no_sync:
        integrations.sync(dry_run=True)
    result = {"owners": [add_owner(owner, args.host, login) for owner, login in rules] or read_config()["owners"]}
    if not args.no_shim:
        result["shim"] = gh.install_shim(args.shim_dir)
    if not args.no_git:
        setup_helper(args.host, global_scope=True)
        result["git"] = {"configured": args.host, "repaired": repair_helpers()}
    if not args.no_sync:
        result["tools"] = integrations.sync()
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ghr", description="Pick the right GitHub login for each repository, without gh auth switch.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("accounts", "List stored gh accounts without showing tokens"), ("list", "List folder mappings")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--machine", help="Read from a paired computer")
    mapping = sub.add_parser("map", help="Map a checkout or parent folder to a stored account")
    mapping.add_argument("path", nargs="?", default=".")
    mapping.add_argument("--account", required=True)
    mapping.add_argument("--machine", help="Save the route on a paired computer")
    mapping.add_argument("--host")
    group = mapping.add_mutually_exclusive_group()
    group.add_argument("--remote", help="Bind the account to a named remote's repository")
    group.add_argument("--repo", help="Bind the account to an exact OWNER/REPO target")
    owners = sub.add_parser("owners", help="Choose accounts by repository owner when no folder mapping applies")
    owner_commands = owners.add_subparsers(dest="owner_action", required=True)
    owner_commands.add_parser("list")
    importer = owner_commands.add_parser("import", help="Copy account rules from another tool")
    importer.add_argument("source", choices=("t3code",))
    for name in ("set", "remove"):
        command = owner_commands.add_parser(name)
        command.add_argument("owner", help="Repository owner, or '*' for every other owner")
        command.add_argument("--host", default="github.com")
        if name == "set":
            command.add_argument("--account", required=True)
    unmap = sub.add_parser("unmap", help="Remove a folder mapping")
    unmap.add_argument("path", nargs="?", default=".")
    unmap.add_argument("--machine")
    unmap.add_argument("--host")
    group = unmap.add_mutually_exclusive_group()
    group.add_argument("--remote")
    group.add_argument("--repo")
    who = sub.add_parser("whoami", help="Explain the selected account and upstream remotes")
    who.add_argument("--path", default=".")
    who.add_argument("--host")
    group = who.add_mutually_exclusive_group()
    group.add_argument("--remote")
    group.add_argument("--repo")
    setup = sub.add_parser("setup", help="Configure ordinary HTTPS git commands to use the router")
    setup.add_argument("--global", dest="global_scope", action="store_true", help="Apply to all checkouts for this host")
    setup.add_argument("--host", default="github.com")
    setup.add_argument("--path", default=".")
    setup.add_argument("--repair", action="store_true", help="Replace helpers saved by older versions, in every mapped checkout and below --path")
    init = sub.add_parser("init", help="Set up rules, the gh shim, Git, and detected tools in one step")
    init.add_argument("--default", metavar="LOGIN", help="Login for every owner without its own rule")
    init.add_argument("--owner", action="append", default=[], metavar="OWNER=LOGIN", help="Login for one owner. Repeat for more")
    init.add_argument("--host", default="github.com")
    init.add_argument("--shim-dir", help="Folder for the gh shim (default ~/.local/bin)")
    init.add_argument("--no-shim", action="store_true")
    init.add_argument("--no-git", action="store_true")
    init.add_argument("--no-sync", action="store_true")
    shim = sub.add_parser("shim", help="Route plain gh commands from every tool")
    shim_commands = shim.add_subparsers(dest="shim_action", required=True)
    shim_commands.add_parser("status")
    for name in ("install", "uninstall"):
        shim_commands.add_parser(name).add_argument("--dir")
    which = sub.add_parser("which", help="Show which login a gh command would use, without running it")
    which.add_argument("--path", default=".")
    which.add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("integrations", help="List supported tools and whether their rules match")
    syncer = sub.add_parser("sync", help="Copy account rules to detected tools")
    syncer.add_argument("names", nargs="*", metavar="TOOL")
    syncer.add_argument("--dry-run", action="store_true")
    syncer.add_argument("--prune", action="store_true", help="Also remove rules that ghr does not have")
    check = sub.add_parser("doctor", help="Find out why a command might use the wrong login")
    check.add_argument("--json", action="store_true")
    for name in ("exec", "gh"):
        cmd = sub.add_parser(name, help="Run an agent/command with isolated credentials" if name == "exec" else "Run gh with the mapped account")
        cmd.add_argument("--path", default=".")
        cmd.add_argument("--host")
        cmd.add_argument("--account", help="Use a stored account for this command without changing any route")
        group = cmd.add_mutually_exclusive_group()
        group.add_argument("--remote", help="Select credentials and gh repository from a named remote")
        group.add_argument("--repo", help="Select credentials and gh repository for OWNER/REPO")
        cmd.add_argument("args", nargs=argparse.REMAINDER)
    helper = sub.add_parser("credential", help=argparse.SUPPRESS)
    helper.add_argument("action", choices=("get", "store", "erase"))
    finder = sub.add_parser("scan", help="Find checkouts under a folder")
    finder.add_argument("path", nargs="?", default=".")
    finder.add_argument("--machine")
    machines = sub.add_parser("machines", help="Pair and manage other computers' dashboards")
    machine_commands = machines.add_subparsers(dest="machine_action", required=True)
    machine_commands.add_parser("list")
    pair = machine_commands.add_parser("add")
    pair.add_argument("name")
    pair.add_argument("--url", required=True, help="Full dashboard session URL, including its fragment")
    forget = machine_commands.add_parser("remove")
    forget.add_argument("name")
    ui = sub.add_parser("ui", help="Open the local account mapping dashboard")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--no-browser", action="store_true")
    ui.add_argument("--persistent-session", action="store_true", help="Keep the dashboard session across restarts for paired computers")
    ui.add_argument("--public-url", help="Trusted HTTPS origin of a reverse proxy, such as Tailscale Serve")
    args = parser.parse_args(argv)
    try:
        if args.command == "machines":
            if args.machine_action == "list":
                result = list_machines()
            elif args.machine_action == "add":
                result = add_machine(args.name, args.url)
            else:
                remove_machine(args.name)
                result = {"removed": args.name}
            print(json.dumps(result, indent=2))
            return
        if getattr(args, "machine", None):
            if args.command in ("accounts", "list"):
                data = remote_request(args.machine, "/api/state")
                result = data["accounts" if args.command == "accounts" else "mappings"]
            elif args.command == "scan":
                result = remote_request(args.machine, "/api/scan?" + urlencode({"path": args.path}))["repositories"]
            else:
                if args.remote:
                    raise RouterError("Remote management uses --repo OWNER/REPO. A remote name is resolved on its own computer.")
                data = {"path": args.path, "host": args.host or "github.com"}
                if args.repo:
                    data["repo"] = args.repo
                if args.command == "map":
                    data["account"] = args.account
                result = remote_request(args.machine, "/api/mappings", "PUT" if args.command == "map" else "DELETE", data)
            print(json.dumps(result, indent=2))
            return
        if args.command == "accounts":
            result = accounts()
        elif args.command == "list":
            result = read_config()["mappings"]
        elif args.command == "owners":
            if args.owner_action == "set":
                result = add_owner(args.owner, args.host, args.account)
            elif args.owner_action == "remove":
                remove_owner(args.owner, args.host)
                result = {"removed": args.owner, "host": args.host}
            elif args.owner_action == "import":
                result = [add_owner(*rule) for rule in integrations.find(args.source).owner_rules()]
            else:
                result = read_config().get("owners", [])
        elif args.command == "map":
            host, target = remote_target(args.path, args.remote, args.host) if args.remote else (args.host or "github.com", args.repo)
            result = add_mapping(args.path, host, args.account, target)
        elif args.command == "unmap":
            host, target = remote_target(args.path, args.remote, args.host) if args.remote else (args.host or "github.com", args.repo)
            remove_mapping(args.path, host, target)
            result = {"removed": str(canonical(args.path)), "host": host}
        elif args.command == "whoami":
            host, target = remote_target(args.path, args.remote, args.host) if args.remote else (args.host, args.repo)
            result = resolve(args.path, host, target=target)
        elif args.command == "init":
            result = initialize(args)
        elif args.command == "shim":
            result = {"status": gh.shim_status, "install": lambda: gh.install_shim(args.dir),
                      "uninstall": lambda: gh.uninstall_shim(args.dir)}[args.shim_action]()
        elif args.command == "which":
            words = args.args[1:] if args.args[:1] == ["--"] else args.args
            result = gh.explain(words[1:] if words[:1] == ["gh"] else words, args.path)
        elif args.command == "integrations":
            result = integrations.list_integrations()
        elif args.command == "sync":
            result = integrations.sync(args.names, args.dry_run, args.prune)
        elif args.command == "doctor":
            rows = doctor.run()
            print(json.dumps(rows, indent=2) if args.json else doctor.render(rows))
            sys.exit(1 if any(row["level"] == "fail" for row in rows) else 0)
        elif args.command == "setup" and args.repair:
            result = {"repaired": repair_helpers(None if args.path == "." else args.path)}
        elif args.command == "setup":
            setup_helper(args.host, args.global_scope, args.path)
            result = {"configured": args.host, "scope": "global" if args.global_scope else "repository"}
        elif args.command == "credential":
            sys.exit(credential(args.action, sys.stdin, sys.stdout))
        elif args.command == "scan":
            result = scan(args.path)
        elif args.command == "ui":
            from .server import serve
            serve(args.port, not args.no_browser, args.public_url, args.persistent_session)
            return
        else:
            command = args.args
            if command and command[0] == "--":
                command = command[1:]
            if args.command == "gh":
                command = ["gh", *command]
                if command[1:2] == ["auth"] and {"switch", "login", "logout", "setup-git"} & set(command[2:]):
                    raise RouterError("Run account management directly with gh. Routed commands must not change shared auth state.")
            if not command:
                raise RouterError("Supply a command after --, for example: ghr exec -- claude")
            path = canonical(args.path)
            host, target = remote_target(path, args.remote, args.host) if args.remote else (args.host, args.repo)
            if args.account:
                host = host or "github.com"
                validate_identity(host, args.account)
                mapping = {"path": str(path), "host": host, "account": args.account,
                           "repository": repository(path), "override": True}
                if target:
                    mapping["repo"] = normalize_repo(target)
            else:
                mapping = resolve(path, host, target=target)
            if target:
                mapping["api_repo"] = normalize_repo(target)
            env = process_env(mapping)
            os.chdir(path)
            if command[0] == "gh":
                os.environ.clear()
                os.environ.update(env)
                env, _ = gh.environment(command[1:])  # Drops the login if gh would contact another host.
                command[0] = real_gh()
            os.execvpe(command[0], command, env)
            return
        print(json.dumps(result, indent=2))
    except (RouterError, OSError) as error:
        print(f"ghr: {error}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
