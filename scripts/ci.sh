#!/usr/bin/env bash
# Everything CI checks. Run it yourself before opening a pull request: scripts/ci.sh
set -euo pipefail
cd "$(dirname "$0")/.."

as_root() { if [ "$(id -u)" = 0 ]; then "$@"; else sudo "$@"; fi; }

if ! command -v runsc >/dev/null; then
  echo "== Installing gVisor"
  curl -fsSL https://gvisor.dev/archive.key | as_root gpg --batch --yes --dearmor -o /usr/share/keyrings/gvisor.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor.gpg] https://storage.googleapis.com/gvisor/releases release main" |
    as_root tee /etc/apt/sources.list.d/gvisor.list >/dev/null
  as_root apt-get update -qq
  as_root apt-get install -y -qq runsc
fi
# Ubuntu 24.04 stops ordinary users from creating sandboxes. CI machines are thrown away, so it is
# switched off there. On your own machine this script only tells you.
restricted=/proc/sys/kernel/apparmor_restrict_unprivileged_userns
if [ "$(id -u)" != 0 ] && [ -r "$restricted" ] && [ "$(cat "$restricted")" = 1 ]; then
  if [ "${CI:-}" = true ]; then
    sudo sysctl -q -w kernel.apparmor_restrict_unprivileged_userns=0
  else
    echo "This Ubuntu blocks sandboxes for ordinary users. See \"The sandbox\" in README.md." >&2
    exit 1
  fi
fi

echo "== Installing"
python3 -m venv .venv
.venv/bin/pip install -q --disable-pip-version-check -r requirements.txt '.[anthropic]'

echo "== Sandbox"
.venv/bin/python -c 'from safelane.core.sandbox import self_test; print("  " + ", ".join(sorted(self_test())))'

echo "== Tests"
.venv/bin/python -m pytest -q -n auto -p no:cacheprovider --disable-warnings

echo "== Dashboard"
(cd platform_app/frontend && npm ci --silent && npm run build --silent >/dev/null)

echo "== Demo"
.venv/bin/safelane demo
