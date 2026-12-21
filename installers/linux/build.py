#!/usr/bin/env python3
"""Сборка Linux-мастера из внешнего worker.pyz с доверенным SHA-256."""

import hashlib
import os
import runpy
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CORE = HERE.parents[1] / "src/hermes_compute/worker/install_worker.py"
HEADER = b"#!/usr/bin/env -S python3 -IB\n"


def build(args, core):
    require = core["require"]
    pin = core["sha256_arg"](args.worker_sha256)
    payload = core["checked_archive"](args.worker.absolute(), pin)
    out = args.out.absolute()
    require(not out.resolve().is_relative_to(HERE.parents[1]), "пакет нужен за пределами исходного дерева")
    require(out.suffix == ".pyz", "ожидается имя выходного файла с расширением .pyz")
    core["absent"](out)
    members = (
        ("__main__.py", (HERE / "wizard.py").read_bytes()),
        ("install_worker.py", CORE.read_bytes()),
        ("worker.pyz", payload),
        ("worker.sha256", (pin + "\n").encode("ascii")),
    )
    with tempfile.TemporaryDirectory(prefix=".linux-setup-build-", dir=out.parent) as temp:
        stage = Path(temp) / "setup.pyz"
        with stage.open("xb") as stream:
            stream.write(HEADER)
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, data in members:
                    archive.writestr(zipfile.ZipInfo(name), data, zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(stage) as archive:
            require(archive.namelist() == [name for name, _ in members] and
                    all(archive.read(name) == data for name, data in members),
                    "выходной пакет не прошёл контроль")
        with stage.open("rb") as stream:
            package_pin = hashlib.file_digest(stream, "sha256").hexdigest()
        stage.chmod(0o755)
        os.link(stage, out)  # Atomic no-overwrite publication, only in the output filesystem.
    print(f"SHA-256 пакета: {package_pin}")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    core = runpy.run_path(str(CORE))
    parser = core["Parser"](description=__doc__, allow_abbrev=False)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True, help="независимо полученный SHA-256 Worker")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        core["require"](sys.platform == "linux" and sys.version_info >= (3, 12), "нужен Linux с Python 3.12+")
        build(args, core)
    except core["Refused"] as exc:
        print(f"Отказ: {exc}.", file=sys.stderr)
        return 2
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
        print("Отказ: не удалось прочитать входы или создать новый пакет.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
