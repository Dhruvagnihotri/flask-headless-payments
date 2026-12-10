#!/usr/bin/env bash
# Publish flask-headless-payments to PyPI using an API token. Nothing is committed or pushed.
#
#   PYPI_TOKEN=pypi-xxx ./publish_payments.sh              publish the version in flask_headless_payments/__version__.py
#   PYPI_TOKEN=pypi-xxx BUMP=patch ./publish_payments.sh   bump first (patch|minor|major)
#   DRY_RUN=1 ./publish_payments.sh                        test, build and `twine check` only
#
# The token is passed to twine through the environment (TWINE_PASSWORD), never
# on the command line where `ps` would show it. Builds and tests run in a
# throwaway virtualenv outside the repo, so nothing heavy lands in the synced tree.
set -euo pipefail
cd "$(dirname "$0")"

DIST=flask-headless-payments
VERSION_FILE=flask_headless_payments/__version__.py
PYTHON=${PYTHON:-python3}

if [ -z "${DRY_RUN:-}" ] && [ -z "${PYPI_TOKEN:-}" ]; then
  echo "Error: PYPI_TOKEN is not set. Usage: PYPI_TOKEN=... ./publish_payments.sh" >&2
  exit 1
fi

read_version() { sed -nE 's/^__version__ = "([^"]+)".*/\1/p' "$VERSION_FILE"; }

if [ -n "${BUMP:-}" ]; then
  "$PYTHON" - "$VERSION_FILE" "$BUMP" <<'PY'
import re, sys
path, part = sys.argv[1], sys.argv[2]
src = open(path).read()
major, minor, patch = map(int, re.search(r'__version__ = "(\d+)\.(\d+)\.(\d+)"', src).groups())
if part == 'major': major, minor, patch = major + 1, 0, 0
elif part == 'minor': minor, patch = minor + 1, 0
elif part == 'patch': patch += 1
else: sys.exit("BUMP must be patch, minor or major")
open(path, 'w').write(re.sub(r'__version__ = "[^"]+"', f'__version__ = "{major}.{minor}.{patch}"', src, count=1))
PY
fi
VERSION=$(read_version)
[ -n "$VERSION" ] || { echo "Error: could not read version from $VERSION_FILE" >&2; exit 1; }
echo "Publishing ${DIST}==${VERSION}"

status=$(curl -s -o /dev/null -w '%{http_code}' "https://pypi.org/pypi/${DIST}/${VERSION}/json" || true)
if [ "$status" = "200" ]; then
  echo "Error: ${DIST} ${VERSION} is already on PyPI. Bump the version (or use BUMP=patch)." >&2
  exit 1
fi

WORK=$(mktemp -d "${TMPDIR:-/tmp}/${DIST}-publish.XXXXXX")
trap 'rm -rf "$WORK" ./build ./*.egg-info' EXIT
"$PYTHON" -m venv "$WORK/venv"
VPY="$WORK/venv/bin/python"
"$VPY" -m pip install -q --upgrade pip build twine
"$VPY" -m pip install -q -e ".[dev]" pytest

echo "Running tests..."
"$VPY" -m pytest -q -p no:cacheprovider

echo "Building..."
rm -rf dist build ./*.egg-info
"$VPY" -m build --outdir "$WORK/dist" >/dev/null
"$VPY" -m twine check "$WORK/dist"/*
ls -1 "$WORK/dist"

if [ -n "${DRY_RUN:-}" ]; then
  echo "DRY_RUN set: not uploading."
  exit 0
fi

TWINE_USERNAME=__token__ TWINE_PASSWORD="$PYPI_TOKEN" "$VPY" -m twine upload --non-interactive "$WORK/dist"/*
echo "Published ${DIST} ${VERSION}: https://pypi.org/project/${DIST}/${VERSION}/"
