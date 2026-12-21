"""Opt-in Desktop owner access; the queue carries only the legacy per-chat origin."""

import json
import re
from pathlib import Path

from hermes_compute.controller import fleet
from hermes_compute.network.routes import SHA, decode, require
from hermes_compute.common.wire import digest

PROFILE = 'default'
SOURCE = 'desktop'
_RECIPE = re.compile(r'[a-z][a-z0-9_-]{0,47}')
_INVALID = (OSError, ValueError, RecursionError)


def _policy(root):
    try:
        fleet._private_directory(root)
        policy = decode(fleet._read(root / 'profile-access.json', private=True))
        require(set(policy) == {'profile', 'source', 'recipes', 'model'}
                and policy['profile'] == PROFILE and policy['source'] == SOURCE
                and type(policy['model']) is bool and type(policy['recipes']) is list
                and all(type(name) is str and _RECIPE.fullmatch(name) for name in policy['recipes'])
                and len(set(policy['recipes'])) == len(policy['recipes']), 'invalid owner policy')
        return policy
    except _INVALID:
        return None


def _record(origin):
    # No session ID or chat data needs to be persisted. Only a trusted caller
    # can attest that this exact origin was bound to this profile and source.
    return dict(origin=origin, profile=PROFILE, source=SOURCE)


def identify(root: Path, profile: str, session: str, source: str) -> str:
    """Call only with a bound session or from a trusted controller, never model arguments."""
    require(type(source) is str and source == SOURCE
            and all(type(value) is str and 0 < len(value) <= 255 and value.isprintable()
                                     for value in (profile, session)), 'invalid Desktop identity')
    origin = digest(json.dumps([profile, session]).encode())
    policy = _policy(root) if profile == PROFILE else None
    if policy and (policy['recipes'] or policy['model']):
        folder = root / 'profile-origins'
        folder.mkdir(mode=0o700, exist_ok=True)
        fleet._private_directory(folder)
        path = folder / (origin + '.json')
        record = _record(origin)
        try:
            raw = fleet._read(path, private=True)
        except FileNotFoundError:
            try:
                fleet._publish(path, None, record)
            except FileExistsError:
                pass  # Another trusted call for the same chat won creation.
            raw = fleet._read(path, private=True)
        require(decode(raw) == record, 'invalid Desktop origin record')
    return origin


def allowed(root: Path, origin: str, capability: str) -> bool:
    """Check current owner policy and locally verified provenance, not cached permission."""
    if type(origin) is not str or SHA.fullmatch(origin) is None or type(capability) is not str:
        return False
    policy = _policy(root)
    if not policy:
        return False
    # Distinguish the model switch from a recipe literally named "model".
    enabled = policy['model'] if capability == 'model' else (
        capability.startswith('recipe:') and capability[7:] in policy['recipes'])
    if not enabled:
        return False
    try:
        folder = root / 'profile-origins'
        fleet._private_directory(folder)
        return decode(fleet._read(folder / (origin + '.json'), private=True)) == _record(origin)
    except _INVALID:
        return False
