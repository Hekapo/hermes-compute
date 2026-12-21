#!/usr/bin/env python3
"""Prepare immutable csc.exe inputs from a pinned, offline payload set."""
import argparse
import hashlib
from pathlib import Path
import re
import shutil
import zipfile

HERE = Path(__file__).resolve().parent
PYTHON_PIN = "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"
FILES = ("Setup.cs", "LanOffer.cs", "MainForm.cs", "Qa.cs", "app.manifest", "build_windows.ps1", "test_lifecycle.ps1")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def pin_package(path, expected):
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or digest(path) != expected:
        raise SystemExit("Pinned SHA-256 does not match the input package")


def read_zip(path, entry):
    z = zipfile.ZipFile(path)
    infos = z.infolist()
    names = {i.filename.casefold() for i in infos}
    if (len(infos) != len(names) or not 1 <= len(infos) <= 1024 or
        entry.casefold() not in names or sum(i.file_size for i in infos) > 64 << 20 or z.testzip() is not None):
        z.close()
        raise SystemExit("Invalid ZIP structure or CRC")
    return z


def write_text(path, text):
    path.write_bytes(text.encode("ascii"))


def prepare(out, worker, worker_pin, runtime, qa):
    pin_package(worker, worker_pin)
    pin_package(runtime, PYTHON_PIN)
    with read_zip(worker, "__main__.py"):
        pass
    with read_zip(runtime, "python.exe") as z:
        if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", name) for name in z.namelist()):
            raise SystemExit("Portable Python ZIP must contain flat, ordinary files")
        portable = "".join(f"{hashlib.sha256(z.read(name)).hexdigest()} {name}\n" for name in sorted(z.namelist()))
    out.mkdir(parents=False)
    for name in FILES:
        if name != "test_lifecycle.ps1" or qa:
            shutil.copyfile(HERE / name, out / name)
    shutil.copyfile(HERE.parents[1] / "src/hermes_compute/worker/install_worker.py", out / "install_worker.py")
    shutil.copyfile(worker, out / "worker.pyz")
    pin_package(out / "worker.pyz", worker_pin)
    write_text(out / "installer.sha256", digest(out / "install_worker.py") + "\n")
    write_text(out / "worker.sha256", worker_pin + "\n")
    write_text(out / "portable.sha256", portable)
    if qa:
        copy = out / "worker-test.pyz"
        shutil.copyfile(out / "worker.pyz", copy)
        with zipfile.ZipFile(copy, "a") as z:
            z.comment = b"Hermes Compute stage C: isolated QA update; not for distribution"
        pin = digest(copy)
        assert pin != worker_pin
        with read_zip(copy, "__main__.py"):
            pass
        write_text(out / "worker-test.sha256", pin + "\n")
        shutil.copyfile(runtime, out / "python-embed.zip")
    rows = "".join(f"{digest(path)} {path.name}\n" for path in sorted(out.iterdir()))
    write_text(out / "inputs.sha256", rows)
    print("input manifest:", digest(out / "inputs.sha256"))
    print("worker SHA-256:", worker_pin)
    print("portable Python files:", len(portable.splitlines()))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--worker", type=Path, required=True)
    ap.add_argument("--worker-sha256", required=True)
    ap.add_argument("--python-zip", type=Path, required=True)
    ap.add_argument("--qa", action="store_true", help="add offline lifecycle fixtures; never distribute the QA update EXE")
    args = ap.parse_args()
    prepare(args.out, args.worker, args.worker_sha256, args.python_zip, args.qa)


if __name__ == "__main__":
    main()
