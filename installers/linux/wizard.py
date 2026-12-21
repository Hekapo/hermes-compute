"""Установка, проверка и удаление Hermes Compute Worker для текущего пользователя."""

import argparse
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import install_worker as core

BASE_NAME = ".hermes-compute-worker"
MARKER = "linux-setup.json"
REGISTRATION = "registration.json"
MEMBERS = {"__main__.py", "install_worker.py", "worker.pyz", "worker.sha256"}
SUCCESS = {
    "install": "Установка проверена. Регистрация сохранена только в приватном локальном файле.",
    "verify": "Установка проверена. Worker не запускался; подключение не проверялось.",
    "uninstall": "Установка удалена. Внешние регистрации и доверие не изменены.",
}


def destination():
    home = Path.home()
    base = core.existing_parent(home / BASE_NAME, trusted=True)
    core.require(home.stat().st_uid == os.geteuid(), "домашний каталог не принадлежит текущему пользователю")
    core.registry_path(base / "worker")
    return base


@contextlib.contextmanager
def embedded():
    with zipfile.ZipFile(sys.argv[0]) as package:
        entries = package.namelist()
        core.require(len(entries) == len(MEMBERS) and set(entries) == MEMBERS, "неверный состав пакета")
        pin_entry = package.getinfo("worker.sha256")
        worker_entry = package.getinfo("worker.pyz")
        core.require(pin_entry.file_size == 65 and 0 < worker_entry.file_size <= core.MAX_ARCHIVE,
                     "неверный размер встроенных файлов")
        pin_bytes = package.read(pin_entry)
        core.require(pin_bytes.endswith(b"\n"), "неверный формат SHA-256")
        yield core.sha256_arg(pin_bytes[:-1].decode("ascii")), package, worker_entry


@contextlib.contextmanager
def exclusive(base):
    import fcntl

    before = core.private_directory(base, only_user=True)
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise core.Refused("другой мастер уже обслуживает этот каталог") from None
        core.require(os.path.samestat(before, os.fstat(fd)) and
                     os.path.samestat(before, core.private_directory(base)), "каталог мастера подменён")
        yield
    finally:
        os.close(fd)


def identity(path, *, directory=False, parent_mount):
    info = core.private_directory(path) if directory else core.file_stat(path)
    record, mount = core.entry(path, info)
    core.require(mount == parent_mount, "смешаны файловые системы")
    return record


def registration_record(path, mount):
    record = identity(path, parent_mount=mount)
    data = core.read_file(path, core.MAX_JSON, private=True, only_user=True)
    core.require(record == identity(path, parent_mount=mount), "файл регистрации изменился")
    return [record, core.fingerprint(data)]


def describe(base, pin):
    _, mount = core.entry(base.parent, core.file_stat(base.parent, directory=True))
    return {
        "format": 1,
        "worker_sha256": pin,
        "base": identity(base, directory=True, parent_mount=mount),
        "worker": identity(base / "worker", directory=True, parent_mount=mount),
        "registration": registration_record(base / REGISTRATION, mount),
    }


def install(base, pin, payload):
    core.require(core.fingerprint(payload) == pin, "SHA-256 встроенного Worker не совпадает с заданным")
    core.absent(base)
    # Detect unsupported filesystems before creating the dedicated directory.
    core.entry(base.parent, core.file_stat(base.parent, directory=True))
    core.make_private_directory(base)
    try:
        with exclusive(base):
            with tempfile.TemporaryDirectory(prefix=".payload-", dir=base) as temp:
                archive = Path(temp) / core.ARCHIVE
                core.write_new(archive, payload)
                args = argparse.Namespace(
                    root=base / "worker", registration_out=base / REGISTRATION,
                    archive=archive, sha256=pin, operations="pycheck", require_ac=False,
                    limit_mib=None, reserve_mib=None, cache_mib=None, ttl=None, timeout=None,
                    jdk=None, windows_snapshot=None, android_config=None,
                )
                core.install(args)
            core.write_new(base / MARKER, json.dumps(describe(base, pin)).encode("ascii"))
            core.sync_directories(base, base.parent)
    except BaseException:
        # Never recursively clean up a failed init. If nothing was created, drop the empty wrapper.
        try:
            base.rmdir()
        except OSError:
            pass
        raise


