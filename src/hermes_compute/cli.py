"""One public command; preserve subprocess isolation and old script arguments."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

BASE = Path(__file__).resolve().parent
ENTRY = {
    "compute": "controller/compute.py",
    "dispatch": "controller/dispatch.py",
    "fleet": "controller/fleet.py",
    "projects": "projects/projects.py",
    "install_worker": "worker/install_worker.py",
    "model_probe": "agents/model_probe.py",
    "setup_connection": "network/setup_connection.py",
}
USAGE = """  bundle PATH                собрать автономный Worker
  bundle-receiver PATH       собрать приёмник сеансов
  devices --config FILE      показать устройства из реестра без подключения
  devices --root DIR         показать устройства контроллера
  worker install|status|update|uninstall ...
  controller start --root DIR [--interval N] [--parallelism N]
  projects list --root DIR   показать имена проектов владельца
  projects plan|publish --root DIR --store DIR NAME ...

Для прежнего синтаксиса укажите имя скрипта перед аргументами:
  hermes-compute compute.py --help
  hermes-compute dispatch.py --help
  hermes-compute fleet.py --help
  hermes-compute projects.py --help
  hermes-compute install_worker.py --help
"""


def _run(command, args):
    flags = "-ISB" if command == "compute" else "-IB"
    argv = [sys.executable, flags, str(BASE / ENTRY[command]), *args]
    if os.name == "nt":
        return subprocess.call(argv)
    os.execv(sys.executable, argv)


def _root(parser):
    parser.add_argument("--root", required=True, type=Path, help="закрытый каталог контроллера")


def _projects(args):
    parser = argparse.ArgumentParser(prog="hermes-compute projects list", allow_abbrev=False)
    _root(parser)
    root = parser.parse_args(args).root
    from hermes_compute.controller.dispatch import RECIPE, private
    from hermes_compute.projects.project_dispatch import policy

    try:
        projects = policy(private(root))
        if not isinstance(projects, dict) or not all(RECIPE.fullmatch(name) for name in projects):
            raise ValueError
    except (OSError, ValueError, TypeError):
        parser.error("невозможно проверить закрытый каталог проектов")
    print(json.dumps(sorted(projects)))
    return 0


def main():
    parser = argparse.ArgumentParser(prog="hermes-compute", description="Hermes Compute",
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog=USAGE, allow_abbrev=False)
    args = sys.argv[1:]
    if not args or args[0] in ("--help", "-h"):
        parser.print_help()
        return 0
    command, *args = args
    if command.endswith(".py") and command[:-3] in ENTRY:
        return _run(command[:-3], args)
    if command in ("bundle", "bundle-receiver"):
        return _run("compute", [command, *args])
    if command == "devices":
        sub = argparse.ArgumentParser(prog="hermes-compute devices", allow_abbrev=False)
        location = sub.add_mutually_exclusive_group(required=True)
        location.add_argument("--root")
        location.add_argument("--config")
        opts = sub.parse_args(args)
        if opts.root is not None:
            return _run("fleet", ["--root", opts.root, "list"])
        return _run("compute", ["--config", opts.config, "list"])
    if command == "worker":
        if args[:1] == ["status"]:
            args[0] = "verify"
        return _run("install_worker", args or ["--help"])
    if command == "controller":
        if args[:1] != ["start"]:
            return _run("dispatch", args or ["--help"])
        sub = argparse.ArgumentParser(prog="hermes-compute controller start", allow_abbrev=False)
        _root(sub)
        sub.add_argument("--interval", type=int, default=10)
        sub.add_argument("--parallelism", type=int, default=1)
        opts = sub.parse_args(args[1:])
        return _run("dispatch", ["--root", str(opts.root), "watch", "--interval", str(opts.interval),
                                 "--parallelism", str(opts.parallelism)])
    if command == "projects" and args[:1] == ["list"]:
        return _projects(args[1:])
    if command == "projects" and args[:1] in (["plan"], ["publish"]):
        sub = argparse.ArgumentParser(prog=f"hermes-compute projects {args[0]}",
                                      allow_abbrev=False, add_help=False)
        _root(sub)
        sub.add_argument("--store", required=True)
        if any(arg in ("--help", "-h") for arg in args):
            return _run("projects", [args[0], "--help"])
        opts, rest = sub.parse_known_args(args[1:])
        return _run("projects", ["--root", str(opts.root), "--store", opts.store, args[0], *rest])
    if command in ENTRY:
        return _run(command, args or ["--help"])
    parser.error("неизвестная команда; используйте --help")
