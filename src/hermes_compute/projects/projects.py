"""Owner-only preparation and publication of exact Compute project versions."""

import argparse
import fcntl
import json
import os
import secrets
import shutil
import stat
import sys
from collections import defaultdict
from contextlib import ExitStack, contextmanager, suppress
from itertools import combinations
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hermes_compute.controller import compute  # noqa: E402
from hermes_compute.common import compute_log  # noqa: E402
from hermes_compute.controller import dispatch  # noqa: E402
from hermes_compute.controller import fleet  # noqa: E402
from hermes_compute.projects import snapshot  # noqa: E402
from hermes_compute.platform.android import OP as ANDROID  # noqa: E402
from hermes_compute.network.routes import SHA, decode, devices, require  # noqa: E402
from hermes_compute.worker.tasks import source_scope  # noqa: E402
from hermes_compute.common.wire import digest  # noqa: E402

OPERATIONS = ("pycheck", "java", ANDROID)
SERVICE = frozenset(
    """devices.json recipes.json costs.json policy.json worker.pyz worker.lock
    registration.json request.json active.json reservation.json summary.json cleanup.json
    result.json compute-kanban.db packaging.gradle local.properties""".split()
)
ANDROID_REQUIRED = {"settings.gradle.kts", "androidApp/build.gradle.kts"}
ANDROID_ROOT = ANDROID_REQUIRED | {"build.gradle.kts", "gradle.properties", "gradle/libs.versions.toml"}
ANDROID_DATA = frozenset(
    """kt java xml pro aidl proto txt json properties csv html css js
    png webp jpg jpeg svg gif ttf otf wav mp3 ogg""".split()
)
POLICY_LIMIT = 1024 * 1024  # dispatch.load
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def android_path(path):
    parts = path.split("/")
    blocked = {"buildsrc", "build-logic", "init.d", "hooks", "scripts", "gradle", "wrapper"}
    if path in ANDROID_ROOT:
        return True
    if {p.casefold() for p in parts} & blocked:
        return False
    if len(parts) >= 2 and parts[-1] in {"build.gradle.kts", "proguard-rules.pro", "consumer-rules.pro"}:
        return "src" not in parts[:-1]
    if len(parts) < 4 or "src" not in parts[1:-2]:
        return False
    _, dot, ext = parts[-1].rpartition(".")
    return bool(dot) and (ext in ANDROID_DATA or (ext == "so" and "jniLibs" in parts[2:-1]))


def check_selection(args):
    paths = dict.fromkeys(args.include, "0" * 64)
    require(len(paths) == len(args.include), "duplicate included path")
    snapshot.validate(paths)
    for path in paths:
        require(
            not SERVICE.intersection(path.casefold().split("/")), f"forbidden service path: {path!r}"
        )
    if args.operation == ANDROID:
        require(ANDROID_REQUIRED <= paths.keys(), "missing Android build inputs")
        for path in paths:
            require(android_path(path), f"forbidden Android input: {path!r}")
    else:
        require(source_scope(args.name, args.include)[0] == args.operation, "source operation mismatch")


