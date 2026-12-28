"""Work out, on this machine, which files and which environment a piece of code needs."""

from __future__ import annotations

import ast
import builtins
import dis
import hashlib
import importlib.util
import io
import json
import os
import platform
import re
import sys
import tarfile
import tokenize
import tomllib
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .local import add_local
from .wire import SCRIPT

ENV = "_funcaway_env.py"  # the PEP 723 block, on the server
_BLOCK = re.compile(r"(?m)^# /// script\s*$\s(?P<body>(^#(| .*)$\s)+)^# ///\s*$")


def _toml(v) -> str:
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, dict):
        return "{" + ", ".join(f"{_toml(k)} = {_toml(x)}" for k, x in v.items()) + "}"
    if isinstance(v, list):
        return "[" + ", ".join(map(_toml, v)) + "]"
    if isinstance(v, str):  # like JSON, but without surrogate pairs
        return json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007f")
    return str(v)


def _is_us(requirement: str) -> bool:
    m = re.match(r"\s*([\w.-]+)", requirement)
    return m is not None and m[1].lower() == "funcaway"


def script_block(path: Path) -> dict | None:
    return _block(path.read_text(encoding="utf-8"))


def _block(text: str) -> dict | None:
    m = _BLOCK.search(text)
    if not m:
        return None
    return tomllib.loads(
        "".join(line[2:] if line.startswith("# ") else line[1:] for line in m["body"].splitlines(True))
    )


def _requirements(rs) -> list:
    """Sorted and spaced the same way, without funcaway: we send our own source, and it may be a local path."""

    def normal(r):
        if not isinstance(r, str) or "@" in r:  # an included group; a URL can contain anything
            return r
        what, _, marker = r.partition(";")
        return "".join(what.split()) + (f" ; {' '.join(marker.split())}" if marker else "")

    return sorted((normal(r) for r in rs if not (isinstance(r, str) and _is_us(r))), key=str)


def _definition(meta: dict, extra=()) -> dict:
    """What decides the environment in the metadata of a script or project, in one form, so that those which differ
    in anything else share it. Nothing else is sent either."""
    table = meta.get("project", meta)
    python = table.get("requires-python")
    new: dict[str, Any] = {
        "requires-python": f"{''.join(python.split())},>=3.11" if python else ">=3.11",  # what funcaway needs
        "dependencies": _requirements([*table.get("dependencies", []), *extra]),
    }
    if "project" in meta:
        optional = {k: _requirements(v) for k, v in table.get("optional-dependencies", {}).items()}
        # uv insists on a version. The project itself is not installed, so any will do.
        new = {"project": {"name": table["name"], "version": "0", **new, "optional-dependencies": optional}}
        new["dependency-groups"] = {k: _requirements(v) for k, v in meta.get("dependency-groups", {}).items()}
    # Without what is about this machine's uv.
    uv = {k: v for k, v in meta.get("tool", {}).get("uv", {}).items() if k not in ("required-version", "cache-dir")}
    if "dev-dependencies" in uv:
        uv["dev-dependencies"] = _requirements(uv["dev-dependencies"])
    uv["sources"] = {k: v for k, v in uv.get("sources", {}).items() if k.lower() != "funcaway"}
    new["tool"] = {"uv": uv}
    return new


def _lock_key(data: bytes) -> str:
    """What in a lock file decides the environment."""
    lock = tomllib.loads(data.decode())
    lock["package"] = [p for p in lock.get("package", []) if p["name"] != "funcaway"]
    for p in lock["package"]:
        if "." in p.get("source", {}).values():  # the project itself
            p.pop("version", None)
    return json.dumps(lock, sort_keys=True, default=str)


def _elsewhere(name: str, base: Path) -> bool:
    """Whether importing `name` here finds the standard library or an installed package, not a file in `base`."""
    if name in sys.stdlib_module_names:
        return True
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return False
    if spec is None:
        return False
    found = [spec.origin] if spec.has_location and spec.origin else spec.submodule_search_locations or []
    places = [Path(p).resolve() for p in found]
    return bool(places) and not any(p.is_relative_to(base) and "site-packages" not in p.parts for p in places)


