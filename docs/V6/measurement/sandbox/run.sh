#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
root=$(realpath ../../../..)
python="$root/.venv/bin/python"
if [[ ! -d .deps/psycopg_pool ]]; then
  "$python" -m pip install --no-deps --target .deps psycopg-pool==3.2.6
fi
tmp=$(mktemp -d)
trap 'rmdir "$tmp" 2>/dev/null || true' EXIT
if [[ $# == 0 ]]; then set -- measure.py distributed.py; fi
env -i PATH="$PATH" HOME="$tmp" PYTHONPATH="$PWD/.deps:$root/backend:$root/backend/test" PYTHON_DOTENV_DISABLED=1 \
  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONHASHSEED=0 TZ=UTC \
  "$python" -B -m pytest -p V6.conftest -p no:cacheprovider -q --tb=short "$@"
