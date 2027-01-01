# funcaway

Add `@remote` to your function to run it on another machine, over SSH or in a container.

Built on [astral-sh/uv](https://github.com/astral-sh/uv/)

## Usage

```python
# example.py
# /// script
# dependencies = ["funcaway"]
# ///
import platform
from funcaway import remote, ssh

@remote(ssh("user@gpu-server", identity="~/.ssh/key"), deps=["torch", "numpy"])  # installed there only
def gpu():
    import torch  # everything in here runs on the server
    return platform.node(), torch.cuda.get_device_name()

if __name__ == "__main__":
    print(platform.node())  # runs here
    print(gpu())            # runs on the server, and the result comes back
```

```console
$ uv run example.py
my-laptop
('gpu-server', 'NVIDIA GeForce RTX 2070 SUPER')
```

The server needs no setup: the first call sends uv if it is missing, builds the environment in `/tmp`, and sends your script with the local modules it imports.

For more examples, see the [examples](https://github.com/u-haru/funcaway/tree/main/examples) directory.

## Installation

```bash
pip install funcaway
# or uv add funcaway
```

## Where to run

```python
from funcaway import docker, podman, remote, ssh

@remote(ssh("user@gpu-server", identity="~/.ssh/key"))
@remote("user@gpu-server")  # the same with the default key
@remote("my-server")        # a name from ~/.ssh/config
@remote(docker("name"))     # a running container; same as "docker:name"
@remote(podman("name"))
```

To choose the host when you call, use `on`:

```python
@remote  # or @remote(deps=[...]), or with a default host
def ask(prompt): ...

ask.on("user@gpu-server")("hi")
```

To go through a server, use `via` (`--via` for commands), or `ProxyJump` in `~/.ssh/config`:

```python
@remote(ssh("user@inner", via=ssh("user@gateway")))
@remote(podman("name", via=ssh("user@gpu-server")))  # a container on that server
```

## Keep the model loaded

The server process ends with your script. To keep it, put [`@tempd`](https://github.com/u-haru/tempd) below `@remote`:

```python
@remote("user@gpu-server", deps=["torch"])
@tempd(idle=300)  # exit after 5 min without calls
def ask(prompt): ...
```

## Commands

```bash
funcaway run user@gpu-server example.py   # run a whole script there
funcaway setup example.py                 # build the environments its decorators ask for ahead of time
funcaway ps user@gpu-server               # list what is running
funcaway stop user@gpu-server example.py  # or --all
funcaway clean user@gpu-server            # delete unused environments and sources
```

## Options

```python
@remote(
    "user@gpu-server",
    deps=["torch"],         # extra packages for the server
    groups=["gpu"],         # or dependency groups, if you use pyproject.toml
    include=["data/*.txt"], # more files to send
    python="3.12",          # Python version on the server
    env={"KEY": "value"},   # environment variables
    isolated=True,          # send only this function, and install only deps
)
```

```python
ask.submit(x)  # returns a Future
ask.local(x)   # run it here
ask.stop()     # stop what this file has running on the server
```

## Files

```python
import shutil
from funcaway import remote_open

with remote_open("user@gpu-server", "/data/model.safetensors", "rb") as src, open("model.safetensors", "wb") as dst:
    shutil.copyfileobj(src, dst)
```

`"wb"` writes. The file appears at the end of the `with` block, and not at all if that fails.

## Context managers

```python
@remote("user@gpu-server")
@contextmanager  # or @asynccontextmanager
def serve():
    p = subprocess.Popen(["python3", "-m", "http.server", "8000"])
    try:
        yield 8000
    finally:
        p.terminate()

with serve() as port:  # or async with
    ...
```

## Notes

- Put your main code inside `if __name__ == "__main__":`. The server imports your script, so code outside the guard would also run there.
- Arguments and return values must be picklable, and are rebuilt with the packages of the other side. Return `tensor.cpu()`, or plain types if you do not have torch here.
- Dependencies come from the script's `# /// script` block or the nearest `pyproject.toml`, and from the lock file if there is one. Packages with `path = ` in `[tool.uv.sources]` are sent too.
- On the server every `@remote` function just runs where it is called, whatever host its decorator names.
- You can call from Windows, but the server must run Linux.
- Files written on the server stay there.
- An `isolated` function must import what it uses itself, and cannot use anything else from the script.
- An exception inside a `with` block is not passed to the function on the server, which only runs its `finally`.
- Only connect to servers you trust.
