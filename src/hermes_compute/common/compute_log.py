"""Private controller diagnostics. No worker dependency, raw messages, arguments or job output."""

import errno
import fcntl
import json
import math
import os
import re
import stat
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

LIMIT = 50_000_000
SEGMENT = 1_000_000
AGE = 14 * 86400
FILE = re.compile(r"compute-(\d{10})-(\d{6})\.jsonl")
HERE = Path(__file__).resolve().parents[1]
ADMISSION = frozenset(
    """cpu_high gpu_high cpu_hot gpu_hot cpu_unknown gpu_unknown disk_unknown disk_low ram_unknown
    ram_low time_invalid time_stale time_future ac_unknown on_battery game_active model_active
    game_unknown model_unknown worker_refusal isolation storage source snapshot unsupported pending
    profile_game_active profile_model_active profile_game_unknown profile_model_unknown
    profile_cpu_unknown profile_gpu_unknown profile_cpu_high profile_gpu_high profile_ram_low
    profile_ram_unknown profile_stats_invalid profile_compute_disabled agent_not_allowed""".split()
)
# Only fixed failure labels are safe. Even ValueError and OSError can include user input.
REASONS = frozenset(
    """no response|short transfer|bad frame|unexpected worker response|output hash mismatch|
    cleanup not confirmed|foreign result|transfer mismatch|unconfirmed result|delivery unknown|
    missing result|invalid status|lost claim|unconfirmed session|unknown recipe|changed recipe|
    changed scheduled snapshot|invalid policy|invalid worker clock|worker did not exit cleanly|
    recovery endpoint changed|unapproved snapshot|unapproved source|worker load policy|
    agent not approved|agent tools enabled|agent route unavailable|agent request refused|
    agent not configured|agent failed|invalid agent run|invalid agent reply|analysis input too large|
    invalid analysis input|agent permission changed|
    worker error: PermissionError|worker error: ValueError|worker error: OSError|
    worker error: RuntimeError|worker error: TimeoutError|isolation unavailable|unknown Compute task|
    invalid identity|changed device|changed capabilities|changed placement|invalid transition""".replace(
        "\n    ", ""
    ).split("|")
)


def _exception(exc):
    info = {"error": type(exc).__name__[:64], "stack": []}
    for key in ("transport_exit", "elapsed_ms"):
        if type(vars(exc).get(key)) is int:
            info[key] = vars(exc)[key]
    if isinstance(exc, OSError) and type(exc.errno) is int:
        info.update(errno=exc.errno, reason=errno.errorcode.get(exc.errno, "os_error"))
    if exc.args and type(exc.args[0]) is str:
        label = exc.args[0]
        if label in REASONS:
            info["reason"] = label
        elif label.startswith("worker declined:"):
            info["reason"] = "worker_declined"
    tb = exc.__traceback__
    while tb:
        code = tb.tb_frame.f_code
        path = Path(code.co_filename)
        if path.parent.parent == HERE:
            info["stack"].append(f"{path.name}:{code.co_name}:{tb.tb_lineno}")
        tb = tb.tb_next
    info["stack"] = info["stack"][-12:]
    return info


def _private(info):
    return info.st_uid == os.getuid() and not info.st_mode & 0o077


@contextmanager
def _locked(root, create):
    if root.resolve(strict=True) != root or not _private(root.stat()):
        raise ValueError("unsafe Compute root")
    folder = root / "logs"
    if create:
        folder.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not _private(os.fstat(fd)):
            raise ValueError("unsafe log directory")
        # Shared by watch threads and short-lived panel/CLI processes, never the queue lock.
        for _ in range(10):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.005)
        else:
            raise TimeoutError
        yield fd
    finally:
        os.close(fd)


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _private(info)


def _store(root, data=b""):
    with _locked(root, bool(data)) as fd:
        now = int(time.time())
        files = []
        for name in sorted(os.listdir(fd)):
            match = FILE.fullmatch(name)
            if not match:
                continue
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not _regular(info):
                continue
            started = int(match[1])
            if started <= now - AGE:
                os.unlink(name, dir_fd=fd)
            else:
                files.append((name, info.st_size, started, int(match[2])))
        if len(data) > min(LIMIT, SEGMENT):
            return
        total = sum(item[1] for item in files) + len(data)
        while files and total > LIMIT:
            name, size, _, _ = files.pop(0)
            os.unlink(name, dir_fd=fd)
            total -= size
        if not data:
            return
        flags = os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK | os.O_NOFOLLOW
        if files and files[-1][2] // 86400 == now // 86400 and files[-1][1] + len(data) <= SEGMENT:
            name = files[-1][0]
        else:
            seq = files[-1][3] + 1 if files and files[-1][2] == now else 0
            name = f"compute-{now:010d}-{seq:06d}.jsonl"
            flags |= os.O_CREAT | os.O_EXCL
        out = os.open(name, flags, 0o600, dir_fd=fd)
        try:
            info = os.fstat(out)
            if _regular(info) and os.write(out, data) != len(data):
                os.ftruncate(out, info.st_size)
        finally:
            os.close(out)


def maintain(root, due):
    """Expire old diagnostics even when no new failures arrive."""
    now = time.monotonic()
    if now < due:
        return due
    try:
        _store(root)
    except Exception:
        pass
    return now + 3600


def record(
    root, stage, exc=None, *, task=None, attempt=None, device=None, receipt=None, sample=None, reasons=()
):
    """Callers supply fixed stages and local IDs only. Never serialize caller objects wholesale."""
    try:
        row = dict(time=datetime.now(timezone.utc).isoformat(timespec="milliseconds"), stage=stage)
        for field, value, pattern in (
            ("task", task, r"t_[a-f0-9]{8}"),
            ("attempt", attempt, r"[a-f0-9]{32}"),
            ("device", device, r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}"),
        ):
            if type(value) is str and re.fullmatch(pattern, value):
                row[field] = value
        if exc is not None:
            row.update(_exception(exc))
        if isinstance(receipt, dict):
            if receipt.get("status") in ("done", "failed", "timeout", "quota", "cancelled"):
                row["status"] = receipt["status"]
            for field, expected in (("exit", int), ("clean", bool)):
                if type(receipt.get(field)) is expected:
                    row[field] = receipt[field]
        if isinstance(sample, dict):
            codes = list(reasons)
            if type(sample.get("reasons")) is list:
                codes.extend(sample["reasons"])
            if codes:
                row["reasons"] = sorted({c for c in codes if type(c) is str and c in ADMISSION})
            for section, keys in (
                ("connection", ("connect_ms",)),
                ("resources", ("cpu_pct", "gpu_pct", "ram_free", "disk_free", "ac_power")),
            ):
                values = sample.get(section)
                if isinstance(values, dict):
                    for key in keys:
                        value = values.get(key)
                        if type(value) is bool or (type(value) in (float, int) and math.isfinite(value)):
                            row[key] = value
        _store(root, (json.dumps(row, separators=(",", ":")) + "\n").encode())
    except Exception:
        # An inaccessible, full or contended log directory cannot change a queue decision.
        pass
