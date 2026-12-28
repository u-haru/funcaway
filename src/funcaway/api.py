from __future__ import annotations

import atexit
import collections
import contextlib
import copy
import functools
import importlib
import inspect
import itertools
import os
import subprocess
import sys
import threading
import types
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, ParamSpec, TypeVar, cast, overload

from . import wire
from .connection import Connection, parse

if TYPE_CHECKING:
    from .project import Bundle

P = ParamSpec("P")
R = TypeVar("R")
WORKER = "FUNCAWAY_WORKER" in os.environ  # true on the server, where decorated functions just run
REGISTRY: dict[tuple[str, str], Callable] = {}  # there: (module, qualified name) -> function


class RemoteError(RuntimeError):
    """The remote traceback. Also raised itself when the original exception cannot be rebuilt here."""

    def __str__(self):
        return "\n" + "".join(self.args)


class _Worker:
    """One worker process on the server and the local process (ssh, docker) that carries its stdin and stdout."""

    def __init__(self, target: Connection, bundle, local_name: str | None, env: dict[str, str]):
        from . import server

        self.bundle, self.host = bundle, target.name
        script = server.start(target, bundle, ["-P", "-m", "funcaway.worker"], bundle.label)
        for _ in range(6):
            # Own session: Ctrl-C must reach us, not kill that process behind our back.
            self.proc = subprocess.Popen(
                target.argv(script), stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True
            )
            assert self.proc.stdout
            try:
                while line := self.proc.stdout.readline():
                    if line.startswith(server.MARK.encode()):
                        break
            except BaseException:
                self.close()
                raise
            if not line:
                self.proc.wait()
                raise ConnectionError(f"could not connect to {self.host} (see the output above)")
            word = line.decode().split(None, 2)
            if word[1] == "ready":
                break
            self.close()
            server.provide(target, bundle, word[2].split())
        else:
            raise RuntimeError(f"could not set up {self.host}")
        self.remote_base = word[2].rstrip("\n")
        self.alive = True
        self.pending: dict[int, Future] = {}
        self.ids = itertools.count()
        self.lock = threading.Lock()  # guards pending and alive
        self.write = threading.Lock()  # one frame at a time
        self.abandoned: collections.deque[int] = collections.deque()  # streams to close when we send something next
        self._send(("hello", {"env": env, "path": bundle.path, "script": (bundle.module, bundle.file, local_name)}))
        threading.Thread(target=self._read, daemon=True).start()
        self.stopped = threading.Event()
        threading.Thread(target=self._ping, daemon=True).start()

    def _send(self, meta, parts=()):
        with self.write:
            while self.abandoned:
                wire.send(self.proc.stdin, ("close", next(self.ids), self.abandoned.popleft()))
            wire.send(self.proc.stdin, meta, parts)

    def _ping(self):
        while not self.stopped.wait(20):
            try:
                self._send(("ping",))
            except (OSError, ValueError):
                return

    def _read(self):
        try:
            while True:
                meta, parts = wire.recv(self.proc.stdout)
                with self.lock:
                    fut = self.pending.pop(meta[1], None)
                if fut:
                    fut.set_result((meta, parts))
                del fut, meta, parts  # do not hold memory while waiting for the next reply
        except (EOFError, OSError, ValueError):
            pass
        with self.lock:
            self.alive = False
            lost, self.pending = self.pending, {}
        for fut in lost.values():
            fut.set_exception(ConnectionError(f"the worker on {self.host} is gone (stopped, crashed or disconnected)"))

    def request(self, kind, *rest, parts=()) -> Future:
        fut, call = Future(), next(self.ids)
        with self.lock:
            if not self.alive:
                raise ConnectionError(f"the worker on {self.host} is gone")
            self.pending[call] = fut
        try:
            self._send((kind, call, *rest), parts)
        except (OSError, ValueError):
            pass  # the reader sees the same broken connection and fails the future
        except BaseException:  # Ctrl-C: the other end is left waiting for the rest of a frame
            self.close()
            raise
        return fut

    def result(self, reply):
        meta, parts = reply
        if meta[0] == "ok":
            try:
                return wire.loads(parts)
            except wire.Unreadable as e:
                there = {}
                with contextlib.suppress(Exception):
                    there = wire.loads(self.wait(self.request("versions", e.packages))[1])
                text = wire.explain("the result here", e.reason, wire.versions(e.packages), there)
                raise RemoteError(text) from e.__cause__
        if meta[0] == "unreadable":
            reason, packages, there = meta[2:]
            raise RemoteError(wire.explain("the arguments on the server", reason, wire.versions(packages), there))
        if meta[0] == "stream":
            return _Stream(self, meta[2])
        text = meta[2].replace(self.remote_base, str(self.bundle.base))
        try:
            error = wire.loads(parts)
        except Exception:
            error = None
        if not isinstance(error, BaseException):
            raise RemoteError(text)
        raise error from RemoteError(text)

    def wait(self, fut):
        try:
            return fut.result()
        except KeyboardInterrupt:
            self.close()  # the only way to interrupt arbitrary code over there
            raise

    def close(self):
        if hasattr(self, "stopped"):
            self.stopped.set()
            self.alive = False
        self.proc.kill()
        self.proc.wait()


