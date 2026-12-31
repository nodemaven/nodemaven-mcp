#!/usr/bin/env bash
# Installs one released version of nodemaven-mcp from PyPI and restarts the service.
# Safe to run again. Run as root on Debian 12+ or Ubuntu 24.04+: deploy.sh 0.2.6
set -euo pipefail

version=${1:?usage: deploy.sh VERSION}
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "bad version: $version" >&2; exit 2; }

here=$(cd "$(dirname "$0")" && pwd)
base=/opt/nodemaven-mcp
umask 022

missing=()
for package in caddy curl python3-venv; do
  status=$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)
  [[ $status == *'ok installed' ]] || missing+=("$package")
done
if ((${#missing[@]})); then
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -yq "${missing[@]}"
fi

# Each version has its own virtualenv, and `current` points at the one in use.
target=$base/$version
if [[ ! -e $target/.installed ]]; then
  mkdir -p "$base"
  python3 -m venv --clear "$target"
  "$target/bin/pip" install -q --disable-pip-version-check "nodemaven-mcp==$version"
  touch "$target/.installed"
fi

healthy() {
  local body
  for _ in {1..20}; do
    body=$(curl -fsS -m 5 -H 'Host: mcp.nodemaven.com' http://127.0.0.1:8000/health 2>/dev/null || true)
    [[ $body == *'"ok"'* ]] && return 0
    sleep 1
  done
  return 1
}

previous=$(readlink "$base/current" || true)
install -m 644 "$here/nodemaven-mcp.service" /etc/systemd/system/nodemaven-mcp.service
ln -sfn "$target" "$base/current"
systemctl daemon-reload
systemctl enable -q nodemaven-mcp
systemctl restart nodemaven-mcp

if ! healthy; then
  echo "nodemaven-mcp $version did not become healthy" >&2
  journalctl -u nodemaven-mcp -n 30 --no-pager >&2 || true
  if [[ -n $previous && $previous != "$target" ]]; then
    echo "rolling back to $previous" >&2
    ln -sfn "$previous" "$base/current"
    systemctl restart nodemaven-mcp
  fi
  exit 1
fi

# The site is a file of its own, so other sites on this Caddy are left alone.
mkdir -p /etc/caddy/conf.d /etc/caddy/nodemaven-mcp
# The catalog names the version that runs, also after a roll back.
sed "s/\"version\": \"[^\"]*\"/\"version\": \"$version\"/" "$here/ai-catalog.json" \
  > /etc/caddy/nodemaven-mcp/ai-catalog.json
install -m 644 "$here/nodemaven-mcp.caddy" /etc/caddy/conf.d/nodemaven-mcp.caddy
grep -qxF 'import conf.d/*.caddy' /etc/caddy/Caddyfile \
  || printf '\nimport conf.d/*.caddy\n' >> /etc/caddy/Caddyfile
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl enable -q --now caddy
systemctl reload caddy

echo "nodemaven-mcp $version is running"
