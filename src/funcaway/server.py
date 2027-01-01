"""What the client asks of the server. The work there is done by agent.py, which boot.sh starts."""

from __future__ import annotations

import hashlib
import io
import json
import shlex
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

from .agent import MARK
from .connection import Connection
from .project import Bundle, tar

UV = "0.13.13"
_BOOT = Path(__file__).with_name("boot.sh").read_text(encoding="utf-8")
_AGENT = Path(__file__).with_name("agent.py").read_text(encoding="utf-8")


def log(msg: str) -> None:
    print(f"[funcaway] {msg}", file=sys.stderr, flush=True)


def _boot(c: Connection, task: str, *args: str) -> str:
    """boot.sh with its arguments."""
    return shlex.join(["set", "--", task, c.tmp, c.uv or "", UV, *args]) + "\n" + _BOOT


def _agent(c: Connection, do: str, **request) -> str:
    """A shell script that runs agent.py, or says that uv is needed first."""
    task = "ask" if do in ("ps", "stop", "clean") else "work"
    return _boot(c, task, _AGENT, json.dumps({"do": do, **request}))


def start(c: Connection, b: Bundle, argv: list[str], label: str, mode: str = "worker") -> str:
    """A shell script that runs Python with `argv`. In mode "worker" it first prints a line for `parse`."""
    # The worker adds the user's directories to its path itself: a queue.py there must not replace Python's own.
    path = b.path[:1] if mode == "worker" else b.path
    return _agent(
        c, "start", env=b.env_id, src=b.src_dir, src_id=b.src_id, path=path, argv=argv, label=label, mode=mode
    )


def file(c: Connection, do: str, path: str) -> str:
    """A shell script that reads or writes a file, as files.py expects it."""
    return _agent(c, do, path=path)


def send_uv(c: Connection, arch: str) -> None:
    log(f"{c.name}: sending uv {UV}")
    c.run(_boot(c, "receive"), _uv(arch))


def provide(c: Connection, b: Bundle, need: list[str]) -> None:
    """Install the one thing `start` said was missing."""
    t = time.time()
    if need[0] == "uv":
        send_uv(c, need[1])
    elif need[0] == "src":
        c.run(_agent(c, "sources", src=b.src_dir, src_id=b.src_id), tar(b.src, b.executable))
    else:
        log(f"{c.name}: building the environment")
        own = bool(c.uv and c.uv != "bundled")
        build = _agent(c, "build", env=b.env_id, own_uv=own, sync=b.sync, here=b.here)
        if missing := parse(c.run(build, tar(b.spec, b.executable))):
            return provide(c, b, missing)
    log(f"{c.name}: {need[0]} ready in {time.time() - t:.1f}s")


def _uv(arch: str) -> bytes:
    """A static uv for the server, fetched here because the server may lack curl or internet access."""
    with urllib.request.urlopen(f"https://pypi.org/pypi/uv/{UV}/json") as r:
        urls = json.load(r)["urls"]
    f = next((u for u in urls if "musllinux" in u["filename"] and arch in u["filename"]), None)
    if f is None:
        raise RuntimeError(f"no uv build for {arch}")
    with urllib.request.urlopen(f["url"]) as r:
        raw = r.read()
    if hashlib.sha256(raw).hexdigest() != f["digests"]["sha256"]:
        raise RuntimeError("uv download is corrupt")
    z = zipfile.ZipFile(io.BytesIO(raw))
    return z.read(next(n for n in z.namelist() if n.endswith("/scripts/uv")))


def prepare(c: Connection, b: Bundle) -> None:
    """Make sure everything `b` needs is on the server."""
    for _ in range(6):
        output = c.run(start(c, b, [], ""))
        if not (need := parse(output)):
            if MARK in output:
                return
            raise ConnectionError(f"unexpected output from {c.name}: {output!r}")
        provide(c, b, need)
    raise RuntimeError(f"could not set up {c.name}")


def parse(output: str) -> list[str]:
    """What is missing, if anything. Lines without our mark come from the user's shell startup files."""
    for line in output.splitlines():
        w = line.split()
        if w[:2] == [MARK, "need"]:
            return w[2:]
    return []


def ps(c: Connection) -> str:
    """One line per program. "detached" means that it does not end with the client."""
    return c.run(_agent(c, "ps"))


def stop(c: Connection, pids: list[int] | None = None, labels: list[str] | None = None, attached=False) -> str:
    """Kill programs by pid or label, or all of ours; `attached`: only those that end with their client."""
    return c.run(_agent(c, "stop", pids=pids, labels=labels, attached=attached))


def clean(c: Connection) -> str:
    return c.run(_agent(c, "clean"))
