"""Owner-initiated probe of a same-UID local model service, not a Hermes provider."""

import argparse
import http.client
import io
import json
import os
import re
import socket
import stat
import struct
import sys
import time
from pathlib import Path
from typing import cast

if __name__ == "__main__":
    # -I drops the script's own directory; load the package from its trusted source directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hermes_compute.platform import meters  # noqa: E402
from hermes_compute.common import profiles  # noqa: E402

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_CONFIG_MAX = 4096
_RESPONSE_MAX = 16 * 1024
_TIMEOUT = 5
_PEERCRED = struct.Struct("iII")


def _unique_dict(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _load_config(dirfd, uid):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with os.fdopen(os.open("model-probe.json", flags, dir_fd=dirfd), "rb") as config:
            meta = os.fstat(config.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid or meta.st_mode & 0o077:
                raise ValueError("config_untrusted")
            if meta.st_nlink != 1:
                raise ValueError("config_untrusted")
            body = config.read(_CONFIG_MAX + 1)
    except OSError:
        raise ValueError("config_untrusted") from None

    try:
        if len(body) > _CONFIG_MAX:
            raise ValueError
        data = json.loads(body, object_pairs_hook=_unique_dict)
        if type(data) is not dict or data.keys() != {"model", "profile"}:
            raise ValueError
        model = data["model"]
        if type(model) is not str or _MODEL.fullmatch(model) is None:
            raise ValueError
        return model, profiles.validate(data["profile"])
    except (ValueError, RecursionError):
        raise ValueError("config_invalid") from None


def _peer_uid(client):
    return _PEERCRED.unpack(client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEERCRED.size))[1]


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _exchange(dirfd, path, uid, model):
    try:
        meta = os.stat("model.sock", dir_fd=dirfd, follow_symlinks=False)
        if not stat.S_ISSOCK(meta.st_mode) or meta.st_uid != uid:
            raise ValueError("socket_untrusted")
        deadline = time.monotonic() + _TIMEOUT
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(_remaining(deadline))
            client.connect(str(path / "model.sock"))
            if _peer_uid(client) != uid:
                raise ValueError("peer_untrusted")

            body = json.dumps(
                {
                    "model": model,
                    "messages": [{"role": "user", "content": "Reply with exactly OK."}],
                    "max_tokens": 16,
                    "stream": False,
                }
            ).encode("ascii")
            request = (
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\n"
                b"Content-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n"
                % len(body)
            ) + body
            client.settimeout(_remaining(deadline))
            client.sendall(request)
            wire = bytearray()
            while True:
                client.settimeout(_remaining(deadline))
                block = client.recv(min(4096, _RESPONSE_MAX + 1 - len(wire)))
                if not block:
                    return wire
                wire.extend(block)
                if len(wire) > _RESPONSE_MAX:
                    raise ValueError("response_too_large")
    except TimeoutError:
        raise ValueError("probe_timeout") from None
    except OSError:
        raise ValueError("probe_unavailable") from None


class _BufferedWire:
    def __init__(self, data):
        self.data = data

    def makefile(self, _mode):
        return io.BytesIO(self.data)


def _answer(wire, model):
    try:
        # HTTPResponse consumes only makefile() here; the transport is already closed.
        with http.client.HTTPResponse(cast(socket.socket, _BufferedWire(wire))) as reply:
            reply.begin()
            lengths = reply.headers.get_all("Content-Length", [])
            if reply.status != 200:
                raise ValueError
            if reply.chunked:
                if lengths:
                    raise ValueError
                body = reply.read(_RESPONSE_MAX + 1)
            else:
                if len(lengths) != 1 or reply.length is None or not 0 <= reply.length <= len(wire):
                    raise ValueError
                body = reply.read()
            data = json.loads(body, object_pairs_hook=_unique_dict)
        if data["model"] != model or type(data["choices"]) is not list:
            raise ValueError
        (choice,) = data["choices"]
        message = choice["message"]
        content = message["content"]
        if (
            choice["finish_reason"] != "stop"
            or message["role"] != "assistant"
            or message.get("tool_calls")
            or message.get("function_call")
            or type(content) is not str
            or content.strip() != "OK"
        ):
            raise ValueError
        return content.strip()
    except (http.client.HTTPException, ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("response_invalid") from None


def run_probe(directory: Path, *, confirmed: bool = False) -> str:
    """A single bounded request; use only from the owner's trusted local OS session."""
    if confirmed is not True:
        raise ValueError("confirmation_required")
    if sys.platform != "linux" or os.getuid() != os.geteuid():
        raise ValueError("platform_unsupported")
    if not Path(directory).is_absolute():
        raise ValueError("config_untrusted")
    uid = os.getuid()
    try:
        dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (OSError, ValueError):
        raise ValueError("config_untrusted") from None
    try:
        meta = os.fstat(dirfd)
        if meta.st_uid != uid or meta.st_mode & 0o077:
            raise ValueError("config_untrusted")
        model, policy = _load_config(dirfd, uid)
        if not profiles.capabilities(policy)["inference"]:
            raise ValueError("inference_disabled")
        path = Path("/proc/self/fd") / str(dirfd)
        stats = meters.sample(path)
        denied = meters.reasons(stats) + profiles._load_reasons(policy, stats)
        if denied:
            raise ValueError(",".join(denied))
        return _answer(_exchange(dirfd, path, uid, model), model)
    finally:
        os.close(dirfd)


def main(argv=None):
    parser = argparse.ArgumentParser(description="One owner-confirmed local model test (Linux only).")
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--run-test", action="store_true", required=True)
    args = parser.parse_args(argv)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("confirmation_required")
    try:
        if input("Type RUN MODEL TEST to send one local request: ") != "RUN MODEL TEST":
            raise SystemExit("confirmation_required")
    except (EOFError, KeyboardInterrupt):
        raise SystemExit("confirmation_required") from None
    try:
        print(run_probe(args.config_dir, confirmed=True))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