def maintain(action, base, pin):
    with exclusive(base):
        core.require({p.name for p in base.iterdir()} == {"worker", REGISTRATION, MARKER},
                     "неизвестные или отсутствующие файлы мастера")
        receipt = base / MARKER
        _, mount = core.entry(base, core.private_directory(base))
        marker_id = identity(receipt, parent_mount=mount)
        raw = core.read_file(receipt, core.MAX_JSON, private=True, only_user=True)
        observed = describe(base, pin)
        core.require(core.decode(raw) == observed,
                     "это не установка данного пакета или её состав изменился")
        args = argparse.Namespace(root=base / "worker", sha256=pin, confirm=True)
        if action == "verify":
            core.verify(args)
        else:
            with core.defer_interrupts():
                core.uninstall(args)
                core.require(registration_record(base / REGISTRATION, mount) == observed["registration"] and
                             identity(receipt, parent_mount=mount) == marker_id and
                             core.read_file(receipt, core.MAX_JSON, private=True) == raw,
                             "файлы мастера изменились; остатки не удалены")
                (base / REGISTRATION).unlink()
                receipt.unlink()
                base.rmdir()
                core.sync_directories(base.parent)
                core.absent(base)


def execute(action, base):
    with contextlib.redirect_stdout(io.StringIO()):
        with embedded() as (pin, package, worker_entry):
            if action == "install":
                install(base, pin, package.read(worker_entry))
            else:
                maintain(action, base, pin)
    if action == "install":
        return f"{SUCCESS[action]}\nФайл: {base / REGISTRATION}"
    return SUCCESS[action]