def _imports(path: Path, top: Path, roots: list[Path], seen: set[Path]) -> None:
    """Collect `path` and every local file it imports, directly or not."""
    if path in seen:
        return
    seen.add(path)
    if path.suffix != ".py":
        return

    def add(where: Path, parts: list[str]) -> bool:
        files = []
        for part in parts:
            where = where / part
            if (where / "__init__.py").is_file():
                files.append(where / "__init__.py")
            elif where.with_name(part + ".py").is_file():
                files.append(where.with_name(part + ".py"))
                break
            elif not where.is_dir():
                break
        for f in files:
            _imports(f, top, roots, seen)
        return bool(files)

    def absolute(parts: list[str]) -> None:
        if parts[0] != "funcaway":
            # Roots after the first are a guess: the file may be meant to be imported from there, or just be there.
            any(add(r, parts) for r in (roots if not _elsewhere(parts[0], top) else roots[:1]))

    for node in ast.walk(ast.parse(path.read_bytes(), str(path))):
        if isinstance(node, ast.Import):
            for a in node.names:
                absolute(a.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            base = node.module.split(".") if node.module else []
            for a in node.names:
                if node.level:
                    add(path.parents[node.level - 1], [*base, a.name])
                else:
                    absolute([*base, a.name])


def function_source(file: Path, f: types.FunctionType) -> str:
    """A module with nothing but `f`, without its decorators and on the same lines as in `file`.

    Raises TypeError if `f` needs anything else from there.
    """
    name = f.__qualname__
    with tokenize.open(file) as h:
        text = h.read()
    for node in ast.walk(ast.parse(text, str(file))):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            if f.__code__.co_firstlineno == min(n.lineno for n in (node, *node.decorator_list)):
                break
    else:
        raise TypeError(f"{name}: isolated=True needs a function defined with def at the top level of a file")
    source = ast.get_source_segment(text, node)
    assert source
    line = text.split("\n")[node.lineno - 1]
    indent = line[: len(line) - len(line.lstrip())]
    # Annotations are not evaluated, so they may name anything.
    head = "from __future__ import annotations" + "\n" * max(node.lineno - 2, 1)
    source = f"{head}{'if 1:' if indent else ''}\n{indent}{source}\n"
    read, maybe, there = _names(compile(source, str(file), "exec", dont_inherit=True))
    # A name the script gives a meaning of its own is from outside even if there is a builtin called the same.
    _, _, here = _names(compile(text, str(file), "exec", dont_inherit=True), nested=False)
    here = (here | {*f.__globals__}) - {n for n, v in vars(builtins).items() if f.__globals__.get(n) is v}
    there |= {*dir(builtins)} - {"__doc__"}  # that of the script is not sent
    # What Python gives every module.
    given = {"__name__", "__file__", "__package__", "__loader__", "__spec__", "__builtins__", "__annotations__"}
    given |= {"__conditional_annotations__", name}
    if missing := sorted({n for n in read - given if n in here or n not in there} | (maybe & here - given)):
        raise TypeError(
            f"{name}: isolated=True sends only this function, but it uses {', '.join(missing)} from outside;"
            " import or define that inside it, or pass it as an argument"
        )
    return source


def _names(module: types.CodeType, nested=True) -> tuple[set[str], set[str], set[str]]:
    """The global names that the code reads, those it reads unless a class sets them first, and those it sets.

    Without `nested`, not in functions and classes.
    """
    read: set[str] = set()
    maybe: set[str] = set()
    known: set[str] = set()

    def visit(code: types.CodeType) -> None:
        # In the body of a class a name is global until it is set. That is certain only before any branch.
        certain: set[str] = set()
        inside = {i.argval for i in dis.get_instructions(code) if i.opname == "STORE_NAME" and code is not module}
        straight = not code.co_exceptiontable
        for i in dis.get_instructions(code):
            if i.opname in ("LOAD_GLOBAL", "LOAD_FROM_DICT_OR_GLOBALS"):
                read.add(i.argval)
            elif i.opname == "LOAD_NAME" and i.argval not in certain:
                (maybe if i.argval in inside else read).add(i.argval)
            elif i.opname == "STORE_GLOBAL" or (i.opname == "STORE_NAME" and code is module):
                known.add(i.argval)
            elif i.opname == "STORE_NAME" and straight:
                certain.add(i.argval)
            elif i.opname == "DELETE_NAME":
                certain.discard(i.argval)
            elif i.opcode in dis.hasjrel or i.opcode in dis.hasjabs:
                straight = False
        for c in code.co_consts if nested else ():
            if isinstance(c, types.CodeType):
                visit(c)

    visit(module)
    return read, maybe, known


def tar(files: dict[str, bytes], executable: set[str]) -> bytes:
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz", compresslevel=1) as tf:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755 if name in executable else 0o644
            tf.addfile(info, io.BytesIO(data))
    return b.getvalue()


def _digest(*x) -> str:
    return hashlib.sha256(repr(x).encode()).hexdigest()[:16]


@dataclass
class Bundle:
    base: Path  # local directory that the source directory on the server mirrors
    label: str
    path: list[str]  # import roots, relative to base
    src: dict[str, bytes]
    spec: dict[str, bytes]  # files that define the environment
    key: list  # what of `spec` decides whether two environments are the same
    here: str  # directory among the spec files to run uv in
    sync: list[str]  # arguments of `uv sync`
    executable: set[str]  # those of src and spec that are
    module: str | None = None  # name of `file` on the server
    file: str | None = None  # `file` relative to base
    variant: tuple = ()  # options that change which files are sent

    def __post_init__(self):
        self.src_id = _digest(sorted(self.src.items()), sorted(self.executable & {*self.src}))
        self.env_id = _digest(self.key, sorted(self.executable & {*self.spec}), self.here, self.sync)
        # Where the sources live does not depend on their content: an edit updates them in place, so
        # processes that outlive a call and watch their files (tempd) notice it.
        self.src_dir = _digest(platform.node(), str(self.base), self.label, self.env_id, self.variant)


def _package_root(file: Path, name: str | None) -> Path:
    """The directory `file` is imported from. `name` is what it is called here, if it was imported:
    that is the only clue when a package has no __init__.py."""
    parts = name.split(".") if name else []
    module = file.parent if file.name == "__init__.py" else file.with_suffix("")
    if len(parts) > 1 and module.parts[-len(parts) :] == tuple(parts):
        return module.parents[len(parts) - 1]
    d = file.parent
    while (d / "__init__.py").is_file():
        d = d.parent
    return d


def _find_project(start: Path) -> Path | None:
    for d in (start, *start.parents):
        f = d / "pyproject.toml"
        if f.is_file() and "project" in tomllib.loads(f.read_text(encoding="utf-8")):
            return d
    return None


def bundle(
    file: Path | None,
    *,
    name: str | None = None,
    main: Path | None = None,
    cwd: Path | None = None,
    modules=(),
    deps=(),
    groups=(),
    include=(),
    python: str | None = None,
    isolated: tuple[str, str] | None = None,
) -> Bundle:
    """Describe what to send to run `file` (or, without one, importable `modules` found from `cwd`).

    The environment comes from the first of: a PEP 723 block in `file`, one in `main` (the script
    being run), the nearest pyproject.toml, or just `deps`.

    `isolated`, the name and source of a function, is sent in place of `file` and all it imports, and then the
    environment is just `deps`.
    """
    if isolated and groups:
        raise ValueError("groups= cannot be combined with isolated=True; use deps=")
    file = file and file.resolve()
    if file and isolated:
        start = file.parent
    else:
        start = _package_root(file, name) if file else (cwd or Path.cwd()).resolve()
    script = meta = project = None
    for f in (file, main and main.resolve()) if not isolated else ():
        if f and f.is_file() and f.suffix == ".py" and (meta := script_block(f)) is not None:
            script = f
            break
    if script:
        base = start if script.is_relative_to(start) else script.parent
    else:
        project = None if isolated else _find_project(start)
        base = project or start
    if file and not file.is_relative_to(base):
        raise ValueError(f"{file} is outside {base}, the directory that would be sent")

    if project:
        lock = project / "uv.lock"
        meta = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        if deps:
            raise ValueError(
                f"deps= cannot be combined with {project}/pyproject.toml; use a dependency group and groups="
            )
    else:
        lock = script and script.with_name(script.name + ".lock")
        if groups:
            raise ValueError("groups= needs a pyproject.toml")
    locked = lock if lock and lock.is_file() else None
    if locked and deps:
        raise ValueError(f"deps= cannot be combined with {locked.name}; add them to the script or remove the lock file")
    if meta is None:  # not even a script block: what runs here should run there
        meta = {} if python else {"requires-python": f"=={sys.version_info[0]}.{sys.version_info[1]}.*"}
    elif python and script and not locked:
        meta.pop("requires-python", None)
    elif project and not locked and "dependencies" in meta["project"].get("dynamic", []):
        raise ValueError(f"{project}/pyproject.toml has dynamic dependencies: run `uv lock`, or list them there")
    sync = [
        "--no-install-package",
        "funcaway",
        *(["--frozen"] if locked else []),
        *(["--python", python] if python else []),
    ]
    definition = _definition(meta, deps)
    text = "".join(f"{_toml(k)} = {_toml(v)}\n" for k, v in definition.items())
    if project:
        spec = {"pyproject.toml": text.encode()}
        sync += ["--no-install-project", *(f"--group={g}" for g in sorted(set(groups)))]
    else:
        spec = {ENV: ("# /// script\n" + "".join(f"# {x}\n" for x in text.splitlines()) + "# ///\n").encode()}
        sync += ["--active", "--script", ENV]
    if locked:
        spec["uv.lock" if project else ENV + ".lock"] = locked.read_bytes()
    where = project or (script.parent if script else base)
    spec, here, executable = add_local(spec, where, definition, script)
    key = [(n, _lock_key(data) if locked and n.endswith(".lock") else data) for n, data in sorted(spec.items())]

    roots = list(dict.fromkeys(d for d in (start, base, base / "src") if d.is_dir() and d.is_relative_to(base)))
    if isolated:
        roots = []
    files: set[Path] = set()
    if file and not isolated:
        _imports(file, base, roots, files)
    for wanted in modules:
        for r in roots:
            p = r.joinpath(*wanted.split("."))
            for f in (p.with_name(p.name + ".py"), p / "__init__.py", p / "__main__.py"):
                if f.is_file():
                    _imports(f, base, roots, files)
                    for d in f.relative_to(r).parents:
                        if (r / d / "__init__.py").is_file():
                            _imports(r / d / "__init__.py", base, roots, files)
    for pattern in include:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ValueError(f"include pattern {pattern!r} must stay inside {base}")
        found = [p for p in base.glob(pattern) if p.is_file()]
        if not found:
            raise FileNotFoundError(f"include pattern {pattern!r} matches nothing in {base}")
        for f in found:
            _imports(f, base, roots, files)
    if file and not isolated:  # packages that contain it
        d = file.parent
        while (d / "__init__.py").is_file():
            _imports(d / "__init__.py", base, roots, files)
            d = d.parent
    src = {f.relative_to(base).as_posix(): f.read_bytes() for f in files if f.is_relative_to(base)}
    if file and isolated:
        src[file.name] = isolated[1].encode()
    executable |= {n for n in src if os.access(base / n, os.X_OK)}
    for f in Path(__file__).parent.glob("*.py"):
        src[f".funcaway/funcaway/{f.name}"] = f.read_bytes()

    module = None
    if file:
        parts = [*file.relative_to(start).with_suffix("").parts]
        if parts[-1] == "__init__" and len(parts) > 1:
            parts.pop()
        # The name it would be imported by, unless that is impossible (`my-script.py`) or taken (`queue.py`).
        importable = all(p.isidentifier() for p in parts) and parts[0] not in sys.stdlib_module_names
        module = ".".join(parts) if importable and not isolated else SCRIPT
    return Bundle(
        base=base,
        label=str(file or " ".join(modules)),
        src=src,
        spec=spec,
        key=key,
        here=here,
        sync=sync,
        executable=executable,
        module=module,
        variant=(tuple(modules), tuple(include), *(isolated or ())[:1]),
        path=[".funcaway", *(r.relative_to(base).as_posix() for r in roots)],
        file=file.relative_to(base).as_posix() if file else None,
    )
