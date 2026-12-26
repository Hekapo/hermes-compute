"""Check the public file list, obvious private data, Python syntax and local Markdown links."""
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\[[^\]\n]*\]\(([^ )\n]+)(?: [^)]*)?\)")
RULES = {
    "user directory": r"(?:/(?:home|Users)/[\w.-]+/|[A-Z]:[\\/]+Users[\\/]+[\w.-]+[\\/])",
    "workstation": r"\b(?!desktop-plugins/)(?:desktop|laptop)-[A-Z0-9]{7}\b",
    "email": r"[\w.%-]+@[a-z0-9.-]+\.[a-z]{2,}\b",
    "private key": r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|\bssh-(?:rsa|ed25519)\s+[A-Za-z0-9+/]{40,}",
    "access token": (r"\b(?:github_pat_[\w-]{25,}|gh[pousr]_\w{20,}|sk-[\w-]{20,}|"
                     r"(?:AKIA|ASIA)[A-Z0-9]{16}|xox[bp]-[\w-]{16,}|AIza[\w-]{33,}|"
                     r"eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,})"),
    "credential": (r"\b(?:api_key|password|passwd|secret|access_token|auth_token)\b['\"]?"
                   r"\s*[:=]\s*['\"][^\s'\"]{8,}['\"]|\b(?:bearer|basic)\s+[\w+./=-]{16,}|"
                   r"(?:https?|ssh)://[^\s/@:]+:[^/\s@]+@"),
}
CHECKS = [(name, re.compile(pattern, re.I)) for name, pattern in RULES.items()]
PRIVATE = {"devices.json", "recipes.json", "policy.json", "collaboration.json", "registration.json",
           "profile-access.json", "model-share.json", "config.yaml", "known_hosts", "id_ed25519", "id_rsa"}


def anchors(text):
    for heading in re.findall(r"^#+ (.+)$", text, re.M):
        yield re.sub(r"[^\w -]", "", heading.strip().lower()).replace(" ", "-")


def inspect_tree(root, names):
    errors, pages, links = [], {}, 0
    for name in sorted(names):
        path = root / name
        leaf = path.name.lower()
        if (path.resolve() != path or not path.is_relative_to(root) or not path.is_file()
                or leaf in PRIVATE or leaf.startswith(".env")
                or leaf.endswith((".hc-connect", ".pem", ".key", ".pfx", ".db", ".sqlite", ".log", ".pyz"))):
            errors.append(f"{name}: unsafe publication path")
            continue
        try:
            text = path.read_bytes().decode("utf-8-sig")
            if "\x00" in text:
                raise ValueError
        except ValueError:
            errors.append(f"{name}: not UTF-8 text")
            continue
        if path.suffix == ".py":
            try:
                compile(text, name, "exec")
            except SyntaxError as exc:
                errors.append(f"{name}:{exc.lineno}: Python syntax")
        for number, line in enumerate(text.splitlines(), 1):
            for category, pattern in CHECKS:
                if pattern.search(line):
                    errors.append(f"{name}:{number}: {category}")
        if path.suffix == ".md":
            pages[path] = text
    for page, text in pages.items():
        for match in LINK.finditer(text):
            href = match[1]
            if href.startswith(("https://", "http://")):
                continue
            links += 1
            base, _, fragment = unquote(href).partition("#")
            target = (page.parent / base).resolve() if base else page
            if (not target.is_relative_to(root) or target.relative_to(root).as_posix() not in names
                    or not target.is_file() or (fragment and fragment not in anchors(pages.get(target, "")))):
                number = text.count("\n", 0, match.start()) + 1
                errors.append(f"{page.relative_to(root)}:{number}: broken local link")
    return errors, links


def main():
    # Discover ignored source names, never read or disclose unapproved contents.
    ignored = subprocess.check_output(
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--",
         "src/hermes_compute/*.py", "tests/*.py"], cwd=ROOT)
    if ignored:
        print(f"Found {ignored.count(0)} ignored Python source(s) under package/tests; review locally",
              file=sys.stderr)
        return 1
    # Compare named files, not a recursive disk scan: the worktree can contain private state.
    raw = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT)
    files = {path.decode() for path in raw.split(b"\0") if path}
    files = {n for n in files if (ROOT / n).exists() or (ROOT / n).is_symlink()}
    rules = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    public = {line[2:] for line in rules if line.startswith("!/") and not line.endswith("/")}
    if public != files:
        print(f"Publication list mismatch: {len(public - files)} missing, {len(files - public)} unapproved", file=sys.stderr)
        return 1
    errors, links = inspect_tree(ROOT, files)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"Checked {len(files)} public files and {links} local links")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