def dialog(zenity, mode, *args):
    try:
        return subprocess.run(
            [zenity, mode, "--title=Hermes Compute Worker", *args],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        return None


def notify(zenity, mode, message):
    result = dialog(zenity, mode, "--no-markup", f"--text={message}", "--ok-label=Закрыть")
    if result is None or result.returncode not in (0, 1) or result.stderr:
        print(message, file=sys.stderr if mode == "--error" else sys.stdout)


def invitation(base, address, output):
    with embedded() as (pin, _, _):
        with exclusive(base):
            recorded = core.decode(core.read_file(base / MARKER, core.MAX_JSON, private=True, only_user=True))
            core.require(recorded == describe(base, pin), "изменилась установка")
            return core.export_card(argparse.Namespace(root=base / "worker", sha256=pin,
                                                       address=address, out=output))


def export_dialog(zenity, base):
    # Inspect only local interface metadata; never connect to the addresses in this list.
    raw = subprocess.run(["/usr/sbin/ip", "-j", "-4", "address", "show", "up"], check=True,
                         stdin=subprocess.DEVNULL, capture_output=True, timeout=4)
    addresses = {info["local"]: entry["ifname"] for entry in json.loads(raw.stdout)
                 for info in entry.get("addr_info", []) if core.local_address(info.get("local"))}
    core.require(addresses, "нет активных локальных адресов")
    rows = [field for address, name in addresses.items() for field in (address, name)]
    pick = dialog(zenity, "--list", "--column=Адрес", "--column=Сеть", "--print-column=1",
                  "--text=Выберите доверенную сеть. Мастер не меняет настройки SSH.", *rows)
    if not pick or pick.returncode != 0:
        return 0
    address = pick.stdout.strip()
    core.require(address in addresses, "неизвестный адрес")
    file = dialog(zenity, "--file-selection", "--save", "--filename=" + str(Path.home() / "worker.hc-connect"))
    if not file or file.returncode != 0:
        return 0
    output = Path(file.stdout.removesuffix("\n"))
    confirm = dialog(zenity, "--question", "--no-markup", "--default-cancel", "--ok-label=Создать",
                     "--text=Файл содержит имя ПК, пользователя, адрес, пути и открытый ключ SSH. "
                     "Передайте файл владельцу сервера лично. Создать приглашение?")
    if not confirm or confirm.returncode != 0:
        return 0
    code = invitation(base, address, output)
    notify(zenity, "--info", "Передайте файл владельцу контроллера. Отдельно сверьте код:\n\n" + code)
    return 0


def graphical(zenity):
    choice = dialog(
        zenity, "--list", "--text=Выберите действие. Ничего не меняется без подтверждения.",
        "--column=Код", "--column=Действие", "--hide-column=1", "--print-column=1",
        "--hide-header", "--width=460", "--height=420", "--ok-label=Продолжить",
        "--cancel-label=Отмена", "install", "Установить", "verify", "Проверить", "uninstall", "Удалить",
        "invite", "Создать приглашение",
    )
    if choice is None:
        return None
    if choice.returncode == 1:  # Zenity can print renderer warnings even on a normal cancel.
        return 0
    if choice.returncode != 0:
        return None
    action = choice.stdout.strip()
    if action not in SUCCESS and action != "invite":
        return 0
    try:
        base = destination()
        if action == "invite":
            return export_dialog(zenity, base)
        if action != "verify":
            if action == "install":
                button = "Установить"
                text = (f"Установить Worker только для текущего пользователя?\n\n{base}\n\n"
                        "Разрешение: только pycheck. Регистрация останется в приватном локальном файле. "
                        "SSH, сеть и автозагрузка не настраиваются.")
            else:
                button = "Удалить"
                text = (f"Удалить Worker и созданный мастером локальный файл регистрации?\n\n{base}\n\n"
                        "Дождитесь окончания заданий и сеансов. Внешние регистрации и доверие не изменятся.")
            confirmation = dialog(zenity, "--question", "--no-markup", "--default-cancel",
                                  f"--text={text}", f"--ok-label={button}", "--cancel-label=Отмена")
            if confirmation is None:
                return None
            if confirmation.returncode != 0:
                return 0 if confirmation.returncode == 1 else None
        message = execute(action, base)
    except core.Refused as exc:
        notify(zenity, "--error", f"Отказ: {exc}.")
        return 2
    except Exception:
        notify(zenity, "--error", "Отказ: операция не завершена; проверьте права, свободное место и состояние файлов.")
        return 2
    notify(zenity, "--info", message)
    return 0


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    parser = core.Parser(
        description=__doc__, allow_abbrev=False, usage="%(prog)s [install --confirm | verify | uninstall --confirm]",
        epilog=f"Каталог: ~/{BASE_NAME}. Удаление также удаляет созданный мастером локальный файл регистрации.",
    )
    parser.add_argument("action", nargs="?", choices=(*SUCCESS, "invite"), help="установить / проверить / удалить")
    parser.add_argument("--confirm", action="store_true", help="явно подтвердить установку или удаление")
    parser.add_argument("--address")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, core.interrupt)
    try:
        core.require(sys.platform == "linux" and sys.version_info >= (3, 12), "нужен Linux с Python 3.12+")
        core.require(os.getuid() == os.geteuid() and os.geteuid() != 0, "запустите от обычного пользователя, без sudo")
        os.umask(0o077)
        if args.action == "invite":
            core.require(args.confirm and args.address and args.out, "нужны --address, --out и --confirm")
            print(invitation(destination(), args.address, args.out))
            return 0
        core.require(args.address is None and args.out is None, "лишние параметры приглашения")
        if args.action is None:
            if not args.confirm and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                zenity = shutil.which("zenity")
                if zenity:
                    result = graphical(zenity)
                    if result is not None:
                        return result
            print("Графический мастер недоступен. Используйте явную команду в терминале.", file=sys.stderr)
            parser.print_help()
            return 2
        core.require(args.action == "verify" or args.confirm, "для установки или удаления требуется явный --confirm")
        print(execute(args.action, destination()))
    except KeyboardInterrupt:
        print("Прервано. Не используйте установку, пока не проверите её.", file=sys.stderr)
        return 130
    except core.Refused as exc:
        print(f"Отказ: {exc}.", file=sys.stderr)
        return 2
    except Exception:
        print("Отказ: операция не завершена; проверьте права, свободное место и состояние файлов.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
