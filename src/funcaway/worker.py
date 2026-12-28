"""The process that runs on the server. Runs calls one at a time, in the main thread."""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import io
import itertools
import os
import queue
import signal
import sys
import threading
import traceback
from typing import Any

from . import aio, wire
from .api import REGISTRY

SILENCE = 90  # the client pings every 20s; after this long without a byte it is gone


def _die():
    # Take child processes (data loaders, ffmpeg, ...) down too, so nothing keeps holding GPU memory. agent.py gave
    # us a group of our own.
    os.killpg(os.getpgrp(), signal.SIGKILL)


def _load(name, script):
    """Import module `name`. `script` is the user's file: its name here, its path, its name on the client."""
    here, path, there = script
    if name != wire.SCRIPT:
        mod = importlib.import_module(name)
    elif name in sys.modules:
        mod = sys.modules[name]
    else:  # a file that cannot be imported by name
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {path}")
        mod = sys.modules[name] = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            del sys.modules[name]
            raise
    if name == here:
        # Values of classes defined in the script arrive under its name on the client, usually __main__.
        sys.modules[there] = mod
    return mod


def _find(kind, module, name, script) -> Any:
    obj = _load(module, script)
    if kind == "call":
        # The function as @remote received it. The module attribute may carry further decorators,
        # which already run on the client.
        return REGISTRY[module, name]
    for attr in name.split("."):
        obj = getattr(obj, attr)
    return obj


def main():
    out = os.fdopen(os.dup(1), "wb")
    inp = os.fdopen(os.dup(0), "rb", buffering=0)
    # stdout carries the protocol, so anything the user's code prints goes to stderr instead.
    os.dup2(2, 1)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)

    (_, hello), _ = wire.recv(inp)
    # Only now, with everything we need imported: a file there may be called queue.py.
    path = [os.path.abspath(p) for p in hello["path"]]
    sys.path[1:1] = path[1:]  # the first is our own, and there already
    os.environ["PYTHONPATH"] = ":".join(path)  # for child processes
    os.environ.update(hello["env"])
    script = hello["script"]

    jobs = queue.Queue()
    writing = threading.Lock()

    def reply(meta, parts=()):
        with writing:
            wire.send(out, meta, parts)

    def read():
        try:
            while True:
                meta, parts = wire.recv(inp, SILENCE)
                if meta[0] == "versions":  # answered at once, however long the current call takes
                    reply(("ok", meta[1]), wire.dumps(wire.versions(meta[2])))
                elif meta[0] != "ping":
                    jobs.put((meta, parts))
                del meta, parts  # do not hold memory while waiting
        finally:
            _die()

    threading.Thread(target=read, daemon=True).start()

    streams, ids = {}, itertools.count()
    while True:
        (kind, call, *rest), parts = jobs.get()
        try:
            if kind in ("call", "attribute"):
                obj = _find(kind, rest[0], rest[1], script)
                args, kwargs = wire.loads(parts)
                value = obj(*args, **kwargs)
                if inspect.isasyncgen(value):  # of an @asynccontextmanager
                    value = aio.steps(value)
                if inspect.isgenerator(value):
                    sid = next(ids)
                    streams[sid] = value
                    answer = ("stream", call, sid), ()
                else:
                    answer = ("ok", call), wire.dumps(value)
            elif kind == "next":
                try:
                    answer = ("ok", call), wire.dumps(next(streams[rest[0]]))
                except StopIteration:
                    del streams[rest[0]]
                    answer = ("end", call), ()
            else:  # close
                gen = streams.pop(rest[0], None)
                if gen is not None:
                    gen.close()
                answer = ("ok", call), wire.dumps(None)
        except wire.Unreadable as e:
            answer = ("unreadable", call, e.reason, e.packages, wire.versions(e.packages)), ()
        except BaseException as e:
            text = traceback.format_exc()
            try:
                body = wire.dumps(e)
            except Exception:
                body = ()
            answer = ("error", call, text), body
        reply(*answer)
        args = kwargs = value = parts = answer = gen = None  # do not hold memory while idle


if __name__ == "__main__":
    # Import under the real name, so classes pickled here are found again.
    importlib.import_module("funcaway.worker").main()