class _Stream(Iterator):
    """What a generator on the server yields. Not a generator itself: one that never started cannot clean up."""

    def __init__(self, worker: _Worker, sid: int):
        self._worker, self._sid, self._pid = worker, sid, os.getpid()
        self._open = True

    def __next__(self):
        if not self._open:
            raise StopIteration
        w = self._worker
        try:
            reply = w.wait(w.request("next", self._sid))
            if reply[0][0] != "end":
                return w.result(reply)
        except BaseException:
            self.close()
            raise
        self._open = False
        raise StopIteration

    def close(self) -> None:
        """Have the server close the generator, without waiting for it. Later calls run after that."""
        if self._abandon():
            try:
                self._worker._send(("ping",))  # sends what is abandoned first
            except (OSError, ValueError):
                pass  # the worker is gone, and the generator with it
            except BaseException:  # Ctrl-C, as in request()
                self._worker.close()
                raise

    def _abandon(self) -> bool:
        # Do not send anything here: the garbage collector can get us here at any moment, even while this very
        # thread sends something. Nor is it for a forked child to close its parent's stream.
        mine = self._open and os.getpid() == self._pid
        if mine:
            self._worker.abandoned.append(self._sid)
        self._open = False
        return mine

    __del__ = _abandon


_workers: dict[tuple, _Worker] = {}
_connecting: dict[tuple, threading.Lock] = {}  # one at a time for each worker


@atexit.register
def _close_all():
    for c in _workers.values():
        if c.proc.poll() is None:
            c.close()


def _forget():  # a forked child must not write into its parent's connections
    _workers.clear()
    _connecting.clear()


os.register_at_fork(after_in_child=_forget)


def _main_file() -> Path | None:
    f = getattr(sys.modules.get("__main__"), "__file__", None)
    return Path(f).resolve() if f else None


_targets: list[_Target] | None = None  # `funcaway setup` collects here what a script it imports decorates


