"""Deterministic storage admission and project placement. No model or network calls."""
import re
import shutil

from hermes_compute.network.routes import require
from hermes_compute.projects import project_space as space

OVERHEAD = 16 << 20  # short-lived profile, responses, metadata and staging
READ_ONLY = re.compile(r'\b(?:explain|lookup|history|search|объясни|история|найди|расскажи|покажи)\b', re.I)


def budget(settings, base):
    value = settings.get('storage', {})
    require(type(value) is dict and value.keys() <= {'quota', 'reserve', 'ttl'}, 'invalid storage policy')
    quota = value.get('quota', space.QUOTA_BYTES)
    reserve = value.get('reserve', settings['reserve'])
    ttl = value.get('ttl', 7 * 86400)
    require(all(type(x) is int for x in (quota, reserve, ttl)) and OVERHEAD <= quota <= 1 << 40
            and settings['reserve'] <= reserve <= 1 << 50 and 3600 <= ttl <= 365 * 86400, 'bad storage bounds')
    return dict(quota=quota, reserve=reserve, ttl=ttl, free=shutil.disk_usage(base).free, stored=space.usage(base))


def capacity(sample):
    require(all(type(sample[k]) is int and sample[k] >= 0 for k in ('stored', 'free', 'quota', 'reserve')),
            'invalid telemetry')
    left = min(sample['free'] - sample['reserve'], sample['quota'] - sample['stored']) - OVERHEAD
    require(left >= 0, 'not enough room for isolated agent')
    return left


def choose(sizes, sample, task, *, focus=(), cached=(), sync=False, link=None, directory=False):
    require(sizes and all(type(n) is int and n >= 0 for n in sizes.values())
            and type(focus) in (tuple, list) and set(focus) <= sizes.keys(), 'invalid selection')
    left = capacity(sample)
    all_paths = sorted(sizes)
    hits = sorted(set(focus) or {n for n in sizes if n.casefold() in task.casefold()})
    warm = set(cached) & sizes.keys()
    slow = bool(link and (link.get('upload_mbps', 100) < 10 or link.get('rtt_ms', 0) > 80))
    selected, reason = all_paths, 'full_scope'
    if not sync:
        if directory and not hits:
            selected, reason = [], 'directory_lookup'
        elif hits and len(hits) < len(sizes):
            selected, reason = hits, 'task_subset'
        elif not hits and READ_ONLY.search(task):
            selected, reason = [], 'lookup'
        elif not hits and slow and not warm and sum(sizes.values()) > 65536:
            selected, reason = [], 'slow_link'
        elif not hits and warm == set(sizes):
            reason = 'cached'
    def cost(names):
        return sum(sizes[n] * (1 if n in warm else 2) + 1024 for n in names)
    if cost(selected) > left:
        require(not sync, 'skip cache refresh')
        selected, reason = [], 'disk_budget'
    mode = 'server' if not selected else 'local' if len(selected) == len(sizes) else 'hybrid'
    return dict(mode=mode, paths=selected, reason=reason, extra_bytes=cost(selected))
