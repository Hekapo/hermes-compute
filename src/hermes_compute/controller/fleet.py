"""Owner imports a private registration. The dashboard can act only on existing IDs."""

import argparse
import fcntl
import json
import os
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hermes_compute.controller import compute  # noqa: E402
from hermes_compute.common import compute_log  # noqa: E402
from hermes_compute.common import profiles  # noqa: E402
from hermes_compute.network.routes import ID, NAME, decode, devices, require  # noqa: E402
from hermes_compute.worker.tasks import OPERATIONS  # noqa: E402
from hermes_compute.common.wire import digest  # noqa: E402


def _read(path, *, private=False):
    require(path.is_absolute() and path.resolve(strict=True) == path, "invalid file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and not info.st_mode & (0o077 if private else 0o022),
            "unsafe file",
        )
        raw = f.read((1 << 20) + 1)
        require(len(raw) <= 1 << 20, "too large")
        return raw


def _private_directory(root):
    require(
        root.is_absolute()
        and root.resolve() == root
        and root.is_dir()
        and root.stat().st_uid == os.getuid()
        and not root.stat().st_mode & 0o077,
        "private directory required",
    )


@contextmanager
def transaction(root):
    _private_directory(root)
    with os.fdopen(
        os.open(root / ".fleet.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600),
        "r+b",
    ) as lock:
        info = os.fstat(lock.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o077,
            "invalid lock",
        )
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = root / "devices.json"
        old = _read(path) if os.path.lexists(path) else None
        cfg = decode(old) if old is not None else {"devices": []}
        devices(cfg)
        original = json.dumps(cfg, sort_keys=True)
        yield cfg
        if json.dumps(cfg, sort_keys=True) == original:
            return
        devices(cfg)
        _publish(path, old, cfg)


def _publish(path, old, cfg):
    root = path.parent
    raw = (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode()
    require(len(raw) <= 1 << 20, "registry too large")
    fd, name = tempfile.mkstemp(prefix=".registry-", dir=root)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if old is None:
            os.link(name, path)
            os.unlink(name)
        else:
            require(_read(path) == old, "registry changed")
            os.replace(name, path)
        _sync_directory(root)
        require(_read(path, private=True) == raw, "registry verification failed")
    finally:
        Path(name).unlink(missing_ok=True)


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def revision(dev):
    # Bind confirmation to the entire normalized entry, not just its friendly name.
    return digest(json.dumps(dev, sort_keys=True, separators=(",", ":")).encode())[:32]


def public(dev):
    return dict(
        id=dev["id"],
        host=dev["host"],
        os=dev["os"],
        route=dev["routes"][0]["name"],
        state=compute.device_state(dev),
        mode=compute.profile_mode(dev),
        revision=revision(dev),
    )


def set_state(dev, state):
    dev["control"] = dict(state=state, revision=secrets.token_hex(16))


def _registration(key, registration, alias, route):
    record = decode(_read(registration, private=True))
    require(set(record) == {"device"}, "invalid worker registration")
    dev = record["device"]
    require(
        isinstance(dev, dict)
        and set(dev) == {"id", "host", "os", "user", "python", "root", "owner", "routes"}
        and dev["id"] == "builder"
        and dev["routes"] == [dict(name="local", local=True)],
        "expected installer output",
    )
    require(
        isinstance(dev["host"], str)
        and dev["host"].isprintable()
        and dev["host"].casefold() != socket.gethostname().casefold(),
        "invalid remote host",
    )
    dev.update(id=key, routes=[dict(name=route, alias=alias)])
    set_state(dev, "pending")
    return dev


def _admit(cfg, dev):
    require(
        dev["host"].casefold() != socket.gethostname().casefold()
        and all(
            other["host"].casefold() != dev["host"].casefold()
            and other["id"].casefold() != dev["id"].casefold()
            for other in cfg["devices"]
        ),
        "device already registered or local",
    )
    return devices({"devices": [*cfg["devices"], dev]})[dev["id"]]


def prepare(root, key, registration, alias, route):
    dev = _registration(key, registration, alias, route)
    with transaction(root) as cfg:
        item = _admit_with_staged(root, cfg, dev)
        cfg["devices"].append(dev)
    return public(item)


def stage(root, key, registration, alias, route):
    """Owner-only: bind a checked local file and trusted SSH name before the panel sees an ID."""
    dev = _registration(key, registration, alias, route)
    with transaction(root) as cfg:
        dev = _admit_with_staged(root, cfg, dev)
        directory = root / "enrollments"
        directory.mkdir(mode=0o700, exist_ok=True)
        _private_directory(directory)
        _publish(directory / (key + ".json"), None, dev)
        _sync_directory(root)
    return public(dev)


def _staged(path, key, cfg):
    dev = decode(_read(path, private=True))
    require(
        dev.get("id") == key
        and isinstance(dev.get("host"), str)
        and dev["host"].isprintable()
        and "profile" not in dev
        and isinstance(dev.get("control"), dict)
        and compute.device_state(dev) == "pending"
        and type(dev.get("routes")) is list
        and len(dev["routes"]) == 1
        and isinstance(dev["routes"][0], dict)
        and set(dev["routes"][0]) == {"name", "alias"},
        "invalid staged registration",
    )
    return _admit(cfg, dev)


def _staged_devices(root, cfg):
    directory = root / "enrollments"
    if not os.path.lexists(directory):
        return
    _private_directory(directory)
    for path in sorted(directory.glob("*.json")):
        if NAME.fullmatch(path.stem):
            try:
                yield _staged(path, path.stem, cfg)
            except (OSError, ValueError, TypeError, KeyError):
                continue


def _admit_with_staged(root, cfg, dev):
    return _admit({"devices": [*cfg["devices"], *_staged_devices(root, cfg)]}, dev)


def _tailnet_presence():
    """Local control-plane snapshot only. No port scans, address lookup or SSH."""
    try:
        proc = subprocess.run(
            ["/usr/bin/tailscale", "status", "--json"], check=True, timeout=0.6,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"},
        )
        state = decode(proc.stdout)
        if state["BackendState"] != "Running" or state["TUN"] is not True:
            return set()
        return {(p["ID"], p["HostName"].casefold(), p["OS"]) for p in state["Peer"].values()
                if p.get("Online") is True and p["ID"] != state["Self"]["ID"]}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return set()


def _lan_presence(links):
    # The Hermes venv need not carry the OS D-Bus bindings. Drop the entire parent environment.
    try:
        reply = subprocess.run(
            ["/usr/bin/python3", "-IB", str(Path(__file__).resolve().parents[1] / "network/lan_presence.py"), *links],
            env={"PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=1.5, check=True,
        )
        rows = json.loads(reply.stdout)
        return rows if type(rows) is list and len(rows) <= 128 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _trusted_catalog(raw):
    catalog = decode(raw)
    discover = catalog.get("discover_tailnet", False)
    interfaces = catalog.get("discover_lan")
    if "discover_lan" in catalog:
        import re

        require(type(interfaces) is list and 1 <= len(interfaces) <= 4
                and all(type(n) is str and n != "lo" and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", n)
                        for n in interfaces) and len(set(interfaces)) == len(interfaces), "invalid LAN scope")
    require(set(catalog) - {"discover_tailnet", "discover_lan"} == {"workers"} and type(discover) is bool
            and type(catalog["workers"]) is list
            and len(catalog["workers"]) <= 64, "invalid trusted workers")
    return catalog


def _trusted_template(raw):
    require(type(raw) is dict and set(raw) - {"links", "node"} ==
            {"id", "os", "host", "user", "python", "root", "routes"}, "invalid trusted worker")
    template = dict(raw)
    node = template.pop("node", None)
    if "node" in raw:
        require(isinstance(node, str) and NAME.fullmatch(node), "invalid node")
    profile = {"mode": "monitor"}
    if "links" in template:
        profile["route_links"] = template.pop("links")
    # A local validation marker satisfies the registry schema, never an identity on the wire.
    return dict(template, profile=profile, owner=revision({"template": raw})), node


def _store_template(root, cfg, dev):
    item = _admit_with_staged(root, cfg, dev)
    require(item["os"] != "windows" or item["root"].endswith("/Hermes Compute Worker/worker"),
            "Windows graphical Worker layout required for local consent")
    path = root / "trusted-workers.json"
    old = _read(path, private=True) if os.path.lexists(path) else None
    catalog = _trusted_catalog(old) if old is not None else {"workers": []}
    require(len(catalog["workers"]) < 64, "trusted workers catalog full")
    # Reserve even entries that are currently offline or hidden by discovery.
    for raw in catalog["workers"]:
        prior, _ = _trusted_template(raw)
        require(isinstance(prior["host"], str) and isinstance(prior["id"], str), "invalid trusted worker")
        _admit({"devices": [prior]}, item)
    template = {k: item[k] for k in ("id", "os", "host", "user", "python", "root", "routes")}
    catalog["workers"].append(template)
    _publish(path, old, catalog)
    return item


def prepare_card(root, path, ask, existing_alias=None):
    """Only a local owner can confirm a card. Do not fetch any addresses from discovery."""
    _private_directory(root)
    require(path.suffix == ".hc-connect" and ".ssh" not in map(str.casefold, path.parts), "invalid invitation")
    raw = _read(path)
    require(0 < len(raw) <= 8192, "invalid card length")
    card = decode(raw)
    require(set(card) == {"format", "computer", "address", "host_key", "installation"}
            and card["format"] == "hc-connect-1", "invalid invitation")
    info = card["computer"]
    require(type(info) is dict and set(info) == {"host", "user", "os", "python", "root"}
            and isinstance(info["host"], str) and NAME.fullmatch(info["host"]), "invalid computer")
    key = info["host"].lower()
    route = dict(name="lan", alias=key, address=card["address"], host_key=card["host_key"],
                 installation=card["installation"])
    if existing_alias:
        require(NAME.fullmatch(existing_alias), "invalid existing SSH alias")
        route.update(alias=existing_alias, existing=True)
    dev, _ = _trusted_template(dict(info, id=key, routes=[route]))
    verified = devices({"devices": [dev]})[key]
    require(verified["root"].endswith("/Hermes Compute Worker/worker" if info["os"] == "windows"
                                      else "/.hermes-compute-worker/worker"), "not a graphical installation")
    value = ask("--entry", "--no-markup", "--width=460", "--text=Введите 20 знаков с экрана Worker. "
                "Не берите их из самого файла приглашения.")
    if value is None:
        return None
    require(secrets.compare_digest(value.strip().lower().replace(" ", ""), digest(raw)[:20]), "card mismatch")
    trust = (f"Использовать существующую проверку SSH для {existing_alias}? " if existing_alias else
             "Разрешить Compute использовать открытый ключ сервера из проверенного приглашения? ")
    message = (f"Компьютер: {verified['host']}\nПользователь: {verified['user']}\nАдрес SSH: {route['address']}\n\n"
               + trust + "OpenSSH должен уже разрешать вход. Сейчас компьютер не получит задания.")
    if ask("--question", "--default-cancel", "--no-markup", "--width=470", "--text=" + message,
           "--ok-label=Подготовить", "--cancel-label=Отмена") is None:
        return None
    with transaction(root) as cfg:
        require(_read(path) == raw, "invitation changed")
        item = _store_template(root, cfg, verified)
    return dict(id=key, host=item["host"], os=item["os"], route="lan", state="prepared", mode="monitor")


def ssh_wizard(root, ask, *, choose_profile=False):
    """Use a local file picker on the controller. Never accept a path over REST."""
    _private_directory(root)
    selected = ask("--file-selection", "--file-filter=Приглашение или регистрация Worker | *.hc-connect *.json")
    if not selected:
        return None
    registration = Path(selected)
    if registration.suffix == ".hc-connect":
        alias = ""
        if choose_profile:
            alias = ask("--entry", "--no-markup", "--width=460", "--text=Для прямого подключения оставьте поле пустым. "
                        "Если вход требует отдельного профиля SSH, введите его проверенное имя.")
            if alias is None:
                return None
        return prepare_card(root, registration, ask, alias.strip())
    _private_directory(registration.parent)
    require(registration.suffix == ".json" and ".ssh" not in map(str.casefold, registration.parts),
            "select an installer JSON outside SSH settings")
    alias = ask("--entry", "--no-markup", "--text=Введите уже проверенное имя подключения SSH, не IP-адрес. "
                "Сервер будет использовать это имя как идентификатор компьютера.")
    if not alias:
        return None
    require(NAME.fullmatch(alias), "invalid alias")
    dev = _registration(alias, registration, alias, "lan")
    host = dev["host"]
    question = (f"Подготовить подключение?\n\nКомпьютер: {host}\nПодключение SSH: {alias}\n\n"
                "Подтвердите, что файл установки и проверенное подключение относятся к одному компьютеру. "
                "Панель запросит подключение отдельно. Компьютер пока не получит заданий.")
    if ask("--question", "--no-markup", "--default-cancel", "--width=460", "--text=" + question,
           "--ok-label=Подготовить", "--cancel-label=Отмена") is None:
        return None
    return ssh_setup(root, alias, registration, alias, "lan", expected=dev)


def ssh_setup(root, key, registration, alias, route, *, expected=None):
    """Prepare one trusted template from the owner's chosen local installer output."""
    require(NAME.fullmatch(key) and key != "auto" and NAME.fullmatch(route)
            and NAME.fullmatch(alias) and alias.rstrip(".").casefold() not in ("localhost", "localhost.localdomain"),
            "expected a named trusted SSH alias")
    try:
        socket.inet_aton(alias.rstrip("."))  # Parse literal IPv4 only; never resolve a hostname.
    except OSError:
        pass
    else:
        raise ValueError("an IP address is not an SSH alias")
    require(registration.suffix == ".json" and ".ssh" not in map(str.casefold, registration.parts),
            "select an installer JSON outside SSH settings")
    _private_directory(registration.parent)
    with transaction(root) as cfg:
        dev = _registration(key, registration, alias, route)
        if expected is not None:
            # set_state creates a new local pending revision on each parse; compare the installer inputs.
            require(dict(dev, control=None) == dict(expected, control=None), "installer registration changed")
        item = _store_template(root, cfg, dev)
    return dict(id=key, host=item["host"], os=item["os"], route=route, state="prepared", mode="monitor")


def _trusted_offers(root, cfg, *, panel=None):
    """Read private owner templates. No SSH, probing or project access while listing."""
    policy = root / "trusted-workers.json"
    if not os.path.lexists(policy):
        return {}
    catalog = _trusted_catalog(_read(policy, private=True))
    discover = catalog.get("discover_tailnet", False)
    interfaces = catalog.get("discover_lan")
    reserved = {"devices": [*cfg["devices"], *_staged_devices(root, cfg)]}
    offers = {}
    online = None
    for raw in catalog["workers"]:
        dev, node = _trusted_template(raw)
        if node is not None:
            if online is None:
                online = _tailnet_presence()
            if not isinstance(dev["host"], str) or (node, dev["host"].casefold(), dev["os"]) not in online:
                continue
        try:
            item = _admit(reserved, dev)
            require(item["host"].isprintable() and all("alias" in r for r in item["routes"]),
                    "expected remote host")
            reserved["devices"].append(item)
            selected = compute.available_route(item)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
        if selected:
            clean = {k: v for k, v in item.items() if k != "owner"}
            offer = dict(id=item["id"], host=item["host"], os=item["os"], route=selected,
                         source="trusted", revision=revision({"trusted": clean, "route": selected, "node": node}))
            offers[item["id"]] = (offer, clean)
    if panel is not None:
        hidden = {item["host"].casefold() for item in reserved["devices"]}
        hidden.add(socket.gethostname().casefold())
    if discover and panel is not None:
        from collections import Counter

        if online is None:
            online = _tailnet_presence()
        counts = Counter(host for _, host, _ in online)
        # Unverified peers are hints, not enrollment handles. Never expose addresses or node IDs.
        panel["nearby"] = [dict(host=host, os=system)
                           for _, host, system in sorted(online, key=lambda row: row[1])
                           if system in ("windows", "linux") and NAME.fullmatch(host)
                           and counts[host] == 1 and host not in hidden][:32]
    if interfaces and panel is not None:
        hidden.update(item["host"] for item in panel.get("nearby", []))
        seen = {}
        records = _lan_presence(interfaces)
        if records is None:
            panel["lan_unavailable"] = True
        else:
            for pair in records:
                if type(pair) is not list or len(pair) != 2:
                    continue
                host, system = pair
                if type(host) is str and NAME.fullmatch(host) and system in ("windows", "linux"):
                    seen.setdefault(host.casefold(), set()).add(system)
            panel["lan"] = [dict(host=host, os=next(iter(systems))) for host, systems in sorted(seen.items())
                            if host not in hidden and len(systems) == 1][:32]
    return offers


def _import_trusted(root, cfg, key, expected):
    offer, template = _trusted_offers(root, cfg).get(key, (None, None))
    require(offer and offer["revision"] == expected, "changed connection")
    owner = compute.identify(template, offer["route"])
    pin = template["routes"][0].get("installation")
    if pin:
        require(digest(owner.encode("ascii")) == pin, "worker installation changed")
    current = _trusted_offers(root, cfg).get(key)
    require(current == (offer, template), "changed during registration")
    dev = _admit_with_staged(root, cfg, dict(template, owner=owner))
    set_state(dev, "pending")
    cfg["devices"].append(dev)
    return public(dev)


def import_staged(root, key, expected):
    require(NAME.fullmatch(key) and ID.fullmatch(expected), "invalid enrollment identity")
    with transaction(root) as cfg:
        directory = root / "enrollments"
        path = directory / (key + ".json")
        if not os.path.lexists(path):
            return _import_trusted(root, cfg, key, expected)
        _private_directory(directory)
        dev = _staged(path, key, cfg)
        require(revision(dev) == expected, "changed enrollment")
        # Consume under the same lock as publication. If publishing later fails, fail closed:
        # the owner must restage the original, not replay an old approval.
        path.unlink()
        _sync_directory(directory)
        set_state(dev, "pending")
        cfg["devices"].append(dev)
    return public(dev)


def panel_options(root):
    from hermes_compute.controller import dispatch

    with transaction(root) as cfg:
        registry = devices(cfg)
        options: dict = dict(placements={})
        try:
            options["enrollments"] = [public(dev) for dev in _staged_devices(root, cfg)]
        except (OSError, ValueError):
            pass
        rules = dispatch.registered(root)
        _, settings = _assignments(root)
        for name in rules:
            try:
                options["placements"][name] = _placement_options(root, name, rules, registry, settings)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue
    # Discovery can wait for mDNS. Enrollment rechecks its revision under lock, so it is safe
    # to present hints against a snapshot without blocking running assignments.
    if "enrollments" in options:
        try:
            offers = _trusted_offers(root, cfg, panel=options)
            options["enrollments"].extend(offer for offer, _ in offers.values())
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            pass
    return options


def _check(dev, *, explicit=None, activate=None, consume=None):
    # A connection check grants no command or source access. Never fall back to another route.
    require(
        not any(r.get("local") for r in dev["routes"])
        and dev["host"].casefold() != socket.gethostname().casefold(),
        "not a remote worker",
    )
    probe = {k: v for k, v in dev.items() if k != "control"}
    selected = explicit or compute.available_route(dev)
    require(selected is not None, "no active route")
    # Approval check and consumption launch distinct Worker processes. Bound each once.
    args = argparse.Namespace(action="probe", route=selected, deadline=time.monotonic() + 7)
    pairing = dev["os"] == "windows" and compute.device_state(dev) == "pending"
    if pairing:
        args.pairing = dict(server=socket.gethostname(), route=selected, binding=revision(dev))
        if consume is not None:
            args.pairing["consume"] = consume
        elif activate is not None:
            args.pairing["peek"] = "only"
    response = compute.request(args, probe)
    conn = response["connection"]
    ops = response["operations"]
    require(
        response["kind"] == "probe"
        and conn["host"] == dev["host"]
        and conn["route"] == selected
        and conn["operations"] == ops
        and type(ops) is list
        and all(op in OPERATIONS for op in ops)
        and response["attempts"] == [],
        "not available for enrollment",
    )
    result = public(dev)
    result["route"] = selected
    result["operations"] = sorted(ops) if profiles.capabilities(dev.get("profile", {}))["compute"] else []
    if pairing:
        result.update(mode="monitor", operations=[])
        ack = response.get("pairing", {"state": "unsupported"})
        require(type(ack) is dict, "invalid Windows confirmation")
        state, ticket = ack.get("state"), ack.get("ticket")
        if state == "unsupported" and activate is None:
            result["consent"] = state
            return result
        require(isinstance(ticket, str) and ID.fullmatch(ticket), "invalid enrollment request")
        if consume is not None:
            require(state == "consumed" and ticket == consume, "Windows did not confirm")
            state = "approved"
        require(state in ("waiting", "approved", "denied"), "unknown Windows decision")
        result.update(consent=state, number=ticket[:8], server=args.pairing["server"])
    result["revision"] = digest(
        json.dumps(
            [
                result,
                *([ticket, sorted(ops)] if pairing else []),
                conn.get("windows_snapshot", ""),
                conn.get("source_scopes", {}),
                conn.get("fixed_operations", ops),
            ],
            sort_keys=True,
        ).encode()
    )[:32]
    if activate is not None:
        require(result["revision"] == activate, "changed capabilities")
        if pairing and consume is None:
            require(state == "approved", "local Windows confirmation required")
            return _check(dev, activate=activate, consume=ticket)
    return result


ROLE_ACTIONS = ("pause-compute", "resume-compute", "pause-agent", "resume-agent")


def _change_role(cfg, dev, verb):
    op, kind = verb.split("-")
    permitted = profiles.permissions(dev.get("profile", {}))
    require(kind in permitted and permitted[kind] == (op == "pause"), "invalid transition")
    item = next(row for row in cfg["devices"] if row["id"] == dev["id"])
    profile = item.setdefault("profile", {})
    held = set(profile.get("holds", ()))
    if op == "pause":
        held.add(kind)
    else:
        held.remove(kind)
    if held:
        profile["holds"] = sorted(held)
    else:
        profile.pop("holds", None)
    set_state(item, "active")
    return public(devices(cfg)[dev["id"]])


def action(root, verb, key, expected):
    require(NAME.fullmatch(key) and ID.fullmatch(expected), "invalid identity")
    with transaction(root) as cfg:
        dev = devices(cfg)[key]
        state = compute.device_state(dev)
        if verb in ROLE_ACTIONS:
            require(revision(dev) == expected, "changed device")
            require(state == "active", "invalid transition")
            return _change_role(cfg, dev, verb)
        require(
            verb
            in {"pending": ("check", "activate"), "active": ("pause",), "paused": ("resume",)}[state],
            "invalid transition",
        )
        if verb != "activate":
            require(revision(dev) == expected, "changed device")
        if verb == "check":
            return _check(dev)
        if verb == "activate":
            _check(dev, activate=expected)
        if verb == "resume" and compute.profile_mode(dev) != "inference":
            _check(dev)
        updated = next(item for item in cfg["devices"] if item["id"] == key)
        if verb == "activate" and dev["os"] == "windows":
            profile = updated.setdefault("profile", {})
            profile["mode"] = "monitor"
            for option in ("peer", "holds"):
                profile.pop(option, None)
        set_state(updated, "paused" if verb == "pause" else "active")
        result = public(devices(cfg)[key])
    return result


def _assignments(root):
    path = root / "assignments.json"
    old = _read(path, private=True) if os.path.lexists(path) else None
    return old, decode(old) if old is not None else {}


def _placement(settings, name):
    rule = settings.get(name, "auto")
    require(isinstance(rule, str) and NAME.fullmatch(rule), "invalid assignment")
    return rule


def placement(root, name):
    return _placement(_assignments(root)[1], name)


def permitted(dev, name, rule):
    profile = dev.get("profile", {})
    if rule is not None and rule["operation"] == "analysis":
        return profiles.approved_agent(profile, name, rule["snapshot"])
    return profiles.capabilities(profile)["compute"]


def candidates(root, name, rule, registry):
    target = placement(root, name)
    return {k: registry[k] for k in rule["devices"] if k in registry and target in ("auto", k)}


def _placement_options(root, name, rules, registry, settings):
    from hermes_compute.controller import dispatch

    require(dispatch.RECIPE.fullmatch(name) and name in rules, "unknown recipe")
    record = (
        dispatch.load(root / "sources" / (name + ".json"))
        if rules[name] is None else {"entry": rules[name]}
    )
    rule, _ = dispatch._describe(root, {name: record["entry"]}, name)
    peers = rule["devices"]
    require(
        type(peers) is list
        and peers
        and all(NAME.fullmatch(k) for k in peers)
        and len(set(peers)) == len(peers),
        "approved workers required",
    )
    host = socket.gethostname().casefold()
    candidates = {
        key: revision(dev)
        for key in peers
        if (dev := registry.get(key)) is not None
        and compute.device_state(dev) == "active"
        and permitted(dev, name, rule)
        and dev["host"].casefold() != host
        and not any(r.get("local") for r in dev["routes"])
    }
    target = _placement(settings, name)
    # Persist a per-project generation even in auto mode so old confirmations cannot survive a round trip.
    generation = settings.get("@revisions", {}).get(name)
    token = digest(json.dumps([name, record, target, candidates, generation], sort_keys=True).encode())[:32]
    return dict(device=target, devices=sorted(candidates), revision=token)


def assign(root, name, key, expected=None):
    from hermes_compute.controller import dispatch

    with transaction(root) as cfg:
        old, settings = _assignments(root)
        options = _placement_options(root, name, dispatch.registered(root), devices(cfg), settings)
        require(expected is None or expected == options["revision"], "changed placement")
        require(key == "auto" or key in options["devices"], "device not approved and active")
        if key != options["device"]:
            if key == "auto":
                settings.pop(name, None)
            else:
                settings[name] = key
            settings.setdefault("@revisions", {})[name] = secrets.token_hex(16)
            _publish(root / "assignments.json", old, settings)
        return dict(recipe=name, device=key)


def claim_current(root, board, task, name, chosen, rule=None):
    """Linearize pause versus a claim, without keeping the lock during execution."""
    with transaction(root) as cfg:
        key = chosen["id"]
        current = devices(cfg).get(key)
        if (
            current != chosen
            or compute.device_state(chosen) != "active"
            or not permitted(chosen, name, rule)
            or placement(root, name) not in ("auto", key)
        ):
            return None
        return board.claim(task)


def _no_open_reservations(root, key):
    from hermes_compute.controller import dispatch

    registry = devices(decode(_read(root / "devices.json")))
    require(key not in dispatch.reserved_devices(root, registry), "unresolved assignment")


def readdress(root, key, expected, name, target):
    """Owner-supplied LAN address, never a discovery result. Preserve the SSH identity pin."""
    with transaction(root) as cfg:
        dev = devices(cfg)[key]
        require(compute.device_state(dev) == "paused" and revision(dev) == expected,
                "pause the current device first")
        _no_open_reservations(root, key)
        item = next(row for row in cfg["devices"] if row["id"] == key)
        route = next((r for r in item["routes"] if r["name"] == name), None)
        require(route and "trust" in route and route["target"] != target, "expected changed pinned address")
        require(not any(target == r.get("target") for other in cfg["devices"] if other["id"] != key
                        for r in other["routes"]), "address belongs to another device")
        route["target"] = target
        set_state(item, "paused")
        candidate = devices(cfg)[key]
        _check(candidate, explicit=name)
        return public(candidate)


def change_route(root, key, expected, name, alias=None):
    """Owner-only. An offline primary is never replaced implicitly."""
    with transaction(root) as cfg:
        dev = devices(cfg)[key]
        require(
            compute.device_state(dev) == "paused" and expected == revision(dev),
            "pause the current device first",
        )
        _no_open_reservations(root, key)
        routes = list(dev["routes"])
        primary = next((r for r in routes if r["name"] == name), None)
        if primary:
            require(alias is None, "cannot replace an existing route")
            routes.remove(primary)
        else:
            require(alias and NAME.fullmatch(alias) and NAME.fullmatch(name), "new SSH alias required")
            primary = {"name": name, "alias": alias}
        item = next(r for r in cfg["devices"] if r["id"] == key)
        item["routes"] = [primary, *routes]
        set_state(item, "paused")
        candidate = devices(cfg)[key]
        _check(candidate, explicit=name)
        return public(candidate)


def forget(root, key, expected):
    """Remove a pending invitation or a paused, unreferenced device. Never erase remote paths."""
    from hermes_compute.controller import dispatch

    with transaction(root) as cfg:
        dev = devices(cfg)[key]
        state = compute.device_state(dev)
        require(state in ("pending", "paused") and expected == revision(dev), "changed or active device")
        if state == "paused":
            _no_open_reservations(root, key)
            for name, entry in dispatch.registered(root).items():
                if entry is None:
                    entry = dispatch.load(root / "sources" / (name + ".json"))["entry"]
                require(key not in entry["devices"], "remove project bindings first")
            path = root / "assignments.json"
            if os.path.lexists(path):
                require(
                    key not in decode(_read(path, private=True)).values(), "remove assignments first"
                )
            if compute.profile_mode(dev) != "inference":
                _check(dev)
        cfg["devices"] = [r for r in cfg["devices"] if r["id"] != key]
    return dict(id=key, state="removed")


def configure(root, key, expected, file):
    policy = profiles.validate(decode(_read(file, private=True)))
    with transaction(root) as cfg:
        dev = devices(cfg)[key]
        state = compute.device_state(dev)
        require(
            state in ("paused", "pending") and expected == revision(dev), "pause before editing policy"
        )
        _no_open_reservations(root, key)
        # Inference-only profiles never start SSH. They require a separate, local owner probe.
        require(
            policy["mode"] != "inference" or state == "paused", "inference mode requires a paused device"
        )
        item = next(r for r in cfg["devices"] if r["id"] == key)
        item["profile"] = policy
        set_state(item, "active" if policy["mode"] == "inference" else state)
        return public(devices(cfg)[key])


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    sub = parser.add_subparsers(dest="verb", required=True)
    for verb in ("prepare", "stage", "ssh-setup"):
        add = sub.add_parser(verb)
        add.add_argument("id")
        add.add_argument("--registration", required=True, type=Path)
        add.add_argument("--alias", required=True)
        add.add_argument("--route", default="lan")
        if verb == "ssh-setup":
            add.add_argument("--confirm", action="store_true", required=True,
                             help="confirm this installer file and existing trusted SSH alias belong together")
    sub.add_parser("panel-options")
    sub.add_parser("list")
    policy = sub.add_parser("profile")
    policy.add_argument("id")
    policy.add_argument("revision")
    policy.add_argument("--file", required=True, type=Path)
    route = sub.add_parser("route")
    route.add_argument("id")
    route.add_argument("revision")
    route.add_argument("name")
    route.add_argument("--alias")
    address = sub.add_parser("readdress")
    for key in ("id", "revision", "name", "target"):
        address.add_argument(key)
    remove = sub.add_parser("forget")
    remove.add_argument("id")
    remove.add_argument("revision")
    target = sub.add_parser("assign")
    target.add_argument("recipe")
    target.add_argument("id")
    target.add_argument("--revision")
    for verb in ("check", "activate", "pause", "resume", "import-staged", *ROLE_ACTIONS):
        cmd = sub.add_parser(verb)
        cmd.add_argument("id")
        cmd.add_argument("revision")
    args = parser.parse_args()
    try:
        return _command(args)
    except Exception as exc:
        compute_log.record(args.root, args.verb, exc, device=getattr(args, "id", None))
        raise


def _command(args):
    if args.verb == "profile":
        return configure(args.root, args.id, args.revision, args.file)
    if args.verb == "list":
        with transaction(args.root) as cfg:
            return [public(x) for x in devices(cfg).values()]
    if args.verb == "readdress":
        return readdress(args.root, args.id, args.revision, args.name, args.target)
    if args.verb == "route":
        return change_route(args.root, args.id, args.revision, args.name, args.alias)
    if args.verb == "forget":
        return forget(args.root, args.id, args.revision)
    if args.verb == "assign":
        return assign(args.root, args.recipe, args.id, args.revision)
    if args.verb == "prepare":
        return prepare(args.root, args.id, args.registration, args.alias, args.route)
    if args.verb == "stage":
        return stage(args.root, args.id, args.registration, args.alias, args.route)
    if args.verb == "ssh-setup":
        return ssh_setup(args.root, args.id, args.registration, args.alias, args.route)
    if args.verb == "import-staged":
        return import_staged(args.root, args.id, args.revision)
    if args.verb == "panel-options":
        return panel_options(args.root)
    return action(args.root, args.verb, args.id, args.revision)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), allow_nan=False))
    except (ValueError, TypeError, KeyError, OSError, EOFError, subprocess.SubprocessError):
        print(json.dumps(dict(error="refused")))
        sys.exit(2)
