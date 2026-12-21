"""Owner-supplied devices and explicit SSH routes. Never discover or enroll by IP."""

import ipaddress
import json
import re
import shlex

PROTOCOL = 1
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
ID = re.compile(r"[0-9a-f]{32}")
SHA = re.compile(r"[0-9a-f]{64}")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "duplicate field")
        obj[key] = value
    return obj


def decode(raw):
    def invalid(_):
        raise ValueError("invalid number")

    obj = json.loads(raw, object_pairs_hook=_unique, parse_constant=invalid)
    require(isinstance(obj, dict), "expected object")
    return obj


def path_for(value, system):
    require(isinstance(value, str) and 1 <= len(value) <= 480, "invalid path")
    windows = system == "windows"
    if windows:
        value = value.replace("\\", "/")
        require(re.fullmatch("[A-Za-z]:/.+", value), "absolute drive path required")
    else:
        require(system == "linux" and value.startswith("/"), "absolute Linux path required")
    for part in value[3 if windows else 1 :].split("/"):
        require(
            re.fullmatch(r"[\w .+@-]+", part) and part.strip() == part and not part.endswith("."),
            "invalid path segment",
        )
        if windows:
            require(
                not re.fullmatch(r"(?i)(CON|AUX|NUL|PRN|COM[1-9]|LPT[1-9])", part.split(".")[0]),
                "reserved path",
            )
    return value


def _route_options(route):
    if set(route) - {"existing"} == {"alias", "name", "address", "host_key", "installation"}:
        from hermes_compute.worker.install_worker import local_address, valid_host_key

        require(local_address(route["address"]) and valid_host_key(route["host_key"])
                and isinstance(route["installation"], str) and SHA.fullmatch(route["installation"]),
                "invalid connection card route")
        if "existing" in route:
            require(route["existing"] is True, "invalid existing profile flag")
            return ()
        return ("HostKeyAlgorithms=ssh-ed25519", "GlobalKnownHostsFile=none", "VerifyHostKeyDNS=no",
                "PreferredAuthentications=publickey", "PasswordAuthentication=no", "Port=22")
    if set(route) == {"alias", "name"}:
        return ()
    require(
        set(route) == {"alias", "name", "target", "source", "trust"}
        and isinstance(route["trust"], str)
        and NAME.fullmatch(route["trust"]),
        "expected pinned address",
    )
    for key in ("target", "source"):
        value = route[key]
        require(isinstance(value, str), "invalid address")
        ip = ipaddress.IPv4Address(value)
        require(
            any(
                ip in ipaddress.ip_network(cidr)
                for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ),
            "private LAN only",
        )
    require(route["target"] != route["source"], "same LAN endpoint")
    return (
        "HostName=" + route["target"],
        "HostKeyAlias=" + route["trust"],
        "BindAddress=" + route["source"],
        "ProxyCommand=none",
        "ProxyJump=none",
    )


