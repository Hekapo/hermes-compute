"""One pinned, offline Android release. Local paths are chosen by the worker owner."""

import hashlib
import io
import os
import shutil
import stat
import time
import zipfile
from pathlib import Path

from hermes_compute.network.routes import SHA, require
from hermes_compute.common.wire import digest

LAUNCHER = "bf27d49e9a613436ecf1df1c8c926e3f804023ad00b66933b57340067443b2ed"
OUT = "androidApp/build/outputs/apk/release/androidApp-release-unsigned.apk"
PACKAGING = """gradle.beforeProject { prj ->
    if (prj.path == ':androidApp') {
        prj.pluginManager.withPlugin('com.android.application') {
            prj.extensions.getByName('android').packaging.jniLibs.keepDebugSymbols.add('**/libgojni.so')
            prj.logger.lifecycle('COMPUTE: keep original libgojni.so')
        }
    }
}
"""
ARGS = [
    "--offline",
    "--no-daemon",
    "--console=plain",
    "--no-parallel",
    "--no-build-cache",
    "--no-configuration-cache",
    "-Porg.gradle.java.installations.auto-download=false",
    "-Porg.gradle.java.installations.auto-detect=false",
    "-Pkotlin.compiler.execution.strategy=in-process",
    ":androidApp:assembleRelease",
]

OP = "android-release"
NEED = 6 * 1024**3


def config(obj):
    paths = ("jdk17", "jdk21", "gradle", "sdk", "modules")
    require(
        isinstance(obj, dict)
        and set(obj) == {*paths, "apk_sha256"}
        and (
            obj["apk_sha256"] is None
            or (isinstance(obj["apk_sha256"], str) and SHA.fullmatch(obj["apk_sha256"]))
        ),
        "invalid Android config",
    )
    for key in paths:
        require(isinstance(obj[key], str), "invalid tool path")
        p = Path(obj[key])
        require(
            p.is_absolute()
            and p != p.parent
            and p.resolve(strict=True) == p
            and p.is_dir()
            and not p.is_junction(),
            "tool location",
        )
    return obj


def _files(root):
    require(root.resolve() == root and root.is_dir() and not root.is_junction(), "tool root")
    pending = [root]
    while pending:
        folder = pending.pop()
        for p in folder.iterdir():
            info = p.lstat()
            require(
                not (getattr(info, "st_file_attributes", 0) & 1024) and not p.is_symlink(), "linked tool"
            )
            if stat.S_ISDIR(info.st_mode):
                pending.append(p)
                continue
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "irregular tool")
            name = p.name.lower()
            if name.endswith((".lck", ".lock")):
                continue
            require(
                not name.startswith(".env")
                and name
                not in {
                    "credentials.json",
                    "gradle.properties",
                    "local.properties",
                    "id_rsa",
                    "id_ed25519",
                }
                and p.suffix.lower()
                not in {".pem", ".key", ".jks", ".pfx", ".kdbx", ".p12", ".keystore"},
                "private tool input",
            )
            yield p, info


def inventory(folder, budget):
    size = 0
    for _, info in _files(folder):
        size += info.st_size
        require(size <= budget, "oversized toolchain")
    return size


def trees(cfg):
    sdk = Path(cfg["sdk"])
    return [
        (Path(cfg["jdk21"]), "j", 450),
        (Path(cfg["jdk17"]), "k", 500),
        (Path(cfg["gradle"]), "g", 220),
        (sdk / "build-tools/36.0.0", "s/build-tools/36.0.0", 180),
        (sdk / "platforms/android-36", "s/platforms/android-36", 150),
        (sdk / "platform-tools", "s/platform-tools", 40),
        (Path(cfg["modules"]), "c/modules-2", 2500),
    ]


def check_tools(cfg, root):
    config(cfg)
    for src, _, _ in trees(cfg):
        require(
            not src.is_relative_to(root)
            and not root.is_relative_to(src)
            and src.is_dir()
            and src.resolve() == src,
            "invalid tool tree",
        )
    launcher = Path(cfg["gradle"]) / "lib/gradle-launcher-9.5.0.jar"
    require(
        launcher.resolve() == launcher and launcher.is_file() and launcher.stat().st_nlink == 1,
        "missing Gradle",
    )
    with launcher.open("rb") as f:
        require(hashlib.file_digest(f, "sha256").hexdigest() == LAUNCHER, "wrong Gradle release")


