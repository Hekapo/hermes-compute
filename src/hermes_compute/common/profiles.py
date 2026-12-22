"""Per-executor policy; never a replacement for existing admission checks."""

import ipaddress
import re

from hermes_compute.platform.meters import _pair, _pct

_AGENT = frozenset(("agent", "compute-agent"))
_MODES = frozenset(("compute", "monitor", "inference", "hybrid")) | _AGENT
_COMPUTE = frozenset(("compute", "hybrid", "compute-agent"))
_INFERENCE = frozenset(("inference", "hybrid"))
_MIB = 1 << 20
_LIMITS = {"cpu_max": (1, 100), "gpu_max": (1, 100), "ram_min_mib": (0, 1048576)}
_DEFAULTS = {"mode": "compute", "protect_game": False, "protect_model": False}


def validate(profile: dict) -> dict:
    """Return a new normalized dict, rejecting unknown fields and implicit coercions."""
    if type(profile) is not dict or profile.keys() - (_DEFAULTS.keys() | _LIMITS.keys() | {"peer", "holds", "route_links", "route_costs"}):
        raise ValueError("invalid profile fields")
    normalized = _DEFAULTS | profile
    mode = normalized["mode"]
    if type(mode) is not str or mode not in _MODES:
        raise ValueError("invalid profile mode")
    if "route_links" in profile:
        links = profile["route_links"]
        if (type(links) is not dict or not 1 <= len(links) <= 8
                or not all(type(name) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", name)
                           and type(iface) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", iface)
                           and iface != "lo" for name, iface in links.items())):
            raise ValueError("invalid route links")
        normalized["route_links"] = dict(links)
    if "route_costs" in profile:
        costs = profile["route_costs"]
        limits = {"connect_ms": (0, 60000), "mbps": (1, 1000000), "success_pct": (1, 100)}
        if (type(costs) is not dict or not costs or set(costs) != set(profile.get("route_links", {}))
                or any(type(entry) is not dict or entry.keys() != limits.keys()
                       or not all(type(entry[k]) is int and low <= entry[k] <= high
                                  for k, (low, high) in limits.items()) for entry in costs.values())):
            raise ValueError("invalid route costs")
        normalized["route_costs"] = {key: dict(entry) for key, entry in costs.items()}
    if "holds" in profile:
        holds = profile["holds"]
        if (type(holds) is not list or not holds or any(type(v) is not str for v in holds)
                or holds != sorted(set(holds)) or not set(holds) <= _grants(mode)):
            raise ValueError("invalid holds")
        normalized["holds"] = list(holds)
    if mode in _AGENT:
        peer = profile.get("peer")
        if type(peer) is not dict or set(peer) - {"launch", "route", "path_prefix"} != {"address", "port", "recipes"}:
            raise ValueError("missing agent policy")
        address, port, recipes = peer["address"], peer["port"], peer["recipes"]
        route = peer.get("route", "tailscale")
        if route not in ("tailscale", "tunnel"):
            raise ValueError("invalid agent policy")
        if "path_prefix" in peer and not (type(peer["path_prefix"]) is str
                                          and re.fullmatch(r"(/p/[a-z][a-z0-9_-]{0,47})?", peer["path_prefix"])):
            raise ValueError("invalid agent policy")
        try:
            address_ok = ((type(address) is str and route == "tailscale"
                           and ipaddress.IPv4Address(address) in ipaddress.ip_network("100.64.0.0/10"))
                          or (route == "tunnel" and address == "127.0.0.1"))
        except ValueError:
            address_ok = False
        if not (
            address_ok
            and type(port) is int and 1024 <= port <= 65535
            and type(recipes) is dict and 1 <= len(recipes) <= 128
            and all(type(k) is str and re.fullmatch("[a-z][a-z0-9_-]{0,47}", k)
                    and type(v) is str and re.fullmatch("[0-9a-f]{64}", v)
                    for k, v in recipes.items())
        ):
            raise ValueError("invalid agent policy")
        normalized["peer"] = dict(peer, recipes=dict(recipes))
        if "launch" in peer:
            from hermes_compute.network.routes import NAME, path_for

            launch = peer["launch"]
            if not (type(launch) is dict and set(launch) == {"route", "python", "receiver", "model", "model_port"}
                    and type(launch["route"]) is str and NAME.fullmatch(launch["route"])
                    and type(launch["model"]) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:+-]{0,127}", launch["model"])
                    and type(launch["model_port"]) is int and 1024 <= launch["model_port"] <= 65535):
                raise ValueError("invalid managed session")
            py = path_for(launch["python"], "windows")
            receiver = path_for(launch["receiver"], "windows")
            if not py.lower().endswith("/python.exe") or not receiver.endswith("/receiver.pyz"):
                raise ValueError("invalid supervisor paths")
            normalized["peer"]["launch"] = dict(launch, python=py, receiver=receiver)
    elif "peer" in profile:
        raise ValueError("agent mode required")
    for key in ("protect_game", "protect_model"):
        if type(normalized[key]) is not bool:
            raise ValueError(f"invalid profile {key}")
    for key, (low, high) in _LIMITS.items():
        if key in normalized:
            value = normalized[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"invalid profile {key}")
    return normalized