def devices(config):
    require(set(config) == {"devices"} and type(config["devices"]) is list, "expected devices")
    by_id, owners, aliases = {}, set(), set()
    for row in config["devices"]:
        require(
            isinstance(row, dict)
            and set(row) - {"control", "profile"}
            == {"id", "os", "host", "user", "owner", "root", "python", "routes"},
            "bad device fields",
        )
        d = dict(row)
        if "profile" in d:
            from hermes_compute.common import profiles

            d["profile"] = profiles.validate(d["profile"])
        if "control" in d:
            control = d["control"]
            require(
                isinstance(control, dict)
                and set(control) == {"state", "revision"}
                and control["state"] in ("pending", "paused", "active")
                and type(control["revision"]) is str
                and ID.fullmatch(control["revision"]),
                "invalid device control",
            )
        require(
            NAME.fullmatch(d["id"]) and d["id"] != "auto" and d["id"] not in by_id,
            "duplicate or invalid device",
        )
        require(ID.fullmatch(d["owner"]) and d["owner"] not in owners, "duplicate or invalid owner")
        require(
            all(isinstance(d[k], str) and d[k].strip() and len(d[k]) <= 255 for k in ("host", "user")),
            "missing identity",
        )
        owners.add(d["owner"])
        for k in ("root", "python"):
            d[k] = path_for(d[k], d["os"])
        require(
            re.fullmatch(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", d["python"].split("/")[-1], re.I),
            "expected Python executable",
        )
        routes = d["routes"]
        require(type(routes) is list and 1 <= len(routes) <= 8, "expected one to eight routes")
        names = set()
        endpoints = set()
        for route in routes:
            require(
                isinstance(route, dict)
                and NAME.fullmatch(route.get("name", ""))
                and route["name"] not in names,
                "bad route name",
            )
            names.add(route["name"])
            if set(route) == {"name", "local"}:
                require(
                    route["local"] is True and len(routes) == 1, "cannot fall back to local execution"
                )
            else:
                require(
                    isinstance(route.get("alias"), str) and NAME.fullmatch(route["alias"]),
                    "invalid SSH alias",
                )
                _route_options(route)
                if "host_key" in route:
                    require(len(routes) == 1 and not d.get("profile", {}).get("peer")
                            and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,62}", d["user"]),
                            "invalid worker-only route")
                alias = route["alias"].lower()
                require(alias not in aliases, "repeated SSH alias")
                endpoint = (alias, route.get("target"), route.get("source"))
                require(endpoint not in endpoints, "repeated route")
                endpoints.add(endpoint)
        launch = d.get("profile", {}).get("peer", {}).get("launch")
        if launch:
            require(d["os"] == "windows" and launch["route"] in names and endpoints,
                    "expected registered Windows session route")
        links = d.get("profile", {}).get("route_links")
        if links is not None:
            require(set(links) == names and len(endpoints) == len(routes), "route links must cover SSH routes")
        aliases.update(endpoint[0] for endpoint in endpoints)
        by_id[d["id"]] = d
    return by_id


def validate_peer(device, hello):
    require(type(hello.get("protocol")) is int and hello["protocol"] == PROTOCOL, "incompatible worker")
    for k in ("owner", "host", "user", "os"):
        require(device[k] == hello.get(k), "unexpected peer: " + k)
    expected = device["routes"][0].get("installation") if device.get("routes") else None
    if expected:
        import hashlib

        require(hashlib.sha256(hello["owner"].encode("ascii")).hexdigest() == expected, "different installation")
    for k in ("pid", "started"):
        require(type(hello.get(k)) is int and hello[k] > 0, "missing process identity")


def command(device, name, *, known_hosts=None):
    route = next((r for r in device["routes"] if r["name"] == name), None)
    if route is None:
        raise ValueError("route not registered")
    py, archive = device["python"], device["root"] + "/worker.pyz"
    if route.get("local") is True:
        return [py, "-ISB", archive]
    if device["os"] == "windows":
        # The Windows SSH endpoint must use its default cmd.exe, not a POSIX shell.
        remote = f'"{py}" -ISB "{archive}"'
    else:
        remote = shlex.join([py, "-ISB", archive])
    options = (
        *_route_options(route),
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "UpdateHostKeys=no",
        "ControlPath=none",
        "ControlMaster=no",
        "ForwardAgent=no",
        "ClearAllForwardings=yes",
        "ForwardX11=no",
        "ConnectionAttempts=1",
        "ConnectTimeout=5",
        "ServerAliveInterval=10",
        "ServerAliveCountMax=2",
    )
    target = route["alias"]
    args = []
    if "host_key" in route and not route.get("existing"):
        require(isinstance(known_hosts, str) and re.fullmatch(r"/[A-Za-z0-9_./-]+", known_hosts),
                "missing private host pin")
        args = ["-F", "none", "-l", device["user"], "-o", "UserKnownHostsFile=" + known_hosts]
        target = route["address"]
    return [
        "ssh",
        "-T",
        *args,
        *(v for option in options for v in ("-o", option)),
        "--",
        target,
        remote,
    ]