def prepare(work, cfg, env, stop):
    # Copy only whitelisted distributions and dependencies. No wrapper or home profile.
    for source, sub, cap in trees(cfg):
        dest = work / sub
        dest.mkdir(parents=True, exist_ok=False)
        remaining = cap * 1024**2
        for i, (p, st) in enumerate(_files(source)):
            if i % 64 == 0 and stop():
                return False
            remaining -= st.st_size
            require(remaining >= 0, "tool budget")
            target = dest / p.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            with p.open("rb") as src, target.open("xb") as dst:
                before = os.fstat(src.fileno())
                require(os.path.samestat(before, st), "tool changed")
                shutil.copyfileobj(src, dst, 1024**2)
                after = os.fstat(src.fileno())
                require(
                    after.st_size == st.st_size == dst.tell() and st.st_mtime_ns == after.st_mtime_ns,
                    "tool changed",
                )
    (work / "packaging.gradle").write_bytes(PACKAGING.encode("ascii"))
    for name in ("gu", "android", "local", "roaming"):
        (work / name).mkdir()
    env.update(
        PATH=str(work / "j/bin") + ";" + str(Path(env["SystemRoot"]) / "System32"),
        JAVA_HOME=str(work / "j"),
        APPDATA=str(work / "roaming"),
        LOCALAPPDATA=str(work / "local"),
        GRADLE_USER_HOME=str(work / "gu"),
        GRADLE_RO_DEP_CACHE=str(work / "c"),
        ANDROID_USER_HOME=str(work / "android"),
        ANDROID_HOME=str(work / "s"),
        JAVA_TOOL_OPTIONS='-XX:ActiveProcessorCount=2 -XX:-UsePerfData -Djava.awt.headless=true -Dfile.encoding=UTF-8 "-Duser.home='
        + str(work / "home")
        + '" "-Djava.io.tmpdir='
        + str(work / "tmp")
        + '"',
    )
    return True


def command(work):
    return [
        str(work / "j/bin/java.exe"),
        "-Xmx128m",
        "-Duser.home=" + str(work / "home"),
        "-Djava.io.tmpdir=" + str(work / "tmp"),
        "-classpath",
        str(work / "g/lib/gradle-gradle-cli-main-9.5.0.jar"),
        "org.gradle.launcher.GradleMain",
        "-p",
        str(work / "src"),
        "--init-script",
        str(work / "packaging.gradle"),
        "--max-workers=2",
        "-Porg.gradle.java.installations.paths=" + str(work / "k"),
        *ARGS,
    ]


def verify(data, expected):
    # expected=None is the reference mode: the owner approved a build that only
    # reports its hash (the receipt carries sha256); the APK must still be sane.
    require(expected is None or (isinstance(expected, str) and digest(data) == expected),
            "wrong approved APK")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            require(
                "AndroidManifest.xml" in names
                and "classes.dex" in names
                and len(names) == len(set(names))
                and sum(f.file_size for f in z.infolist()) <= 512 * 1024**2
                and z.testzip() is None,
                "invalid APK",
            )
    except zipfile.BadZipFile as err:
        raise ValueError("bad APK") from err


def execute(box, env, work, policy, stop, timeout):
    start = time.monotonic()
    try:
        if not prepare(work, policy["android"], env, stop):
            return 130
        remaining = timeout - (time.monotonic() - start)
        if remaining <= 0:
            return 124
        return box.run(command(work), env, work / "job.log", stop, remaining)
    except (ValueError, OSError) as exc:
        with (work / "job.log").open("ab") as log:
            log.write(("Android preparation: " + type(exc).__name__ + "\n").encode())
        return 1


def budget(root, policy):
    # Windows files under construction may disappear during a scan. Do not
    # hold directory handles that deny write sharing while Gradle is working.
    remaining = policy["limit"]
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as entries:
                for item in entries:
                    try:
                        info = item.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    require(not (getattr(info, "st_file_attributes", 0) & 1024), "unexpected link")
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(item.path)
                    elif stat.S_ISREG(info.st_mode):
                        remaining -= info.st_size
                    else:
                        raise ValueError("special file")
        except FileNotFoundError:
            continue
        require(remaining >= 0, "quota")
    require(shutil.disk_usage(root).free >= policy["reserve"], "reserved space")
