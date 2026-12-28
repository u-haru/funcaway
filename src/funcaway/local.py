"""Packages that `[tool.uv.sources]` takes from a directory (or archive) on this machine."""

from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
import tomllib
from pathlib import Path


def _sources(meta: dict) -> list[tuple[str, str]]:
    """(name, path) of every `path = ` source. A source can be a list, one entry per platform."""
    table = meta.get("tool", {}).get("uv", {}).get("sources", {})
    return [(name, s["path"]) for name, v in table.items() for s in (v if isinstance(v, list) else [v]) if "path" in s]


def _files(d: Path) -> list[Path]:
    """What belongs to the package: what git does not ignore or, outside git, all but caches and hidden directories."""
    try:
        r = subprocess.run(["git", "ls-files", "-coz", "--exclude-standard"], cwd=d, capture_output=True)
        files = [d / os.fsdecode(n) for n in r.stdout.split(b"\0") if n] if r.returncode == 0 else []
    except FileNotFoundError:
        files = []
    if not files:
        for where, dirs, names in os.walk(d):
            w = Path(where)
            dirs[:] = [
                n
                for n in dirs
                if not n.startswith(".")
                and n not in ("__pycache__", "node_modules")
                and not (w / n / "pyvenv.cfg").exists()
                and not (w / n / "CACHEDIR.TAG").exists()
            ]
            files += [w / n for n in names]
    return [f for f in files if f.is_file() and not f.name.startswith(".env")]  # secrets


def _relative(text: str, where: Path, paths: list[str]) -> str:
    """Make absolute paths relative: the server has the same layout, but elsewhere. And it has no backslashes."""
    for p in paths:
        there = Path(os.path.relpath(p, where) if Path(p).is_absolute() else p).as_posix()
        if Path(p).is_absolute() or (os.sep == "\\" and "\\" in p):
            for quoted in (json.dumps(p, ensure_ascii=False), f"'{p}'"):
                text = text.replace(quoted, json.dumps(there, ensure_ascii=False))
    return text


def _strings(v) -> list[str]:
    if isinstance(v, dict):
        v = list(v.values())
    return [v] if isinstance(v, str) else [s for x in v for s in _strings(x)] if isinstance(v, list) else []


def _refuse_local(meta: dict, file: str) -> None:
    """Refuse other ways to name local files: the server would look for them on its own disk."""
    uv = meta.get("tool", {}).get("uv", {})
    where = [meta.get(k) for k in ("project", "dependencies", "dependency-groups", "build-system")]
    bad = [s for s in _strings([*where, uv]) if re.search(r"(^|@)\s*file:|@\s*\.{0,2}/", s)]
    index = uv.get("index", [])
    links = [i.get("url", "") for i in (index if isinstance(index, list) else [index])]
    links += _strings([uv.get(k) for k in ("find-links", "index-url", "extra-index-url")])
    bad += [s for s in links if "://" not in s]
    if bad := [s for s in bad if not re.match(r"\s*funcaway\b", s, re.I)]:
        raise ValueError(f"{file}: {bad[0]!r} is on this machine; use [tool.uv.sources] with path = instead")


def _verify(files: dict[str, bytes], specs: list[str], tops: set[str]) -> None:
    """Every path the server's uv will follow must lead to something we send."""
    for name in specs:
        text = files[name].decode()
        if name.endswith(".py"):  # a PEP 723 block and nothing else
            text = "".join(line[2:] for line in text.splitlines(True) if not line.startswith("# ///"))
        meta = tomllib.loads(text)
        used = _sources(meta)
        if name.endswith(".lock"):
            for package in meta.get("package", []):
                source = package.get("source", {})
                used += [(package["name"], source[k]) for k in ("path", "directory", "editable") if k in source]
        for n, p in used:
            to = posixpath.normpath(posixpath.join(posixpath.dirname(name), p))
            if n.lower() != "funcaway" and p != "." and (posixpath.isabs(p) or to not in tops):
                raise ValueError(f"{name}: {n} = {{ path = {p!r} }} does not lead to a copy we send")


def add_local(
    spec: dict[str, bytes], where: Path, meta: dict, skip: Path | None = None
) -> tuple[dict[str, bytes], str, set[str]]:
    """Add the packages `meta`, found in `where`, takes from this machine, and those they take in turn.

    Files keep their places relative to each other, so relative paths, also those in lock files, stay
    valid. Returns the files, the directory among them that corresponds to `where`, and which are executable.
    """
    where = where.resolve()
    found: dict[Path, bytes] = {}
    tops: list[Path] = []
    todo = [(where, n, p) for n, p in _sources(meta) if n.lower() != "funcaway"]  # we send that ourselves
    _refuse_local(meta, str(where))
    if not todo:
        _verify(spec, list(spec), set())
        return spec, ".", set()
    paths = [p for _, _, p in todo]
    while todo:
        base, name, p = todo.pop()
        top = Path(os.path.normpath(base / p))  # not resolve(): the server has no symbolic links
        if top in tops:
            continue
        if not top.exists():
            raise FileNotFoundError(f"{name} = {{ path = {p!r} }}: {top} does not exist")
        tops.append(top)
        if top.is_file():
            found[top] = top.read_bytes()
            continue
        found.update((f, f.read_bytes()) for f in _files(top) if f != skip)
        if (project := top / "pyproject.toml") in found:
            text = found[project].decode()
            inner_meta = tomllib.loads(text)
            _refuse_local(inner_meta, str(project))
            inner = _sources(inner_meta)
            found[project] = _relative(text, top, [q for _, q in inner]).encode()
            todo += [(top, n, q) for n, q in inner]
    root = Path(os.path.commonpath([where, *(t if t.is_dir() else t.parent for t in tops)]))
    here = where.relative_to(root)
    out = {f.relative_to(root).as_posix(): data for f, data in found.items()}
    for name, data in spec.items():
        if not name.endswith(".lock"):  # uv writes relative paths there
            data = _relative(data.decode(), where, paths).encode()
        out[(here / name).as_posix()] = data
    specs = [(here / n).as_posix() for n in spec]
    specs += [(t.relative_to(root) / "pyproject.toml").as_posix() for t in tops if t / "pyproject.toml" in found]
    _verify(out, specs, {t.relative_to(root).as_posix() for t in tops})
    executable = {f.relative_to(root).as_posix() for f in found if os.access(f, os.X_OK)}
    return out, here.as_posix(), executable