class _Target:
    """Connects on first use. Calls with the same target and options share one worker.

    Without a target it only holds the options, for `on` to complete.
    """

    def __init__(self, target, file: Path | None, local_name: str | None, modules=(), env=None, **options):
        if isinstance(target, str):
            target = parse(target)
        self.connection, self.file, self.local_name, self.modules = target, file, local_name, modules
        self.env = {k: str(v) for k, v in (env or {}).items()}
        self.options: dict[str, Any] = {k: tuple(v) if isinstance(v, (list, tuple)) else v for k, v in options.items()}
        for k in ("deps", "groups", "include"):
            if isinstance(options.get(k), str):
                raise TypeError(f"{k}= takes a list")
        self.key = (target, file, modules, tuple(sorted(self.env.items())), tuple(sorted(self.options.items())))
        if _targets is not None:
            _targets.append(self)

    def on(self, target: Connection | str) -> _Target:
        t = copy.copy(self)
        t.connection = parse(target) if isinstance(target, str) else target
        t.key = (t.connection, *self.key[1:])
        if _targets is not None:
            _targets.append(t)
        return t

    def bundle(self, main: Path | None) -> Bundle:
        from .project import bundle

        name = self.local_name
        if name == "__main__":  # started with `python -m pkg.mod`?
            name = getattr(sys.modules[name].__spec__, "name", None)
        return bundle(self.file, name=name, main=main, modules=self.modules, **self.options)

    def connect(self) -> _Worker:
        with _connecting.setdefault(self.key, threading.Lock()):
            c = _workers.get(self.key)
            if c is None or not c.alive:
                b = self.bundle(_main_file())
                if b.module and self.local_name in sys.modules:
                    # Results that use the script's classes come back under the name it has on the server.
                    sys.modules.setdefault(b.module, sys.modules[self.local_name])
                c = _workers[self.key] = _Worker(self.connection, b, self.local_name, self.env)
            return c

    def submit(self, module: str | None, name: str, args, kwargs) -> tuple[_Worker, Future]:
        parts = wire.dumps((args, kwargs))
        c = self.connect()
        return c, c.request("attribute" if module else "call", module or c.bundle.module, name, parts=parts)

    def call(self, module, name, args, kwargs):
        c, fut = self.submit(module, name, args, kwargs)
        return c.result(c.wait(fut))


def _chain(c: _Worker, raw: Future) -> Future:
    out: Future = Future()
    out.set_running_or_notify_cancel()

    def finish(f):
        try:
            out.set_result(c.result(f.result()))
        except BaseException as e:
            out.set_exception(e)

    # Not in the thread that reads replies: rebuilding a value may have to ask the server something.
    raw.add_done_callback(lambda f: threading.Thread(target=finish, args=(f,), daemon=True).start())
    return out


def _qualname(f: Callable) -> str:
    return cast(types.FunctionType, f).__qualname__


