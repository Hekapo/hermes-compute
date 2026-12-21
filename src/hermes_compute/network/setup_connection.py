#!/usr/bin/env -S python3 -IB
"""Local owner launcher next to fleet.py; no network or access to SSH configuration."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hermes_compute.controller import fleet  # noqa: E402


def ask(*args):
    result = subprocess.run(["/usr/bin/zenity", *args, "--title=Hermes Compute · Подключение"],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8")
    if result.returncode == 1:
        return None
    result.check_returncode()
    return result.stdout.removesuffix("\n")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / ".local/state/hermes-compute")
    root = parser.parse_args().root
    if os.geteuid() == 0 or not (root / "devices.json").is_file():
        ask("--error", "--text=Запустите мастер от имени владельца действующей очереди Compute.")
        return 2
    try:
        result = fleet.ssh_wizard(root, ask, choose_profile=True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        ask("--error", "--text=Проверьте приглашение, код сверки, имя SSH и отсутствие дубликатов. "
            "Перед повтором откройте список компьютеров.")
        return 2
    if result:
        ask("--info", "--text=Откройте Hermes Compute и обновите список. "
            "Выберите компьютер и подтвердите подключение в панели.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, subprocess.SubprocessError):
        sys.exit("Для мастера нужен графический сеанс Linux с Zenity.")