def _grants(mode):
    return {name for name, modes in (("compute", _COMPUTE), ("agent", _AGENT)) if mode in modes}


def permissions(profile):
    """Only owner-provisioned roles have a switch. Missing is not the same as paused."""
    policy = validate(profile)
    return {name: name not in policy.get("holds", ()) for name in sorted(_grants(policy["mode"]))}


def effective_mode(profile):
    policy = validate(profile)
    if not policy.get("holds"):
        return policy["mode"]
    enabled = _grants(policy["mode"]) - set(policy["holds"])
    # With at least one hold, zero or one job types remain.
    return next(iter(enabled), "monitor")


def capabilities(profile: dict) -> dict:
    """Return mode permissions, not availability, authorization or evidence of execution."""
    mode = validate(profile)["mode"]
    return dict(compute=permissions(profile).get("compute", False), inference=mode in _INFERENCE, monitor=True)


def approved_agent(profile, name, pin):
    policy = validate(profile)
    return bool(pin) and permissions(policy).get("agent", False) and policy["peer"]["recipes"].get(name) == pin


def agent_reasons(profile, stats):
    policy = validate(profile)
    if not permissions(policy).get("agent"):
        return ["agent_not_allowed"]
    return _load_reasons(policy, stats)


def reasons(profile: dict, stats: dict) -> list[str]:
    """Return additional refusals for compute; keep all existing checks in force."""
    policy = validate(profile)
    if not permissions(policy).get("compute"):
        return ["profile_compute_disabled"]
    if type(stats) is not dict:
        return ["profile_stats_invalid"]
    return _load_reasons(policy, stats)


def _load_reasons(policy: dict, stats: dict) -> list[str]:
    """Apply extra load constraints after the caller has checked its distinct capability."""
    found = []
    for metric in ("cpu", "gpu"):
        limit = policy.get(f"{metric}_max")
        if limit is not None:
            load = stats.get(f"{metric}_pct")
            if not _pct(load):
                found.append(f"profile_{metric}_unknown")
            elif load >= limit:
                found.append(f"profile_{metric}_high")

    if "ram_min_mib" in policy:
        free = stats.get("ram_free")
        if not _pair(free, stats.get("ram_total")):
            found.append("profile_ram_unknown")
        elif free <= policy["ram_min_mib"] * _MIB:
            found.append("profile_ram_low")

    for kind in ("game", "model"):
        if policy[f"protect_{kind}"]:
            active = stats.get(f"{kind}_active")
            if active is True:
                found.append(f"profile_{kind}_active")
            elif active is not False:
                found.append(f"profile_{kind}_unknown")
    return found
