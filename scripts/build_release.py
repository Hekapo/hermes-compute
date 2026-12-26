#!/usr/bin/env python3
"""Build the flat release layout from the package sources.

Usage: python3 scripts/build_release.py DEST [--python PYTHON] [--no-smoke]

Flattens src/hermes_compute/**/*.py into DEST (module basenames are unique),
rewrites package imports to flat ones, then verifies: no package imports
remain, every local import resolves to a built file, the whole tree compiles,
and each module imports cleanly under the target interpreter.
"""
import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / 'src' / 'hermes_compute'
SKIP = {'__init__.py', '__main__.py', 'cli.py'}


def packages():
    found = {'hermes_compute'}
    for init in SRC.rglob('__init__.py'):
        rel = init.relative_to(SRC).parent
        found.add('hermes_compute' if str(rel) == '.'
                  else 'hermes_compute.' + rel.as_posix().replace('/', '.'))
    return found


def flatten(text, pkgs):
    text = re.sub(
        r'if __name__ == "__main__" and not __package__:\n'
        r'    sys\.path\.insert\(0, str\(Path\(__file__\)\.resolve\(\)\.parents\[2\]\)\)',
        'sys.path.insert(0, str(Path(__file__).resolve().parent))', text)
    # Other launchers have different guards or comments before their path setup.
    text = text.replace('sys.path.insert(0, str(Path(__file__).resolve().parents[2]))',
                        'sys.path.insert(0, str(Path(__file__).resolve().parent))')

    def paren(m):
        if m.group(1) in pkgs:
            raise SystemExit(f'parenthesized package import unsupported: {m.group(0)}')
        return f'from {m.group(1).split(".")[-1]} import ('

    text = re.sub(r'from (hermes_compute[\w.]*) import \(', paren, text)

    def fix(m):
        dotted, names = m.group(1), m.group(2)
        if dotted in pkgs:
            return f'import {names}'
        return f'from {dotted.split(".")[-1]} import {names}'

    return re.sub(r'from (hermes_compute[\w.]*) import ([\w, ]+?(?: as \w+)?(?:, [\w]+(?: as \w+)?)*)', fix, text)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('dest')
    parser.add_argument('--python', default=sys.executable)
    parser.add_argument('--no-smoke', action='store_true')
    args = parser.parse_args()
    dest = Path(args.dest).resolve(strict=False)
    dest.mkdir(parents=True, exist_ok=True)
    pkgs = packages()
    names = set()
    for path in SRC.rglob('*.py'):
        if '__pycache__' in path.parts or path.name in SKIP:
            continue
        if path.name in names:
            raise SystemExit(f'basename collision: {path.name}')
        names.add(path.name)
        (dest / path.name).write_text(flatten(path.read_text(), pkgs))
    built = {n[:-3] for n in names}
    pkg_dirs = {p.name for p in SRC.rglob('__init__.py')} - {SRC.name}

    problems = []
    for name in sorted(names):
        text = (dest / name).read_text()
        for line in text.splitlines():
            stripped = line.strip()
            if re.match(r'^(from|import) hermes_compute\b', stripped):
                problems.append(f'{name}: leftover package import: {stripped}')
            m = re.match(r'^from (\w+) import|^(?:import )(\w+)(?: as \w+)?\b', stripped)
            if m:
                module = m.group(1) or m.group(2)
                if module in pkg_dirs:
                    problems.append(f'{name}: package name used as module: {stripped}')
                elif module != 'hermes_compute' and module in {
                        x.stem for x in SRC.rglob('*.py')} and module not in built:
                    problems.append(f'{name}: unresolved local import: {stripped}')
    if problems:
        raise SystemExit('\n'.join(problems))
    compileall = subprocess.run(
        [args.python, '-m', 'compileall', '-q', str(dest)], capture_output=True, text=True)
    if compileall.returncode:
        raise SystemExit('compile failed:\n' + compileall.stdout + compileall.stderr)
    shutil.rmtree(dest / '__pycache__', ignore_errors=True)

    if not args.no_smoke:
        for stem in sorted(built):
            probe = subprocess.run(
                [args.python, '-IB', '-c',
                 f'import sys; sys.path.insert(0, {str(dest)!r}); import {stem}'],
                capture_output=True, text=True)
            if probe.returncode:
                raise SystemExit(f'import smoke failed for {stem}:\n{probe.stderr[-500:]}')
    print(f'flat release built in {dest}: {len(names)} modules, smoke '
          f'{"skipped" if args.no_smoke else "passed"}')


if __name__ == '__main__':
    main()
