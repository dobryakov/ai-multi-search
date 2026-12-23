#!/bin/sh
# Единая точка входа для тестов: на хосте (Ubuntu/glibc) использует .venv,
# внутри kanban OpenCode runner (Alpine/musl) — отдельный .venv-runner,
# т.к. это разные платформы и один venv не может обслуживать обе.
# .venv-runner создаётся один раз:
#   docker run --rm -v "$PWD":/workspace -w /workspace kanban-opencode-runner:<tag> \
#     sh -c 'python3 -m venv .venv-runner && .venv-runner/bin/pip install -e .[dev]'
set -e
cd "$(dirname "$0")/.."

if [ -x .venv/bin/python3 ] && .venv/bin/python3 -c "import pytest" >/dev/null 2>&1; then
  PY=.venv/bin/python3
elif [ -x .venv-runner/bin/python3 ] && .venv-runner/bin/python3 -c "import pytest" >/dev/null 2>&1; then
  PY=.venv-runner/bin/python3
else
  echo "test.sh: no usable venv found (.venv or .venv-runner with pytest installed)" >&2
  exit 1
fi

exec "$PY" -m pytest "$@"
