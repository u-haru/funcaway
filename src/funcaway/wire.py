"""Message framing shared by both ends. Must stay importable on old Pythons: the worker uses it too.

A frame is: part count, part sizes, then the parts. Part 0 is a small pickled tuple saying what the
message is. The rest is the payload: a pickle followed by its large buffers, sent without copying.
The payload stays undecoded until someone asks, so a value that cannot be unpickled on this side
fails that one call and not the connection.
"""

from __future__ import annotations

import io
import pickle
import select
import struct
from importlib import metadata

SCRIPT = "_funcaway_script"  # what a script that is not an importable module is called on the server


def dumps(obj):
    buffers = []
    head = pickle.dumps(obj, protocol=5, buffer_callback=buffers.append)
    return [memoryview(head), *(b.raw() for b in buffers)]


class Unreadable(Exception):
    """A value could not be rebuilt. `packages` are the top-level modules it needed until then."""

    def __init__(self, reason: str, packages: list[str]):
        super().__init__(reason, packages)
        self.reason, self.packages = reason, packages


def loads(parts):
    try:
        return pickle.loads(parts[0], buffers=parts[1:])
    except Exception as e:
        raise Unreadable(f"{type(e).__name__}: {e}", _packages(parts)) from e


def _packages(parts) -> list[str]:
    seen = {}

    class Recorder(pickle.Unpickler):
        def find_class(self, module, name):
            seen[module.partition(".")[0]] = True
            return super().find_class(module, name)

    try:
        Recorder(io.BytesIO(parts[0]), buffers=parts[1:]).load()
    except Exception:
        pass  # as before, but now we know how far it came
    return list(seen)


def versions(packages: list[str]) -> dict[str, str]:
    """The installed versions of those that come from a distribution."""
    try:
        dists = metadata.packages_distributions()
        return {p: metadata.version(dists[p][0]) for p in packages if p in dists}
    except Exception:
        return {}


def explain(what: str, reason: str, here: dict[str, str], there: dict[str, str]) -> str:
    lines = [f"cannot rebuild {what}: {reason}"]
    for p in {**here, **there}:
        if here.get(p) != there.get(p):
            lines.append(f"  {p}: {here.get(p, 'not installed')} here, {there.get(p, 'not installed')} on the server")
    return "\n".join(lines)


def send(f, meta, parts=()):
    parts = [memoryview(pickle.dumps(meta, protocol=4)), *parts]
    f.write(struct.pack(f"!{len(parts) + 1}Q", len(parts), *(p.nbytes for p in parts)))
    for p in parts:
        f.write(p)
    f.flush()


def _read(f, n, timeout):
    buf = bytearray(n)
    view, got = memoryview(buf), 0
    while got < n:
        if timeout is not None:
            # poll, unlike select, has no limit on file descriptor numbers
            p = select.poll()
            p.register(f, select.POLLIN)
            if not p.poll(timeout * 1000):
                raise EOFError("timed out")
        k = f.readinto(view[got:])
        if not k:
            raise EOFError("connection closed")
        got += k
    return buf


def recv(f, timeout=None):
    """Read one frame. With `timeout`, `f` must be unbuffered."""
    (n,) = struct.unpack("!Q", _read(f, 8, timeout))
    sizes = struct.unpack(f"!{n}Q", _read(f, 8 * n, timeout))
    meta, *parts = [_read(f, s, timeout) for s in sizes]
    return pickle.loads(meta), parts
