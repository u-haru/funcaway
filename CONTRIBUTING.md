# Contributing

```bash
uv run pytest  # over SSH to a throwaway container, if there is podman or docker
FUNCAWAY_TEST_HOST=user@host FUNCAWAY_TEST_IDENTITY=~/.ssh/key uv run pytest  # or to a real server
FUNCAWAY_TEST_CONTAINERS="docker:name podman:name" uv run pytest tests/test_containers.py
uv run ruff check && uv run ruff format --check && uv run ty check
uvx --from shellcheck-py shellcheck -s sh src/funcaway/boot.sh
```