def encoded(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def changes(previous, current):
    removed, added = previous.keys() - current.keys(), current.keys() - previous.keys()
    old_hashes, new_hashes = defaultdict(list), defaultdict(list)
    for path in removed:
        old_hashes[previous[path]].append(path)
    for path in added:
        new_hashes[current[path]].append(path)
    renamed = []
    for sha in old_hashes.keys() & new_hashes.keys():
        if len(old_hashes[sha]) == len(new_hashes[sha]) == 1:
            old, new = old_hashes[sha][0], new_hashes[sha][0]
            renamed.append(dict(old=old, new=new))
            removed.remove(old)
            added.remove(new)
    return dict(
        added=sorted(added),
        removed=sorted(removed),
        renamed=sorted(renamed, key=lambda x: x["old"]),
        edited=sorted(p for p in previous.keys() & current.keys() if previous[p] != current[p]),
    )


def inode(info):
    return [info.st_dev, info.st_ino]


def optional_stat(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def private(info):
    require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "private directories required")


@contextmanager
def directories(args):
    with ExitStack() as stack:
        try:
            endpoints = tuple(
                stack.enter_context(snapshot.open_directory(p)) for p in (args.root, args.store)
            )
        except OSError as err:
            raise ValueError("private root and store must exist without aliases") from err
        for fd in endpoints:
            private(os.fstat(fd))
        yield endpoints


def policy(fd, name):
    def fingerprint(info):
        condition = (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and 0 <= info.st_size <= POLICY_LIMIT
        )
        require(condition, "invalid policy file")
        return (inode(info), info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    info = optional_stat(fd, name)
    require(info is not None, f"missing {name}")
    original = fingerprint(info)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        require(fingerprint(os.fstat(stream.fileno())) == original, "policy changed during read")
        content = stream.read(info.st_size + 1)
        final = optional_stat(fd, name)
        require(
            len(content) == info.st_size
            and fingerprint(os.fstat(stream.fileno())) == original
            and final is not None
            and fingerprint(final) == original,
            "policy changed during read",
        )
    return content, original


def source_names(root_fd, catalog):
    if optional_stat(root_fd, "sources") is None:
        return frozenset()
    fd = os.open("sources", DIR_FLAGS, dir_fd=root_fd)
    try:
        private(os.fstat(fd))
        names = {Path(p).stem for p in os.listdir(fd) if p.endswith(".json")}
    finally:
        os.close(fd)
    require(all(dispatch.RECIPE.fullmatch(p) and p not in catalog for p in names), "ambiguous project")
    return frozenset(names)


def namespace_unchanged(args, root_fd, store_fd):
    try:
        with directories(args) as current:
            before = [inode(os.fstat(fd)) for fd in (root_fd, store_fd)]
            require(before == [inode(os.fstat(fd)) for fd in current], "root or store moved")
    except (OSError, ValueError) as err:
        raise ValueError("directory changed during publication") from err


def draft(args, root_fd, store_fd):
    root, store = args.root, args.store
    project = args.project
    identity = dispatch.project_identity(project)
    for first, second in combinations((root, store, project), 2):
        require(not first.is_relative_to(second) and not second.is_relative_to(first), "paths overlap")
    root_identity, store_identity = inode(os.fstat(root_fd)), inode(os.fstat(store_fd))
    require(len({tuple(x) for x in (identity, root_identity, store_identity)}) == 3, "paths overlap")
    catalog_file = policy(root_fd, "recipes.json")
    registry_file = policy(root_fd, "devices.json")
    catalog = decode(catalog_file[0])
    dynamic = source_names(root_fd, catalog)
    require(
        dispatch.RECIPE.fullmatch(args.name) and args.name not in catalog and args.name not in dynamic,
        "invalid or existing name",
    )
    target = store / args.name / "src"
    require(optional_stat(store_fd, args.name) is None, "version already exists")
    check_selection(args)
    registry = devices(decode(registry_file[0]))
    peers = sorted(set(args.device))
    require(
        len(peers) == len(args.device) and all(peer in registry for peer in peers), "invalid devices"
    )
    require(
        all(
            compute.device_state(registry[p]) != "pending"
            and fleet.permitted(registry[p], args.name, None)
            for p in peers
        ),
        "unconfirmed or non-compute worker",
    )
    if args.operation == ANDROID:
        require(all(registry[p]["os"] == "windows" for p in peers), "Android requires Windows devices")
    previous, base_key = {}, None
    if args.base is not None:
        old = catalog.get(args.base)
        require(
            dispatch.RECIPE.fullmatch(args.base)
            and isinstance(old, dict)
            and set(old) == {"operation", "snapshot", "include", "project", "devices"}
            and old["operation"] == args.operation
            and SHA.fullmatch(old["snapshot"])
            and sorted(old["devices"]) == peers,
            "base must be exact and permissions must match",
        )
        baseline = Path(old["project"])
        require(not root.is_relative_to(baseline) and not baseline.is_relative_to(root), "paths overlap")
        before = dispatch.project_identity(baseline)
        previous, prev_blobs = snapshot.collect(
            baseline, old["include"], source_identity=before, text_only=args.operation != ANDROID
        )
        del prev_blobs
        require(snapshot.key(previous) == old["snapshot"], "base snapshot changed")
        base_key = digest(encoded([args.base, old]))
    manifest, blobs = snapshot.collect(
        project, args.include, source_identity=identity, text_only=args.operation != ANDROID
    )
    entry = dict(
        operation=args.operation,
        include=sorted(manifest),
        project=str(target),
        snapshot=snapshot.key(manifest),
        devices=peers,
    )
    report = dict(
        format="compute-project-v1",
        root=str(root),
        name=args.name,
        project=str(project),
        identity=identity,
        root_identity=root_identity,
        store_identity=store_identity,
        base=args.base,
        base_key=base_key,
        recipe=entry,
        manifest=manifest,
        device_bindings={peer: digest(encoded(registry[peer])) for peer in peers},
        changes=changes(previous, manifest),
    )
    report["confirmation"] = digest(encoded(report))
    return report, blobs, (catalog, dynamic, catalog_file, registry_file)


def plan(args):
    with directories(args) as (root_fd, store_fd):
        report, _, _ = draft(args, root_fd, store_fd)
        return report


def publication_absent(root_fd, catalog_file):
    try:
        return policy(root_fd, "recipes.json") == catalog_file
    except (OSError, ValueError):
        return False  # Uncertain publication: keep the complete tree.


def publish(args):
    with directories(args) as (root_fd, store_fd), fleet.transaction(args.root):
        # Same inode lock as dispatch.scheduler_lock; also serializes projects writers.
        fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        report, blobs, observed = draft(args, root_fd, store_fd)
        require(report["confirmation"] == args.confirm, "review changed: confirmation mismatch")
        entry = report["recipe"]
        catalog, dynamic, catalog_file, registry_file = observed
        updated = dict(catalog, **{args.name: entry})
        data = encoded(updated)
        require(len(data) <= POLICY_LIMIT, "recipe catalogue too large")
        name = args.name
        os.mkdir(name, 0o700, dir_fd=store_fd)
        version_fd = os.open(name, DIR_FLAGS, dir_fd=store_fd)
        replacing = committed = False
        temp = None
        try:
            os.fsync(store_fd)
            manifest = report["manifest"]
            snapshot.materialize(Path("src"), manifest, blobs, blobs.__getitem__, parent_fd=version_fd)
            namespace_unchanged(args, root_fd, store_fd)
            source = optional_stat(version_fd, "src")
            require(source is not None and stat.S_ISDIR(source.st_mode), "missing staged snapshot")
            folder = Path(entry["project"])
            saved, _ = snapshot.collect(
                folder, entry["include"], source_identity=inode(source), text_only=False
            )
            require(saved == manifest, "saved snapshot mismatch")

            candidate = ".recipes-" + secrets.token_hex(16) + ".part"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(candidate, flags, 0o600, dir_fd=root_fd)
            temp = candidate
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            namespace_unchanged(args, root_fd, store_fd)
            require(
                policy(root_fd, "recipes.json") == catalog_file
                and policy(root_fd, "devices.json") == registry_file
                and source_names(root_fd, catalog) == dynamic
                and dispatch.project_identity(folder) == inode(source),
                "policy changed during publication",
            )
            replacing = True
            os.replace(temp, "recipes.json", src_dir_fd=root_fd, dst_dir_fd=root_fd)
            committed = True
            temp = None
            os.fsync(root_fd)
            require(
                decode(policy(root_fd, "recipes.json")[0]) == updated, "published catalogue mismatch"
            )
            resolved, key = dispatch.recipe(args.root, name)
            require(resolved == entry, "published recipe mismatch")
            return dict(recipe=entry, name=name, recipe_key=key, confirmation=args.confirm)
        finally:
            try:
                if temp is not None:
                    with suppress(FileNotFoundError):
                        os.unlink(temp, dir_fd=root_fd)
                if not committed and (not replacing or publication_absent(root_fd, catalog_file)):
                    current = optional_stat(store_fd, name)
                    if current is not None and inode(current) == inode(os.fstat(version_fd)):
                        shutil.rmtree(name, dir_fd=store_fd)
            finally:
                os.close(version_fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--store", type=Path, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "publish"):
        cmd = sub.add_parser(action)
        cmd.add_argument("name")
        cmd.add_argument("--project", type=Path, required=True)
        cmd.add_argument("--operation", choices=OPERATIONS, required=True)
        cmd.add_argument("--base")
        cmd.add_argument("--include", action="append", required=True)
        cmd.add_argument("--device", action="append", required=True)
        if action == "publish":
            cmd.add_argument("--confirm", required=True)
    args = parser.parse_args()
    try:
        result = plan(args) if args.action == "plan" else publish(args)
    except (OSError, ValueError, TypeError, KeyError) as err:
        compute_log.record(args.root, "project_" + args.action, err)
        parser.exit(2, f"projects: {err}\n")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
