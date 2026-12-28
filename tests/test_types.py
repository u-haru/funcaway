"""Editors and type checkers must see through @remote."""

import subprocess
import sys

CODE = """from concurrent.futures import Future
from funcaway import remote

@remote("host")
def f(a: int, b: str = "") -> list[int]: return [a]

x: list[int] = f(1, b="x")
y: Future[list[int]] = f.submit(1)
z: list[int] = f.local(1)
f("wrong")
"""


def test_signature_is_kept(tmp_path):
    (tmp_path / "t.py").write_text(CODE)
    p = subprocess.run(
        [sys.executable, "-m", "ty", "check", "--output-format", "concise", "--python", sys.prefix, "t.py"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    errors = [line for line in p.stdout.splitlines() if line.startswith("t.py:")]
    assert len(errors) == 1 and errors[0].startswith("t.py:10:"), p.stdout + p.stderr
