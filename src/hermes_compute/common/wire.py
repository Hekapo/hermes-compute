"""Bounded JSON frames followed by explicitly sized binary fields on SSH stdin/stdout."""

import hashlib
import json
import os
import time

from hermes_compute.network.routes import SHA, decode, require

HEADER_LIMIT = 4 << 20
RESULT_LIMIT = 64 << 20
LOG_LIMIT = 128 << 10
LINK_VERSION = 1
LINK_BYTES = 1 << 20
LINK_HEADER_LIMIT = 512
LINK_TIMEOUT = 10  # Maximum seconds, independent of the job timeout.


def digest(data):
    return hashlib.sha256(data).hexdigest()


def packet(stream, *, bound=HEADER_LIMIT):
    line = stream.readline(bound + 1)
    if not line:
        raise EOFError("no response")
    require(len(line) <= bound and line.endswith(b"\n"), "bad frame")
    return decode(line.decode("utf-8"))


class WorkerError(ValueError):
    """The peer reported an error, not proof that the task never ran."""


def worker_reply(stream, *, bound=HEADER_LIMIT):
    frame = packet(stream, bound=bound)
    require(type(frame) is dict, 'invalid worker frame')
    if frame.get('kind') == 'error':
        raise WorkerError('worker_error')
    return frame


def send(stream, **fields):
    data = (
        json.dumps(fields, allow_nan=False, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        + b"\n"
    )
    require(len(data) <= HEADER_LIMIT, "header too large")
    stream.write(data)
    stream.flush()


def read_blob(stream, size, bound):
    require(type(size) is int and 0 <= size <= bound, "invalid payload length")
    data = stream.read(size)
    if len(data) != size:
        raise EOFError("short transfer")
    return data


def link_send_payload(writer, kind):
    # Non-compressible synthetic bytes, even if the SSH route uses compression.
    data = os.urandom(LINK_BYTES)
    sha = digest(data)
    send(writer, kind=kind, size=len(data), sha256=sha)
    require(writer.write(data) == len(data), "short link write")
    writer.flush()
    return sha


def link_recv_payload(reader, kind):
    header = packet(reader, bound=LINK_HEADER_LIMIT)
    size, sha = header.get("size"), header.get("sha256")
    require(set(header) == {"kind", "size", "sha256"} and header["kind"] == kind
            and type(size) is int and size == LINK_BYTES
            and isinstance(sha, str) and SHA.fullmatch(sha), "invalid link payload header")
    # The header marks the start of the transfer at the receiver. Neither
    # connection/RTT nor data generation or hashing is in the timed interval.
    started = time.monotonic_ns()
    data = read_blob(reader, size, LINK_BYTES)
    elapsed = max(1, time.monotonic_ns() - started)
    require(digest(data) == sha, "invalid link payload checksum")
    return len(data), sha, elapsed