class Remote(Generic[P, R]):
    """A function decorated with `@remote`. Call it like the original."""

    def __init__(self, f: Callable[P, R], target: _Target | None):
        functools.update_wrapper(self, f)
        self._name = _qualname(f)
        self._f, self._target = f, target  # no target: we are on the server, so just run it
        self._bound: tuple = ()  # the object, for a method
        self._made: tuple | None = None  # how to get this from the function that the module has

    def _there(self) -> _Target | None:
        if self._target is not None and self._target.connection is None:
            raise TypeError(f"{self._name}: @remote names no host; choose one with {self._name}.on(host)")
        return self._target

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        target = self._there()
        if target is None:
            return self.local(*args, **kwargs)
        return cast(R, target.call(None, self._name, (*self._bound, *args), kwargs))

    def on(self, target: Connection | str) -> Remote[P, R]:
        """The same function with the same options, but running on `target`. This one does not change."""
        if self._target is None:
            return self
        new = copy.copy(self)
        new._target, new._made = self._target.on(target), (Remote.on, (self, target))
        return new

    def submit(self, *args: P.args, **kwargs: P.kwargs) -> Future[R]:
        """Start the call without waiting for it. The worker runs calls one after another."""
        target = self._there()
        if target is not None:
            return _chain(*target.submit(None, self._name, (*self._bound, *args), kwargs))
        fut: Future[R] = Future()
        try:
            fut.set_result(self.local(*args, **kwargs))
        except Exception as e:
            fut.set_exception(e)
        return fut

    def local(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Run it on this machine."""
        return cast(Any, self._f)(*self._bound, *args, **kwargs)

    def stop(self) -> bool:
        """Stop everything this function's file has running on the server, whichever client started it.

        Returns False if there was nothing. The next call starts afresh.
        """
        target = self._there()
        if target is None:
            return False
        from . import server

        mine = [_workers.pop(k, None) for k in [*_workers] if k[:2] == target.key[:2]]
        for c in mine:
            if c:
                c.close()
        rest = server.stop(target.connection, labels=[str(target.file)])
        return bool(mine or rest)

    @overload
    def __get__(self, obj: None, owner: Any = None) -> Remote[P, R]: ...
    @overload
    def __get__(self, obj: object, owner: Any = None) -> Remote[..., R]: ...

    def __get__(self, obj, owner=None) -> Any:  # methods
        if obj is None:
            return self
        new = copy.copy(self)
        new._bound, new._made = (obj,), (Remote.__get__, (self, obj))
        new.__dict__["__wrapped__"] = types.MethodType(self._f, obj)  # for inspect.signature
        return new

    def __copy__(self) -> Remote[P, R]:
        new = object.__new__(type(self))
        new.__dict__.update(self.__dict__)
        return new

    def __reduce__(self) -> Any:  # pickle by name, like any function
        return self._made or self._name


@overload
def remote(target: Callable[P, R], /) -> Remote[P, R]: ...


@overload
def remote(
    target: Connection | str | None = None,
    *,
    deps=(),
    groups=(),
    include=(),
    python: str | None = None,
    env: dict[str, Any] | None = None,
) -> Callable[[Callable[P, R]], Remote[P, R]]: ...


def remote(target: Any = None, *, deps=(), groups=(), include=(), python=None, env=None) -> Any:
    """Make a function run on `target`. The rest of the script stays on this machine.

    Without a target, as in `@remote` or `@remote(deps=[...])`, choose one for each call: `f.on("user@host")(x)`.

    deps     extra packages for the server only, for scripts without a lock file
    groups   dependency groups from pyproject.toml to install on the server
    include  glob patterns of more files to send; imported local modules are found on their own
    python   Python version for the server, if the script or project should not decide
    env      environment variables, set before the script is loaded

    The function gains `.on(target)`, which returns it for another target, `.submit(...)`, which returns a Future,
    `.local(...)`, which runs it here, and `.stop()`.
    """

    def decorate(f: Callable[P, R]) -> Remote[P, R]:
        original, name = inspect.unwrap(f), _qualname(f)
        if inspect.iscoroutinefunction(original) or inspect.isasyncgenfunction(original):
            raise TypeError("async functions are not supported; use .submit() to avoid blocking")
        if WORKER:
            REGISTRY[f.__module__, name] = f
            return Remote(f, None)
        inner = f
        while inner is not None:
            if isinstance(inner, Remote):
                raise TypeError(f"{name}: @remote cannot be stacked; to go through a server, use via=")
            inner = getattr(inner, "__wrapped__", None)
        if "<locals>" in name:
            raise TypeError(f"{name}: only module-level functions can run remotely")
        file = Path(inspect.getfile(original)).resolve()
        return Remote(
            f, _Target(target, file, f.__module__, deps=deps, groups=groups, include=include, python=python, env=env)
        )

    if callable(target):  # a bare @remote
        f, target = target, None
        return decorate(f)
    return decorate


class _Module:
    def __init__(self, target, module, path=""):
        self._target, self._module, self._path = target, module, path

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Module(self._target, self._module, f"{self._path}.{name}".lstrip("."))

    def __call__(self, *args, **kwargs):
        return self._target.call(self._module, self._path, args, kwargs)

    def submit(self, *args, **kwargs) -> Future:
        return _chain(*self._target.submit(self._module, self._path, args, kwargs))

    def __repr__(self):
        return f"<remote {self._module}{'.' if self._path else ''}{self._path} on {self._target.connection.name}>"


def module(target: Connection | str, name: str, *, deps=(), groups=(), include=(), python: str | None = None, env=None):
    """A stand-in for module `name` whose functions run on `target`. It need not be installed here.

    Only calls travel: `m.linalg.norm(x)` works, reading a constant such as `m.pi` does not.
    """
    if WORKER:
        return importlib.import_module(name)
    main = _main_file()
    # Beside the running script if there is one, else (a REPL) in the current directory.
    file = main if main and main.suffix == ".py" and "site-packages" not in main.parts else None
    t = _Target(
        target,
        file,
        "__main__" if file else None,
        (name,),
        deps=deps,
        groups=groups,
        include=include,
        python=python,
        env=env,
    )
    return _Module(t, name)
