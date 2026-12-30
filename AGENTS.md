# Agent notes

## Python interpreter

- Project venv: `.venv/bin/python` (Python 3.12+, see `pyproject.toml` `requires-python`).
- Tests: `.venv/bin/python -m pytest` (system `python3` has no pytest).
- One-off scripts in this repo: `.venv/bin/python` if the venv exists, otherwise `python3`.
- Docker image / compose healthcheck uses `python` inside the container.
